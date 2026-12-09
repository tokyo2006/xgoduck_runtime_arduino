"""板端轮询：上报 MQTT 标识，并按 id 请求提醒播报。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

import voice_process  # noqa: E402


class ReminderPollTest(unittest.TestCase):
    def test_wake_message_carries_the_id_and_the_text(self):
        self.assertEqual(voice_process.reminder_wake({'id': 'abc', 'text': '喝水'}),
                         '[reminder] abc 喝水')
        self.assertEqual(voice_process.reminder_wake({'id': 'abc'}), '[reminder] abc')

    def test_client_id_comes_from_the_saved_binding(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'binding.json').write_text(json.dumps(
                {'mqtt': {'client_id': 'GID_X@@@14_b5@@@14_b5'}}))
            original = voice_process.PRIVATE
            voice_process.PRIVATE = root
            try:
                self.assertEqual(voice_process.push_client_id(), 'GID_X@@@14_b5@@@14_b5')
            finally:
                voice_process.PRIVATE = original

    def test_missing_binding_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as temp:
            original = voice_process.PRIVATE
            voice_process.PRIVATE = Path(temp)
            try:
                self.assertEqual(voice_process.push_client_id(), '')
            finally:
                voice_process.PRIVATE = original


if __name__ == '__main__':
    unittest.main()
