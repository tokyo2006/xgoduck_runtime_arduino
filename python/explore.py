"""A small, self-contained free-exploration brain for XGO Duck.

This follows the parts of Microduck's ``autod/src/brain.rs`` and
``autod/src/obstacle.rs`` that make a duck walk around on its own:

  * goals at 16 directions x 1/2/3 m in the odometry frame, scored by a
    decaying novelty grid and remembered places where obstacles stopped it;
  * an energy budget that makes it slow down / rest after activity;
  * the ToF freshness, slow-down and stop/turn-away gate;
  * pivot-before-walk and goal progress/patience handling.

It is deliberately pure Python and independent of I/O so it can be unit
tested with synthetic poses and obstacle readings.  Non-essential character
states (dance, sneeze, petting, ball play, etc.) are not included in this
first version.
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
MAP_WALL_M = 0.15

CELL_M = 0.5
NOVELTY_DECAY_S = 985.0       # 3% per 30 s, like the official grid
VISIT_CAP = 60.0

# XGO Duck can walk at 0.08 m/s (see the measured voice moves); keep autonomy
# below the ordinary 0.2 m/s manual limit.  The legacy ToF guard stays in
# front of these commands as a second, independent hard stop.
DEFAULT_MAX_SPEED = 0.16
DEFAULT_MAX_TURN = 0.5

REST_ENTER_ENERGY = 0.20
REST_EXIT_ENERGY = 0.55


def _wrap(a):
    return (a + math.pi) % (2.0 * math.pi) - math.pi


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
        self.blocked_commit = None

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
        self.blocked_commit = None

    def _enter(self, state, duration):
        self.state = state
        self.t_state = 0.0
        self.state_dur = float(duration)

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

    # -- goal selection ---------------------------------------------------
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

    # -- obstacle commands ------------------------------------------------
    def _gate(self, vx, wz, obstacle, pose):
        """Apply the official freshness / steer-away / hard-stop gate.

        Returns ``(vx, wz, gate)``.  On a hard stop the state is switched to a
        short turn-away; the caller's caller sees the same command.
        """
        if obstacle is None or obstacle.age_s > STALE_S:
            return 0.0, wz, 'unseen'
        aging = obstacle.age_s > FRESH_S
        if aging:
            vx *= 0.5
        away = obstacle.away
        if obstacle.ahead_m < STOP_M:
            if self.state == 'wander':
                self._remember_block(pose, obstacle.ahead_m)
            self.stop_heat += 1.0
            duration = 1.2
            self.turn_rate = self.max_turn * away
            if self.stop_heat >= 3.0:
                self.stop_heat = 0.0
                self.turn_rate = self.max_turn * away
                duration = 1.8
            self._enter('turn', duration)
            self.goal = None
            return 0.0, self.turn_rate, 'blocked'
        if obstacle.ahead_m < REACT_M:
            closeness = max(0.0, min(1.0, (REACT_M - obstacle.ahead_m) / (REACT_M - STOP_M)))
            return vx * (1.0 - 0.8 * closeness), wz + away * 0.6 * closeness, 'reacting'
        if aging:
            return vx, wz, 'aging'
        return vx, wz, 'clear'

    # -- one tick ---------------------------------------------------------
    def step(self, dt, pose, obstacle):
        dt = max(0.0, float(dt))
        self.clock += dt
        self.t_state += dt
        self.stop_heat = max(0.0, self.stop_heat - dt / 12.0)
        self._decay(dt)

        if self.state == 'wander':
            self._dwell(pose[0], pose[1], dt)
            self.energy = max(0.05, self.energy - dt / 110.0)
        elif self.state == 'rest':
            self.energy = min(1.0, self.energy + dt / 70.0)
        elif self.state in ('look', 'chill'):
            self.energy = min(1.0, self.energy + dt / 180.0)

        if self.energy <= REST_ENTER_ENERGY and self.state not in ('rest', 'turn'):
            self._enter('rest', 18.0)
            self.goal = None
            self.cmd = (0.0, 0.0, 0.0)

        if self.state in ('look', 'chill'):
            self.cmd = (0.0, 0.0, 0.0)
            if self.t_state >= self.state_dur:
                if self.energy <= REST_ENTER_ENERGY:
                    self._enter('rest', 18.0)
                else:
                    self.goal = None
                    self.best_left = float('inf')
                    self.progress_at = 0.0
                    self._enter('wander', 60.0)
            return ExploreCommand(0.0, 0.0, 0.0, self.state, self.goal, self.energy, 'idle')

        if self.state == 'rest':
            self.cmd = (0.0, 0.0, 0.0)
            if self.energy >= REST_EXIT_ENERGY or self.t_state >= self.state_dur:
                self._enter('look', self.rng.uniform(0.6, 1.4))
            return ExploreCommand(0.0, 0.0, 0.0, self.state, self.goal, self.energy, 'rest')

        if self.state == 'turn':
            vx, wz = 0.0, self.turn_rate
            self.cmd = (vx, 0.0, wz)
            self.walking_s = 0.0
            if self.t_state >= self.state_dur:
                self.goal = None
                self._enter('look', self.rng.uniform(0.5, 1.0))
            return ExploreCommand(vx, 0.0, wz, self.state, self.goal, self.energy, 'turn')

        # ---- wander -----------------------------------------------------
        if self.retarget_in <= 0.0:
            self.retarget_in = self.rng.uniform(1.2, 3.0)
            pep = 0.65 + 0.35 * self.energy
            self.wander_vx = self.rng.uniform(0.6 * self.max_speed, self.max_speed) * pep

        if self.goal is None:
            self.goal = self.pick_goal(pose)
            self.best_left = float('inf')
            self.progress_at = self.t_state
            self._enter('wander', 60.0)   # keep wander state; only reset timers
            self.t_state = 0.0
            self.progress_at = 0.0

        dx, dy = self.goal[0] - pose[0], self.goal[1] - pose[1]
        distance = math.hypot(dx, dy)
        if distance < self.best_left - GOAL_PROGRESS_M:
            self.best_left = distance
            self.progress_at = self.t_state
        if distance < GOAL_REACHED_M or self.t_state - self.progress_at > GOAL_PATIENCE_S:
            self.goal = None
            self._enter('look', self.rng.uniform(0.7, 1.5))
            self.cmd = (0.0, 0.0, 0.0)
            return ExploreCommand(0.0, 0.0, 0.0, self.state, self.goal, self.energy, 'arrived')

        delta = _wrap(math.atan2(dy, dx) - pose[2])
        pivoting = abs(delta) > 0.7
        if pivoting:
            self.wander_wz = 0.9 * self.max_turn * (1.0 if delta > 0 else -1.0)
        else:
            self.wander_wz = max(-self.max_turn, min(self.max_turn, 1.2 * delta))
        approach = max(0.3, min(1.0, distance / GOAL_SLOW_M))
        base_vx = 0.0 if pivoting else self.wander_vx * approach

        vx, wz, gate = self._gate(base_vx, self.wander_wz, obstacle, pose)
        if self.state != 'wander':
            # A hard stop switched us into turn-away.
            self.cmd = (vx, 0.0, wz)
            return ExploreCommand(vx, 0.0, wz, self.state, self.goal, self.energy, gate)

        if vx > 0.01:
            if self.cmd[0] <= 0.01:
                self.walking_s = 0.0
            self.walking_s += dt
        else:
            self.walking_s = 0.0
        # Unlike the upstream .3 m/s duck, XGO walks at measured speeds down to
        # 0.08 m/s, so no start kick is needed and a gate's slow-down stands.
        vx = max(0.0, min(self.max_speed, vx))
        self.cmd = (vx, 0.0, wz)
        return ExploreCommand(vx, 0.0, wz, self.state, self.goal, self.energy, gate,
                              heading_error=delta)

    def notify_blocked(self, side=None):
        """The independent legacy ToF guard stopped us; turn instead of retrying forever."""
        if self.state in ('look', 'rest', 'turn'):
            return
        self.stop_heat += 1.0
        self.turn_rate = self.max_turn * (1.0 if side is None else (1.0 if side >= 0 else -1.0))
        self._enter('turn', 1.2)
        self.goal = None
        self.cmd = (0.0, 0.0, self.turn_rate)
