"""唤醒词选择：English 'Hey Ducky' 仍走纯 C NEON 引擎。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from voice_config import DEFAULTS, WAKE_MODELS, VoiceConfig, wake_profile  # noqa: E402


class WakeWordChoiceTest(unittest.TestCase):
    def test_english_choice_ships_a_neon_companion(self):
        phrase, profile = wake_profile({'wake_word': 'en'})

        self.assertEqual(phrase, 'Hey Ducky')
        self.assertEqual(Path(profile['model_path']).name, 'hey_ducky.onnx')
        self.assertTrue((WAKE_MODELS / 'hey_ducky_int8.bin').is_file())
        # NEON 引擎只支持 input_scale=1 的模型
        self.assertEqual(profile['input_scale'], 1.)
        self.assertEqual(profile['threshold'], .5)
        self.assertTrue(profile['shared_capture'])

    def test_chinese_choice_keeps_the_playback_threshold(self):
        phrase, profile = wake_profile({'wake_word': 'cn'})

        self.assertEqual(phrase, '小鸭小鸭')
        self.assertEqual(Path(profile['model_path']).name, 'xiaoya.onnx')
        # 播放中打断的门槛高于待机（上游 0.3.11 为防 TTS 自触发提到 0.63）。
        self.assertEqual(profile.get('playback_threshold'), .63)

    def test_auto_keeps_the_old_inference(self):
        self.assertEqual(wake_profile({'cloud_region': 'cn'})[0], '小鸭小鸭')
        self.assertEqual(wake_profile({'ota_url': 'https://x', 'language': 'cn'})[0], '小鸭小鸭')
        self.assertEqual(wake_profile({'cloud_region': 'global'})[0], 'Hey Ducky')

    def test_default_is_auto_so_existing_boards_do_not_change(self):
        self.assertEqual(DEFAULTS['wake_word'], 'auto')
        self.assertEqual(wake_profile({})[0], '小鸭小鸭')

    def test_config_accepts_only_known_wake_words(self):
        self.assertEqual(VoiceConfig.validate({'wake_word': 'en'}), {'wake_word': 'en'})
        self.assertEqual(VoiceConfig.validate({'wake_word': 'cn'}), {'wake_word': 'cn'})
        self.assertEqual(VoiceConfig.validate({'wake_word': 'auto'}), {'wake_word': 'auto'})
        with self.assertRaises(ValueError):
            VoiceConfig.validate({'wake_word': 'ducky'})


if __name__ == '__main__':
    unittest.main()
