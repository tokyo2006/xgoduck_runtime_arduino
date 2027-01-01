"""Cycle-based free exploration: walk -> scan -> walk, stop-turn/sidestep."""
import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from explore_cycle import (ExploreCycleBrain, SCAN_SEQUENCE, SCAN_TOTAL_S,
                           WALK_SEGMENT_M, SIDESTEP_SPEED)
from tof_geometry import Obstacle

CLEAR = Obstacle(1.0, 1.0, 0.0)


class ExploreCycleBrainTest(unittest.TestCase):
    def test_walking_uses_a_level_head(self):
        brain = ExploreCycleBrain(seed=1)
        for _ in range(20):
            out = brain.step(0.05, (0, 0, 0), CLEAR)
            self.assertEqual(out.head, (0.0, 0.0, 0.0, 0.0))
            self.assertEqual(brain.state, 'wander')

    def test_walk_distance_ends_in_a_left_right_up_down_scan(self):
        brain = ExploreCycleBrain(seed=1)
        brain.step(0.05, (0, 0, 0), CLEAR)
        out = brain.step(0.05, (WALK_SEGMENT_M + 0.01, 0, 0), CLEAR)
        self.assertEqual(out.state, 'observe')
        self.assertEqual(out.vx, 0.0)
        heads = []
        states = set()
        for _ in range(200):
            out = brain.step(0.05, (WALK_SEGMENT_M + 0.01, 0, 0), CLEAR)
            states.add(out.state)
            if out.head not in heads:
                heads.append(out.head)
            if out.state == 'wander':
                break
        self.assertEqual(states, {'observe', 'wander'})
        self.assertEqual(heads, [(0.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.6, 0.0),
                                 (0.0, 0.0, -0.6, 0.0), (0.0, -0.45, 0.0, 0.0),
                                 (0.0, 0.40, 0.0, 0.0)])
        self.assertIn((0.0, 0.0, 0.6, 0.0), heads)
        self.assertIn((0.0, 0.0, -0.6, 0.0), heads)
        self.assertIn((0.0, -0.45, 0.0, 0.0), heads)
        self.assertIn((0.0, 0.40, 0.0, 0.0), heads)

    def test_scan_never_moves_the_legs(self):
        brain = ExploreCycleBrain(seed=1)
        brain.step(0.05, (0, 0, 0), CLEAR)
        brain.step(0.05, (WALK_SEGMENT_M + 0.01, 0, 0), CLEAR)
        for _ in range(120):
            out = brain.step(0.05, (WALK_SEGMENT_M + 0.01, 0, 0), CLEAR)
            if out.state == 'observe':
                self.assertEqual((out.vx, out.vy, out.wz), (0.0, 0.0, 0.0))

    def test_obstacle_stops_then_turns_in_place(self):
        brain = ExploreCycleBrain(seed=2)
        out = brain.step(0.05, (0, 0, 0), Obstacle(0.20, 1.0, 0.0))
        self.assertEqual((out.vx, out.vy), (0.0, 0.0))
        self.assertEqual(brain.state, 'turn')
        self.assertEqual(out.gate, 'reacting')
        self.assertGreater(brain.turn_rate, 0.0)
        out = brain.step(0.05, (0, 0, 0), Obstacle(0.20, 1.0, 0.0))
        self.assertEqual(out.state, 'turn')
        self.assertGreater(out.wz, 0.0)

    @staticmethod
    def _advance_to_wander(brain, obstacle):
        for _ in range(200):
            out = brain.step(0.05, (0, 0, 0), obstacle)
            if brain.state == 'wander':
                return out
        raise AssertionError('brain never returned to wander')

    def test_next_obstacle_uses_sidestep_then_next_turns_again(self):
        obstacle = Obstacle(0.20, 1.0, 0.0)
        brain = ExploreCycleBrain(seed=2)
        brain.step(0.05, (0, 0, 0), obstacle)
        self.assertEqual(brain.state, 'turn')
        self._advance_to_wander(brain, obstacle)
        # A second obstacle wraps up the two-turn streak, not a sidestep yet.
        brain.step(0.05, (0, 0, 0), obstacle)
        self.assertEqual(brain.state, 'turn')
        self._advance_to_wander(brain, obstacle)
        # The third obstacle uses a side-step.
        brain.step(0.05, (0, 0, 0), obstacle)
        self.assertEqual(brain.state, 'sidestep')
        out = brain.step(0.05, (0, 0, 0), obstacle)
        self.assertEqual(out.state, 'sidestep')
        self.assertEqual(out.vx, 0.0)
        self.assertAlmostEqual(out.vy, SIDESTEP_SPEED)
        self.assertEqual(out.wz, 0.0)
        self._advance_to_wander(brain, obstacle)
        # After a side-step the streak restarts with a turn.
        brain.step(0.05, (0, 0, 0), obstacle)
        self.assertEqual(brain.state, 'turn')

    def test_settle_pause_after_turn_and_sidestep(self):
        obstacle = Obstacle(0.20, 1.0, 0.0)
        brain = ExploreCycleBrain(seed=2)
        brain.step(0.05, (0, 0, 0), obstacle)
        while brain.state != 'settle':
            brain.step(0.05, (0, 0, 0), obstacle)
        out = brain.step(0.05, (0, 0, 0), obstacle)
        self.assertEqual(out.state, 'settle')
        self.assertEqual((out.vx, out.vy, out.wz), (0.0, 0.0, 0.0))

    def test_no_random_idle_states_are_chosen(self):
        brain = ExploreCycleBrain(seed=3)
        seen = set()
        for _ in range(4000):
            out = brain.step(0.05, (0, 0, 0), CLEAR)
            seen.add(out.state)
        self.assertTrue(seen <= {'wander', 'observe', 'turn', 'sidestep', 'settle'}, seen)


if __name__ == '__main__':
    unittest.main()
