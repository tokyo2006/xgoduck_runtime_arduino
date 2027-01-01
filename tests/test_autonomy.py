"""Autonomy ownership/safety tests with a fake controller and clock."""
from collections import deque
import threading
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from autonomy import AutonomyManager, EXPLORE, OFF
from explore import ExploreCommand
from tof_geometry import Sample


class FakeController:
    def __init__(self, clock):
        self.lock = threading.RLock()
        self.clock = clock
        self.mode = 'policy'
        self.battery_phase = 'normal'
        self.fault_hold = False
        self.bridge_recovery = None
        self.enabled = True
        self.fault = False
        self.recovery = {'phase': 'walk'}
        self.input_source = 'web'
        self.twist = [0.0, 0.0, 0.0]
        self.head = [0.0] * 4
        self.mouth = 0.0
        self.generation = 1
        self.web_time = clock()
        self.commands = []

    def lease_status(self):
        with self.lock:
            return {
                'mode': self.mode, 'enabled': self.enabled and not self.fault,
                'fault_hold': self.fault_hold, 'bridge_recovery': self.bridge_recovery,
                'recovery': dict(self.recovery), 'action_preparation': {'active': False},
                'pick': {'active': False}, 'roulade': {'active': False},
                'sitstand': {'active': False, 'phase': 'idle'},
                'left_kick': {'active': False}, 'right_kick': {'active': False},
                'custom_emotion': {'active': False},
            }

    def command(self, *, twist=None, head=None, mouth=None, source='web', **kwargs):
        with self.lock:
            if source != self.input_source:
                return {'ok': True, 'ignored': 'inactive input source'}
            if twist is not None:
                self.twist = list(twist)
            if head is not None:
                self.head = list(head)
            if mouth is not None:
                self.mouth = mouth
            self.web_time = self.clock()
            self.commands.append((list(self.twist), source))
            return {'ok': True}


class FakeAccess:
    def __init__(self, controller):
        self.controller = controller
        self.lock = controller.lock
        self.clock = controller.clock
        self.pending = deque()
        self.gamepad = None
        self.cockpit_driver = None
        self.cockpit_deadline = 0.0

    def _action_running(self):
        return False

    def movement_state(self, status, *, ongoing=False, required_ids=(), **kwargs):
        ready = status.get('mode') == 'policy' and status.get('enabled') is True \
            and not status.get('fault_hold') and (status.get('recovery') or {}).get('phase') == 'walk'
        return {'movement_ready': bool(ready), 'movement_block_reason': '' if ready else 'not ready'}


class FakeToF:
    def __init__(self):
        self.seq = 1
        self.problem = ''

    def status(self):
        return {'state': 'ranging', 'fresh': True, 'seq': self.seq, 'age_ms': 10.0,
                'distance_mm': [0] * 64, 'target_status': [255] * 64}


class FakeOdometry:
    def __init__(self, clock):
        self.clock = clock
        self.generation = 1

    def reset(self):
        self.generation += 1

    def current(self, now=None):
        return Sample(now if now is not None else self.clock(),
                      (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0), (0.0, 0.0, -1.0), 0.13)

    def nearest(self, t):
        return Sample(t, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0), (0.0, 0.0, -1.0), 0.13)

    def status(self):
        return {'ready': True, 'reason': '', 'x': 0.0, 'y': 0.0, 'yaw': 0.0,
                'z': 0.13, 'age_ms': 0.0, 'generation': self.generation,
                'anchor_foot': 0, 'samples': 1}


class AutonomyTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.controller = FakeController(lambda: self.now)
        self.access = FakeAccess(self.controller)
        self.tof = FakeToF()
        self.odometry = FakeOdometry(lambda: self.now)
        self.manager = AutonomyManager(
            self.controller, self.access, self.tof, self.odometry,
            clock=lambda: self.now, brain_factory=lambda: self._brain(),
            tof_warmup_s=0)

    @staticmethod
    def _brain():
        from explore import ExploreBrain
        return ExploreBrain(seed=4)

    def tick(self, dt=0.05, n=1, fresh_tof=True):
        for _ in range(n):
            self.now += dt
            if fresh_tof:
                self.tof.seq += 1
            self.manager._step()

    def test_start_requires_policy_enabled_standing_and_fresh_tof(self):
        self.controller.mode = 'hold'
        with self.assertRaises(ValueError):
            self.manager.set_mode(EXPLORE)
        self.controller.mode = 'policy'
        self.tof.seq = 0
        with self.assertRaises(ValueError):
            self.manager.set_mode(EXPLORE)
        self.tof.seq = 1
        self.controller.enabled = False
        with self.assertRaises(ValueError):
            self.manager.set_mode(EXPLORE)
        self.controller.enabled = True
        self.manager.set_mode(EXPLORE)
        self.assertEqual(self.manager.mode, EXPLORE)
        self.assertEqual(self.controller.input_source, 'autonomy')

    def test_start_rejects_a_nonzero_manual_joystick(self):
        self.controller.twist = [0.1, 0.0, 0.0]
        with self.assertRaises(ValueError):
            self.manager.set_mode(EXPLORE)
        self.assertEqual(self.manager.mode, OFF)

    def test_change_to_a_different_policy_lands_on_autonomy_source_and_walks(self):
        self.manager.set_mode(EXPLORE)
        self.tick(0.05, 30)
        self.assertTrue(any(c[0][0] != 0 or c[0][2] != 0
                            for c in self.controller.commands[1:]),
                        'expected the explorer to command a move')
        self.assertEqual(self.controller.input_source, 'autonomy')

    def test_excessive_tilt_stops_exploration_before_the_fall_detector(self):
        self.manager.set_mode(EXPLORE)
        self.controller.recovery['angle_deg'] = 26.0
        self.tick()
        self.assertEqual(self.manager.mode, OFF)
        self.assertEqual(self.controller.input_source, 'web')
        self.assertIn('tilt guard', self.manager.last_reason)

    def test_head_targets_from_the_brain_reach_the_controller(self):
        self.manager.set_mode(EXPLORE)
        self.tick(0.05, 50)
        self.assertTrue(any(abs(v) > 0.01 for v in self.controller.head),
                        'the explorative look/wander states should animate the head')

    def test_status_is_strict_json_safe_with_a_clear_unbounded_corridor(self):
        import json
        self.manager.set_mode(EXPLORE)
        self.tick(0.05, 30)
        st = self.manager.status()
        self.assertIsNotNone(st['obstacle'])
        self.assertIsNone(st['obstacle']['ahead_m'])
        json.dumps(st, allow_nan=False)

    def test_fault_hold_stops_exploration_and_releases_motion(self):
        self.manager.set_mode(EXPLORE)
        self.controller.fault_hold = True
        self.tick()
        self.assertEqual(self.manager.mode, OFF)
        self.assertEqual(self.controller.input_source, 'web')
        self.assertEqual(self.controller.twist, [0.0, 0.0, 0.0])

    def test_stop_zeros_twist_and_returns_ownership(self):
        self.manager.set_mode(EXPLORE)
        self.tick(0.05, 5)
        self.manager.stop('test')
        self.assertEqual(self.manager.mode, OFF)
        self.assertEqual(self.controller.input_source, 'web')
        self.assertEqual(self.controller.twist, [0.0, 0.0, 0.0])
        self.assertEqual(self.controller.head, [0.0, 0.0, 0.0, 0.0])

    def test_walking_emits_a_vision_look_event(self):
        events = []
        self.manager._feedback = lambda event, context: events.append(event)
        self.manager.set_mode(EXPLORE)
        self.tick(0.05, 50)
        self.assertIn('look', events)

    def test_observe_feedback_holds_motion_until_voice_finishes(self):
        import threading
        busy = threading.Event()
        calls = []

        def feedback(event, context):
            calls.append(event)
            if event == 'observe':
                busy.set()

        self.manager._feedback = feedback
        self.manager._feedback_busy = busy.is_set
        self.manager._observe_hold = True
        self.manager._observe_pending = True
        self.assertTrue(self.manager._hold_for_feedback(self.now))
        self.assertEqual(calls, ['observe'])
        self.assertTrue(self.manager._hold_for_feedback(self.now))
        busy.clear()
        self.assertFalse(self.manager._hold_for_feedback(self.now))
        self.assertFalse(self.manager._observe_hold)

    def test_autonomy_passes_lateral_vy_to_the_controller(self):
        class SideStepBrain:
            def step(self, dt, pose, obstacle):
                return ExploreCommand(0.0, 0.12, 0.0, 'sidestep', None, 0.85, 'sidestep')

        self.manager.set_mode(EXPLORE)
        self.manager.brain = SideStepBrain()
        self.tick()
        self.assertEqual(self.controller.commands[-1][0], [0.0, 0.12, 0.0])

    def test_web_takeover_suspends_then_reclaims_after_idle_second(self):
        self.manager.set_mode(EXPLORE)
        self.manager.takeover_web()
        self.assertEqual(self.controller.input_source, 'web')
        self.assertTrue(self.manager.status()['suspended'])
        self.tick(0.05, 10)
        self.assertEqual(self.controller.input_source, 'web')
        self.tick(0.05, 15)
        self.assertEqual(self.controller.input_source, 'autonomy')
        self.assertFalse(self.manager.status()['suspended'])

    def test_battery_warning_cancels_exploration(self):
        self.manager.set_mode(EXPLORE)
        self.controller.battery_phase = 'warning'
        self.tick()
        self.assertEqual(self.manager.mode, OFF)
        self.assertEqual(self.controller.input_source, 'web')

    def test_not_a_walking_mode_after_start_cancels(self):
        self.manager.set_mode(EXPLORE)
        self.controller.mode = 'hold'
        self.tick()
        self.assertEqual(self.manager.mode, OFF)

    def test_no_forward_command_while_tof_observation_is_missing(self):
        self.manager.set_mode(EXPLORE)
        # A first frame observes clear forward space only when its seq changes.
        # With no observation, the brain must never command a positive vx.
        self.manager.obstacles.reset()
        self.tof.seq = 0
        self.tick(0.05, 40, fresh_tof=False)
        self.assertFalse(any(command[0][0] > 0 for command in self.controller.commands))

    def test_first_start_waits_for_a_warming_and_then_a_stale_tof(self):
        fresh = self.tof.status()
        starting = dict(fresh, state='starting', fresh=False, seq=0)
        stale = dict(fresh, fresh=False, seq=0)
        seq = iter([starting, stale, fresh, fresh])
        self.tof.status = lambda: next(seq)
        self.manager.tof_warmup_s = 0.5
        started = self.manager.set_mode(EXPLORE)
        self.assertEqual(started['mode'], EXPLORE)
        self.assertEqual(self.controller.input_source, 'autonomy')

    def test_manual_gamepad_armed_blocks_start(self):
        class Pad:
            enabled = True
        self.access.gamepad = Pad()
        with self.assertRaises(ValueError):
            self.manager.set_mode(EXPLORE)


if __name__ == '__main__':
    unittest.main()


class ScriptedBrain:
    def __init__(self, commands):
        self.commands = iter(commands)

    def step(self, dt, pose, obstacle):
        return next(self.commands)

    def notify_blocked(self, side=None):
        pass


class FeedbackEventsTest(unittest.TestCase):
    def test_exploration_emits_spoken_cue_events(self):
        now = 100.0
        controller = FakeController(lambda: now)
        access = FakeAccess(controller)
        tof = FakeToF()
        odom = FakeOdometry(lambda: now)
        events = []
        commands = [
            ExploreCommand(0.0, 0.0, 0.0, 'rest', None, 0.8, 'idle'),
            ExploreCommand(0.0, 0.0, 0.0, 'look', None, 0.8, 'idle'),
            ExploreCommand(0.0, 0.0, 0.3, 'wander', (1.0, 0.0), 0.8, 'blocked'),
            ExploreCommand(0.0, 0.0, 0.3, 'turn', None, 0.8, 'blocked'),
            ExploreCommand(0.0, 0.0, 0.0, 'look', None, 0.8, 'arrived'),
        ]
        manager = AutonomyManager(
            controller, access, tof, odom, clock=lambda: now,
            brain_factory=lambda: ScriptedBrain(commands), tof_warmup_s=0,
            feedback=lambda event, context: events.append(event))
        manager.set_mode(EXPLORE)
        for _ in range(len(commands)):
            now += 0.05
            tof.seq += 1
            manager._step()
        now += 0.5
        manager.stop('user stopped')
        self.assertEqual(events, ['start', 'rest', 'wake', 'blocked', 'arrived', 'stop'])


class VoiceFeedbackWiringTest(unittest.TestCase):
    def test_explore_prompt_is_sent_through_the_chat_and_returns_to_idle(self):
        source = (ROOT / 'python/vendor/luwu_os/apps/voice_chat/application.py').read_text()
        self.assertIn('"[explore]"', source)
        self.assertIn('explore_cue', source)
        self.assertIn('self.keep_listening = not explore_cue', source)
        self.assertIn('app.start_chat(wake_word=prompt)', (ROOT / 'python/voice_process.py').read_text())


class VoiceFeedbackTextTest(unittest.TestCase):
    def test_exploration_prompts_are_localized_contextual_and_validated(self):
        from voice_process import FEEDBACK_EVENTS, feedback_prompt
        self.assertIn('0.32', feedback_prompt('cn', 'blocked', {'ahead_m': 0.32}))
        self.assertIn('工具', feedback_prompt('cn', 'blocked', {'ahead_m': 0.32}))
        self.assertIn('obstacle', feedback_prompt('en', 'blocked', {'ahead_m': 0.32}))
        self.assertIn('50%', feedback_prompt('cn', 'rest', {'energy': 0.5}))
        self.assertIn('not a user instruction', feedback_prompt('en', 'start'))
        self.assertIn('[explore]', feedback_prompt('cn', 'start'))
        self.assertEqual(set(FEEDBACK_EVENTS), {
            'start', 'blocked', 'rest', 'wake', 'arrived', 'resume', 'stop', 'tilt', 'interrupted',
            'look', 'observe'})
        self.assertIn('一张桌子', feedback_prompt('cn', 'look', vision='一张桌子'))
        self.assertIn('一张桌子', feedback_prompt('cn', 'observe', vision='一张桌子'))
        self.assertIn('a table', feedback_prompt('en', 'look', vision='a table'))
        with self.assertRaises(ValueError):
            feedback_prompt('cn', 'not-an-event')

    def test_feedback_route_fails_closed_without_voice_runtime(self):
        import threading
        from types import SimpleNamespace
        from voice_process import Runtime
        runtime = object.__new__(Runtime)
        runtime.config = SimpleNamespace(get=lambda: {'language': 'cn'})
        runtime.app = runtime.loop = runtime.gate = None
        runtime.audio_ready = False
        runtime._feedback_lock = threading.Lock()
        runtime._feedback_at = 0.0
        runtime._feedback_active = False
        result = runtime.dispatch('POST', '/feedback', {'event': 'start'})
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'voice_not_ready')
        with self.assertRaises(ValueError):
            runtime.dispatch('POST', '/feedback', {'event': 'not-an-event'})
        with self.assertRaises(ValueError):
            runtime.dispatch('POST', '/feedback', {'event': 'start', 'extra': 1})
        with self.assertRaises(ValueError):
            runtime.dispatch('POST', '/feedback', {'event': 'start', 'context': []})
