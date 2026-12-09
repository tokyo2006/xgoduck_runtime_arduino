"""到点提醒的播报桥：打断当前会话，再让服务端用 `[reminder]` 直接开口。

放在 vendor 之外有两个原因：可以用假对象做单元测试，以及上游同步覆盖
`vendor/luwu_os/apps/voice_chat/application.py` 时，补丁只需三条线重新贴回。
"""
import asyncio
import json
import time
import urllib.request

IDLE = 'idle'
CONNECTING = 'connecting'
LISTENING = 'listening'
SPEAKING = 'speaking'


async def prepare_for_notify(app) -> bool:
    """把设备从不适合播报的状态拉回 idle；正在出声时直接打断。"""
    if getattr(app, '_closing', False):
        return False
    state = getattr(app, 'state', None)
    if state == CONNECTING:
        # 另一次会话正在建立（通常是同一秒到达的轮询投递）。让它继续，
        # 否则两边都会拆掉对方的会话，最后谁都没出声。
        return False
    audio = getattr(app, 'audio', None)
    playing = audio is not None and not audio.is_playback_idle()
    if state == IDLE and not playing:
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
    # start_chat 在会话锁被占用时会直接返回；没有真的建起会话就不要报成功。
    return getattr(app, 'state', None) != IDLE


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
    """打断 + 播报 + 说完。ACK 由服务端在台词交给 TTS 后完成，这里只报是否起来。"""
    if not await notify_reminder(app, text):
        return False
    await wait_for_speech(app, timeout)
    return True


def reminder_id(reason: str) -> str:
    """从 `[reminder] <id> <text>` 里取 id。"""
    body = str(reason or "").replace("[reminder]", "", 1).strip()
    return body.split(" ", 1)[0] if body else ""


async def acknowledge(app, rid: str, timeout: float = 5.0) -> bool:
    """播报成功后告诉服务端；推送路径没有轮询循环替它 ACK。"""
    if not rid:
        return False
    config = getattr(app, "config", {}) or {}
    base = str(config.get("reminder_url") or "http://192.168.50.189:8003").rstrip("/")
    payload = json.dumps({"id": rid}).encode()
    request = urllib.request.Request(
        base + "/api/reminders/ack", data=payload,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        await asyncio.to_thread(lambda: urllib.request.urlopen(request, timeout=timeout).close())
        print("[reminder] ack", rid, flush=True)
        return True
    except Exception as exc:
        print("[reminder] ack failed:", type(exc).__name__, exc, flush=True)
        return False
