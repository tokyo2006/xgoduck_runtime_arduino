"""Frame source + board driver. Both have fake twins so the loop is testable
without a duck on the network."""
import threading
import time
import secrets
from dataclasses import dataclass

import requests

try:
    import cv2
except ImportError:
    cv2 = None


class FramePollSource:
    """Pulls the newest still frame instead of subscribing to the MJPEG stream.

    The MJPEG path lets OpenCV/FFmpeg buffer several frames, which shows up as
    noticeable lag in the browser preview. ``camera/frame`` always returns the
    current frame, so there is no queue to drain.
    """

    def __init__(self, url, start_url=None, stop_url=None, timeout=3.0, fps=12.0):
        self.url = url
        self.start_url = start_url
        self.stop_url = stop_url
        self.timeout = timeout
        self.period = 1.0 / max(1.0, fps)
        self._session = requests.Session()
        self._started = False
        self._last_start = 0.0

    def _post(self, url) -> bool:
        if not url:
            return False
        try:
            resp = self._session.post(url, json={}, headers={"X-Device-Test": "1"},
                                      timeout=self.timeout)
            return resp.status_code == 200
        except Exception:
            return False

    def _ensure_camera(self):
        now = time.monotonic()
        if self._started or now - self._last_start < 5.0:
            return
        self._last_start = now
        self._started = self._post(self.start_url)

    def read(self):
        self._ensure_camera()
        t0 = time.monotonic()
        try:
            resp = self._session.get(self.url, timeout=self.timeout)
        except Exception:
            time.sleep(0.2)
            return None
        if resp.status_code != 200 or not resp.content:
            # the media service may have restarted the camera; re-arm next tick
            self._started = False
            time.sleep(0.2)
            return None
        import numpy as np
        frame = cv2.imdecode(np.frombuffer(resp.content, dtype=np.uint8), cv2.IMREAD_COLOR)
        # keep a steady cadence without stacking up requests
        rest = self.period - (time.monotonic() - t0)
        if rest > 0:
            time.sleep(rest)
        return frame

    def close(self):
        self._post(self.stop_url)
        self._session.close()


class MjpegSource:
    """Reads the duck's MJPEG stream through OpenCV's FFmpeg backend.

    The board's media proxy keeps the camera idle until ``POST camera/start``,
    so the source starts it (and stops it on close) itself.
    """

    def __init__(self, url, start_url=None, stop_url=None, reconnect_delay=1.0, timeout=5.0):
        self.url = url
        self.start_url = start_url
        self.stop_url = stop_url
        self.reconnect_delay = reconnect_delay
        self.timeout = timeout
        self._cap = None

    def _post(self, url):
        if not url:
            return
        try:
            requests.post(url, json={}, headers={"X-Device-Test": "1"}, timeout=self.timeout)
        except Exception:
            pass

    def _open(self):
        self._post(self.start_url)
        self._cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
        if not self._cap.isOpened():
            self._cap.release()
            self._cap = None
            raise ConnectionError(f"cannot open stream {self.url}")

    def read(self):
        if self._cap is None:
            self._open()
        ok, frame = self._cap.read()
        if not ok:
            self._cap.release()
            self._cap = None
            time.sleep(self.reconnect_delay)
            return None
        return frame

    def close(self):
        if self._cap is not None:
            self._cap.release()
            self._cap = None
        self._post(self.stop_url)


class FakeSource:
    """Yields frames from a list, looping forever."""

    def __init__(self, frames):
        self.frames = frames
        self._i = 0

    def read(self):
        frame = self.frames[self._i % len(self.frames)]
        self._i += 1
        return frame

    def close(self):
        pass


@dataclass
class Twist:
    forward: float = 0.0
    lateral: float = 0.0
    yaw: float = 0.0


class CockpitDriver:
    """Drives the duck through its leased cockpit-joystick API.

    The board releases a lease after 0.4 s without a command, so the loop must
    call drive() at >= 5 Hz. On timeout the board raises an error; we re-`begin`
    and retry once, so a slow tick never leaves the duck walking.
    """

    def __init__(self, motion_url, controller_id=None, timeout=2.0):
        self.motion_url = motion_url
        # 板端按 controller_id 记忆递增序号；进程重启后沿用同一个 id 会被判
        # "Cockpit command retired."，所以每次启动生成新的 24 位十六进制 id。
        self._configured_id = controller_id
        self.controller_id = secrets.token_hex(12)
        self.timeout = timeout
        self._sequence = 0
        self._begun = False
        self.session = requests.Session()
        self.session.headers.update({"X-Duck-Cockpit": "1"})
        # Vision runs at a few fps; the board's cockpit lease is 0.4 s. A
        # background sender keeps the lease alive between frames so slow
        # detection never turns into stop-start walking.
        self._send_lock = threading.Lock()
        self._keepalive_stop = threading.Event()
        self._keepalive_thread = None

    def _next_seq(self):
        self._sequence += 1
        return self._sequence

    def _post(self, kind, twist=None):
        with self._send_lock:
            body = {"controller_id": self.controller_id,
                    "sequence": self._next_seq(), "kind": kind}
            if twist is not None:
                body["twist"] = twist
            resp = self.session.post(self.motion_url, json=body, timeout=self.timeout)
            if resp.status_code == 403:
                raise PermissionError("board rejected the cockpit request (origin/header)")
            if resp.status_code != 200:
                raise RuntimeError(f"motion {kind} failed: {resp.status_code} {resp.text[:120]}")
            return resp.json()

    # 板端 cockpit 摇杆上限（walk 模式）：vx, vy, wz
    LIMITS = (0.15, 0.3, 1.0)

    def _status(self):
        url = self.motion_url.replace('/api/cockpit/motion', '/api/status')
        try:
            return self.session.get(url, timeout=2).json()
        except Exception:
            return {}

    def begin(self):
        # 只有没站稳时才起身；走路过程中再发 stand 会让双足失去平衡。
        status = self._status()
        if status.get('mode') not in ('hold', 'policy') or status.get('enabled') is not True:
            try:
                self._post("stand")
                time.sleep(3.0)
            except Exception:
                pass
        self._begun = True
        self._start_keepalive()
        # 板端要求 begin 也带完整 twist，否则返回 400 Cockpit joystick input exceeds bounds
        return self._post("begin", [0.0, 0.0, 0.0])

    def _start_keepalive(self):
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            return
        self._keepalive_stop.clear()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, name='cockpit-keepalive', daemon=True)
        self._keepalive_thread.start()

    def _keepalive_loop(self):
        while not self._keepalive_stop.wait(0.2):
            if not self._begun:
                continue
            payload = getattr(self, '_last_payload', None)
            if payload is None:
                continue
            try:
                self._post("drive", payload)
            except Exception:
                pass

    def drive(self, twist):
        values = (twist.forward, twist.lateral, twist.yaw)
        payload = [max(-limit, min(limit, float(value))) for value, limit in zip(values, self.LIMITS)]
        if not self._begun:
            self.begin()
        self._last_payload = payload
        self._last_drive = time.monotonic()
        try:
            return self._post("drive", payload)
        except RuntimeError as exc:
            message = str(exc).lower()
            if "retired" in message:
                # 旧 id 的序号已被板端记住：换一个全新会话再试。
                self.controller_id = secrets.token_hex(12)
                self._sequence = 0
                self._begun = False
            elif "timed out" not in message:
                raise
            self.begin()
            return self._post("drive", payload)

    def keepalive(self):
        """两次检测之间补发上一帧的速度，保持 0.4s 租约不过期。"""
        if not self._begun or not getattr(self, '_last_payload', None):
            return
        if time.monotonic() - getattr(self, '_last_drive', 0.0) < 0.2:
            return
        try:
            self._last_drive = time.monotonic()
            self._post("drive", self._last_payload)
        except Exception:
            pass

    def release(self):
        self._keepalive_stop.set()
        if not self._begun:
            return {"ok": True}
        self._begun = False
        try:
            return self._post("release")
        except Exception:
            return {"ok": False}

    def stop(self):
        self._keepalive_stop.set()
        self._begun = False
        try:
            return self._post("stop")
        except Exception:
            return {"ok": False}


class FakeDriver:
    def __init__(self):
        self.commands = []
        self.begun = False
        self.released = False

    def begin(self):
        self.begun = True

    def drive(self, twist):
        self.commands.append((twist.forward, twist.lateral, twist.yaw))

    def release(self):
        self.released = True

    def stop(self):
        self.released = True


class TofReader:
    """Reads the duck's ToF snapshot; returns the centre distance in mm.

    The board reports an 8x8 grid plus summary fields. Only a fresh, ranging
    frame is trusted — stale or non-detected zones must not look like a wall.
    """

    def __init__(self, url, timeout=1.0, max_age_ms=1500):
        self.url = url
        self.timeout = timeout
        self.max_age_ms = max_age_ms

    def read(self):
        """Return the full fresh ToF snapshot (grid_mm included), or None."""
        try:
            data = requests.get(self.url, timeout=self.timeout).json()
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if data.get("state") != "ranging" or not data.get("fresh", False):
            return None
        age = data.get("age_ms")
        if isinstance(age, (int, float)) and age > self.max_age_ms:
            return None
        return data

    def read_mm(self):
        data = self.read()
        if not data:
            return None
        for key in ("center_mm", "min_mm"):
            value = data.get(key)
            if isinstance(value, (int, float)) and value > 0:
                return float(value)
        return None


class Light:
    def __init__(self, url, timeout=1.0):
        self.url = url
        self.timeout = timeout
        self.state = None

    def set(self, enabled):
        try:
            requests.post(self.url, json={"enabled": bool(enabled)}, timeout=self.timeout)
            self.state = bool(enabled)
        except Exception:
            pass


class TofPoller:
    """Keeps the newest ToF snapshot in memory for the dashboard.

    The preview page shows the 8x8 grid whether or not tracking is running, so
    the sensor must be sampled independently of the control loop. A dedicated
    thread owns the HTTP request; readers only copy the cached frame, so a slow
    or absent sensor never stalls the loop.
    """

    def __init__(self, reader, interval=0.5, max_age_ms=1500):
        self._reader = reader
        self._interval = interval
        self._max_age = max_age_ms / 1000.0
        self._lock = threading.Lock()
        self._data, self._stamp = None, 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name='tof-poller', daemon=True)
        self._thread.start()

    def current(self):
        """Latest frame, or None when absent or older than max_age_ms."""
        with self._lock:
            data, stamp = self._data, self._stamp
        if data is None or time.monotonic() - stamp > self._max_age:
            return None
        return data

    def close(self):
        self._stop.set()
        self._thread.join(timeout=2)

    def _run(self):
        while not self._stop.is_set():
            try:
                data = self._reader.read()
            except Exception:
                data = None
            if data:
                with self._lock:
                    self._data, self._stamp = data, time.monotonic()
            self._stop.wait(self._interval)


def tof_payload(snapshot):
    """Dashboard payload: the full grid plus the summary fields the page draws."""
    if not snapshot:
        return None
    return {
        "center_mm": snapshot.get("center_mm"),
        "min_mm": snapshot.get("min_mm"),
        "max_mm": snapshot.get("max_mm"),
        "valid_zones": snapshot.get("valid_zones"),
        "age_ms": snapshot.get("age_ms"),
        "grid_mm": snapshot.get("grid_mm"),
    }
