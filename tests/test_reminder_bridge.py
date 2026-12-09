"""到点提醒的打断与播报桥。"""
import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

import reminder_bridge  # noqa: E402


class FakeAudio:
    def __init__(self, idle=True):
        self.idle = idle
        self.cleared = 0

    def is_playback_idle(self):
        return self.idle

    def clear_play_queue(self):
        self.cleared += 1
        self.idle = True


class FakeApp:
    def __init__(self, state='idle', playing=False, stopping=False):
        self.state = state
        self.audio = FakeAudio(idle=not playing)
        self._closing = False
        self.started = []
        self.stopped = 0
        self.to_idle = 0
        self.stopping = stopping
        self.fail_stop = False

    async def start_chat(self, wake_word=None):
        self.started.append(wake_word)

    async def stop_chat(self):
        if self.fail_stop:
            raise RuntimeError('boom')
        self.stopped += 1
        self.state = 'idle'

    def _back_to_idle(self):
        self.to_idle += 1
        self.state = 'idle'


class PrepareNotifyTest(unittest.IsolatedAsyncioTestCase):
    async def test_idle_device_starts_a_session_without_stopping_anything(self):
        app = FakeApp(state='idle')
        self.assertTrue(await reminder_bridge.notify_reminder(app, '[reminder] x 喝水'))
        self.assertEqual(app.started, ['[reminder] x 喝水'])
        self.assertEqual(app.stopped, 0)

    async def test_playing_duck_is_interrupted_before_speaking(self):
        app = FakeApp(state='speaking', playing=True)
        self.assertTrue(await reminder_bridge.notify_reminder(app, '[reminder] x 喝水'))
        self.assertEqual(app.audio.cleared, 1)
        self.assertEqual(app.stopped, 1)
        self.assertEqual(app.started, ['[reminder] x 喝水'])

    async def test_listening_duck_is_interrupted_before_speaking(self):
        app = FakeApp(state='listening')
        self.assertTrue(await reminder_bridge.notify_reminder(app, '[reminder] x 喝水'))
        self.assertEqual(app.stopped, 1)
        self.assertEqual(app.started, ['[reminder] x 喝水'])

    async def test_closing_app_never_starts_a_session(self):
        app = FakeApp()
        app._closing = True
        self.assertFalse(await reminder_bridge.notify_reminder(app, 'x'))
        self.assertEqual(app.started, [])

    async def test_stop_failure_does_not_report_success(self):
        app = FakeApp(state='speaking', playing=True)
        app.fail_stop = True
        self.assertFalse(await reminder_bridge.notify_reminder(app, 'x'))
        self.assertEqual(app.started, [])


class WaitForSpeechTest(unittest.IsolatedAsyncioTestCase):
    async def test_does_not_ack_before_the_duck_actually_spoke(self):
        app = FakeApp(state='idle')
        self.assertFalse(await reminder_bridge.wait_for_speech(app, timeout=0.3))

    async def test_returns_true_after_speaking_and_returning_to_idle(self):
        app = FakeApp(state='speaking')

        async def finish():
            await asyncio.sleep(0.1)
            app.state = 'idle'

        task = asyncio.create_task(finish())
        self.assertTrue(await reminder_bridge.wait_for_speech(app, timeout=2))
        await task

    async def test_announce_reports_success_only_when_the_session_finished(self):
        app = FakeApp(state='idle')

        async def speak():
            await asyncio.sleep(0.05)
            app.state = 'speaking'
            await asyncio.sleep(0.5)
            app.state = 'idle'

        task = asyncio.create_task(speak())
        self.assertTrue(await reminder_bridge.announce(app, '[reminder] x 喝水', timeout=2))
        await task


if __name__ == '__main__':
    unittest.main()
