"""电量上报：电压→百分比，以及 Duck.GetStatus / get_device_status 里的字段。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT / 'python/vendor/luwu_os/apps/voice_chat')]

from battery_report import battery_percent  # noqa: E402
import duck_thing  # noqa: E402


class BatteryPercentTest(unittest.TestCase):
    def test_curve_endpoints_and_midpoints(self):
        self.assertEqual(battery_percent(8.4), 100)
        self.assertEqual(battery_percent(8.5), 100)   # 钳制
        self.assertEqual(battery_percent(7.6), 60)
        self.assertEqual(battery_percent(7.4), 50)
        self.assertEqual(battery_percent(6.2), 0)
        self.assertEqual(battery_percent(6.0), 0)     # 钳制
        self.assertEqual(battery_percent(7.7), 65)    # 7.6~7.8 之间线性插值

    def test_invalid_voltage_is_none(self):
        for value in (None, True, '7.7', float('nan')):
            with self.subTest(value=value):
                self.assertIsNone(battery_percent(value))


class StateBatteryTest(unittest.TestCase):
    def test_state_reports_voltage_and_percent(self):
        motion = {'mode': 'policy', 'battery': {'voltage_v': 7.7, 'low': False, 'phase': 'normal'}}
        thing = duck_thing.DuckThing(0, 't')
        with patch.object(duck_thing, 'request', return_value={'motion': motion, 'control': {}}):
            state = thing.state()
        self.assertEqual(state['battery']['voltage_v'], 7.7)
        self.assertEqual(state['battery']['percent'], 65)
        self.assertFalse(state['battery']['low'])

    def test_state_without_a_reading_still_answers(self):
        motion = {'mode': 'policy'}
        thing = duck_thing.DuckThing(0, 't')
        with patch.object(duck_thing, 'request', return_value={'motion': motion, 'control': {}}):
            state = thing.state()
        self.assertIsNone(state['battery']['percent'])
        self.assertIsNone(state['battery'].get('voltage_v'))


if __name__ == '__main__':
    unittest.main()
