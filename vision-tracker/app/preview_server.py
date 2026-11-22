"""Tiny MJPEG-over-HTTP preview server.

Deliberately dependency-free (stdlib only): one producer thread pushes the
latest annotated JPEG, any number of browser clients read it.
"""
import json
import threading
import time
from http import server

from .pages import PAGE_FACES_HTML, PAGE_HTML

BOUNDARY = "ducktrack"


class FrameHub:
    def __init__(self):
        self._lock = threading.Condition()
        self._jpeg = None
        self._seq = 0
        self._status = {}
        # remote control (voice/LLM): {"active": bool, "target": "person"|"ball"}
        self._control = {"active": False, "target": None}

    def set_control(self, **changes):
        with self._lock:
            self._control.update({k: v for k, v in changes.items() if v is not None})
            self._lock.notify_all()
            return dict(self._control)

    def get_control(self):
        with self._lock:
            return dict(self._control)

    def publish(self, jpeg, status=None):
        with self._lock:
            self._jpeg = jpeg
            self._seq += 1
            if status is not None:
                self._status = status
            self._lock.notify_all()

    def wait_frame(self, last_seq, timeout=5.0):
        with self._lock:
            if self._seq == last_seq:
                self._lock.wait(timeout)
            return self._seq, self._jpeg, self._status


class LivePreview:
    """Proxy the board MJPEG stream into the hub while tracking is idle."""

    def __init__(self, hub, url):
        self.hub = hub
        self.url = url
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="live-preview", daemon=True)

    def start(self):
        if self.url:
            self.thread.start()

    def _run(self):
        import requests
        while not self.stop.is_set():
            try:
                with requests.get(self.url, stream=True, timeout=(3, 10)) as resp:
                    if resp.status_code != 200:
                        time.sleep(2)
                        continue
                    buf = b""
                    for chunk in resp.iter_content(8192):
                        if self.stop.is_set():
                            return
                        buf += chunk
                        while True:
                            start = buf.find(b"\xff\xd8")
                            if start < 0:
                                buf = buf[-1:]
                                break
                            end = buf.find(b"\xff\xd9", start + 2)
                            if end < 0:
                                buf = buf[start:]
                                break
                            jpeg = buf[start:end + 2]
                            buf = buf[end + 2:]
                            if not self.hub.get_control().get("active"):
                                self.hub.publish(jpeg, {"state": "live", "fps": 0,
                                                        "tracks": 0, "target": None})
            except Exception:
                time.sleep(1)

def _make_handler(hub, faces=None, frame_url=None, camera_start_url=None, camera_stop_url=None, stream_url=None):
    class Handler(server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def _read_body(self, limit=2_000_000):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > limit:
                raise ValueError("invalid body size")
            return self.rfile.read(length)

        def _json(self, payload, status=200):
            body = json.dumps(payload, default=float).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self):
            from urllib.parse import unquote
            if not self.path.startswith("/faces/") or faces is None:
                self.send_error(404)
                return
            name = unquote(self.path[len("/faces/"):])
            self._json({"deleted": faces.store.delete(name)})

        def do_POST(self):
            from urllib.parse import parse_qs, urlsplit
            parts = urlsplit(self.path)
            if parts.path in ("/faces/enroll", "/faces/identify"):
                if faces is None or not faces.available:
                    self._json({"error": "face engine unavailable"}, 503)
                    return
                try:
                    data = self._read_body()
                except Exception as exc:
                    self._json({"error": str(exc)}, 400)
                    return
                if parts.path == "/faces/enroll":
                    name = (parse_qs(parts.query).get("name") or [""])[0]
                    result = faces.enroll(name, data)
                    if result is None:
                        self._json({"error": "no usable face in image"}, 400)
                    else:
                        self._json(result)
                else:
                    self._json(faces.identify(data))
                return
            if self.path in ("/faces/camera/start", "/faces/camera/stop"):
                import requests as _requests
                url = camera_start_url if self.path.endswith("start") else camera_stop_url
                if not url:
                    self._json({"error": "camera url not configured"}, 503)
                    return
                try:
                    warm = self.path.endswith("start")
                    resp = _requests.post(
                        url, json={"warm": warm},
                        headers={"X-Device-Test": "1"}, timeout=6)
                    self._json({"ok": resp.status_code == 200})
                except Exception as exc:
                    self._json({"error": str(exc)}, 502)
                return
            if self.path != "/control":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("body must be an object")
            except Exception as exc:
                body = json.dumps({"error": str(exc)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            action = payload.get("action")
            target = payload.get("target")
            if action == "start":
                if target not in (None, "person", "ball"):
                    target = None
                state = hub.set_control(active=True, target=target)
            elif action == "stop":
                state = hub.set_control(active=False)
            elif action == "status":
                state = hub.get_control()
            else:
                state = {"error": "action must be start/stop/status"}
            body = json.dumps(state, default=float).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            page = {"/": PAGE_HTML, "/index.html": PAGE_HTML,
                    "/faces": PAGE_FACES_HTML, "/faces/": PAGE_FACES_HTML}.get(self.path)
            if page is not None:
                body = page.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/snapshot.jpg":
                if not frame_url:
                    self._json({"error": "no frame url configured"}, 503)
                    return
                import requests as _requests
                try:
                    resp = _requests.get(frame_url, timeout=4)
                    resp.raise_for_status()
                    body = resp.content
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as exc:
                    self._json({"error": str(exc)}, 502)
                return
            if self.path == "/faces/available":
                self._json({"available": bool(faces and faces.available)})
                return
            if self.path == "/faces/list":
                self._json({"people": faces.store.list_people() if faces else []})
                return
            if self.path.startswith("/faces/identify") and faces is not None:
                from urllib.parse import parse_qs, urlsplit
                query = parse_qs(urlsplit(self.path).query)
                if (query.get("capture") or ["0"])[0] not in ("1", "true"):
                    self._json({"error": "use POST with an image or ?capture=1"}, 400)
                    return
                if not frame_url:
                    self._json({"error": "no frame url configured"}, 503)
                    return
                import requests as _requests
                try:
                    resp = _requests.get(frame_url, timeout=4)
                    resp.raise_for_status()
                    self._json(faces.identify(resp.content))
                except Exception as exc:
                    self._json({"error": str(exc)}, 502)
                return
            if self.path == "/status.json":
                _seq, _jpeg, status = hub.wait_frame(-1, timeout=0.1)
                payload = dict(status or {})
                payload["control"] = hub.get_control()
                body = json.dumps(payload, default=float).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/control":
                body = json.dumps(hub.get_control(), default=float).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path in ("/stream.mjpg", "/stream"):
                self.send_response(200)
                self.send_header("Content-Type",
                                 f"multipart/x-mixed-replace; boundary={BOUNDARY}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seq = -1
                try:
                    while True:
                        seq, jpeg, _status = hub.wait_frame(seq, timeout=5.0)
                        if jpeg is None:
                            continue
                        self.wfile.write(b"--" + BOUNDARY.encode() + b"\r\n")
                        self.wfile.write(b"Content-Type: image/jpeg\r\n")
                        self.wfile.write(b"Content-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n")
                        self.wfile.write(jpeg)
                        self.wfile.write(b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    return
                return

            self.send_error(404)

    return Handler


class PreviewServer:
    def __init__(self, host="0.0.0.0", port=8099, faces=None, frame_url=None,
                 camera_start_url=None, camera_stop_url=None, stream_url=None):
        self.hub = FrameHub()
        self.httpd = server.ThreadingHTTPServer(
            (host, port),
            _make_handler(self.hub, faces=faces, frame_url=frame_url,
                          camera_start_url=camera_start_url,
                          camera_stop_url=camera_stop_url),
        )
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.url = f"http://{host}:{port}/"
        self.live = LivePreview(self.hub, stream_url)

    def start(self):
        self.thread.start()
        self.live.start()
        return self

    def publish_jpeg(self, jpeg, status=None):
        self.hub.publish(jpeg, status)

    def publish_status(self, status):
        """Update the JSON state without a new frame (e.g. camera unavailable)."""
        with self.hub._lock:
            self.hub._status = status
            self.hub._lock.notify_all()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
