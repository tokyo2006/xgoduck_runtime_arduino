"""到点提醒的播报桥：打断当前会话，再让服务端用 `[reminder]` 直接开口。

放在 vendor 之外有两个原因：可以用假对象做单元测试，以及上游同步覆盖
`vendor/luwu_os/apps/voice_chat/application.py` 时，补丁只需三条线重新贴回。
"""
import asyncio
import time

IDLE = 'idle'
LISTENING = 'listening'
SPEAKING = 'speaking'


async def prepare_for_notify(app) -> bool:
    """把设备从不适合播报的状态拉回 idle；正在出声时直接打断。"""
    if getattr(app, '_closing', False):
        return False
    audio = getattr(app, 'audio', None)
    playing = audio is not None and not audio.is_playback_idle()
    if getattr(app, 'state', None) == IDLE and not playing:
        return True
    try:
        if audio is not None:
            # 直接打断：丢掉正在播的内容，不等这一轮说完。
            audio.clear_play_queue()
        if getattr(app, 'state', None) in (LISTENING, SPEAKING):
            await app.stop_chat()
        else:
            app._back_to_idle()
    except Exception as exc:
        print(f'[app] prepare_notify failed: {exc}', flush=True)
        return False
    return getattr(app, 'state', None) == IDLE


async def notify_reminder(app, text: str) -> bool:
    if not await prepare_for_notify(app):
        return False
    await app.start_chat(wake_word=text)
    return True


async def wait_for_speech(app, timeout: float = 25.0) -> bool:
    """等到这次播报真的结束，供调用方决定是否 ACK。"""
    deadline = time.monotonic() + timeout
    spoke = False
    while time.monotonic() < deadline:
        state = getattr(app, 'state', None)
        audio = getattr(app, 'audio', None)
        idle = audio is None or audio.is_playback_idle()
        if state == SPEAKING:
            spoke = True
        if spoke and state == IDLE and idle:
            return True
        await asyncio.sleep(0.2)
    return spoke


async def announce(app, text: str, timeout: float = 25.0) -> bool:
    """打断 + 播报 + 说完；返回是否真的出声，用于 ACK 时机。"""
    if not await notify_reminder(app, text):
        return False
    return await wait_for_speech(app, timeout)
