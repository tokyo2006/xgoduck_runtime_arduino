"""Context-driven silent emotion gestures (server llm.emotion -> head keyframes)."""
import sys
import threading
import time
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'python'))

import controller as controller_module  # noqa: E402
import test_motion_baseline as baseline  # noqa: E402
from custom_emotions import CustomEmotionManager  # noqa: E402
from voice_application import reaction_emotion_from_message  # noqa: E402

PACK = ROOT / 'emotions_pack'


class ReactionGestureTest(baseline.BaselineTest):
    def setUp(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.custom_emotions = CustomEmotionManager(PACK)
        self.c.custom_emotions.load_all()
        self.sounds = []
        self.sound_event = threading.Event()

        def sound(path, label, instance_id):
            self.sounds.append((path, label, instance_id))
            self.sound_event.set()
            return {'ok': True, 'mode': 'codec', 'instance_id': instance_id}

        self.c.emotion_sound = sound
        self.c.emotion_sound_stop = lambda upto=None: True
        self.c.set_mode('policy')
        self.tick(80)

    def tick(self, count=1, gravity=(0.0, 0.0, -1.0)):
        for _ in range(count):
            self.now += 0.02
            self.feedback(enabled=True)
            self.c.filtered['grav'] = list(gravity)
            self.c.filtered['gyro_rad'] = [0.0, 0.0, 0.0]
            self.c.step()

    # --- mapping ---------------------------------------------------------
    def test_mapping_only_uses_standing_non_fall_pack_emotions(self):
        specs = self.c.custom_emotions.specs
        self.assertTrue(controller_module.REACTION_EMOTIONS)
        for word, name in controller_module.REACTION_EMOTIONS.items():
            with self.subTest(emotion=word):
                self.assertIn(name, specs)
                self.assertFalse(specs[name].sit)
                self.assertFalse(specs[name].has_fall_stages)

    def test_unmapped_words_are_ignored(self):
        for word in ('neutral', 'listen', 'thinking_state', 'unknown', '', None):
            with self.subTest(word=word):
                self.assertFalse(self.c.react_emotion(word)['ok'])
                self.assertIsNone(self.c._active_emotion)

    # --- silent behaviour ------------------------------------------------
    def test_happy_gesture_is_silent_and_leaves_the_tts_mouth_alone(self):
        self.c.mouth = 12.0
        reply = self.c.react_emotion('happy')
        self.assertTrue(reply['ok'], reply)
        self.assertEqual(reply['name'], 'yes_fast')
        self.assertEqual(self.sounds, [])
        self.assertTrue(self.c.status()['custom_emotion']['silent'])

        self.c.mouth = 18.0
        self.tick(3)
        self.assertEqual(self.c.mouth, 18.0)
        self.tick(120)
        self.assertFalse(self.c.status()['custom_emotion']['active'])
        self.assertEqual(self.c.mouth, 18.0)
        self.assertEqual(self.c.head, [0.0] * 4)

    def test_gesture_moves_the_head_without_audio(self):
        self.assertTrue(self.c.react_emotion('laughing')['ok'])
        peak = 0.0
        for _ in range(60):
            self.tick(1)
            peak = max(peak, max(abs(v) for v in self.c.head))
        self.assertGreater(peak, 0.05)
        self.assertEqual(self.sounds, [])

    def test_seated_duck_can_gesture(self):
        self.c.sitstand_phase = 'sit'
        self.tick(1)
        reply = self.c.react_emotion('sad')
        self.assertTrue(reply['ok'], reply)
        self.tick(20)
        self.assertTrue(self.c.status()['custom_emotion']['active'])

    # --- ordering rules --------------------------------------------------
    def test_cooldown_and_single_active_gesture(self):
        self.assertTrue(self.c.react_emotion('happy')['ok'])
        self.assertFalse(self.c.react_emotion('sad')['ok'])
        self.c.stop_custom_emotion()
        self.tick(1)  # re-establish the upright history after the stop
        self.assertFalse(self.c.react_emotion('sad')['ok'])
        self.now += controller_module.REACTION_COOLDOWN_S + 0.1
        self.assertTrue(self.c.react_emotion('sad')['ok'])

    def test_explicit_emotion_still_plays_audio(self):
        self.c.start_custom_emotion('yes')
        self.assertTrue(self.sound_event.wait(1.0))
        self.assertEqual(len(self.sounds), 1)
        self.assertEqual(self.sounds[0][1], 'emotion:yes')

    def test_reply_gesture_is_skipped_while_autonomy_owns_motion(self):
        self.c.input_source = 'autonomy'
        self.assertFalse(self.c.react_emotion('laughing')['ok'])
        self.assertIsNone(self.c._active_emotion)
        self.c.input_source = 'web'
        self.assertTrue(self.c.react_emotion('happy')['ok'])

    def test_motion_access_skips_reaction_while_an_action_runs(self):
        self.access.heartbeat(101)
        self.access.action = {'kind': 'move', 'state': 'running'}
        self.assertFalse(self.access.react_emotion('happy')['ok'])
        self.assertIsNone(self.c._active_emotion)

    def test_motion_access_forwards_when_idle(self):
        self.access.heartbeat(101)
        reply = self.access.react_emotion('happy')
        self.assertTrue(reply['ok'], reply)
        self.assertEqual(reply['name'], 'yes_fast')

    # --- reviewer findings ------------------------------------------------
    def test_reply_gesture_does_not_block_a_deliberate_action(self):
        self.access.heartbeat(101)
        self.assertTrue(self.c.react_emotion('happy')['ok'])
        for _ in range(60):
            self.tick(1)
            self.access.tick()
        self.access.heartbeat(101)
        reply = self.access.start_action(kind='move', twist=[.08, 0, 0], duration=2, session=101)
        self.assertEqual(reply['status'], 'accepted', reply)
        self.assertIsNone(self.c._active_emotion)

    def test_deliberate_action_preempts_an_audible_emotion_too(self):
        self.c.start_custom_emotion('sad')
        self.assertTrue(self.sound_event.wait(1.0))
        self.access.heartbeat(101)
        for _ in range(70):
            self.tick(1)
            self.access.tick()
        self.access.heartbeat(101)
        reply = self.access.start_action(kind='move', twist=[.08, 0, 0], duration=2, session=101)
        self.assertEqual(reply['status'], 'accepted', reply)
        self.assertIsNone(self.c._active_emotion)

    def test_silent_gesture_survives_a_short_link_hiccup(self):
        from unittest.mock import patch
        self.assertTrue(self.c.react_emotion('sad')['ok'])
        with patch.object(self.c, '_command_link_ok_locked', return_value=False):
            self.tick(20)   # 0.4 s < grace
            self.assertTrue(self.c.status()['custom_emotion']['active'])
            self.tick(30)   # 1.0 s total > grace
        self.assertFalse(self.c.status()['custom_emotion']['active'])

    def test_low_battery_blocks_a_reaction(self):
        self.c.battery_phase = 'warning'
        self.assertFalse(self.c.react_emotion('happy')['ok'])
        self.assertFalse(self.access.react_emotion('sad')['ok'])

    def test_mcp_play_emotion_does_not_reference_an_unassigned_local(self):
        # The MCP PlayEmotion tool queues kind='custom_emotion'; validation
        # used a local `c` that the function only binds further down.
        self.access.heartbeat(101)
        for _ in range(60):
            self.tick(1)
            self.access.tick()
        self.access.heartbeat(101)
        reply = self.access.start_action(kind='custom_emotion', emotion_name='excited',
                                         duration=2, session=101)
        self.assertIn(reply['status'], ('accepted', 'queued'), reply)
        self.assertIsNotNone(self.c._active_emotion)

    def test_battery_warning_aborts_a_running_gesture(self):
        self.assertTrue(self.c.react_emotion('sad')['ok'])
        self.c.battery_phase = 'warning'
        self.tick(2)
        self.assertFalse(self.c.status()['custom_emotion']['active'])

    def test_silent_preemption_keeps_the_tts_mouth(self):
        self.c.mouth = 12.0
        self.assertTrue(self.c.react_emotion('happy')['ok'])
        self.tick(1)
        self.c.command(twist=[0.05, 0, 0], source='web')
        self.assertIsNone(self.c._active_emotion)
        self.assertEqual(self.c.mouth, 12.0)

    # --- voice hook ------------------------------------------------------
    def test_only_llm_messages_carry_reply_emotion(self):
        self.assertEqual(
            reaction_emotion_from_message({'type': 'llm', 'emotion': 'happy', 'text': '🙂'}),
            'happy')
        self.assertIsNone(reaction_emotion_from_message({'type': 'llm', 'text': '🙂'}))
        self.assertIsNone(reaction_emotion_from_message({'type': 'stt', 'emotion': 'happy'}))
        self.assertIsNone(reaction_emotion_from_message({'type': 'tts', 'emotion': 'happy'}))
        self.assertIsNone(reaction_emotion_from_message(None))


if __name__ == '__main__':
    unittest.main()
