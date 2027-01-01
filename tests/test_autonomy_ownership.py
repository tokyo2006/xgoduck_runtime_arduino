"""The existing manual ownership paths must yield/stop the exploration manager."""
from pathlib import Path
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from motion_access import MotionAccess


class Auto:
    def __init__(self):
        self.takeovers = 0
        self.stops = []

    def takeover_web(self):
        self.takeovers += 1

    def stop(self, reason):
        self.stops.append(reason)


class Controller:
    def __init__(self):
        self.lock = threading.RLock()
        self.input_source = 'autonomy'
        self._roller_pose = None
        self.twist = [0.0, 0.0, 0.0]
        self.head = [0.0] * 4
        self.mouth = 0.0
        self.commands = []

    def command(self, *, twist=None, head=None, mouth=None, source='web', **kwargs):
        self.commands.append((twist, head, mouth, source))
        if twist is not None:
            self.twist = list(twist)
        return {'ok': True}


class OwnershipHookTest(unittest.TestCase):
    def setUp(self):
        self.clock_now = 10.0
        self.c = Controller()
        self.access = MotionAccess(self.c, clock=lambda: self.clock_now)
        self.access.autonomy = Auto()

    def test_a_real_web_motion_takes_over_from_autonomy(self):
        self.access.web_command(twist=[0.1, 0.0, 0.0])
        self.assertEqual(self.access.autonomy.takeovers, 1)
        self.assertEqual(self.c.commands[-1][3], 'web')

    def test_an_idle_heartbeat_does_not_take_over(self):
        self.access.web_command(idle_heartbeat=True, twist=[0.0, 0.0, 0.0])
        self.assertEqual(self.access.autonomy.takeovers, 0)

    def test_manual_stop_ends_autonomy_on_the_web_path(self):
        self.access.web_command(manual_stop=True, twist=[0.0, 0.0, 0.0])
        self.assertEqual(self.access.autonomy.stops, ['manual stop'])
        self.assertEqual(self.access.autonomy.takeovers, 0)

    def test_manual_actions_stop_autonomy(self):
        self.access._manual_action_started()
        self.assertEqual(self.access.autonomy.stops, ['manual action'])


if __name__ == '__main__':
    unittest.main()
