"""网关下发的 self.remote_wakeup：能执行，但不暴露给 LLM。"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python/vendor/luwu_os/apps/voice_chat'))
sys.path.insert(0, str(ROOT / 'python'))

from iot.thing import ThingManager  # noqa: E402
from mcp_server import McpServer  # noqa: E402


class FakeProvider:
    def __init__(self):
        self.calls = []

    def mcp_remote_wakeup(self, arguments):
        self.calls.append(arguments)
        return {'status': 'ok', 'message': '提醒播报已排队'}

    def mcp_camera_available(self):
        return False


class RemoteWakeupTest(unittest.TestCase):
    def test_gateway_wakeup_is_dispatched_to_the_app(self):
        provider = FakeProvider()
        mcp = McpServer(ThingManager(), self_provider=provider)

        reply = mcp.handle_message({
            'id': 7, 'method': 'tools/call',
            'params': {'name': 'self.remote_wakeup',
                       'arguments': {'reason': '[reminder] abc 喝水', 'action': 'listen'}},
        })

        self.assertFalse(reply['result']['isError'])
        self.assertEqual(provider.calls, [{'reason': '[reminder] abc 喝水',
                                           'action': 'listen'}])

    def test_wakeup_is_not_advertised_to_the_llm(self):
        provider = FakeProvider()
        mcp = McpServer(ThingManager(), self_provider=provider)

        reply = mcp.handle_message({'id': 8, 'method': 'tools/list'})
        names = [tool['name'] for tool in reply['result']['tools']]

        self.assertNotIn('self.remote_wakeup', names)
        self.assertIn('self.get_device_status', names)


if __name__ == '__main__':
    unittest.main()
