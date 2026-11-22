"""Tiny MJPEG-over-HTTP preview server.

Deliberately dependency-free (stdlib only): one producer thread pushes the
latest annotated JPEG, any number of browser clients read it.
"""
import json
import threading
import time
from http import server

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


def _make_handler(hub):
    class Handler(server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):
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
            if self.path in ("/", "/index.html"):
                body = (
                    "<!doctype html><meta charset=utf-8>"
                    "<title>Duck tracking</title>"
                    "<body style='margin:0;background:#111;color:#ddd;font-family:monospace'>"
                    "<img src='/stream.mjpg' style='width:100%;max-width:960px;display:block'>"
                    "<div id=s style='padding:6px 10px'>connecting…</div>"
                    "<script>"
                    "setInterval(async()=>{try{const r=await fetch('/status.json');"
                    "document.getElementById('s').textContent=JSON.stringify(await r.json())}"
                    "catch(e){}},1000);"
                    "</script></body>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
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
    def __init__(self, host="0.0.0.0", port=8099):
        self.hub = FrameHub()
        self.httpd = server.ThreadingHTTPServer((host, port), _make_handler(self.hub))
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.url = f"http://{host}:{port}/"

    def start(self):
        self.thread.start()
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
