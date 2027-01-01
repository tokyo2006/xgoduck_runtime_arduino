"""ToF geometry and the obstacle memory used by free exploration.

Ported from Pollen Robotics Microduck's ``kinematics/src/tof.rs`` and
``autod/src/obstacle.rs`` (Apache-2.0).  The robot geometry is XGO Duck's own
MJCF via :mod:`duck_kinematics`; the sensor-frame constants were checked
against that model at zero head angles (+x forward, +y left, +z up).

The XGO ToF driver publishes 64 zones in the same order SparkFun's example
prints them: the display grid reverses the raw column order (``grid_mm``).
``BEAM_RAW_INDEX`` maps the top-left-first beam order the reprojector expects
back to those raw arrays.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math

from duck_kinematics import (HeadFk, TOF_FOV_DEG, TOF_ROWS, TOF_COLS,
                             level_from_gravity, qrot)

ROW = TOF_ROWS
COL = TOF_COLS
N_ZONES = ROW * COL
TRUSTED_STATUS = (4, 5, 6, 9, 10, 12, 13)
NO_TARGET = 255

# grid_mm[y][x] = raw[y*8 + (7-x)]; beam index i = y*8 + x (top-left first).
BEAM_RAW_INDEX = tuple(y * COL + (COL - 1 - x) for y in range(ROW) for x in range(COL))

FLOOR_SAFETY = 0.85
MIN_RANGE_M = 0.10

# Obstacle model constants from autod/src/obstacle.rs.
STOP_M = 0.15
REACT_M = 0.45
FRESH_S = 0.9
STALE_S = 1.5
BEAK_M = 0.18
HALF_WIDTH_M = 0.12
MAX_HEIGHT_M = 0.35
MAX_RANGE_M = 1.5
CONFIRM_M = 0.08
FORWARD_AZ_RAD = 0.3
TURNED_RAD = 0.45
MOVED_M = 0.5


@dataclass(frozen=True, slots=True)
class Sample:
    """One state sample paired with a ToF frame (time in host monotonic seconds)."""
    t: float
    pose: tuple      # (x, y, yaw), odometry frame, metres/radians
    head: tuple      # measured [neck_pitch, head_pitch, head_yaw, head_roll], rad
    gravity: tuple   # projected gravity in the trunk frame, unit g
    trunk_height_m: float | None = None


@dataclass(frozen=True, slots=True)
class Zone:
    kind: str                 # 'empty' | 'floor' | 'too_close' | 'hit'
    point: tuple
    range_m: float = 0.0      # horizontal range from the sensor, gravity-levelled
    height_m: float = 0.0     # height above the floor, gravity-levelled


@dataclass(frozen=True, slots=True)
class Obstacle:
    ahead_m: float
    away: float              # +1 left, -1 right
    age_s: float             # since the forward corridor was last observed


def _normalize3(v):
    n = math.sqrt(v[0]*v[0] + v[1]*v[1] + v[2]*v[2])
    return (v[0]/n, v[1]/n, v[2]/n) if n > 1e-12 else (0.0, 0.0, 0.0)


def _to_world(pose, body):
    s, c = math.sin(pose[2]), math.cos(pose[2])
    return (pose[0] + c*body[0] - s*body[1],
            pose[1] + s*body[0] + c*body[1])


def _to_body(pose, world):
    s, c = math.sin(pose[2]), math.cos(pose[2])
    dx, dy = world[0] - pose[0], world[1] - pose[1]
    return (c*dx + s*dy, -s*dx + c*dy)


def _wrap(a):
    return (a + math.pi) % (2.0 * math.pi) - math.pi


class Reprojector:
    """Turn one 8x8 slant-range grid into floor/hit points in the trunk frame."""

    def __init__(self, model, head_fk=None):
        self.fk = head_fk or HeadFk(model)
        self.trunk_height_m = model.trunk_height_m
        half = math.radians(TOF_FOV_DEG / 2.0 - TOF_FOV_DEG / COL / 2.0)
        step = 2.0 * half / (COL - 1)
        self.beams = []
        for i in range(N_ZONES):
            elevation = half - (i // COL) * step
            azimuth = half - (i % COL) * step
            ce = math.cos(elevation)
            self.beams.append((ce * math.cos(azimuth), ce * math.sin(azimuth),
                               math.sin(elevation)))

    def sensor_in_trunk(self, head_joints):
        return self.fk.tof_in_trunk(head_joints)

    def project(self, ranges, head_joints, gravity, trunk_height_m=None):
        """``ranges`` is beam-order (top-left first) metres or None."""
        sensor = self.fk.tof_in_trunk(head_joints)
        level = level_from_gravity(gravity)
        sensor_level = qrot(level, sensor.pos)
        height = self.trunk_height_m if trunk_height_m is None else trunk_height_m
        above_floor = sensor_level[2] + height
        floor_threshold = above_floor * FLOOR_SAFETY
        zones = []
        for i in range(N_ZONES):
            r = ranges[i]
            if r is None:
                zones.append(Zone('empty', (0.0, 0.0, 0.0)))
                continue
            direction = qrot(sensor.quat, self.beams[i])
            dlev = qrot(level, direction)
            downward = -dlev[2]
            point = (sensor.pos[0] + r*direction[0],
                     sensor.pos[1] + r*direction[1],
                     sensor.pos[2] + r*direction[2])
            if above_floor > 0.0 and downward > 0.0 and r * downward >= floor_threshold:
                zones.append(Zone('floor', point))
                continue
            horizontal = r * math.hypot(dlev[0], dlev[1])
            if horizontal < MIN_RANGE_M:
                zones.append(Zone('too_close', point))
                continue
            levelled = qrot(level, point)
            zones.append(Zone('hit', point, horizontal, levelled[2] + height))
        return zones


class ObstacleModel:
    """Confirmed obstacle hits remembered in odometry coordinates.

    Mirrors ``autod/src/obstacle.rs``: two nearby hits (or a hit near last
    frame) confirm a hazard; hazards live for STALE_S; a fresh forward corridor
    can be observed by a trusted range, the floor, or a 255 "nothing there".
    """

    def __init__(self, model=None, reprojector=None, head_fk=None):
        if reprojector is None:
            if model is None:
                from duck_kinematics import load_model
                model = load_model()
            reprojector = Reprojector(model, head_fk=head_fk)
        self.rp = reprojector
        self.hazards = []       # (x, y, t)
        self.previous = []      # (x, y, height)
        self.seen = None        # (t, pose)

    def reset(self):
        self.hazards.clear()
        self.previous.clear()
        self.seen = None

    def observe(self, snapshot, at):
        """Fold a fresh XGO ToF snapshot into the model, viewed from ``at``."""
        distance = snapshot.get('distance_mm')
        status = snapshot.get('target_status')
        if (not isinstance(distance, list) or not isinstance(status, list)
                or len(distance) < N_ZONES or len(status) < N_ZONES):
            return False
        ranges = [None] * N_ZONES
        observed = [False] * N_ZONES
        for i, raw in enumerate(BEAM_RAW_INDEX):
            stat = status[raw]
            mm = distance[raw]
            if stat in TRUSTED_STATUS and isinstance(mm, (int, float)) and mm > 0:
                ranges[i] = float(mm) / 1000.0
                observed[i] = True
            elif stat == NO_TARGET:
                observed[i] = True
        zones = self.rp.project(ranges, at.head, at.gravity, at.trunk_height_m)
        sensor = self.rp.sensor_in_trunk(at.head)
        forward = 0
        hits = []
        for i, zone in enumerate(zones):
            direction = qrot(sensor.quat, self.rp.beams[i])
            ahead = direction[0] > 0.0 and abs(math.atan2(direction[1], direction[0])) < FORWARD_AZ_RAD
            if ahead and observed[i]:
                forward += 1
            if zone.kind == 'hit' and zone.height_m <= MAX_HEIGHT_M and zone.range_m <= MAX_RANGE_M:
                x, y = _to_world(at.pose, (zone.point[0], zone.point[1]))
                hits.append((x, y, zone.height_m))
        if forward >= 2:
            self.seen = (at.t, at.pose)

        def close(a, b):
            return math.sqrt((a[0]-b[0])**2 + (a[1]-b[1])**2 + (a[2]-b[2])**2) <= CONFIRM_M

        for i, hit in enumerate(hits):
            confirmed = any(close(hit, other) for j, other in enumerate(hits) if j != i)
            if not confirmed:
                confirmed = any(close(hit, other) for other in self.previous)
            if confirmed:
                self.hazards.append((hit[0], hit[1], at.t))
        self.previous = hits
        self.hazards = [h for h in self.hazards if at.t - h[2] <= STALE_S]
        return True

    def summary(self, at):
        """The nearest hazard in the body-wide forward corridor, or None."""
        if self.seen is None:
            return None
        seen_t, seen_pose = self.seen
        turned = abs(_wrap(at.pose[2] - seen_pose[2])) > TURNED_RAD
        moved = math.hypot(at.pose[0] - seen_pose[0], at.pose[1] - seen_pose[1]) > MOVED_M
        age = float('inf') if turned or moved else max(0.0, at.t - seen_t)
        ahead = float('inf')
        left = right = float('inf')
        for hx, hy, ht in self.hazards:
            if at.t - ht > STALE_S:
                continue
            x, y = _to_body(at.pose, (hx, hy))
            if x <= 0.0:
                continue
            if abs(y) < HALF_WIDTH_M:
                ahead = min(ahead, max(0.0, x - BEAK_M))
            d = math.hypot(x, y)
            if y >= 0.0:
                left = min(left, d)
            else:
                right = min(right, d)
        return Obstacle(ahead, 1.0 if left >= right else -1.0, age)

    @staticmethod
    def fresh(obstacle):
        return obstacle is not None and obstacle.age_s <= FRESH_S


def summary_at(model, sample, now):
    """Convenience for callers whose sample is a few milliseconds old."""
    return replace(sample, t=now)
