"""Background contact odometry for XGO Duck.

The controller runs its own 50 Hz policy loop; this small, independent worker
historises 50 Hz state samples and advances the contact odometry ported from
Microduck.  It never writes motor commands.  It reads only the existing
feedback/filter snapshots under the controller's lock, so the 50 Hz policy loop
is unaffected, and it stops integrating whenever the robot is not in an
ordinary standing/walking state.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import math
import threading
import time

from duck_kinematics import (Odometry, qmul, qyaw, level_from_gravity,
                             angles_deg_to_official)
from tof_geometry import Sample

SAMPLE_PERIOD = 0.02          # 50 Hz, like the official odometry
STALE_S = 0.25
HISTORY = 50


@dataclass(frozen=True, slots=True)
class _Input:
    seq: int
    angles_deg: tuple
    gravity: tuple
    gyro_rad: tuple
    now: float
    head: tuple
    ready: bool
    reason: str
    stationary: bool = False


class OdometryTracker:
    """Runs 50 Hz odometry and keeps the last second of pose/head samples."""

    def __init__(self, controller, *, clock=time.monotonic, period=SAMPLE_PERIOD):
        self.controller = controller
        self.clock = clock
        self.period = period
        self.odometry = Odometry()
        self.history = deque(maxlen=HISTORY)
        self.generation = 0
        self.ready = False
        self.reason = 'waiting for standing feedback'
        self.last_sample = None
        self.last_update = None
        self.last_seq = None
        self._yaw = 0.0
        self._yaw_bias = 0.0
        self._last_t = None
        self._reset_pending = True
        self._stop = threading.Event()
        self.thread = None
        self._lock = threading.Lock()

    # -- status / history -------------------------------------------------
    def status(self):
        with self._lock:
            sample = self.last_sample
            if sample is None:
                return dict(ready=False, reason=self.reason, generation=self.generation,
                            x=None, y=None, yaw=None, z=None, age_ms=None)
            age = max(0.0, self.clock() - sample.t)
            return dict(ready=bool(self.ready and age <= STALE_S), reason=self.reason,
                        generation=self.generation,
                        x=sample.pose[0], y=sample.pose[1], yaw=sample.pose[2],
                        z=sample.trunk_height_m, age_ms=age * 1000.0,
                        anchor_foot=self.odometry.anchor_foot, samples=len(self.history),
                        yaw_bias_dps=math.degrees(self._yaw_bias))

    def latest(self):
        with self._lock:
            return self.last_sample

    def history_samples(self):
        with self._lock:
            return tuple(self.history)

    def nearest(self, t):
        with self._lock:
            if not self.history:
                return None
            return min(self.history, key=lambda s: abs(s.t - t))

    def current(self, now=None):
        """Latest sample with its timestamp advanced to now (same pose)."""
        now = self.clock() if now is None else now
        with self._lock:
            return replace(self.last_sample, t=now) if self.last_sample is not None else None

    # -- worker -----------------------------------------------------------
    def reset(self):
        with self._lock:
            self.odometry.reset()
            self.history.clear()
            self.last_sample = None
            self.last_update = None
            self.last_seq = None
            self._yaw = 0.0
            self._last_t = None
            self._reset_pending = True
            self.generation += 1
            self.ready = False

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return self
        self.thread = threading.Thread(target=self._run, name='duck-odometry', daemon=True)
        self.thread.start()
        return self

    def close(self):
        self._stop.set()
        if self.thread is not None:
            self.thread.join(timeout=2)

    def _read_input(self):
        c = self.controller
        with c.lock:
            fb = c.feedback
            filt = c.filtered
            if fb is None or filt is None or fb.seq == self.last_seq:
                return None
            now = self.clock()
            if now - (self.last_update or -1e9) < self.period * 0.8:
                return None
            mode = c.mode
            phase = getattr(c.recovery, 'phase', None)
            action = c.action_preparation is not None
            sit = c.sitstand_phase != 'idle'
            kick = bool(c.kick_until and now < c.kick_until)
            roulade = c._roulade_on(now) if hasattr(c, '_roulade_on') else bool(c.roulade_until)
            pick = c.pick_active
            emotion = c._active_emotion is not None
            enabled = bool(fb.enabled)
            imu_ok = bool(fb.imu_ok)
            ready = (enabled and imu_ok and mode in ('policy', 'hold')
                     and phase == 'walk' and not (action or sit or kick or roulade or pick or emotion))
            reason = ''
            if not ready:
                if not enabled:
                    reason = 'motors are not enabled'
                elif mode not in ('policy', 'hold'):
                    reason = 'not in hold/policy mode'
                elif phase != 'walk':
                    reason = f'recovery phase is {phase}'
                elif action or sit or kick or roulade or pick or emotion:
                    reason = 'a special action is running'
                elif not imu_ok:
                    reason = 'IMU has no valid sample'
            head_idx = (10, 11, 12, 13)  # servo IDs 30-33 in MOTOR_IDS order
            head = tuple(math.radians(fb.angles[i]) for i in head_idx)
            # A zero command does not prove the robot is still (the policy
            # can balance or drift), but it does mean we are not commanding a
            # turn.  Bias adaptation is allowed only then, with a sanity cap
            # on the observed rate and no heading-hold correction.
            twist = getattr(c, 'twist', None)
            heading = getattr(c, 'heading', None)
            stationary = (twist is not None and len(twist) == 3
                          and all(abs(float(v)) <= 1e-9 for v in twist)
                          and not (heading is not None
                                   and abs(float(getattr(heading, 'correction', 0.0))) > 1e-9))
            return _Input(fb.seq, tuple(fb.angles), tuple(filt['grav']), tuple(filt['gyro_rad']),
                          now, head, ready, reason, stationary)

    def _run(self):
        while not self._stop.is_set():
            try:
                inp = self._read_input()
                if inp is not None:
                    self._consume(inp)
            except Exception as exc:  # keep the worker alive; the reason is visible in status
                with self._lock:
                    self.ready = False
                    self.reason = 'odometry error: ' + str(exc)[:160]
            self._stop.wait(0.008)

    def _consume(self, inp):
        if not inp.ready:
            with self._lock:
                if self.ready or self.last_sample is not None or not self._reset_pending:
                    self.odometry.reset()
                    self.history.clear()
                    self.last_sample = None
                    self._yaw = 0.0
                    self._last_t = None
                    self._reset_pending = True
                    self.generation += 1
                self.ready = False
                self.reason = inp.reason
                self.last_seq = inp.seq
                self.last_update = inp.now
            return

        with self._lock:
            if self._reset_pending:
                self.odometry.reset()
                self._yaw = 0.0
                self._last_t = None
                self._reset_pending = False
            dt = max(0.0, inp.now - self._last_t) if self._last_t is not None else self.period
            dt = min(dt, 0.1)
            g = inp.gravity
            gyro = inp.gyro_rad
            denom = g[1]*g[1] + g[2]*g[2]
            if denom > 0.01 and dt > 0:
                raw_rate = -(gyro[1]*g[1] + gyro[2]*g[2]) / denom
                # The 2026-12-14 gyro zero is only accurate to about 0.6 deg/s
                # on this Duck; over a minute that becomes an obvious heading
                # error.  While standing with no commanded twist, average the
                # measured yaw rate into a slow bias estimate.  Large rates
                # (being picked up / pushed) are rejected, and commanded turns
                # are excluded by the stationary gate in _read_input.
                if inp.stationary and abs(raw_rate) < 0.20:
                    alpha = min(1.0, dt / 0.5)
                    self._yaw_bias += alpha * (raw_rate - self._yaw_bias)
                    self._yaw += (raw_rate - self._yaw_bias) * dt
                else:
                    self._yaw += raw_rate * dt
            self._last_t = inp.now
            quat = qmul(qyaw(self._yaw), level_from_gravity(g))
            joints = angles_deg_to_official(inp.angles_deg)
            self.odometry.update(joints, quat)
            pos = self.odometry.position
            # qyaw * level can have a small Euler-yaw offset while the trunk
            # is tilted; the integrated heading is the pose heading we want.
            sample = Sample(inp.now, (pos[0], pos[1], self._yaw), inp.head,
                            g, pos[2])
            self.history.append(sample)
            self.last_sample = sample
            self.ready = True
            self.reason = ''
            self.last_seq = inp.seq
            self.last_update = inp.now


class ManualOdometry:
    """A deterministic tracker for tests / simulation (no thread, no controller)."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.odometry = Odometry()
        self.history = deque(maxlen=HISTORY)
        self.generation = 0
        self.ready = False
        self.reason = 'manual'
        self.last_sample = None
        self._yaw = 0.0
        self._last_t = None
        self._reset_pending = True

    def reset(self):
        self.odometry.reset()
        self.history.clear()
        self.last_sample = None
        self._yaw = 0.0
        self._last_t = None
        self._reset_pending = True
        self.generation += 1
        self.ready = False

    def update(self, t, angles_deg, gravity=(0.0, 0.0, -1.0), gyro_rad=(0.0, 0.0, 0.0),
               *, head=(0.0, 0.0, 0.0, 0.0), ready=True):
        if not ready:
            self.ready = False
            return None
        if self._reset_pending:
            self.odometry.reset()
            self._yaw = 0.0
            self._last_t = None
            self._reset_pending = False
        dt = self.period if self._last_t is None else min(0.1, max(0.0, t - self._last_t))
        g = tuple(gravity)
        denom = g[1]*g[1] + g[2]*g[2]
        if denom > 0.01 and dt:
            self._yaw -= (gyro_rad[1]*g[1] + gyro_rad[2]*g[2]) / denom * dt
        self._last_t = t
        quat = qmul(qyaw(self._yaw), level_from_gravity(g))
        self.odometry.update(angles_deg_to_official(angles_deg), quat)
        pos = self.odometry.position
        sample = Sample(t, (pos[0], pos[1], self._yaw), tuple(head), g, pos[2])
        self.history.append(sample)
        self.last_sample = sample
        self.ready = True
        return sample

    period = SAMPLE_PERIOD

    def status(self):
        s = self.last_sample
        if s is None:
            return dict(ready=False, reason=self.reason, generation=self.generation,
                        x=None, y=None, yaw=None, z=None, age_ms=None)
        return dict(ready=self.ready, reason=self.reason, generation=self.generation,
                    x=s.pose[0], y=s.pose[1], yaw=s.pose[2], z=s.trunk_height_m,
                    age_ms=max(0.0, self.clock() - s.t) * 1000.0,
                    anchor_foot=self.odometry.anchor_foot, samples=len(self.history))

    def current(self, now=None):
        now = self.clock() if now is None else now
        return replace(self.last_sample, t=now) if self.last_sample is not None else None

    def nearest(self, t):
        if not self.history:
            return None
        return min(self.history, key=lambda s: abs(s.t - t))

    def history_samples(self):
        return tuple(self.history)
