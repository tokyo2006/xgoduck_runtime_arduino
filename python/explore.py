"""Free-exploration brain for XGO Duck.

This follows the parts of Microduck's ``autod/src/brain.rs`` and
``autod/src/obstacle.rs`` that make a duck walk around on its own:

  * goals at 16 directions x 1/2/3 m in the odometry frame, scored by a
    decaying novelty grid and remembered places where obstacles stopped it;
  * an energy budget that makes it slow down / rest after activity;
  * the ToF freshness, slow-down and stop/turn-away gate;
  * pivot-before-walk and goal progress/patience handling;
  * the standing character states that do not need XGO-unavailable body-pose
    or head-IMU channels: chill, look around, survey, stretch, ruffle, dance,
    sneeze and rest.  Their head motion is real; only the head is animated
    (XGO's policy has no body-pose input), so these are head-only versions.

It is deliberately pure Python and independent of I/O so it can be unit
tested with synthetic poses and obstacle readings.  Petting, ball play, laser
chasing, ground pick and nap-while-seated need extra perception or actions and
remain outside this first free-exploration brain.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import random

from tof_geometry import STOP_M, REACT_M, FRESH_S, STALE_S, BEAK_M

GOAL_DISTANCES = (1.0, 2.0, 3.0)
GOAL_DIRECTIONS = 16
GOAL_REACHED_M = 0.25
GOAL_PROGRESS_M = 0.10
GOAL_PATIENCE_S = 8.0
GOAL_SLOW_M = 0.4
BLOCKED_S = 300.0
BLOCKED_M = 0.4

CELL_M = 0.5
NOVELTY_DECAY_S = 985.0       # 3% per 30 s, like the official grid
VISIT_CAP = 60.0

# XGO Duck can walk at 0.08 m/s (see the measured voice moves); keep autonomy
# below the ordinary 0.2 m/s manual limit.  The legacy ToF guard stays in
# front of these commands as a second, independent hard stop.
DEFAULT_MAX_SPEED = 0.10
DEFAULT_MAX_TURN = 0.35
PIVOT_BEFORE_WALK_RAD = 0.35  # XGO: pivoting on smaller errors is more stable than walking through them

REST_ENTER_ENERGY = 0.20
REST_EXIT_ENERGY = 0.55
HEAD_LIMIT = 1.0

# Expressive standing states available on XGO.  Durations are intentionally
# shorter than Microduck's (a small, light robot reads fine at a faster pace).
_STATE_DURATIONS = {
    'chill': (2.0, 4.5),
    'look': (2.2, 4.5),
    'survey': (4.0, 7.0),
    'stretch': (3.2, 4.2),
    'ruffle': (1.3, 1.9),
    'dance': (4.0, 6.0),
    'sneeze': (2.6, 3.2),
    'turn': (0.8, 2.0),
    'rest': (18.0, 18.0),
    'wander': (90.0, 90.0),
}

_ENERGY_PER_S = {
    'wander': -1.0 / 110.0,
    'turn': -1.0 / 70.0,
    'dance': -1.0 / 45.0,
    'rest': 1.0 / 40.0,
    'chill': 1.0 / 120.0,
}


def _wrap(a):
    return (a + math.pi) % (2.0 * math.pi) - math.pi


def _clamp_head(h):
    return tuple(max(-HEAD_LIMIT, min(HEAD_LIMIT, float(v))) for v in h)


@dataclass(frozen=True, slots=True)
class ExploreCommand:
    vx: float
    vy: float
    wz: float
    state: str
    goal: tuple | None
    energy: float
    gate: str
    heading_error: float = 0.0
    head: tuple = (0.0, 0.0, 0.0, 0.0)


class ExploreBrain:
    def __init__(self, *, max_speed=DEFAULT_MAX_SPEED, max_turn=DEFAULT_MAX_TURN, seed=None):
        self.max_speed = float(max_speed)
        self.max_turn = float(max_turn)
        self.rng = random.Random(seed)
        self.visits = {}
        self.blocked = []
        self.energy = 0.85
        self.clock = 0.0
        self.state = 'look'
        self.t_state = 0.0
        self.state_dur = 0.8
        self.goal = None
        self.best_left = float('inf')
        self.progress_at = 0.0
        self.wander_vx = self.max_speed * 0.8
        self.retarget_in = 0.0
        self.wander_wz = 0.0
        self.cmd = (0.0, 0.0, 0.0)
        self.walking_s = 0.0
        self.stop_heat = 0.0
        self.turn_rate = 0.0
        self.head = (0.0, 0.0, 0.0, 0.0)
        self._startup = True
        self.glancing = True
        self.glance_in = 0.0

    # -- housekeeping -----------------------------------------------------
    def reset(self, *, keep_memory=False):
        if not keep_memory:
            self.visits.clear()
            self.blocked.clear()
            self.energy = 0.85
        self.clock = 0.0
        self.state = 'look'
        self.t_state = 0.0
        self.state_dur = 0.8
        self.goal = None
        self.best_left = float('inf')
        self.progress_at = 0.0
        self.cmd = (0.0, 0.0, 0.0)
        self.walking_s = 0.0
        self.stop_heat = 0.0
        self.turn_rate = 0.0
        self.head = (0.0, 0.0, 0.0, 0.0)
        self._startup = True
        self.glancing = True
        self.glance_in = 0.0
        self.retarget_in = 0.0

    def _duration(self, state):
        lo, hi = _STATE_DURATIONS.get(state, (1.0, 2.0))
        return self.rng.uniform(lo, hi)

    def _enter(self, state, duration=None):
        self.state = state
        self.t_state = 0.0
        self.state_dur = self._duration(state) if duration is None else float(duration)
        self.retarget_in = 0.0
        if state == 'wander':
            # The upstream starts a walk already "glancing": the first tick
            # flips to the forward-looking pose at once.
            self.glancing = True
            self.glance_in = 0.0

    def _begin_wander(self):
        self._enter('wander')
        self.goal = None
        self.best_left = float('inf')
        self.progress_at = 0.0

    def _begin_obstacle_turn(self, away, duration):
        self.turn_rate = self.max_turn * away
        self._enter('turn', duration)
        self.goal = None

    def _end_bout(self):
        """Leave Wander without choosing the next state yet: a short settle."""
        self.goal = None
        self._enter('look', self.rng.uniform(0.7, 1.5))

    # -- next-state choice (official weights, restricted to XGO states) -----
    def _choose_next(self):
        e = self.energy
        prev = self.state
        if prev == 'turn':
            table = (('wander', .55), ('look', .25), ('chill', .20))
        elif prev == 'look':
            table = (('wander', .38 + .20 * e), ('turn', .10), ('chill', .12),
                     ('survey', .08), ('stretch', .08 if e > .3 else 0.0),
                     ('ruffle', .07), ('dance', .05 if e > .4 else 0.0),
                     ('sneeze', .03))
        elif prev in ('ruffle', 'sneeze'):
            table = (('look', .35), ('chill', .25), ('wander', .30),
                     ('survey', .10))
        else:  # standing states choose with energy-weighted pool
            table = (
                ('wander', .16 + .28 * e),
                ('turn', .06),
                ('rest', .03 + .11 * (1.0 - e)),
                ('stretch', .05 if e > .3 else 0.0),
                ('ruffle', .06),
                ('dance', .05 if e > .4 else 0.0),
                ('sneeze', .03),
                ('look', .12 + .06 * (1.0 - e)),
                ('chill', .10),
            )
        total = sum(w for _, w in table)
        pick = self.rng.uniform(0.0, total)
        for state, weight in table:
            pick -= weight
            if pick <= 0.0:
                return state
        return 'chill'

    def _start_next(self):
        state = self._choose_next()
        if state == 'wander':
            self._begin_wander()
        elif state == 'turn':
            rate = self.rng.uniform(0.8, 1.0) * self.max_turn
            rate *= 1.0 if self.rng.random() < 0.5 else -1.0
            self.turn_rate = rate
            self._enter('turn')
            self.goal = None
        elif state == 'rest':
            self._enter('rest')
            self.goal = None
        else:
            self._enter(state)
            self.goal = None

    # -- novelty / goals ---------------------------------------------------
    def _decay(self, dt):
        if not self.visits or dt <= 0:
            return
        factor = math.exp(-dt / NOVELTY_DECAY_S)
        if factor < 0.9999:
            for key in list(self.visits):
                value = self.visits[key] * factor
                if value < 0.002:
                    del self.visits[key]
                else:
                    self.visits[key] = value

    @staticmethod
    def _cell(x, y):
        return (int(math.floor(x / CELL_M)), int(math.floor(y / CELL_M)))

    def visit_at(self, x, y):
        return self.visits.get(self._cell(x, y), 0.0)

    def _dwell(self, x, y, dt):
        key = self._cell(x, y)
        self.visits[key] = min(VISIT_CAP, self.visits.get(key, 0.0) + dt)

    def _remember_block(self, pose, ahead_m):
        reach = BEAK_M + max(0.0, ahead_m) + 0.1
        cx = pose[0] + reach * math.cos(pose[2])
        cy = pose[1] + reach * math.sin(pose[2])
        now = self.clock
        self.blocked.append((cx, cy, now))
        self.blocked = [b for b in self.blocked if now - b[2] <= BLOCKED_S]

    def pick_goal(self, pose):
        x, y, yaw = pose
        now = self.clock
        self.blocked = [b for b in self.blocked if now - b[2] <= BLOCKED_S]
        offset = self.rng.uniform(0.0, math.tau)
        best = (float('inf'), (x + math.cos(yaw), y + math.sin(yaw)))
        for k in range(GOAL_DIRECTIONS):
            heading = offset + math.tau * k / GOAL_DIRECTIONS
            ch, sh = math.cos(heading), math.sin(heading)
            for distance in GOAL_DISTANCES:
                steps = max(1, int(distance / 0.25))
                dwell = 0.0
                shut = False
                for i in range(1, steps + 1):
                    r = distance * i / steps
                    px, py = x + r * ch, y + r * sh
                    dwell += self.visit_at(px, py)
                    shut = shut or any(math.hypot(bx - px, by - py) < BLOCKED_M
                                       for bx, by, _ in self.blocked)
                turn = abs(_wrap(heading - yaw)) / math.pi
                score = (dwell / steps if steps else 0.0) + (100.0 if shut else 0.0) \
                    - 0.5 * distance + 0.6 * turn + self.rng.uniform(0.0, 0.5)
                if score < best[0]:
                    best = (score, (x + distance * ch, y + distance * sh))
        return best[1]

    def pick_heading(self, pose, spread=math.pi):
        """A heading biased toward the least visited of nine nearby directions."""
        x, y, yaw = pose
        best = (float('inf'), yaw)
        for k in range(9):
            h = yaw + spread * (k - 4) / 4.0
            score = 0.0
            for d in (0.7, 1.5, 2.5):
                score += self.visit_at(x + d * math.cos(h), y + d * math.sin(h)) * (1.7 - 0.4 * d)
            score += self.rng.uniform(0.0, 0.5)
            if score < best[0]:
                best = (score, h)
        return best[1]

    # -- obstacle commands ------------------------------------------------
    def _gate(self, vx, wz, obstacle, pose):
        """The official freshness / steer-away / hard-stop gate."""
        if obstacle is None or obstacle.age_s > STALE_S:
            return 0.0, wz, 'unseen'
        aging = obstacle.age_s > FRESH_S
        if aging:
            vx *= 0.5
        if obstacle.ahead_m < REACT_M:
            # Stop first and use the same in-place turn as Duck.Turn.  The old
            # Microduck steering gate kept vx alive and added wz; on XGO that
            # looked like a sideways shuffle and built roll until it toppled.
            if self.state == 'wander':
                self._remember_block(pose, obstacle.ahead_m)
            self.stop_heat += 1.0
            duration = 1.2
            if self.stop_heat >= 3.0:
                self.stop_heat = 0.0
                duration = 1.8
            gate = 'blocked' if obstacle.ahead_m < STOP_M else 'reacting'
            self._begin_obstacle_turn(obstacle.away, duration)
            return 0.0, self.turn_rate, gate
        if aging:
            return vx, wz, 'aging'
        return vx, wz, 'clear'

    # -- head motions for the variety states -------------------------------
    def _head_look_proc(self, dt):
        if self.retarget_in <= 0.0:
            self.retarget_in = self.rng.uniform(0.7, 1.8)
            self.head = _clamp_head((
                self.rng.uniform(-0.15, 0.15),
                self.rng.uniform(-0.45, 0.25),
                self.rng.uniform(-0.75, 0.75),
                (self.rng.uniform(-0.35, 0.35) if self.rng.random() < 0.5 else 0.0),
            ))
        self.retarget_in -= dt

    def _head_chill_proc(self, dt):
        if self.retarget_in <= 0.0:
            self.retarget_in = self.rng.uniform(1.2, 3.0)
            self.head = _clamp_head((
                self.rng.uniform(-0.05, 0.05),
                self.rng.uniform(-0.15, 0.15),
                self.rng.uniform(-0.25, 0.25),
                (self.rng.uniform(-0.12, 0.12) if self.rng.random() < 0.3 else 0.0),
            ))
        self.retarget_in -= dt

    def _head_wander_proc(self, dt, wz):
        self.glance_in -= dt
        if self.glance_in <= 0.0:
            self.glancing = not self.glancing
            if self.glancing:
                self.glance_in = self.rng.uniform(0.35, 0.7)
                self.head = _clamp_head((
                    0.0,
                    self.rng.uniform(-0.18, 0.05),
                    self.rng.uniform(-0.40, 0.40),
                    (self.rng.uniform(-0.10, 0.10) if self.rng.random() < 0.3 else 0.0),
                ))
            else:
                self.glance_in = self.rng.uniform(1.5, 3.5)
                self.head = _clamp_head((
                    0.0,
                    self.rng.uniform(-0.10, 0.03),
                    max(-0.35, min(0.35, 0.5 * wz)),
                    0.0,
                ))

    def _head_for_state(self, state, dt):
        """Update self.head for a standing character state."""
        t = self.t_state
        dur = max(1e-6, self.state_dur)
        if state == 'look':
            self._head_look_proc(dt)
            return self.head
        if state == 'chill':
            self._head_chill_proc(dt)
            return self.head
        if state == 'survey':
            phase = math.tau * t / dur
            self.head = _clamp_head((0.0, -0.05, 0.75 * math.sin(phase), 0.0))
            return self.head
        if state == 'stretch':
            # Rise, hold, release, then a quick gathering shake (head only).
            rise_end, release_start = 1.0, max(1.4, dur - 1.2)
            shake_start = max(release_start, dur - 0.7)
            env = min(1.0, t / rise_end) if t < release_start else max(0.0, 1.0 - (t - release_start))
            if t < shake_start:
                self.head = _clamp_head((
                    env * 0.25, env * 0.55,
                    env * 0.10 * math.sin(math.tau * 0.3 * t),
                    env * 0.15 * math.sin(math.tau * 0.25 * t + 1.0),
                ))
            else:
                ts = t - shake_start
                decay = max(0.0, 1.0 - ts / 0.8)
                self.head = _clamp_head((
                    -0.10 * decay, -0.30 * decay,
                    0.55 * decay * math.sin(math.tau * 3.5 * ts),
                    0.20 * decay * math.sin(math.tau * 3.5 * ts + 1.2),
                ))
            return self.head
        if state == 'ruffle':
            env = min(1.0, t / 0.15) * max(0.0, min(1.0, (dur - t) / 0.4))
            w = math.tau * 4.5 * t
            self.head = _clamp_head((
                -0.08 * env, -0.15 * env,
                0.45 * env * math.sin(w + 0.9),
                0.25 * env * math.sin(w + 2.2),
            ))
            return self.head
        if state == 'dance':
            env = min(1.0, t / 0.5) * max(0.0, min(1.0, (dur - t) / 1.0))
            self.head = _clamp_head((
                0.0,
                env * 0.18 * math.sin(math.tau * 0.55 * t),
                env * 0.35 * math.sin(math.tau * 0.55 * t + 0.7),
                env * 0.45 * math.sin(math.tau * 1.1 * t + 1.0),
            ))
            return self.head
        if state == 'sneeze':
            if t < 0.75:
                r = (t / 0.75) ** 1.4
                self.head = _clamp_head((0.15 * r, 0.50 * r, 0.0, 0.0))
            elif t < 0.85:
                self.head = _clamp_head((0.15, 0.50, 0.0, 0.0))
            else:
                ts = t - 0.85
                if ts < 0.5:
                    ring = math.sin(math.tau * 5.0 * ts) * (1.0 - ts / 0.5)
                    self.head = _clamp_head((
                        -0.10, -0.60 * (1.0 - ts / 0.5), 0.25 * ring, 0.20 * ring,
                    ))
                else:
                    td = ts - 0.5
                    self.head = _clamp_head((
                        0.0, 0.05, 0.5 * math.sin(math.tau * 0.35 * td), 0.0,
                    ))
            return self.head
        if state == 'rest':
            sink = min(1.0, t / 5.0) ** 1.2
            self.head = _clamp_head((
                -0.08 * sink,
                -0.42 * sink,
                0.05 * math.sin(math.tau * 0.11 * t),
                0.18 * sink,
            ))
            return self.head
        if state == 'turn':
            side = 1.0 if self.turn_rate >= 0 else -1.0
            self.head = _clamp_head((0.0, 0.08, 0.45 * side, 0.12 * side))
            return self.head
        self.head = (0.0, 0.0, 0.0, 0.0)
        return self.head

    # -- one tick ---------------------------------------------------------
    def step(self, dt, pose, obstacle):
        dt = max(0.0, float(dt))
        self.clock += dt
        self.t_state += dt
        self.stop_heat = max(0.0, self.stop_heat - dt / 12.0)
        self._decay(dt)

        if self.state == 'wander':
            self._dwell(pose[0], pose[1], dt)
        rate = _ENERGY_PER_S.get(self.state, 1.0 / 240.0)
        self.energy = max(0.05, min(1.0, self.energy + rate * dt))

        if self.energy <= REST_ENTER_ENERGY and self.state not in ('rest', 'turn'):
            self._enter('rest')
            self.goal = None
            self.cmd = (0.0, 0.0, 0.0)
            self.head = _clamp_head((0.0, 0.0, 0.0, 0.0))
            return ExploreCommand(0.0, 0.0, 0.0, 'rest', None, self.energy, 'rest')

        if self.state == 'wander':
            return self._step_wander(dt, pose, obstacle)

        if self.state == 'turn':
            vx, wz = 0.0, self.turn_rate
            self.cmd = (vx, 0.0, wz)
            self.walking_s = 0.0
            head = self._head_for_state('turn', dt)
            if self.t_state >= self.state_dur:
                self._end_bout()
            return ExploreCommand(vx, 0.0, wz, 'turn', self.goal, self.energy, 'turn',
                                  head=head)

        if self.state == 'rest':
            self.cmd = (0.0, 0.0, 0.0)
            head = self._head_for_state('rest', dt)
            if self.energy >= REST_EXIT_ENERGY or self.t_state >= self.state_dur:
                self._enter('look', self.rng.uniform(0.6, 1.2))
            return ExploreCommand(0.0, 0.0, 0.0, 'rest', self.goal, self.energy, 'rest',
                                  head=head)

        # Standing character states: no locomotion, only head motion.
        self.cmd = (0.0, 0.0, 0.0)
        head = self._head_for_state(self.state, dt)
        vx = wz = 0.0
        gate = 'idle'
        if self.t_state >= self.state_dur:
            if self.state == 'look' and self._startup:
                self._startup = False
                self._begin_wander()
            else:
                self._start_next()
        # On the transition tick return zero for whatever state just ended.
        return ExploreCommand(0.0, 0.0, 0.0, self.state, self.goal, self.energy, gate,
                              head=head)

    def _step_wander(self, dt, pose, obstacle):
        if self.retarget_in <= 0.0:
            self.retarget_in = self.rng.uniform(1.2, 3.0)
            pep = 0.65 + 0.35 * self.energy
            self.wander_vx = self.rng.uniform(0.6 * self.max_speed, self.max_speed) * pep
        self.retarget_in -= dt

        if self.goal is None:
            self.goal = self.pick_goal(pose)
            self.best_left = float('inf')
            self.progress_at = self.t_state
            self._enter('wander')
            self.t_state = 0.0
            self.progress_at = 0.0

        dx, dy = self.goal[0] - pose[0], self.goal[1] - pose[1]
        distance = math.hypot(dx, dy)
        if distance < self.best_left - GOAL_PROGRESS_M:
            self.best_left = distance
            self.progress_at = self.t_state
        if distance < GOAL_REACHED_M:
            self._end_bout()
            return ExploreCommand(0.0, 0.0, 0.0, self.state, self.goal, self.energy,
                                  'arrived', head=(0.0, 0.0, 0.0, 0.0))

        delta = _wrap(math.atan2(dy, dx) - pose[2])
        pivoting = abs(delta) > PIVOT_BEFORE_WALK_RAD
        # XGO's gait turns much slower than Microduck's.  Count only the
        # walking part against the 8 s patience budget; otherwise a slow turn
        # to a valid goal expires before the duck ever issues its first step.
        if pivoting:
            self.progress_at = self.t_state
        elif self.t_state - self.progress_at > GOAL_PATIENCE_S:
            self._end_bout()
            return ExploreCommand(0.0, 0.0, 0.0, self.state, self.goal, self.energy,
                                  'idle', head=(0.0, 0.0, 0.0, 0.0))

        if pivoting:
            self.wander_wz = 0.9 * self.max_turn * (1.0 if delta > 0 else -1.0)
        else:
            self.wander_wz = max(-self.max_turn, min(self.max_turn, 0.8 * delta))
        approach = max(0.3, min(1.0, distance / GOAL_SLOW_M))
        base_vx = 0.0 if pivoting else self.wander_vx * approach

        vx, wz, gate = self._gate(base_vx, self.wander_wz, obstacle, pose)
        # Reaction steering was allowed to add up to 0.6 rad/s on top of the
        # normal correction; never exceed the stated whole-system turn cap.
        wz = max(-self.max_turn, min(self.max_turn, wz))
        if self.state != 'wander':
            # A hard stop switched us to turn-away.
            self.cmd = (vx, 0.0, wz)
            head = self._head_for_state('turn', dt)
            return ExploreCommand(vx, 0.0, wz, 'turn', self.goal, self.energy, gate,
                                  heading_error=delta, head=head)

        if vx > 0.01:
            if self.cmd[0] <= 0.01:
                self.walking_s = 0.0
            self.walking_s += dt
        else:
            self.walking_s = 0.0
        # Unlike the upstream .3 m/s duck, XGO walks at measured speeds down to
        # 0.08 m/s, so no start kick is needed and a gate's slow-down stands.
        vx = max(0.0, min(self.max_speed, vx))
        self._head_wander_proc(dt, wz)
        # Rhythmic head bob while walking, like the official brain. It is
        # added to the glance target rather than replacing it.
        bob = 0.05 * math.sin(math.tau * 2.2 * self.t_state) if vx > 0.02 else 0.0
        head = _clamp_head((self.head[0], self.head[1] + bob, self.head[2], self.head[3]))
        self.cmd = (vx, 0.0, wz)
        return ExploreCommand(vx, 0.0, wz, 'wander', self.goal, self.energy, gate,
                              heading_error=delta, head=head)

    def notify_blocked(self, side=None):
        """The independent legacy ToF guard stopped us; turn instead of retrying forever."""
        if self.state in ('rest', 'turn'):
            return
        self.stop_heat += 1.0
        self._begin_obstacle_turn(1.0 if side is None or side >= 0 else -1.0, 1.2)
        self.cmd = (0.0, 0.0, self.turn_rate)
