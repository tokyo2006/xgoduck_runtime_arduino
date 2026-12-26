"""Cached forward-only ToF guard. No hardware I/O in policy/control calls."""
import copy
import json
import math
from pathlib import Path
import threading
import time

# Accept the former clearance and coverage settings in existing board files.
DEFAULTS = dict(enabled=True, stop_mm=100., slow_mm=150., clear_margin_mm=50.,
                max_age_ms=600., rows=[2, 6], columns=[2, 6], min_valid_zones=3)

# Fail-closed timing: tolerate brief dropouts, then hold forward travel.
FAULT_GRACE_S = 1.2
RECOVER_FRAMES = 2


def load_settings(path):
    try:
        values = json.loads(Path(path).read_text())
    except FileNotFoundError:
        values = {}
    return validate_settings(values)


def validate_settings(values):
    settings = copy.deepcopy(DEFAULTS)
    if not isinstance(values, dict) or set(values)-set(settings):
        raise ValueError('Unknown obstacle avoidance settings')
    settings.update(values)
    if type(settings['enabled']) is not bool:
        raise ValueError('enabled must be boolean')
    for key in ('stop_mm', 'slow_mm', 'clear_margin_mm', 'max_age_ms'):
        if isinstance(settings[key], bool) or not isinstance(settings[key], (int, float)) or not math.isfinite(settings[key]):
            raise ValueError('Avoidance distances and age must be finite numbers')
    if not (100 <= settings['stop_mm'] < settings['slow_mm'] <= 2000
            and 0 <= settings['clear_margin_mm'] <= 500 and 200 <= settings['max_age_ms'] <= 1000):
        raise ValueError('Obstacle avoidance settings are outside supported limits')
    for key in ('rows', 'columns'):
        v = settings[key]
        if not isinstance(v, list) or len(v) != 2 or any(type(n) is not int for n in v) or not 0 <= v[0] < v[1] <= 8:
            raise ValueError('ToF region must be an interval within the 8x8 grid')
    area = (settings['rows'][1]-settings['rows'][0])*(settings['columns'][1]-settings['columns'][0])
    if type(settings['min_valid_zones']) is not int or not 1 <= settings['min_valid_zones'] <= area:
        raise ValueError('Invalid minimum ToF zone coverage')
    return settings


class ForwardAvoidance:
    def __init__(self, monitor, *, settings=None, settings_path=None, clock=time.monotonic):
        self.monitor, self.clock = monitor, clock
        self.settings_path = Path(settings_path) if settings_path is not None else None
        self.settings = copy.deepcopy(DEFAULTS)
        self.config_error = ''
        try:
            if settings_path is not None:
                self.settings = load_settings(settings_path)
            if settings is not None:
                self.settings = validate_settings(dict(self.settings, **settings))
        except (OSError, ValueError, TypeError) as exc:
            self.config_error = str(exc)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.frame, self.received = {}, self.clock()
        self.distance, self.valid = None, 0
        self.speed = .2
        self.stop_count, self.last_stop = 0, None
        # Fail-closed memory: a sensor that never answered must not wedge the
        # duck, but one that goes silent after working has to stop forward travel.
        self.ever_available = False
        self.fault_since = None
        self.good_streak = 0
        self.no_target = False

    def _thresholds(self):
        # Give faster Roller travel an additional distance margin.
        extra = max(0., self.speed-.2)*750.
        return self.settings['stop_mm']+extra, self.settings['slow_mm']+extra

    def update(self, frame):
        now = self.clock()
        with self.lock:
            self.frame, self.received = dict(frame), now
            values, targets = [], 0
            grid = frame.get('grid_mm')
            counts = frame.get('target_count')
            rows = range(self.settings['rows'][0], self.settings['rows'][1])
            cols = range(self.settings['columns'][0], self.settings['columns'][1])
            if isinstance(grid, list) and len(grid) == 8 and all(isinstance(r, list) and len(r) == 8 for r in grid):
                for y in rows:
                    for x in cols:
                        value = grid[y][x]
                        if not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
                            values.append(float(value))
                        if (isinstance(counts, list) and len(counts) == 64
                                and isinstance(counts[y*8+x], int) and counts[y*8+x] > 0):
                            targets += 1
            self.valid, self.distance = len(values), min(values) if values else None
            # A fresh frame with no targets in the region means "nothing in range"
            # (empty hallway), not a broken sensor.
            self.no_target = bool(self.valid == 0 and targets == 0
                                  and counts is not None and self._fresh(frame, now))
            healthy = self._fresh(frame, now) and (self.distance is not None or self.no_target)
            if healthy:
                self.ever_available = True
                self.good_streak += 1
                if self.good_streak >= RECOVER_FRAMES:
                    self.fault_since = None
            else:
                self.good_streak = 0
                if self.fault_since is None:
                    self.fault_since = now

    def _fresh(self, frame, now):
        """Frame carries a current ranging snapshot; distance may still be absent."""
        seq, age = frame.get('seq'), frame.get('age_ms')
        if isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age):
            return False
        age = float(age) + max(0., now-self.received)*1000
        return bool(not self.config_error and frame.get('state') == 'ranging'
                    and frame.get('fresh') is True and type(seq) is int and seq > 0
                    and 0 <= age <= self.settings['max_age_ms'])

    def _available(self, age):
        seq = self.frame.get('seq')
        return bool(not self.config_error and self.frame.get('state') == 'ranging'
                    and self.frame.get('fresh') is True and type(seq) is int and seq > 0
                    and not isinstance(age, bool) and isinstance(age, (int, float))
                    and math.isfinite(age) and 0 <= age <= self.settings['max_age_ms']
                    and self.distance is not None)

    def _snapshot(self, speed=None):
        if speed is not None and speed > 0:
            self.speed = float(speed)
        stop, slow = self._thresholds()
        age = self.frame.get('age_ms')
        age = (float(age)+(self.clock()-self.received)*1000
               if not isinstance(age, bool) and isinstance(age, (int, float)) and math.isfinite(age) else None)
        enabled = self.settings['enabled']
        available = self._available(age)
        healthy = self._fresh(self.frame, self.clock()) and (self.distance is not None or self.no_target)
        # A latched fault stays in force until two consecutive good frames arrive,
        # so one lucky frame cannot resume a walk into whatever blinded the sensor.
        faulted = (self.ever_available and self.fault_since is not None
                   and self.clock()-self.fault_since >= FAULT_GRACE_S)
        reason, scale, state = '', 1., 'clear'
        sensor_state = self.frame.get('state')
        if not enabled:
            state = 'disabled'
        elif self.config_error:
            scale, state = 0., 'unavailable'
            reason = '避障配置无效：'+self.config_error
        elif faulted:
            scale, state = 0., 'fault'
            reason = '前方测距已中断，暂时停止前进并保持平衡。可以后退或原地转向。'
        elif sensor_state in ('absent', 'offline'):
            state = sensor_state
        elif not healthy:
            state = 'unavailable'
        elif self.distance is None:
            state = 'clear'
        elif self.distance <= stop:
            scale, state = 0., 'blocked'
            reason = f'前方约 {self.distance/10:.0f} 厘米有障碍，已停止前进并保持平衡。可以后退或原地转向。'
        elif self.distance < slow:
            scale, state = max(0., min(1., (self.distance-stop)/(slow-stop))), 'slowing'
        return dict(enabled=enabled, available=available, state=state, scale=scale,
                    forward_ready=scale > 0,
                    front_distance_mm=self.distance if available else None,
                    valid_front_zones=self.valid, age_ms=age, frame_seq=self.frame.get('seq'),
                    stop_distance_mm=stop, slow_distance_mm=slow, blocking_reason=reason,
                    roi_rows=list(self.settings['rows']), roi_columns=list(self.settings['columns']),
                    stop_count=self.stop_count, last_stop=dict(self.last_stop) if self.last_stop else None)

    def set_enabled(self, enabled):
        """开关避障并把选择持久化到板端配置文件。"""
        if type(enabled) is not bool:
            raise ValueError('enabled must be boolean')
        if self.config_error:
            raise ValueError(self.config_error)
        if self.settings['enabled'] != enabled:
            updated = dict(self.settings, enabled=enabled)
            if self.settings_path is not None:
                pending = self.settings_path.with_suffix('.tmp')
                self.settings_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    pending.write_text(json.dumps(updated, indent=2) + '\n')
                    pending.replace(self.settings_path)
                finally:
                    pending.unlink(missing_ok=True)
            with self.lock:
                self.settings = updated
        return {'enabled': enabled}

    def status(self):
        with self.lock:
            return self._snapshot()

    def preview(self, vx):
        with self.lock:
            return self._snapshot(vx)

    def limit(self, twist):
        values = list(twist) if twist is not None else [0., 0., 0.]
        if values[0] > 0:
            values[0] *= self.preview(values[0])['scale']
        return values

    def stopped(self, requested_vx, source, decision):
        with self.lock:
            self.stop_count += 1
            self.last_stop = dict(sequence=self.stop_count, requested_vx=requested_vx,
                source=source, reason=decision['blocking_reason'], distance_mm=decision['front_distance_mm'],
                time_monotonic=self.clock())
        print('[forward-avoidance]', self.last_stop['reason'], flush=True)

    def start(self):
        if not self.settings['enabled']:
            return
        def run():
            while not self.stop_event.is_set():
                try:
                    # status renews the monitor lease. Its worker alone calls
                    # the MCU at 15 Hz, even with all browser pages closed.
                    self.update(self.monitor.status())
                except Exception as exc:
                    self.update(dict(state='unavailable', fresh=False, error_message=str(exc)))
                self.stop_event.wait(.05)
        self.thread = threading.Thread(target=run, name='forward-tof', daemon=True)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2)


class GuardedWalkingPolicy:
    """Only walking/roller command input is guarded; model math stays unchanged."""
    def __init__(self, policy, guard):
        object.__setattr__(self, '_policy', policy)
        object.__setattr__(self, '_guard', guard)

    def __getattr__(self, name):
        return getattr(self._policy, name)

    def __setattr__(self, name, value):
        setattr(self._policy, name, value)

    def infer(self, grav, gyro_rad, angles_deg, vels_deg, cmd=None, head=None):
        return self._policy.infer(grav, gyro_rad, angles_deg, vels_deg,
                                  self._guard.limit(cmd), head)
