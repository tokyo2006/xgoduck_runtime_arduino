"""Cycle-based free exploration for XGO Duck.

This is the user-visible exploration loop: walk with the head level, stop after
a short distance, sweep the head left/right/up/down, give the vision model a
chance to write a comment, then walk again.  Obstacles stop the walk and are
handled by an in-place turn or a sideways step.  No random character states
interrupt the cycle.
"""
from __future__ import annotations

import math

from explore import ExploreBrain, ExploreCommand, _wrap
from tof_geometry import STOP_M, REACT_M, FRESH_S, STALE_S

# How far to walk between the head sweeps.
WALK_SEGMENT_M = 0.8

# A head sweep: (hold seconds, [neck, head_pitch, head_yaw, head_roll]).
# Positive head_pitch points the USB camera downward on this duck; positive
# head_yaw is left.  The brief centre pauses make the captured frames settle.
SCAN_SEQUENCE = (
    (0.30, (0.0, 0.0, 0.0, 0.0)),
    (0.70, (0.0, 0.0, 0.60, 0.0)),   # left
    (0.35, (0.0, 0.0, 0.0, 0.0)),
    (0.70, (0.0, 0.0, -0.60, 0.0)),  # right
    (0.35, (0.0, 0.0, 0.0, 0.0)),
    (0.70, (0.0, -0.45, 0.0, 0.0)),  # up
    (0.35, (0.0, 0.0, 0.0, 0.0)),
    (0.70, (0.0, 0.40, 0.0, 0.0)),   # down
    (0.50, (0.0, 0.0, 0.0, 0.0)),
)
SCAN_TOTAL_S = sum(duration for duration, _ in SCAN_SEQUENCE)

TURN_S = 1.20
SIDESTEP_S = 0.45
SIDESTEP_SPEED = 0.12
SETTLE_S = 0.50
# If a second obstacle arrives within this window after a turn, side-step
# instead.  He did one turn, then one side-step, then turns again if needed.
AVOID_REPEAT_S = 6.0

# Reuse the already-debugged XGO motion envelope from ExploreBrain.
DEFAULT_MAX_SPEED = 0.10
DEFAULT_MAX_TURN = 0.35
PIVOT_BEFORE_WALK_RAD = 0.35

# The upstream goal machinery still gives a sensible direction and novelty.
from explore import GOAL_PATIENCE_S, GOAL_PROGRESS_M, GOAL_REACHED_M  # noqa: E402


class ExploreCycleBrain(ExploreBrain):
    """Simple walk -> scan -> walk cycle with stop/turn/sidestep avoidance."""

    def __init__(self, *, max_speed=DEFAULT_MAX_SPEED, max_turn=DEFAULT_MAX_TURN, seed=None):
        super().__init__(max_speed=max_speed, max_turn=max_turn, seed=seed)
        self._reset_cycle()

    def _reset_cycle(self):
        self.state = 'wander'
        self.t_state = 0.0
        self.state_dur = 0.0
        self.goal = None
        self.best_left = float('inf')
        self.progress_at = 0.0
        self._walk_start = None
        self.cmd = (0.0, 0.0, 0.0)
        self.head = (0.0, 0.0, 0.0, 0.0)
        self.turn_rate = 0.0
        self.turn_rate = 0.0
        self._side_dir = 0.0
        self._last_avoid_kind = None
        self._last_avoid_at = -999.0
        self._avoid_turn_streak = 0

    def reset(self, *, keep_memory=False):
        super().reset(keep_memory=keep_memory)
        self._reset_cycle()
        self.clock = 0.0

    # -- state entry helpers ---------------------------------------------
    def _begin_wander(self):
        self.state = 'wander'
        self.t_state = 0.0
        self.state_dur = 0.0
        self.goal = None
        self.best_left = float('inf')
        self.progress_at = 0.0
        self._walk_start = None
        self.cmd = (0.0, 0.0, 0.0)
        self.head = (0.0, 0.0, 0.0, 0.0)
        self.turn_rate = 0.0
        self._side_dir = 0.0

    def _begin_observe(self):
        self.state = 'observe'
        self.t_state = 0.0
        self.state_dur = SCAN_TOTAL_S
        self.goal = None
        self.cmd = (0.0, 0.0, 0.0)
        self.head = (0.0, 0.0, 0.0, 0.0)
        self.turn_rate = 0.0
        self._side_dir = 0.0

    def _begin_turn(self, away, duration=TURN_S):
        self.state = 'turn'
        self.t_state = 0.0
        self.state_dur = duration
        self.goal = None
        self.turn_rate = (1.0 if away >= 0 else -1.0) * self.max_turn
        self.cmd = (0.0, 0.0, self.turn_rate)
        self.head = (0.0, 0.0, 0.0, 0.0)
        self._side_dir = 0.0

    def _begin_settle(self):
        self.state = 'settle'
        self.t_state = 0.0
        self.state_dur = SETTLE_S
        self.goal = None
        self.turn_rate = 0.0
        self._side_dir = 0.0
        self.cmd = (0.0, 0.0, 0.0)
        self.head = (0.0, 0.0, 0.0, 0.0)

    def _begin_sidestep(self, away, duration=SIDESTEP_S):
        self.state = 'sidestep'
        self.t_state = 0.0
        self.state_dur = duration
        self.goal = None
        self.turn_rate = 0.0
        self._side_dir = 1.0 if away >= 0 else -1.0
        self.cmd = (0.0, self._side_dir * SIDESTEP_SPEED, 0.0)
        self.head = (0.0, 0.0, 0.0, 0.0)

    def _start_avoid(self, pose, obstacle):
        """Stop first; try turns before a sideways step, not fast alternation."""
        if self.state == 'wander':
            self._remember_block(pose, obstacle.ahead_m)
        away = 1.0 if obstacle.away >= 0 else -1.0
        if self.clock - self._last_avoid_at > AVOID_REPEAT_S:
            self._avoid_turn_streak = 0
        if self._avoid_turn_streak >= 2:
            self._begin_sidestep(away)
            self._avoid_turn_streak = 0
            self._last_avoid_kind = 'sidestep'
        else:
            self._begin_turn(away)
            self._avoid_turn_streak += 1
            self._last_avoid_kind = 'turn'
        self._last_avoid_at = self.clock

    def notify_blocked(self, side=None):
        """Legacy ToF guard fired: stop and use the same avoidance action."""
        if self.state != 'wander':
            return
        away = 1.0 if side is None or side >= 0 else -1.0
        if self.clock - self._last_avoid_at > AVOID_REPEAT_S:
            self._avoid_turn_streak = 0
        if self._avoid_turn_streak >= 2:
            self._begin_sidestep(away)
            self._avoid_turn_streak = 0
            self._last_avoid_kind = 'sidestep'
        else:
            self._begin_turn(away)
            self._avoid_turn_streak += 1
            self._last_avoid_kind = 'turn'
        self._last_avoid_at = self.clock

    # -- observation / scan ----------------------------------------------
    def _scan_head(self):
        elapsed = self.t_state
        start = 0.0
        for duration, head in SCAN_SEQUENCE:
            start += duration
            if elapsed < start:
                return head
        return (0.0, 0.0, 0.0, 0.0)

    def _step_observe(self):
        self.cmd = (0.0, 0.0, 0.0)
        self.head = self._scan_head()
        if self.t_state >= SCAN_TOTAL_S:
            self._begin_wander()
            return ExploreCommand(0.0, 0.0, 0.0, 'wander', None, self.energy, 'idle',
                                  head=(0.0, 0.0, 0.0, 0.0))
        return ExploreCommand(0.0, 0.0, 0.0, 'observe', None, self.energy, 'idle',
                              head=self.head)

    # -- walking ----------------------------------------------------------
    def _step_wander_cycle(self, dt, pose, obstacle):
        if self.goal is None:
            self.goal = self.pick_goal(pose)
            self.best_left = math.hypot(self.goal[0] - pose[0], self.goal[1] - pose[1])
            self.progress_at = self.t_state
            self._walk_start = (pose[0], pose[1])
        if self._walk_start is None:
            self._walk_start = (pose[0], pose[1])

        dx, dy = self.goal[0] - pose[0], self.goal[1] - pose[1]
        distance = math.hypot(dx, dy)
        if distance < self.best_left - GOAL_PROGRESS_M:
            self.best_left = distance
            self.progress_at = self.t_state

        # Stop after the requested distance and sweep the head.
        walked = math.hypot(pose[0] - self._walk_start[0], pose[1] - self._walk_start[1])
        if walked >= WALK_SEGMENT_M or self.t_state - self.progress_at > GOAL_PATIENCE_S:
            self._begin_observe()
            return ExploreCommand(0.0, 0.0, 0.0, 'observe', None, self.energy, 'idle',
                                  head=(0.0, 0.0, 0.0, 0.0))
        if distance < GOAL_REACHED_M:
            self._begin_observe()
            return ExploreCommand(0.0, 0.0, 0.0, 'observe', None, self.energy, 'idle',
                                  head=(0.0, 0.0, 0.0, 0.0))

        delta = _wrap(math.atan2(dy, dx) - pose[2])
        pivoting = abs(delta) > PIVOT_BEFORE_WALK_RAD
        if pivoting:
            self.wander_wz = 0.9 * self.max_turn * (1.0 if delta > 0 else -1.0)
        else:
            self.wander_wz = max(-self.max_turn, min(self.max_turn, 0.8 * delta))
        approach = max(0.3, min(1.0, distance / 0.4))
        base_vx = 0.0 if pivoting else self.wander_vx * approach

        if obstacle is None or obstacle.age_s > STALE_S:
            self.cmd = (0.0, 0.0, self.wander_wz)
            return ExploreCommand(0.0, 0.0, self.wander_wz, 'wander', self.goal,
                                  self.energy, 'unseen', heading_error=delta,
                                  head=(0.0, 0.0, 0.0, 0.0))
        if obstacle.ahead_m < REACT_M:
            gate = 'blocked' if obstacle.ahead_m < STOP_M else 'reacting'
            self._start_avoid(pose, obstacle)
            self.cmd = (0.0, 0.0, 0.0)
            return ExploreCommand(0.0, 0.0, 0.0, self.state, None, self.energy, gate,
                                  heading_error=delta, head=(0.0, 0.0, 0.0, 0.0))
        vx = base_vx * (0.5 if obstacle.age_s > FRESH_S else 1.0)
        gate = 'aging' if obstacle.age_s > FRESH_S else 'clear'
        self.cmd = (vx, 0.0, self.wander_wz)
        return ExploreCommand(vx, 0.0, self.wander_wz, 'wander', self.goal,
                              self.energy, gate, heading_error=delta,
                              head=(0.0, 0.0, 0.0, 0.0))

    def step(self, dt, pose, obstacle):
        dt = max(0.0, float(dt))
        self.clock += dt
        self.t_state += dt
        self._decay(dt)
        if self.state == 'wander':
            self._dwell(pose[0], pose[1], dt)
            return self._step_wander_cycle(dt, pose, obstacle)
        if self.state == 'observe':
            return self._step_observe()
        if self.state == 'turn':
            if self.t_state >= self.state_dur:
                self._begin_settle()
                return ExploreCommand(0.0, 0.0, 0.0, 'settle', None, self.energy, 'idle')
            self.cmd = (0.0, 0.0, self.turn_rate)
            return ExploreCommand(0.0, 0.0, self.turn_rate, 'turn', None, self.energy,
                                  'turn', head=(0.0, 0.0, 0.0, 0.0))
        if self.state == 'settle':
            if self.t_state >= self.state_dur:
                self._begin_wander()
                return ExploreCommand(0.0, 0.0, 0.0, 'wander', None, self.energy, 'idle')
            self.cmd = (0.0, 0.0, 0.0)
            return ExploreCommand(0.0, 0.0, 0.0, 'settle', None, self.energy, 'idle')
        if self.state == 'sidestep':
            if self.t_state >= self.state_dur:
                self._begin_settle()
                return ExploreCommand(0.0, 0.0, 0.0, 'settle', None, self.energy, 'idle')
            vy = self._side_dir * SIDESTEP_SPEED
            self.cmd = (0.0, vy, 0.0)
            return ExploreCommand(0.0, vy, 0.0, 'sidestep', None, self.energy,
                                  'sidestep', head=(0.0, 0.0, 0.0, 0.0))
        self._begin_wander()
        return ExploreCommand(0.0, 0.0, 0.0, 'wander', None, self.energy, 'idle')
