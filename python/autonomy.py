"""Free exploration manager for XGO Duck.

One armed mode, one owner of the twist, and a deliberately small API:

    set_mode('explore' | 'off')   explicit user intent (API / MCP / button)
    takeover_web()                a manual web command is about to arrive
    stop(reason)                  hard stop, hand motion ownership back to 'web'

While armed, a 20 Hz thread feeds the ToF obstacle model and
:class:`explore.ExploreBrain`, then sends ordinary ``controller.command``
twists with source ``autonomy``.  All the existing readiness, ToF guard,
feedback and watchdog checks stay in front of it.  A manual joystick,
gamepad or mobile-cockpit lease temporarily suspends the mode; it resumes
after one second of no manual input and a fresh standing confirmation.  A
voice motion action, a mode change, a special action, a fall or a fault
cancels the mode permanently (the user must ask to explore again).

The manager never calls the MCU or the Bridge directly.
"""
from __future__ import annotations

from dataclasses import replace
import math
import threading
import time

from explore_cycle import ExploreCycleBrain
from motion_feedback import LEG_IDS
from odometry_tracker import STALE_S as ODO_STALE_S
from tof_geometry import ObstacleModel, FRESH_S

EXPLORE = 'explore'
OFF = 'off'
RESUME_GRACE_S = 1.0
TOF_POLL_S = 0.05
MAX_DT = 0.25
EXPLORE_TILT_STOP_DEG = 25.0   # earlier than the controller's 55-degree fall detector


class AutonomyManager:
    def __init__(self, controller, access, tof, odometry, *, clock=time.monotonic,
                 tick=0.05, brain_factory=None, tof_warmup_s=2.0, feedback=None,
                 feedback_busy=None):
        self.controller = controller
        self.access = access
        self.tof = tof
        self.odometry = odometry
        self.clock = clock
        self.tick_s = float(tick)
        self.tof_warmup_s = float(tof_warmup_s)
        self._feedback = feedback if callable(feedback) else None
        self._feedback_busy = feedback_busy if callable(feedback_busy) else None
        self._feedback_at = {}
        self._brain_factory = brain_factory or (lambda: ExploreCycleBrain(seed=None))
        self._lock = access.lock                    # controller RLock, recursive
        self.mode = OFF
        self.brain = None
        self.obstacles = ObstacleModel()
        self.last_reason = 'idle'
        self.last_state = None
        self.last_command = None
        self.last_goal = None
        self.last_gate = None
        self.last_obstacle = None
        self.last_energy = None
        self.last_tof_at = None
        self.started_at = None
        self.suspended_reason = ''
        self.suspended_since = None
        self._resume_after = None
        self._last_tick = None
        self._last_tof_seq = None
        self._last_odometry_generation = None
        self._observe_hold = False
        self._observe_pending = False
        self._stop = threading.Event()
        self.thread = None

    # -- lifecycle --------------------------------------------------------
    def start_worker(self):
        if self.thread is not None and self.thread.is_alive():
            return self
        self.thread = threading.Thread(target=self._run, name='duck-autonomy', daemon=True)
        self.thread.start()
        return self

    def close(self):
        self._stop.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
        try:
            self.stop('shutdown')
        except Exception:
            pass

    # -- status -----------------------------------------------------------
    def _tof_problem(self):
        """Return a reason if the ToF sample is not usable for starting."""
        try:
            snapshot = self.tof.status()
        except Exception as exc:
            return 'ToF 读取失败: ' + str(exc)[:120]
        if not isinstance(snapshot, dict):
            return 'ToF 数据不可用'
        if snapshot.get('state') != 'ranging':
            return 'ToF 尚未返回测距数据'
        if not snapshot.get('fresh'):
            return 'ToF 数据已过期'
        seq = snapshot.get('seq')
        if type(seq) is not int or seq <= 0:
            return 'ToF 没有有效帧'
        return ''

    def _start_block(self, status, check_tof=True):
        c = self.controller
        if c.mode != 'policy':
            return '请先切到「行走 / 起身」模式并站稳，再开启自由探索。'
        if status.get('enabled') is not True:
            return '舵机尚未使能，请先站起来。'
        if getattr(c, 'battery_phase', 'normal') != 'normal':
            return '电量低，暂不开始自由探索。'
        if status.get('fault_hold') or status.get('bridge_recovery'):
            return '运动反馈暂时中断，无法开始自由探索。'
        recovery = status.get('recovery') or {}
        if recovery.get('phase') != 'walk':
            return '小鸭正在起身或恢复，请站稳后再试。'
        if status.get('action_preparation', {}).get('active'):
            return '小鸭正在准备动作，请稍后再试。'
        if (status.get('pick') or {}).get('active') or (status.get('roulade') or {}).get('active'):
            return '小鸭正在执行动作，请稍后再试。'
        sit = status.get('sitstand') or {}
        if sit.get('active'):
            return '小鸭正在坐下或站起，请站稳后再试。'
        for key in ('left_kick', 'right_kick'):
            if (status.get(key) or {}).get('active'):
                return '小鸭正在踢腿，请稍后再试。'
        if (status.get('custom_emotion') or {}).get('active'):
            return '小鸭正在播放表情，请稍后再试。'
        if self.access._action_running() or self.access.pending:
            return '小鸭仍有动作在排队或执行，请稍后再试。'
        return ''

    def _idle_block(self, status):
        c = self.controller
        if c.mode != 'policy':
            return '请先在「行走 / 起身」模式站稳。'
        if status.get('enabled') is not True:
            return '请先让小鸭站起来。'
        if getattr(c, 'battery_phase', 'normal') != 'normal':
            return '电量低。'
        if status.get('fault_hold') or status.get('bridge_recovery'):
            return '运动反馈暂时中断。'
        if (status.get('recovery') or {}).get('phase') != 'walk':
            return '小鸭正在起身或恢复。'
        if status.get('action_preparation', {}).get('active'):
            return '正在准备动作。'
        if any((status.get(k) or {}).get('active') for k in
               ('pick', 'roulade', 'left_kick', 'right_kick', 'custom_emotion')):
            return '小鸭正在执行动作。'
        if (status.get('sitstand') or {}).get('active'):
            return '小鸭正在坐下或站起。'
        if self.access._action_running() or self.access.pending:
            return '小鸭仍有动作在排队或执行。'
        return ''

    def _takeover_block(self):
        c = self.controller
        if c.input_source != 'web':
            return '当前由手柄、手机或语音控制；请先停止它们，再开启自由探索。'
        if self.access.gamepad is not None and self.access.gamepad.enabled:
            return '手柄控制已启用；请先在设置里关闭手柄控制。'
        if self.access.cockpit_driver is not None and self.access.clock() < self.access.cockpit_deadline:
            return '手机摇杆仍在控制；请松开摇杆后再开启自由探索。'
        if any(abs(v) > 1e-9 for v in c.twist):
            return '请先松开摇杆，再开启自由探索。'
        return ''

    def status(self):
        with self._lock:
            now = self.clock()
            try:
                st = self.controller.lease_status()
            except Exception:
                st = {}
            block = ''
            if self.mode == OFF:
                # Read-only status must not create a ToF sampling lease by
                # itself; the start path checks ToF freshness when clicked.
                block = self._start_block(st, check_tof=False) or self._takeover_block()
            return dict(
                mode=self.mode, armed=self.mode == EXPLORE,
                active=bool(self.mode == EXPLORE and self.suspended_reason == ''),
                suspended=bool(self.mode == EXPLORE and self.suspended_reason != ''),
                suspended_reason=self.suspended_reason,
                available=(block == ''), block_reason=block,
                reason=self.last_reason, state=self.last_state,
                goal=list(self.last_goal) if self.last_goal else None,
                energy=self.last_energy, gate=self.last_gate,
                obstacle=(dict(
                    ahead_m=(self.last_obstacle.ahead_m
                             if math.isfinite(self.last_obstacle.ahead_m) else None),
                    age_s=(self.last_obstacle.age_s
                           if math.isfinite(self.last_obstacle.age_s) else None),
                    away=(self.last_obstacle.away
                          if math.isfinite(self.last_obstacle.away) else None))
                    if self.last_obstacle is not None else None),
                tof_age_ms=(None if self.last_tof_at is None else
                            max(0.0, now - self.last_tof_at) * 1000.0),
                odometry=self.odometry.status(),
                started_at=self.started_at,
                input_source=self.controller.input_source,
                last_command=self.last_command,
            )

    @staticmethod
    def _tof_problem_from(snapshot):
        if not isinstance(snapshot, dict):
            return 'ToF 数据不可用'
        if snapshot.get('state') != 'ranging':
            return 'ToF 尚未返回测距数据'
        if not snapshot.get('fresh'):
            return 'ToF 数据已过期'
        seq = snapshot.get('seq')
        if type(seq) is not int or seq <= 0:
            return 'ToF 没有有效帧'
        return ''

    def _clear_last(self):
        self.last_state = None
        self.last_goal = None
        self.last_gate = None
        self.last_obstacle = None
        self.last_energy = None
        self.last_command = None
        self.last_tof_at = None
        self._last_tof_seq = None
        self._last_tick = None
        self._last_odometry_generation = None
        self._observe_hold = False
        self._observe_pending = False

    # -- optional spoken feedback ---------------------------------------
    def _emit_feedback(self, event, context=None):
        """Queue a live commentary cue; never let feedback affect motion."""
        if self._feedback is None:
            return
        if self._feedback_busy is not None:
            try:
                if self._feedback_busy():
                    return
            except Exception:
                pass
        now = self.clock()
        gap = {'blocked': 12.0, 'arrived': 8.0, 'rest': 0.8, 'wake': 0.8,
               'start': 0.3, 'stop': 0.3, 'resume': 0.8, 'tilt': 0.5,
               'interrupted': 0.5, 'observe': 0.3, 'look': 4.0}.get(event, 1.0)
        last = self._feedback_at.get(event)
        if last is not None and now - last < gap:
            return
        self._feedback_at[event] = now
        try:
            self._feedback(event, dict(context or {}))
        except Exception as exc:
            print('[autonomy] feedback unavailable:', event, type(exc).__name__, exc,
                  flush=True)

    # -- explicit mode change --------------------------------------------
    def _warm_tof(self):
        """Wake the on-demand ToF monitor and give it a moment for its first frame.

        The monitor sleeps when no page is watching.  A single status() only
        starts its worker; without this wait the first click after idle would
        always be rejected as 'ToF has no data yet'.
        """
        if self.tof_warmup_s <= 0:
            return
        deadline = time.monotonic() + self.tof_warmup_s
        while True:
            try:
                snapshot = self.tof.status()
            except Exception:
                snapshot = None
            problem = self._tof_problem_from(snapshot)
            if not problem:
                return
            # Wait for the monitor's first frame, for a stale frame to refresh
            # after its lease slept, or for a reconnect.  Hard sensor faults and
            # malformed snapshots fail immediately instead of stalling the click.
            if not isinstance(snapshot, dict) or snapshot.get('state') not in (
                    'starting', 'initializing', 'ranging', 'unavailable'):
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(0.05)

    def set_mode(self, mode):
        if mode in ('stop', 'off', 'disable', None):
            return self.stop('user stopped')
        if mode != EXPLORE:
            raise ValueError('mode must be explore or off')
        self._warm_tof()
        with self._lock:
            if self.mode == EXPLORE:
                return self.status()
            now = self.clock()
            st = self.controller.lease_status()
            block = self._start_block(st, check_tof=False) or self._idle_block(st) \
                or self._takeover_block() or self._tof_problem()
            if block:
                raise ValueError(block)
            # The legacy ToF guard uses movement_state's standing-since state;
            # require a real stable stance, not just a policy model.
            movement = self.access.movement_state(
                st, ongoing=False, required_ids=LEG_IDS)
            if not movement.get('movement_ready'):
                raise ValueError(movement.get('movement_block_reason') or '小鸭还没有站稳。')
            self.odometry.reset()
            self.obstacles.reset()
            self.brain = self._brain_factory()
            self.mode = EXPLORE
            self.last_reason = 'exploring'
            self.started_at = now
            self.suspended_reason = ''
            self.suspended_since = None
            self._resume_after = None
            self._clear_last()
            c = self.controller
            c.input_source = 'autonomy'
            c.twist = [0.0, 0.0, 0.0]
            c.head = [0.0, 0.0, 0.0, 0.0]
            c.generation += 1
            c.web_time = time.monotonic()
            self._last_tick = now
            print('[autonomy] explore start', flush=True)
            context = {}
            energy = getattr(self.brain, 'energy', None)
            if isinstance(energy, (int, float)) and math.isfinite(energy):
                context['energy'] = round(energy, 2)
            self._emit_feedback('start', context)
            return self.status()

    def _stop_locked(self, reason):
        c = self.controller
        if c.input_source == 'autonomy':
            try:
                c.command(twist=[0.0, 0.0, 0.0], head=[0.0, 0.0, 0.0, 0.0],
                          source='autonomy')
            except Exception:
                pass
            c.twist = [0.0, 0.0, 0.0]
            c.head = [0.0, 0.0, 0.0, 0.0]
            c.input_source = 'web'
            c.generation += 1
        self.mode = OFF
        self.brain = None
        self.suspended_reason = ''
        self.suspended_since = None
        self._resume_after = None
        self.last_reason = reason or 'stopped'
        print('[autonomy] explore stop:', self.last_reason, flush=True)
        if self.last_reason == 'shutdown':
            pass
        elif self.last_reason in ('user stopped', 'manual stop', 'cockpit stop'):
            self._emit_feedback('stop')
        elif self.last_reason.startswith('exploration tilt guard'):
            self._emit_feedback('tilt', {'reason': self.last_reason})
        else:
            self._emit_feedback('interrupted', {'reason': self.last_reason})
        self.last_command = None
        self.obstacles.reset()
        self._last_tof_seq = None
        self.started_at = None
        return self.status()

    def stop(self, reason='stopped'):
        with self._lock:
            if self.mode == OFF:
                return self.status()
            return self._stop_locked(reason)

    # -- ownership transitions -------------------------------------------
    def takeover_web(self):
        """A non-idle /api/command is arriving; let the web joystick own motion."""
        with self._lock:
            if self.mode != EXPLORE or self.controller.input_source != 'autonomy':
                return False
            c = self.controller
            try:
                c.command(twist=[0.0, 0.0, 0.0], head=[0.0, 0.0, 0.0, 0.0], source='autonomy')
            except Exception:
                pass
            c.twist = [0.0, 0.0, 0.0]
            c.head = [0.0, 0.0, 0.0, 0.0]
            c.input_source = 'web'
            c.generation += 1
            self._suspend('manual web input', self.clock())
            return True

    def _suspend(self, reason, now):
        if not self.suspended_reason:
            self.suspended_reason = reason
            self.suspended_since = now
            self._resume_after = now + RESUME_GRACE_S
            self.last_command = None
            print('[autonomy] suspended:', reason, flush=True)

    # -- worker -----------------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            try:
                self._step()
            except Exception as exc:
                with self._lock:
                    self.last_reason = 'autonomy error: ' + str(exc)[:160]
            self._stop.wait(self.tick_s)

    def _hard_stop_reason(self, status):
        c = self.controller
        if c.mode != 'policy':
            return 'motion mode left policy'
        if status.get('enabled') is not True:
            return 'motors are not enabled'
        if getattr(c, 'battery_phase', 'normal') != 'normal':
            return 'low battery'
        if status.get('fault_hold') or status.get('bridge_recovery'):
            return 'motion feedback is interrupted'
        recovery = status.get('recovery') or {}
        if recovery.get('phase') != 'walk':
            return 'recovery is active'
        angle = recovery.get('angle_deg')
        if (isinstance(angle, (int, float)) and not isinstance(angle, bool)
                and math.isfinite(angle) and angle >= EXPLORE_TILT_STOP_DEG):
            return 'exploration tilt guard: %.1f deg' % angle
        if status.get('action_preparation', {}).get('active'):
            return 'action preparation is active'
        if any((status.get(k) or {}).get('active') for k in
               ('pick', 'roulade', 'left_kick', 'right_kick', 'custom_emotion')):
            return 'a special action is active'
        if (status.get('sitstand') or {}).get('active'):
            return 'sit/stand is active'
        if self.access._action_running() or self.access.pending:
            return 'a motion action is active'
        return ''

    def _observe_tof(self, now):
        try:
            snap = self.tof.status()
        except Exception:
            return
        if not isinstance(snap, dict):
            return
        seq = snap.get('seq')
        if seq == self._last_tof_seq:
            return
        if snap.get('state') != 'ranging' or type(seq) is not int or seq <= 0:
            self._last_tof_seq = seq if type(seq) is int else self._last_tof_seq
            return
        self._last_tof_seq = seq
        age = snap.get('age_ms')
        if isinstance(age, bool) or not isinstance(age, (int, float)) or age < 0:
            return
        frame_t = now - float(age) / 1000.0
        sample = self.odometry.nearest(frame_t)
        if sample is None or abs(sample.t - frame_t) > 0.15:
            return
        if self.obstacles.observe(snap, sample):
            self.last_tof_at = now

    def _step(self):
        with self._lock:
            if self.mode != EXPLORE:
                return
            now = self.clock()
            c = self.controller
            status = c.lease_status()
            if self._last_odometry_generation != self.odometry.generation:
                self._last_odometry_generation = self.odometry.generation
                self.obstacles.reset()
                self._last_tof_seq = None
            self._observe_tof(now)

            hard = self._hard_stop_reason(status)
            if hard:
                self._stop_locked(hard)
                return

            sample = self.odometry.current(now)
            if sample is not None:
                obstacle = self.obstacles.summary(sample)
                self.last_obstacle = obstacle
            else:
                obstacle = None
                self.last_obstacle = None

            source = c.input_source
            if source == 'autonomy':
                if self._observe_hold and self._hold_for_feedback(now):
                    return
                movement = self.access.movement_state(
                    status, ongoing=True, required_ids=LEG_IDS)
                if not movement.get('movement_ready'):
                    self._stop_locked(movement.get('movement_block_reason') or 'motion not ready')
                    return
                if sample is None:
                    c.command(twist=[0.0, 0.0, 0.0], source='autonomy')
                    self.last_state = 'waiting-odometry'
                    self.last_reason = 'waiting for odometry'
                    self._last_tick = now
                    return
                dt = 0.0 if self._last_tick is None else min(MAX_DT, max(0.0, now - self._last_tick))
                self._last_tick = now
                previous_state, previous_gate = self.last_state, self.last_gate
                cmd = self.brain.step(dt, sample.pose, obstacle)
                scan_finished = previous_state == 'observe' and cmd.state != 'observe'
                if cmd.state != self.last_state:
                    print('[autonomy] state', cmd.state, 'energy', round(cmd.energy, 2),
                          'gate', cmd.gate,
                          'goal', (None if cmd.goal is None else [round(cmd.goal[0], 2),
                                                                   round(cmd.goal[1], 2)]),
                          flush=True)
                obstacle_context = {}
                if self.last_obstacle is not None:
                    if math.isfinite(self.last_obstacle.ahead_m):
                        obstacle_context['ahead_m'] = round(self.last_obstacle.ahead_m, 2)
                    if math.isfinite(self.last_obstacle.away):
                        obstacle_context['away'] = self.last_obstacle.away
                if previous_state == 'rest' and cmd.state != 'rest':
                    self._emit_feedback('wake', {'energy': round(cmd.energy, 2)})
                if cmd.state == 'rest' and previous_state != 'rest':
                    self._emit_feedback('rest', {'energy': round(cmd.energy, 2)})
                if cmd.gate == 'blocked' and previous_gate != 'blocked':
                    self._emit_feedback('blocked', obstacle_context)
                if cmd.gate == 'arrived' and previous_gate != 'arrived':
                    self._emit_feedback('arrived')
                if scan_finished:
                    self._observe_pending = True
                    self._observe_hold = True
                elif cmd.state == 'wander' and cmd.vx > 0.01:
                    self._emit_feedback('look', obstacle_context)
                self.last_state, self.last_goal = cmd.state, cmd.goal
                self.last_gate, self.last_energy = cmd.gate, cmd.energy
                self.last_command = [round(cmd.vx, 4), round(cmd.vy, 4), round(cmd.wz, 4)]
                if scan_finished:
                    self._send_hold_command()
                    return
                out = c.command(twist=[cmd.vx, cmd.vy, cmd.wz],
                                head=list(cmd.head), source='autonomy')
                if isinstance(out, dict) and out.get('forward_blocked'):
                    self.brain.notify_blocked()
                    self._emit_feedback('blocked', obstacle_context)
                    self.last_gate = 'blocked'
                return

            # Not our owner right now: manual joystick, gamepad, cockpit or
            # voice temporarily took the twist.  Keep the mode armed but pause
            # the brain, then resume after a quiet second + fresh stance.
            self._handle_suspended(status, now, source, sample, obstacle)

    def _hold_for_feedback(self, now):
        """Hold still after a scan until its visual feedback has been spoken."""
        if not self._observe_hold:
            return False
        busy = False
        if self._feedback_busy is not None:
            try:
                busy = bool(self._feedback_busy())
            except Exception:
                busy = False
        if self._observe_pending:
            if busy:
                self._send_hold_command()
                return True
            self._observe_pending = False
            self._emit_feedback('observe', {})
            self._send_hold_command()
            return True
        if busy:
            self._send_hold_command()
            return True
        self._observe_hold = False
        self._last_tick = now
        return False

    def _send_hold_command(self):
        c = self.controller
        try:
            c.command(twist=[0.0, 0.0, 0.0], head=[0.0, 0.0, 0.0, 0.0], source='autonomy')
        except Exception:
            pass
        c.twist = [0.0, 0.0, 0.0]
        c.head = [0.0, 0.0, 0.0, 0.0]
        self.last_command = [0.0, 0.0, 0.0]

    def _handle_suspended(self, status, now, source, sample, obstacle):
        c = self.controller
        reason = source
        if source == 'web' and any(abs(v) > 1e-9 for v in c.twist):
            reason = 'manual web input'
        elif self.access.gamepad is not None and self.access.gamepad.enabled:
            reason = 'gamepad'
        elif self.access.cockpit_driver is not None and self.access.clock() < self.access.cockpit_deadline:
            reason = 'mobile cockpit'
        elif source == 'voice' or self.access._action_running() or self.access.pending:
            reason = 'voice action'
        self._suspend(reason, now)
        if now < (self._resume_after or float('inf')):
            return
        if source != 'web':
            return
        if self.access.gamepad is not None and self.access.gamepad.enabled:
            return
        if self.access.cockpit_driver is not None and self.access.clock() < self.access.cockpit_deadline:
            return
        if any(abs(v) > 1e-9 for v in c.twist):
            return
        if self.access._action_running() or self.access.pending:
            return
        # A resume is a fresh start, not an ongoing gait: require the same
        # stable standing confirmation as set_mode() rather than the wider
        # tilt allowance used while we are already driving.
        movement = self.access.movement_state(status, ongoing=False, required_ids=LEG_IDS)
        if not movement.get('movement_ready'):
            return
        c.input_source = 'autonomy'
        c.twist = [0.0, 0.0, 0.0]
        c.generation += 1
        self.suspended_reason = ''
        self.suspended_since = None
        self._resume_after = None
        self._last_tick = now
        self.last_reason = 'resumed after manual input'
        print('[autonomy] resumed after', reason, flush=True)
        self._emit_feedback('resume')
        if sample is not None:
            obstacle = self.obstacles.summary(sample)
            self.last_obstacle = obstacle

    # -- compatibility name used by main's status wrapper -----------------
    def armed(self):
        return self.mode == EXPLORE
