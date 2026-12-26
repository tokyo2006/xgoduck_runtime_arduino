"""ToF reprojection and obstacle memory, with synthetic 8x8 frames."""
import math
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from duck_kinematics import load_model
from tof_geometry import (ObstacleModel, Reprojector, Sample, Zone,
                          BEAM_RAW_INDEX, FRESH_S, STALE_S, NO_TARGET)

LEVEL = (0.0, 0.0, -1.0)


def snapshot(ranges=None, statuses=None):
    """Build a raw snapshot from beam-order (top-left first) ranges."""
    ranges = ranges or [None] * 64
    if statuses is None:
        statuses = [5 if value is not None else NO_TARGET for value in ranges]
    raw_d = [0] * 64
    raw_s = [NO_TARGET] * 64
    for beam, (value, status) in enumerate(zip(ranges, statuses)):
        raw = BEAM_RAW_INDEX[beam]
        raw_s[raw] = status
        if value is not None:
            raw_d[raw] = int(round(value * 1000))
    return {'distance_mm': raw_d, 'target_status': raw_s, 'seq': 1,
            'state': 'ranging', 'fresh': True, 'age_ms': 10}


def sample(t, pose=(0.0, 0.0, 0.0), head=(0, 0, 0, 0), gravity=LEVEL, height=0.13):
    return Sample(t, pose, head, gravity, height)


def wall(ranges, mm, rows=(2, 3, 4), cols=(3, 4)):
    for i in range(64):
        if i // 8 in rows and i % 8 in cols:
            ranges[i] = mm / 1000.0
    return ranges


class ReprojectorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = load_model()
        cls.rp = Reprojector(cls.model)

    def test_sensor_frame_is_aligned_at_zero_head_pose(self):
        sensor = self.rp.sensor_in_trunk((0, 0, 0, 0))
        self.assertGreater(sensor.pos[0], 0.09)
        self.assertGreater(sensor.pos[2], 0.10)

    def test_center_wall_is_a_hit_ahead_at_about_its_range(self):
        ranges = [None] * 64
        wall(ranges, 500)
        zones = self.rp.project(ranges, (0, 0, 0, 0), LEVEL, 0.13)
        hits = [z for z in zones if z.kind == 'hit']
        self.assertTrue(hits)
        self.assertTrue(any(0.4 < z.point[0] < 0.6 for z in hits))
        self.assertTrue(all(math.isfinite(z.height_m) for z in hits))

    def test_floor_returns_are_not_hits(self):
        zones = self.rp.project([1.0] * 64, (0, 0, 0, 0), LEVEL, 0.13)
        kinds = [z.kind for z in zones]
        self.assertIn('floor', kinds)
        self.assertGreater(kinds.count('floor'), 0)
        # Every return is classified; the bottom of the grid should be floor.
        self.assertEqual(zones[7 * 8 + 3].kind, 'floor')

    def test_short_returns_below_ten_centimetres_are_discarded(self):
        ranges = [None] * 64
        wall(ranges, 50)
        zones = self.rp.project(ranges, (0, 0, 0, 0), LEVEL, 0.13)
        self.assertTrue(any(z.kind == 'too_close' for z in zones))

    def test_pitched_trunk_still_removes_the_floor(self):
        # Tilt the trunk forward 20 degrees: gravity now has a forward component.
        g = math.radians(20)
        tilted = (math.sin(g), 0.0, -math.cos(g))
        zones = self.rp.project([1.0] * 64, (0, 0, 0, 0), tilted, 0.13)
        self.assertTrue(any(z.kind == 'floor' for z in zones))


class ObstacleModelTest(unittest.TestCase):
    def setUp(self):
        self.model = ObstacleModel(load_model())
        self.s = sample(100.0)

    def test_never_observed_has_no_summary(self):
        self.assertIsNone(self.model.summary(self.s))

    def test_all_no_target_means_clear_and_fresh(self):
        self.assertTrue(self.model.observe(snapshot(), self.s))
        out = self.model.summary(self.s)
        self.assertIsNotNone(out)
        self.assertEqual(out.ahead_m, float('inf'))
        self.assertEqual(out.age_s, 0.0)
        self.assertTrue(ObstacleModel.fresh(out))

    def test_wall_ahead_is_confirmed_and_turns_toward_the_clearer_side(self):
        ranges = wall([None] * 64, 500)
        self.assertTrue(self.model.observe(snapshot(ranges), self.s))
        out = self.model.summary(self.s)
        self.assertLess(out.ahead_m, 0.5)
        self.assertGreater(out.ahead_m, 0.2)
        self.assertEqual(out.away, 1.0)

    def test_one_stray_zone_is_not_confirmed(self):
        ranges = [None] * 64
        ranges[3 * 8 + 3] = 0.5
        self.model.observe(snapshot(ranges), self.s)
        self.assertEqual(self.model.summary(self.s).ahead_m, float('inf'))

    def test_a_single_zone_confirms_against_the_previous_frame(self):
        ranges = [None] * 64
        ranges[3 * 8 + 3] = 0.5
        self.model.observe(snapshot(ranges), self.s)
        self.model.observe(snapshot(ranges), sample(100.05))
        self.assertLess(self.model.summary(sample(100.05)).ahead_m, 0.5)

    def test_age_is_fresh_until_0_9s_then_stale_at_1_5s(self):
        self.model.observe(snapshot(), self.s)
        out = self.model.summary(sample(100.0 + FRESH_S + 0.01))
        self.assertFalse(ObstacleModel.fresh(out))
        self.assertLess(out.age_s, STALE_S)
        stale = self.model.summary(sample(100.0 + STALE_S + 0.1))
        self.assertGreater(stale.age_s, STALE_S)

    def test_turning_or_moving_invalidates_the_forward_observation(self):
        self.model.observe(snapshot(), self.s)
        turned = self.model.summary(sample(100.1, (0, 0, 0.5)))
        self.assertEqual(turned.age_s, float('inf'))
        moved = self.model.summary(sample(100.1, (0.6, 0, 0)))
        self.assertEqual(moved.age_s, float('inf'))

    def test_remembered_hazard_expires(self):
        self.model.observe(snapshot(wall([None] * 64, 400)), self.s)
        early = self.model.summary(sample(101.0))
        self.assertLess(early.ahead_m, 0.5)
        self.model.observe(snapshot(wall([None] * 64, 400)), sample(103.0))
        late = self.model.summary(sample(103.0))
        self.assertLess(late.ahead_m, 0.5)


if __name__ == '__main__':
    unittest.main()
