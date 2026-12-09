"""Pure control law for visual servoing. No I/O, no threading: easy to test.

Input is the selected target's bounding box in normalized frame coordinates
(0..1, origin top-left) plus the latest ToF range in millimetres. Output is a
twist triple in the duck's cockpit units: [forward m/s, lateral, yaw rad/s].
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    yaw_gain: float = 1.2
    yaw_deadband: float = 0.10
    max_yaw: float = 0.8
    approach_below: float = 0.22
    retreat_above: float = 0.55
    forward_speed: float = 0.10
    back_speed: float = 0.06
    search_yaw: float = 0.35
    lost_grace_s: float = 1.5
    min_tof_mm: float = 350
    stop_tof_mm: float = 250
    # Vision drives the approach beyond this range; the ToF only takes over
    # once it can actually see the target (<= 1 m by default).
    tof_engage_mm: float = 1000.0
    max_forward_delta: float = 0.02   # m/s per control tick


@dataclass
class Command:
    forward: float = 0.0
    lateral: float = 0.0
    yaw: float = 0.0
    searching: bool = False

    def as_twist(self):
        return [self.forward, self.lateral, self.yaw]


def _clamp(value, lo, hi):
    return lo if value < lo else hi if value > hi else value


class Servo:
    """Stateful controller: remembers how long the target has been missing and
    slews forward speed so the gait never gets a step change."""

    def __init__(self, limits: Limits | None = None):
        self.limits = limits or Limits()
        self._lost_for = 0.0
        self._last_forward = 0.0
        self._last_yaw = 0.0

    def reset(self):
        self._lost_for = 0.0
        self._last_forward = 0.0
        self._last_yaw = 0.0

    def step(self, bbox, tof_mm, dt):
        """bbox: (cx, cy, w, h) normalized, or None when the target is missing."""
        lim = self.limits
        if bbox is None:
            self._lost_for += dt
            if self._lost_for <= lim.lost_grace_s:
                return self._slew(Command(searching=False))
            return self._slew(Command(yaw=lim.search_yaw, searching=True))

        self._lost_for = 0.0
        cx, _cy, _w, h = bbox

        # Turn first: keep the target centred before walking towards it.
        offset = cx - 0.5
        yaw = 0.0
        if abs(offset) > lim.yaw_deadband:
            # map [-.5, .5] -> [-1, 1] after removing the deadband
            norm = (abs(offset) - lim.yaw_deadband) / (0.5 - lim.yaw_deadband)
            yaw = _clamp(lim.yaw_gain * norm, 0.0, lim.max_yaw)
            yaw = -yaw if offset > 0 else yaw   # target right -> turn right (negative yaw)

        forward = 0.0
        tof_engaged = (tof_mm is not None and tof_mm <= lim.tof_engage_mm)
        if tof_engaged:
            # Inside the ToF's useful range the range finder owns the last
            # approach: walk straight until the target is at the stop distance.
            # Do not steer from the bbox here: at ~30 cm the real target can
            # leave the frame and the colour blob may latch onto orange
            # furniture at the edge.
            yaw = 0.0
            if tof_mm >= lim.min_tof_mm:
                forward = lim.forward_speed
            else:
                forward = 0.0
        elif h < lim.approach_below:
            forward = lim.forward_speed
        # Never reverse: a biped backing up is unstable. A target closer than
        # the stop distance simply stops the walk.

        return self._slew(Command(forward=forward, yaw=yaw))

    def _slew(self, cmd: Command) -> Command:
        lim = self.limits
        # 转向也做斜率限制，避免一帧左一帧右
        delta_yaw = cmd.yaw - self._last_yaw
        max_yaw_delta = getattr(lim, 'max_yaw_delta', 0.2)
        if delta_yaw > max_yaw_delta:
            cmd.yaw = self._last_yaw + max_yaw_delta
        elif delta_yaw < -max_yaw_delta:
            cmd.yaw = self._last_yaw - max_yaw_delta
        self._last_yaw = cmd.yaw
        delta = cmd.forward - self._last_forward
        if delta > lim.max_forward_delta:
            cmd.forward = self._last_forward + lim.max_forward_delta
        elif delta < -lim.max_forward_delta:
            cmd.forward = self._last_forward - lim.max_forward_delta
        self._last_forward = cmd.forward
        return cmd
