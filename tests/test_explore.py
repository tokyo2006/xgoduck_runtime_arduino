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

    def test_reacting_zone_stops_and_turns_towards_clearer_side(self):
        brain = wander_brain()
        out = brain.step(0.05, (0, 0, 0), Obstacle(0.30, 1.0, 0.0))
        self.assertEqual(out.vx, 0.0)
        self.assertEqual(out.state, 'turn')
        self.assertGreater(out.wz, 0.0)
        self.assertEqual(out.gate, 'reacting')
        self.assertIsNone(brain.goal)

    def test_reacting_turn_uses_the_turn_limit(self):
        brain = wander_brain(goal=(4.0, 0.0))
        brain.max_turn = 0.25
        out = brain.step(0.05, (0, 0, 0), Obstacle(0.30, 1.0, 0.0))
        self.assertEqual(out.gate, 'reacting')
        self.assertEqual(out.state, 'turn')
        self.assertLessEqual(out.wz, brain.max_turn + 1e-9)
        self.assertAlmostEqual(out.wz, brain.max_turn)

    def test_reacting_turn_does_not_flip_on_the_next_noisy_read(self):
        brain = wander_brain(goal=(4.0, 0.0))
        first = brain.step(0.05, (0.0, 0.0, 0.0), Obstacle(0.30, 1.0, 0.0))
        second = brain.step(0.05, (0.0, 0.0, 0.0), Obstacle(0.30, -1.0, 0.0))
        self.assertGreater(first.wz, 0.0)
        self.assertGreater(second.wz, 0.0)
        self.assertEqual(second.state, 'turn')

    def test_pivot_first_when_goal_is_far_off_bearing(self):
        brain = wander_brain(goal=(0.0, 3.0))     # 90 degrees to the left
        out = brain.step(0.05, (0, 0, 0), CLEAR)
        self.assertEqual(out.vx, 0.0)
        self.assertGreater(out.wz, 0.0)

    def test_slow_pivot_time_does_not_consume_goal_patience(self):
        # XGO's in-place turn is slow; a 90-degree goal must not expire while
        # the duck is still turning into its walking direction.
        brain = wander_brain(goal=(0.0, 3.0))
        yaw = 0.0
        walked = False
        for _ in range(400):
            out = brain.step(0.05, (0.0, 0.0, yaw), CLEAR)
            yaw += out.wz * 0.05
            if out.vx > 0.0:
                walked = True
                break
        self.assertTrue(walked, 'goal expired before the pivot finished')
        self.assertGreater(out.vx, 0.0)
        self.assertEqual(out.state, 'wander')

    def test_small_bearing_error_walks_without_pivoting(self):
        brain = wander_brain(goal=(3.0 * math.cos(0.2), 3.0 * math.sin(0.2)))
        out = brain.step(0.05, (0.0, 0.0, 0.0), CLEAR)
        self.assertGreater(out.vx, 0.0)
        self.assertEqual(out.gate, 'clear')

    def test_moderate_bearing_error_pivots_for_xgo_stability(self):
        brain = wander_brain(goal=(3.0 * math.cos(0.5), 3.0 * math.sin(0.5)))
        out = brain.step(0.05, (0.0, 0.0, 0.0), CLEAR)
        self.assertEqual(out.vx, 0.0)

    def test_patience_timeout_is_not_an_arrival(self):
        brain = wander_brain(goal=(3.0, 0.0))
        for _ in range(200):
            out = brain.step(0.05, (0.0, 0.0, 0.0), CLEAR)
            if out.state != 'wander':
                break
        self.assertEqual(brain.state, 'look')
        self.assertNotEqual(out.gate, 'arrived')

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


class ExploreHeadAndStatesTest(unittest.TestCase):
    def test_standing_look_and_chill_move_only_the_head(self):
        for state in ('look', 'chill'):
            brain = ExploreBrain(seed=9)
            brain._enter(state)
            seen_nonzero = False
            for _ in range(30):
                out = brain.step(0.05, (0, 0, 0), CLEAR)
                self.assertEqual(out.vx, 0.0)
                self.assertEqual(out.wz, 0.0)
                self.assertTrue(all(-1.0 <= value <= 1.0 for value in out.head))
                seen_nonzero = seen_nonzero or any(abs(value) > 0.01 for value in out.head)
            self.assertTrue(seen_nonzero, state)

    def test_walking_has_a_small_head_bob_and_glances(self):
        brain = wander_brain(goal=(4.0, 0.0), seed=5)
        heads = []
        for _ in range(80):
            out = brain.step(0.05, (0, 0, 0), CLEAR)
            heads.append(out.head)
        self.assertTrue(any(abs(head[2]) > 0.05 for head in heads))
        self.assertTrue(any(abs(head[1]) > 0.02 for head in heads))
        self.assertTrue(all(-1.0 <= value <= 1.0 for head in heads for value in head))

    def test_survey_sweeps_the_head_both_ways_without_walking(self):
        brain = ExploreBrain(seed=2)
        brain._enter('survey')
        yaws = []
        for _ in range(int(brain.state_dur / 0.05) + 2):
            out = brain.step(0.05, (0, 0, 0), CLEAR)
            self.assertEqual(out.vx, 0.0)
            self.assertEqual(out.wz, 0.0)
            yaws.append(out.head[2])
        self.assertGreater(max(yaws), 0.4)
        self.assertLess(min(yaws), -0.4)

    def test_gesture_states_only_animate_the_head_and_finish(self):
        for state in ('stretch', 'ruffle', 'dance', 'sneeze'):
            brain = ExploreBrain(seed=11)
            brain._enter(state)
            brain._choose_next = lambda: 'look'
            duration = brain.state_dur
            moved = False
            steps = 0
            while brain.state == state and steps < 400:
                out = brain.step(0.05, (0, 0, 0), CLEAR)
                self.assertEqual(out.vx, 0.0)
                self.assertEqual(out.wz, 0.0)
                moved = moved or any(abs(x) > 0.01 for x in out.head)
                steps += 1
            self.assertTrue(moved, state)
            self.assertLessEqual(steps * 0.05, duration + 0.06, state)
            self.assertNotEqual(brain.state, state)

    def test_turn_state_faces_its_direction_with_the_head(self):
        brain = ExploreBrain(seed=3)
        brain.turn_rate = brain.max_turn
        brain._enter('turn', 1.0)
        out = brain.step(0.05, (0, 0, 0), CLEAR)
        self.assertEqual(out.wz, brain.turn_rate)
        self.assertGreater(out.head[2], 0.2)
        out = brain.step(1.01, (0, 0, 0), CLEAR)
        self.assertNotEqual(brain.state, 'turn')

    def test_weighted_next_state_never_returns_an_unknown_state(self):
        allowed = {'wander', 'turn', 'rest', 'stretch', 'ruffle', 'dance',
                   'sneeze', 'look', 'chill', 'survey'}
        brain = ExploreBrain(seed=8)
        for state in allowed:
            brain._enter(state)
            for _ in range(20):
                self.assertIn(brain._choose_next(), allowed)
