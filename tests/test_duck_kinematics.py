"""XGO Duck FK and contact-odometry checks with the vendored MJCF."""
import math
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from duck_kinematics import (Odometry, HeadFk, load_model, qrot,
                             angles_deg_to_official, OFFICIAL_JOINT_NAMES)
from rl_core import MOTOR_IDS, DEFAULT_DEG


def yawq(y):
    return (math.cos(y / 2), 0.0, 0.0, math.sin(y / 2))


def rollq(r):
    return (math.cos(r / 2), math.sin(r / 2), 0.0, 0.0)


class KinematicsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = load_model()
        cls.fk = HeadFk(cls.model)

    def test_model_is_xgoduck_with_the_expected_joint_names(self):
        self.assertEqual(self.model.num_joints(), 14)
        self.assertEqual(self.model.joint_names[:5], [
            'left_hip_yaw', 'left_hip_roll', 'left_hip_pitch', 'left_knee', 'left_ankle'])
        self.assertEqual(self.model.joint_names[5:9], [
            'neck_pitch', 'head_pitch', 'head_yaw', 'head_roll'])
        self.assertAlmostEqual(self.model.trunk_height_m, 0.129394, places=6)
        self.assertIn('left_foot', self.model.site_names)
        self.assertIn('right_foot', self.model.site_names)
        self.assertIn('tof', self.model.site_names)
        self.assertIn('head_camera', self.model.site_names)

    def test_zero_head_pose_puts_the_tof_frame_along_the_trunk_axes(self):
        pose = self.fk.tof_in_trunk([0, 0, 0, 0])
        self.assertEqual(tuple(round(v, 6) for v in pose.pos),
                         (0.099676, 0.019622, 0.108367))
        # (1,0,0) at the sensor is straight ahead in the trunk frame.
        fwd = qrot(pose.quat, (1, 0, 0))
        self.assertAlmostEqual(fwd[0], 1.0, places=4)
        self.assertAlmostEqual(fwd[1], 0.0, places=4)
        self.assertAlmostEqual(fwd[2], 0.0, places=4)

    def test_camera_cv2_axes_are_right_down_forward(self):
        pose = self.fk.camera_in_trunk_cv2([0, 0, 0, 0])
        right = qrot(pose.quat, (1, 0, 0))
        down = qrot(pose.quat, (0, 1, 0))
        forward = qrot(pose.quat, (0, 0, 1))
        self.assertAlmostEqual(right[1], -1.0, places=5)
        self.assertAlmostEqual(down[2], -1.0, places=5)
        self.assertAlmostEqual(forward[0], 1.0, places=5)

    def test_positive_head_yaw_looks_left_and_positive_head_pitch_looks_down(self):
        left = qrot(self.fk.tof_in_trunk([0, 0, 0.3, 0]).quat, (1, 0, 0))
        self.assertGreater(left[1], 0.2)      # +y is left
        down = qrot(self.fk.tof_in_trunk([0, 0.2, 0, 0]).quat, (1, 0, 0))
        self.assertLess(down[2], -0.1)       # -z is down

    def test_feet_are_below_the_trunk_and_mirror_left_right(self):
        z = [0.0] * self.model.num_joints()
        left = self.model.site_pose('left_foot', z).pos
        right = self.model.site_pose('right_foot', z).pos
        self.assertLess(left[2], -0.12)
        self.assertGreater(left[1], 0.02)
        self.assertLess(right[1], -0.02)
        self.assertAlmostEqual(left[2], right[2], places=4)

    def test_default_pose_is_standing_above_the_sole(self):
        angles = angles_deg_to_official(DEFAULT_DEG)
        odo = Odometry(self.model)
        for _ in range(5):
            odo.update(angles, (1, 0, 0, 0))
        self.assertGreater(odo.position[2], 0.12)
        self.assertLess(odo.position[2], 0.15)


class OdometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = load_model()

    def test_standing_still_stays_at_the_origin(self):
        odo = Odometry(self.model)
        joints = [0.0] * 15
        for _ in range(200):
            odo.update(joints, (1, 0, 0, 0))
        x, y, z = odo.position
        self.assertLess(abs(x), 1e-9)
        self.assertLess(abs(y), 1e-9)
        self.assertGreater(z, 0.02)
        self.assertEqual(odo.yaw, 0.0)

    def test_yaw_follows_the_supplied_orientation(self):
        odo = Odometry(self.model)
        joints = [0.0] * 15
        for _ in range(10):
            odo.update(joints, yawq(0.3))
        self.assertAlmostEqual(odo.yaw, 0.3, places=9)

    def test_mouth_moves_no_odometry(self):
        still, chatting = Odometry(self.model), Odometry(self.model)
        quiet = [0.0] * 15
        open_mouth = list(quiet)
        open_mouth[OFFICIAL_JOINT_NAMES.index('mouth')] = 42.0
        for _ in range(10):
            still.update(quiet, (1, 0, 0, 0))
            chatting.update(open_mouth, (1, 0, 0, 0))
        self.assertEqual(still.position, chatting.position)

    def test_anchor_switch_needs_two_confirmed_ticks(self):
        odo = Odometry(self.model)
        joints = [0.0] * 15
        for _ in range(10):
            odo.update(joints, (1, 0, 0, 0))
        settled = odo.anchor_foot
        away = 0.35 if settled == 0 else -0.35
        odo.update(joints, rollq(away))
        odo.update(joints, (1, 0, 0, 0))
        self.assertEqual(odo.anchor_foot, settled)
        for _ in range(5):
            odo.update(joints, rollq(away))
        self.assertNotEqual(odo.anchor_foot, settled)

    def test_a_stance_hip_sweep_moves_smoothly(self):
        odo = Odometry(self.model)
        joints = [0.0] * 15
        for _ in range(10):
            odo.update(joints, (1, 0, 0, 0))
        hips = [OFFICIAL_JOINT_NAMES.index(n) for n in ('left_hip_pitch', 'right_hip_pitch')]
        start = odo.position
        last = start
        for i in range(1, 51):
            joints[hips[0]] = joints[hips[1]] = 0.2 * (i / 50.0)
            odo.update(joints, (1, 0, 0, 0))
            now = odo.position
            step = math.sqrt(sum((now[k] - last[k]) ** 2 for k in range(3)))
            self.assertLess(step, 0.02, f'tick {i} jumped {step} m')
            last = now
        moved = math.hypot(last[0] - start[0], last[1] - start[1])
        self.assertGreater(moved, 0.005)

    def test_xgo_left_and_right_servo_ids_map_to_official_joint_order(self):
        angles = [0.0] * 15
        angles[MOTOR_IDS.index(14)] = 30.0       # left_ankle
        angles[MOTOR_IDS.index(24)] = -30.0      # right_ankle
        official = angles_deg_to_official(angles)
        self.assertAlmostEqual(official[OFFICIAL_JOINT_NAMES.index('left_ankle')],
                               math.radians(30.0))
        self.assertAlmostEqual(official[OFFICIAL_JOINT_NAMES.index('right_ankle')],
                               math.radians(-30.0))


if __name__ == '__main__':
    unittest.main()
