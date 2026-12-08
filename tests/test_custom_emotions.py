"""Validate the bundled MicroDuck emotion pack without any hardware."""
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from custom_emotions import (  # noqa: E402
    CustomEmotionManager,
    default_emotions_dir,
    load_wav_pcm16_mono,
    read_emotion_specs,
)


class EmotionPackTest(unittest.TestCase):
    def setUp(self):
        self.manager = CustomEmotionManager(ROOT / 'emotions_pack')
        self.summary = self.manager.load_all()

    def test_pack_loads_sixteen_emotions_without_errors(self):
        self.assertEqual(len(self.summary['emotions']), 16)
        self.assertEqual(self.summary['errors'], {})
        self.assertEqual(self.summary['registry_version'], 1)

    def test_seated_and_play_dead_metadata(self):
        specs = self.manager.specs
        self.assertTrue(specs['devastated'].sit)
        self.assertFalse(specs['devastated'].has_fall_stages)
        for name in ('play_dead_v1', 'play_dead_v2', 'play_dead_v2_soft'):
            spec = specs[name]
            self.assertTrue(spec.sit, name)
            self.assertTrue(spec.has_fall_stages, name)
            self.assertEqual(spec.push_knee_deg, 45.0, name)
            self.assertIsNotNone(spec.relax_at_s, name)
        # v2 variants re-arm the motors; v1 stays unloaded.
        self.assertEqual(specs['play_dead_v1'].end_mode, 'off')
        self.assertEqual(specs['play_dead_v2'].end_mode, 'hold')
        self.assertEqual(specs['play_dead_v2_soft'].end_mode, 'hold')

    def test_every_emotion_samples_and_every_wav_decodes(self):
        for spec in self.manager.specs.values():
            with self.subTest(emotion=spec.name):
                start = spec.sample(0.0)
                self.assertIsNotNone(start)
                self.assertEqual(len(start[0]), 4)
                self.assertGreaterEqual(start[1], 0.0)
                mid = spec.sample(spec.duration_s / 2)
                self.assertIsNotNone(mid)
                self.assertLessEqual(abs(mid[0][0]), 1.0)
                self.assertIsNone(spec.sample(spec.duration_s))
                self.assertTrue(spec.sound_files)
                for rel in spec.sound_files:
                    pcm, rate, duration = load_wav_pcm16_mono(ROOT / 'emotions_pack' / rel)
                    self.assertGreater(len(pcm), 0)
                    self.assertIn(rate, (8000, 16000, 22050, 24000, 32000, 44100, 48000))
                    self.assertGreater(duration, 0.0)

    def test_voice_catalog_hides_play_dead_variants(self):
        # The MCP PlayEmotion tool must never expose an unload/fall action.
        voice_items = [spec for spec in self.manager.specs.values() if not spec.has_fall_stages]
        self.assertEqual(len(voice_items), 13)
        self.assertNotIn('play_dead_v1', {spec.name for spec in voice_items})

    def test_default_dir_matches_app_data_layout(self):
        self.assertEqual(default_emotions_dir().name, 'custom_emotions')
        specs, errors = read_emotion_specs(ROOT / 'missing-emotions-dir')
        self.assertEqual((specs, errors), ({}, {}))


if __name__ == '__main__':
    unittest.main()
