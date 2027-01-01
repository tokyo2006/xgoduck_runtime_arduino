"""The background odometry worker's input gates and public snapshot."""
from pathlib import Path
from types import SimpleNamespace
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from odometry_tracker import OdometryTracker, ManualOdometry
from rl_core import MOTOR_IDS, DEFAULT_DEG


class FakeFeedback:
    def __init__(self, seq=1, angles=None, enabled=True, imu_ok=True):
        self.seq, self.angles = seq, list(angles or DEFAULT_DEG)
        self.enabled, self.imu_ok = enabled, imu_ok


class FakeController:
    def __init__(self, clock):
        self.lock = threading.RLock()
        self.clock = clock
        self.feedback = FakeFeedback()
        self.filtered = {'grav': [0.0, 0.0, -1.0], 'gyro_rad': [0.0, 0.0, 0.0]}
        self.mode = 'policy'
        self.recovery = SimpleNamespace(phase='walk')
        self.action_preparation = None
        self.sitstand_phase = 'idle'
        self.kick_until = 0.0
        self.pick_active = False
        self._active_emotion = None
        self.twist = [0.0, 0.0, 0.0]

    def _roulade_on(self, now):
        return False


class OdometryTrackerTest(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.c = FakeController(lambda: self.now)
        self.t = OdometryTracker(self.c, clock=lambda: self.now)

    def test_read_and_consume_produce_a_standing_pose(self):
        inp = self.t._read_input()
        self.assertIsNotNone(inp)
        self.assertTrue(inp.ready)
        self.t._consume(inp)
        self.assertTrue(self.t.ready)
        s = self.t.status()
        self.assertTrue(s['ready'])
        self.assertGreater(s['z'], 0.12)
        self.assertAlmostEqual(s['x'], 0.0, places=6)
        self.assertEqual(len(self.t.history), 1)

    def test_duplicate_feedback_sequence_is_not_reconsumed(self):
        self.t._consume(self.t._read_input())
        self.assertIsNone(self.t._read_input())
        old = self.t.last_sample
        self.now += 0.02
        self.c.feedback.seq = 2
        new = self.t._read_input()
        self.assertIsNotNone(new)
        self.t._consume(new)
        self.assertIsNot(self.t.last_sample, old)

    def test_special_action_stops_integration_and_resets_pose(self):
        self.t._consume(self.t._read_input())
        self.assertGreater(len(self.t.history), 0)
        self.now += 0.02
        self.c.feedback.seq = 2
        self.c.pick_active = True
        inp = self.t._read_input()
        self.assertFalse(inp.ready)
        self.t._consume(inp)
        self.assertFalse(self.t.ready)
        self.assertEqual(self.t.last_sample, None)
        self.assertEqual(len(self.t.history), 0)

    def test_unenabled_or_shadow_feedback_is_not_odometry_input(self):
        self.c.feedback.enabled = False
        self.assertFalse(self.t._read_input().ready)
        self.c.feedback.enabled = True
        self.c.mode = 'shadow'
        self.assertFalse(self.t._read_input().ready)

    def test_tilted_gravity_does_not_turn_the_integrated_pose_yaw(self):
        self.c.filtered['grav'] = [0.2, 0.3, -0.93]
        self.t._consume(self.t._read_input())
        st = self.t.status()
        self.assertAlmostEqual(st['yaw'], 0.0, places=6)

    def test_stationary_gyro_bias_is_learned_and_does_not_rotate_the_pose(self):
        self.c.filtered['gyro_rad'] = [0.0, 0.0, 0.0115]   # stable residual, ~0.66 deg/s
        for _ in range(250):
            self.now += 0.02
            self.c.feedback.seq += 1
            inp = self.t._read_input()
            self.assertIsNotNone(inp)
            self.assertTrue(inp.stationary)
            self.t._consume(inp)
        st = self.t.status()
        self.assertLess(abs(st['yaw']), 0.01)
        self.assertGreater(st['yaw_bias_dps'], 0.5)

    def test_commanded_turn_is_never_learned_as_gyro_bias(self):
        self.c.filtered['gyro_rad'] = [0.0, 0.0, 0.5]
        self.c.twist = [0.0, 0.0, 0.2]
        for _ in range(30):
            self.now += 0.02
            self.c.feedback.seq += 1
            inp = self.t._read_input()
            self.assertFalse(inp.stationary)
            self.t._consume(inp)
        self.assertLess(abs(self.t.status()['yaw_bias_dps']), 1e-6)
        self.assertGreater(self.t.status()['yaw'], 0.2)

    def test_manual_odometry_exposes_a_continuous_pose(self):
        m = ManualOdometry(clock=lambda: self.now)
        for i in range(10):
            self.now += 0.02
            s = m.update(self.now, DEFAULT_DEG)
        self.assertIsNotNone(s)
        self.assertGreater(s.trunk_height_m, 0.12)
        self.assertEqual(m.status()['x'], s.pose[0])
        self.assertEqual(len(m.history_samples()), 10)


if __name__ == '__main__':
    unittest.main()
