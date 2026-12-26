"""Free-exploration brain: safety gate, goals, energy and patience."""
import math
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from explore import ExploreBrain
from tof_geometry import Obstacle

CLEAR = Obstacle(1.0, 1.0, 0.0)


def wander_brain(goal=(4.0, 0.0), *, seed=1, energy=0.85, max_speed=0.16):
    brain = ExploreBrain(seed=seed, max_speed=max_speed)
    brain.state = 'wander'
    brain.t_state = 10.0
    brain.progress_at = 10.0
    brain.goal = goal
    brain.best_left = math.hypot(*goal)
    brain.energy = energy
    brain.wander_vx = max_speed
    brain.retarget_in = 10.0
    return brain


class ExploreBrainTest(unittest.TestCase):
    def test_initial_look_pauses_then_walks_with_a_fresh_obstacle_view(self):
        brain = ExploreBrain(seed=1)
        for _ in range(7):
            out = brain.step(0.1, (0, 0, 0), CLEAR)
            self.assertEqual(out.vx, 0.0)
            self.assertEqual(out.state, 'look')
        for _ in range(12):
            out = brain.step(0.1, (0, 0, 0), CLEAR)
            if brain.state == 'wander' and brain.goal is not None:
                break
        self.assertEqual(brain.state, 'wander')
        self.assertIsNotNone(brain.goal)
        out = brain.step(0.1, (0, 0, 0), CLEAR)
        self.assertEqual(out.state, 'wander')
        self.assertGreaterEqual(out.vx, 0.0)

    def test_never_seen_obstacle_forbids_forward(self):
        brain = wander_brain()
        for _ in range(20):
            out = brain.step(0.05, (0, 0, 0), None)
            self.assertEqual(out.vx, 0.0)

    def test_stale_obstacle_forbids_forward(self):
        brain = wander_brain()
        out = brain.step(0.05, (0, 0, 0), Obstacle(1.0, 1.0, 1.6))
        self.assertEqual(out.vx, 0.0)
        self.assertEqual(out.gate, 'unseen')

    def test_aging_view_halves_forward_speed(self):
        brain = wander_brain()
        clear = brain.step(0.05, (0, 0, 0), CLEAR)
        aging = brain.step(0.05, (0, 0, 0), Obstacle(1.0, 1.0, 1.0))
        self.assertGreater(clear.vx, 0.0)
        self.assertAlmostEqual(aging.vx, clear.vx * 0.5)
        self.assertEqual(aging.gate, 'aging')

    def test_close_obstacle_stops_and_turns_away(self):
        brain = wander_brain()
        out = brain.step(0.05, (0, 0, 0), Obstacle(0.05, -1.0, 0.0))
        self.assertEqual(out.vx, 0.0)
        self.assertEqual(out.state, 'turn')
        self.assertLess(out.wz, 0.0)
        self.assertEqual(out.gate, 'blocked')
        self.assertIsNone(brain.goal)
        self.assertTrue(brain.blocked)

    def test_reacting_zone_slows_and_steers_towards_clearer_side(self):
        brain = wander_brain()
        out = brain.step(0.05, (0, 0, 0), Obstacle(0.30, 1.0, 0.0))
        self.assertGreater(out.vx, 0.0)
        self.assertLess(out.vx, 0.16)
        self.assertGreater(out.wz, 0.0)
        self.assertEqual(out.gate, 'reacting')

    def test_pivot_first_when_goal_is_far_off_bearing(self):
        brain = wander_brain(goal=(0.0, 3.0))     # 90 degrees to the left
        out = brain.step(0.05, (0, 0, 0), CLEAR)
        self.assertEqual(out.vx, 0.0)
        self.assertGreater(out.wz, 0.0)

    def test_patience_gives_up_and_looks_for_a_new_goal(self):
        brain = wander_brain(goal=(3.0, 0.0))
        for _ in range(200):
            out = brain.step(0.05, (0, 0, 0), CLEAR)
            if out.state != 'wander':
                break
        self.assertEqual(brain.state, 'look')
        self.assertIsNone(brain.goal)

    def test_reaching_a_goal_ends_the_bout(self):
        brain = wander_brain(goal=(0.1, 0.0))
        out = brain.step(0.05, (0, 0, 0), CLEAR)
        self.assertEqual(brain.state, 'look')

    def test_low_energy_enters_rest(self):
        brain = wander_brain(energy=0.2001)
        out = brain.step(0.05, (0, 0, 0), CLEAR)
        self.assertEqual(out.state, 'rest')
        self.assertEqual(out.vx, 0.0)
        for _ in range(120):
            out = brain.step(0.05, (0, 0, 0), CLEAR)
        self.assertGreater(brain.energy, 0.20)

    def test_low_energy_rest_does_not_resume_while_still_tired(self):
        brain = wander_brain(energy=0.2001)
        brain.step(0.05, (0, 0, 0), CLEAR)
        self.assertEqual(brain.state, 'rest')
        for _ in range(30):
            out = brain.step(0.05, (0, 0, 0), CLEAR)
        self.assertIn(brain.state, ('rest', 'look'))
        self.assertEqual(out.vx, 0.0)

    def test_visits_accumulate_and_goals_change(self):
        brain = wander_brain(goal=(1.0, 0.0))
        for _ in range(10):
            brain.step(0.05, (0.1, 0.0, 0.0), CLEAR)
        self.assertGreater(len(brain.visits), 0)
        self.assertTrue(all(v >= 0 for v in brain.visits.values()))
        old = brain.goal
        brain.goal = None
        brain.t_state = 0.0
        out = brain.step(0.05, (0.1, 0.0, 0.0), CLEAR)
        self.assertNotEqual(out.goal, old)

    def test_legacy_guard_stop_forces_a_turn(self):
        brain = wander_brain()
        brain.notify_blocked(side=-1)
        self.assertEqual(brain.state, 'turn')
        self.assertLess(brain.turn_rate, 0.0)
        self.assertIsNone(brain.goal)


if __name__ == '__main__':
    unittest.main()
