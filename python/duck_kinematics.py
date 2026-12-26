"""XGO Duck forward kinematics and contact odometry.

Ported from Pollen Robotics Microduck's ``kinematics`` and ``odometry`` crates
(Apache-2.0).  The geometry is XGO Duck's own MJCF, vendored from
``xgoduck_rl`` (see ``python/xgoduck_anchors.json`` for provenance); the
kinematic tree, site frames and contact-anchor estimator follow the official
implementation so the same geometry can drive obstacle projection and future
visual tracking.

Frames and conventions match MJCF / the upstream odometry:
  * quaternions are Hamilton, scalar first: (w, x, y, z);
  * a site pose maps vectors from the trunk frame to the site frame;
  * joint angles passed to :class:`Model` are radians, in model joint order;
  * the robot's measured angles arrive in ``MOTOR_IDS`` order in degrees.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET

MODEL_PATH = Path(__file__).with_name('models') / 'xgoduck_robot_walk.xml'
ANCHORS_PATH = Path(__file__).with_name('xgoduck_anchors.json')

# Joint names in the order the Microduck wire protocol / odometry uses them.
# XGO's servo IDs are mirrored left/right relative to the upstream duck, so
# names (not indices) are the stable link between the two layouts.
OFFICIAL_JOINT_NAMES = (
    'left_hip_yaw', 'left_hip_roll', 'left_hip_pitch', 'left_knee', 'left_ankle',
    'neck_pitch', 'head_pitch', 'head_yaw', 'head_roll', 'mouth',
    'right_hip_yaw', 'right_hip_roll', 'right_hip_pitch', 'right_knee', 'right_ankle',
)

# XGO Duck: IDs 10-14 are LEFT, 20-24 are RIGHT (see rl_core.POLICY_IDS).
JOINT_MOTOR_IDS = {
    'left_hip_yaw': 10, 'left_hip_roll': 11, 'left_hip_pitch': 12,
    'left_knee': 13, 'left_ankle': 14,
    'right_hip_yaw': 20, 'right_hip_roll': 21, 'right_hip_pitch': 22,
    'right_knee': 23, 'right_ankle': 24,
    'neck_pitch': 30, 'head_pitch': 31, 'head_yaw': 32, 'head_roll': 33,
    'mouth': 34,
}

# XGO's ``head_camera`` / ``tof`` sites are stored in the head body frame with
# identity orientation.  At zero head angles that frame is OpenGL-style:
# +x right, +y up, +z back.  Rotating 180 degrees about x gives the cv2 camera
# frame used by the upstream head FK.  The ToF sensor frame is then the
# upstream (+x forward, +y left, +z up) frame.
SITE_TO_CV2 = (0.0, 1.0, 0.0, 0.0)
SENSOR_IN_CV2 = (0.5, 0.5, -0.5, 0.5)

HEAD_JOINT_NAMES = ('neck_pitch', 'head_pitch', 'head_yaw', 'head_roll')
TOF_FOV_DEG = 45.0
TOF_ROWS = 8
TOF_COLS = 8


def qnormalize(q):
    w, x, y, z = q
    n = math.sqrt(w*w + x*x + y*y + z*z)
    if n < 1e-12:
        return (1.0, 0.0, 0.0, 0.0)
    return (w/n, x/n, y/n, z/n)


def qmul(a, b):
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (aw*bw - ax*bx - ay*by - az*bz,
            aw*bx + ax*bw + ay*bz - az*by,
            aw*by - ax*bz + ay*bw + az*bx,
            aw*bz + ax*by - ay*bx + az*bw)


def qconj(q):
    return (q[0], -q[1], -q[2], -q[3])


def qrot(q, v):
    w, x, y, z = q
    vx, vy, vz = v
    tx = 2.0 * (y*vz - z*vy)
    ty = 2.0 * (z*vx - x*vz)
    tz = 2.0 * (x*vy - y*vx)
    return (vx + w*tx + (y*tz - z*ty),
            vy + w*ty + (z*tx - x*tz),
            vz + w*tz + (x*ty - y*tx))


def qaxis(axis, angle):
    s = math.sin(0.5 * angle)
    c = math.cos(0.5 * angle)
    return (c, axis[0]*s, axis[1]*s, axis[2]*s)


def qyaw(yaw):
    return (math.cos(0.5 * yaw), 0.0, 0.0, math.sin(0.5 * yaw))


def qyaw_of_quat(q):
    w, x, y, z = q
    siny = 2.0 * (w*z + x*y)
    cosy = 1.0 - 2.0 * (y*y + z*z)
    return math.atan2(siny, cosy)


def level_from_gravity(gravity):
    """Rotation taking the trunk frame to a gravity-levelled frame.

    Identical to the upstream ``level_from_gravity``: a small/implausible
    gravity vector levels nothing, and an exactly inverted robot gets an
    arbitrary consistent half turn.
    """
    gx, gy, gz = gravity
    n = math.sqrt(gx*gx + gy*gy + gz*gz)
    if n < 0.5:
        return (1.0, 0.0, 0.0, 0.0)
    g = (gx/n, gy/n, gz/n)
    # axis = g x down, down = (0, 0, -1)
    axis = (-g[1], g[0], 0.0)
    s = math.hypot(axis[0], axis[1])
    c = -g[2]
    if s < 1e-9:
        if c > 0.0:
            return (1.0, 0.0, 0.0, 0.0)
        return (0.0, 1.0, 0.0, 0.0)
    return qaxis((axis[0]/s, axis[1]/s, 0.0), math.atan2(s, c))


@dataclass(frozen=True, slots=True)
class Pose:
    pos: tuple
    quat: tuple = (1.0, 0.0, 0.0, 0.0)

    def transform_point(self, p):
        r = qrot(self.quat, p)
        return (self.pos[0] + r[0], self.pos[1] + r[1], self.pos[2] + r[2])

    def __mul__(self, other):
        return Pose(self.transform_point(other.pos), qnormalize(qmul(self.quat, other.quat)))


IDENTITY = Pose((0.0, 0.0, 0.0), (1.0, 0.0, 0.0, 0.0))


def _floats(node, name, count):
    text = node.get(name)
    if text is None:
        return None
    values = tuple(float(v) for v in text.split())
    if len(values) != count:
        raise ValueError(f'{node.tag} {name} needs {count} numbers, got {len(values)}')
    return values


def _rest(node):
    pos = _floats(node, 'pos', 3) or (0.0, 0.0, 0.0)
    quat = _floats(node, 'quat', 4)
    return Pose(pos, qnormalize(quat) if quat else (1.0, 0.0, 0.0, 0.0))


def _norm3(v):
    n = math.sqrt(v[0]*v[0] + v[1]*v[1] + v[2]*v[2])
    return (0.0, 0.0, 1.0) if n < 1e-12 else (v[0]/n, v[1]/n, v[2]/n)


class Model:
    """A compiled MJCF kinematic tree.  Build once per process."""

    def __init__(self, xml_text):
        root = ET.fromstring(xml_text)
        world = root.find('worldbody')
        if world is None:
            raise ValueError('MJCF has no worldbody')
        trunk = None
        for child in world:
            if child.tag == 'body' and child.get('name') == 'trunk_base':
                trunk = child
                break
        if trunk is None:
            raise ValueError('MJCF has no trunk_base body')
        trunk_pos = _floats(trunk, 'pos', 3) or (0.0, 0.0, 0.0)
        self.trunk_height_m = trunk_pos[2]
        self.joint_names = []
        self.joint_ranges = []
        self._site_chains = {}
        self._collect(trunk, True, [])
        self._joint_index = {name: i for i, name in enumerate(self.joint_names)}
        self.site_names = tuple(self._site_chains)

    def _collect(self, body, root, ancestors_rest):
        # The trunk body's MJCF pos is its standing placement in the world;
        # FK is expressed in the trunk frame, so the root contributes identity.
        pose = IDENTITY if root else _rest(body)
        joint = None
        j = body.find('joint')
        if j is not None:
            name = j.get('name') or ''
            axis = _floats(j, 'axis', 3) or (0.0, 0.0, 1.0)
            axis = _norm3(axis)
            rng = _floats(j, 'range', 2)
            idx = len(self.joint_names)
            self.joint_names.append(name)
            self.joint_ranges.append(rng)
            joint = (idx, axis)
        chain = ancestors_rest + [(pose, joint)]
        for site in body.findall('site'):
            name = site.get('name')
            if name:
                # A site is a leaf link: its rest pose, no hinge.
                self._site_chains[name] = chain + [(_rest(site), None)]
        for child in body.findall('body'):
            self._collect(child, False, chain)

    def joint_index(self, name):
        return self._joint_index.get(name)

    def num_joints(self):
        return len(self.joint_names)

    def site_pose(self, name, angles):
        """Pose of a named site in the trunk frame.

        ``angles`` is indexed by ``self.joint_names`` (radians).  Raises
        ``ValueError`` on a short slice rather than silently using zeros.
        """
        chain = self._site_chains.get(name)
        if chain is None:
            raise KeyError(name)
        if len(angles) < len(self.joint_names):
            raise ValueError('angle slice must cover every model joint')
        t = IDENTITY
        for rest, joint in chain:
            t = t * rest
            if joint is not None:
                idx, axis = joint
                q = qaxis(axis, angles[idx])
                t = Pose(t.pos, qnormalize(qmul(t.quat, q)))
        return t


def load_model(path=None):
    return Model(Path(path or MODEL_PATH).read_text(encoding='utf-8'))


def controller_angles_deg_to_model(angles_deg):
    """Convert XGO servo angles in ``MOTOR_IDS`` order to model radians."""
    model = _model_singleton()
    out = [0.0] * model.num_joints()
    for name, idx in model._joint_index.items():
        motor = JOINT_MOTOR_IDS.get(name)
        if motor is None:
            continue
        out[idx] = math.radians(angles_deg[angles_deg_index(motor)])
    return out


def angles_deg_to_official(angles_deg):
    """XGO ``MOTOR_IDS`` degrees -> official 15-joint radians order."""
    from rl_core import MOTOR_IDS
    return [math.radians(angles_deg[MOTOR_IDS.index(JOINT_MOTOR_IDS[name])])
            for name in OFFICIAL_JOINT_NAMES]


def angles_deg_index(motor_id):
    from rl_core import MOTOR_IDS
    return MOTOR_IDS.index(motor_id)


_MODEL = None


def _model_singleton():
    global _MODEL
    if _MODEL is None:
        _MODEL = load_model()
    return _MODEL


def reset_model_cache():
    global _MODEL
    _MODEL = None


class HeadFk:
    """Head camera / ToF poses in the trunk frame, with XGO's frame constants."""

    def __init__(self, model):
        self.model = model
        self._joint_idx = [model.joint_index(name) for name in HEAD_JOINT_NAMES]
        if any(i is None for i in self._joint_idx):
            raise ValueError('model lacks a head joint')
        self._tof_site = 'tof' if 'tof' in model.site_names else None
        if 'head_camera' not in model.site_names:
            raise ValueError('model has no head_camera site')

    def _angles(self, head_joints):
        angles = [0.0] * self.model.num_joints()
        for idx, angle in zip(self._joint_idx, head_joints):
            angles[idx] = float(angle)
        return angles

    def site_in_trunk(self, site, head_joints):
        return self.model.site_pose(site, self._angles(head_joints))

    def camera_in_trunk_cv2(self, head_joints):
        pose = self.site_in_trunk('head_camera', head_joints)
        return Pose(pose.pos, qnormalize(qmul(pose.quat, SITE_TO_CV2)))

    def tof_in_trunk(self, head_joints):
        site = self._tof_site or 'head_camera'
        pose = self.site_in_trunk(site, head_joints)
        # The vendored XGO site frame is OpenGL-style.  This combination gives
        # +x forward, +y left, +z up in the trunk frame at zero head angles.
        return Pose(pose.pos, qnormalize(qmul(qmul(pose.quat, SITE_TO_CV2), SENSOR_IN_CV2)))


class Odometry:
    """Contact-based leg odometry, a direct port of upstream ``Odometry``."""

    SWITCH_MARGIN = -0.010
    SWITCH_CONFIRM_TICKS = 2

    def __init__(self, model=None, anchors=None, *,
                 left_site='left_foot', right_site='right_foot'):
        self.model = model or _model_singleton()
        self.feet = (left_site, right_site)
        if anchors is None:
            data = json.loads(ANCHORS_PATH.read_text())
            anchors = data['sides']
        self.left_anchors = tuple(tuple(float(v) for v in p) for p in anchors['left'])
        self.right_anchors = tuple(tuple(float(v) for v in p) for p in anchors['right'])
        self._joint_map = [self.model.joint_index(name) for name in OFFICIAL_JOINT_NAMES]
        self._angles = [0.0] * self.model.num_joints()
        self.anchor_foot = 0
        self.anchor_local = (0.0, 0.0, 0.0)
        self.anchor_xy = (0.0, 0.0)
        self.position = (0.0, 0.0, 0.0)
        self.yaw = 0.0
        self.pending = None
        self.pending_ticks = 0
        self._needs_init = True

    def reset(self):
        self.anchor_foot = 0
        self.anchor_local = (0.0, 0.0, 0.0)
        self.anchor_xy = (0.0, 0.0)
        self.position = (0.0, 0.0, 0.0)
        self.yaw = 0.0
        self.pending = None
        self.pending_ticks = 0
        self._needs_init = True

    def _anchors(self, foot):
        return self.left_anchors if foot == 0 else self.right_anchors

    def update(self, joints_official, quat_wxyz):
        """Consume one fresh 15-joint sample (official order, radians) and orientation."""
        for angle, idx in zip(joints_official, self._joint_map):
            if idx is not None:
                self._angles[idx] = float(angle)
        rot = qnormalize(tuple(quat_wxyz))
        feet = (
            self.model.site_pose(self.feet[0], self._angles),
            self.model.site_pose(self.feet[1], self._angles),
        )
        if self._needs_init:
            anchor_world = qrot(rot, feet[self.anchor_foot].pos)
            self.anchor_xy = (anchor_world[0], anchor_world[1])
            self._needs_init = False
        self._reproject(rot, feet)
        low = self._lowest_corner(rot, feet)
        if low is None:
            self.pending = None
            self.pending_ticks = 0
        else:
            foot, local, world_xy = low
            if self.pending is not None and self.pending[0] == foot:
                self.pending_ticks += 1
            else:
                self.pending = (foot, local, world_xy)
                self.pending_ticks = 1
            if self.pending_ticks >= self.SWITCH_CONFIRM_TICKS:
                foot, local, world_xy = self.pending
                self.anchor_foot = foot
                self.anchor_local = local
                self.anchor_xy = world_xy
                self._reproject(rot, feet)
                self.pending = None
                self.pending_ticks = 0
        self.yaw = qyaw_of_quat(rot)

    def _reproject(self, rot, feet):
        contact_in_trunk = feet[self.anchor_foot].transform_point(self.anchor_local)
        contact = qrot(rot, contact_in_trunk)
        self.position = (self.anchor_xy[0] - contact[0],
                         self.anchor_xy[1] - contact[1],
                         -contact[2])

    def _lowest_corner(self, rot, feet):
        lowest = -self.SWITCH_MARGIN  # a candidate must be below world z = -0.01
        best = None
        for foot in (0, 1):
            pose = feet[foot]
            for corner in self._anchors(foot):
                in_world = qrot(rot, pose.transform_point(corner))
                world = (self.position[0] + in_world[0],
                         self.position[1] + in_world[1],
                         self.position[2] + in_world[2])
                if world[2] < lowest:
                    lowest = world[2]
                    best = (foot, corner, (world[0], world[1]))
        return best
