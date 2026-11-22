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


PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>小鸭 · 视觉跟随</title>
<style>
 :root{color-scheme:dark;--bg:#080f14;--card:#101a22;--line:#1d2c38;--text:#e6edf3;--muted:#8b98a5;--accent:#3fb950;--warn:#d29922;--danger:#f85149}
 *{box-sizing:border-box}
 body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
 header{display:flex;align-items:center;gap:14px;padding:14px 20px;border-bottom:1px solid var(--line)}
 header h1{font-size:17px;margin:0;letter-spacing:.5px}
 header .sub{color:var(--muted);font-size:12px}
 .pill{border:1px solid var(--line);border-radius:999px;padding:3px 10px;font-size:12px;color:var(--muted)}
 .pill.ok{color:var(--accent);border-color:rgba(63,185,80,.4)}
 .pill.bad{color:var(--danger);border-color:rgba(248,81,73,.4)}
 main{display:grid;grid-template-columns:minmax(0,2fr) minmax(280px,1fr);gap:14px;padding:14px 20px 30px;max-width:1280px;margin:0 auto}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
 .card h2{font-size:13px;margin:0;padding:10px 12px;border-bottom:1px solid var(--line);color:var(--muted);font-weight:600;letter-spacing:.4px}
 .stream-wrap{position:relative;background:#000;min-height:240px}
 .stream-wrap img{display:block;width:100%;height:auto}
 .hud{position:absolute;left:10px;top:10px;display:flex;gap:8px;flex-wrap:wrap}
 .hud .tag{background:rgba(0,0,0,.55);border:1px solid var(--line);border-radius:6px;padding:3px 8px;font-size:12px}
 .hud .tag b{color:var(--accent);font-weight:600}
 .side{display:flex;flex-direction:column;gap:14px}
 .body{padding:12px}
 .big{font:600 34px/1.1 ui-monospace,SFMono-Regular,Menlo,monospace}
 .big small{font-size:13px;color:var(--muted);font-weight:400;margin-left:6px}
 .meta{display:flex;gap:10px;flex-wrap:wrap;color:var(--muted);font-size:12px;margin-top:6px}
 .meta b{color:var(--text);font-weight:600}
 canvas{display:block;width:100%;height:auto;image-rendering:pixelated;border-radius:6px;background:#0b1319}
 .legend{display:flex;gap:10px;color:var(--muted);font-size:11px;margin-top:6px;align-items:center}
 .legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px}
 .bar{height:8px;background:#0b1319;border-radius:4px;overflow:hidden;margin:6px 0 2px}
 .bar span{display:block;height:100%;background:linear-gradient(90deg,#2f81f7,#3fb950);width:50%;transition:width .15s}
 .row{display:flex;justify-content:space-between;font-size:12px;color:var(--muted)}
 .row b{color:var(--text)}
 .controls{display:flex;gap:8px;flex-wrap:wrap}
 button{border:1px solid #2f81f7;background:#1f6feb;color:#fff;border-radius:7px;padding:8px 12px;font-size:13px;cursor:pointer}
 button.ghost{background:transparent;color:#58a6ff}
 button.danger{background:transparent;border-color:var(--danger);color:#ff7b72}
 button:disabled{opacity:.5;cursor:default}
 #msg{color:var(--muted);font-size:12px;margin-top:8px;min-height:18px}
 @media(max-width:820px){main{grid-template-columns:1fr}}
</style>
</head>
<body>
<header>
  <h1>DUCK VISION</h1>
  <span class="sub">YOLOv8n · IoU 跟踪 · 伺服控制律</span>
  <span id="state" class="pill">连接中…</span>
  <span id="fps" class="pill">-- fps</span>
</header>
<main>
  <section class="card">
    <h2>实时画面</h2>
    <div class="stream-wrap">
      <img id="stream" src="/stream.mjpg" alt="camera">
      <div id="shotTime" style="position:absolute;right:10px;bottom:10px;color:#8b98a5;font-size:11px"></div>
      <div class="hud">
        <span class="tag">目标 <b id="target">--</b></span>
        <span class="tag">轨迹 <b id="tracks">0</b></span>
        <span class="tag">死区 <b id="deadzone">±0.08</b></span>
      </div>
    </div>
  </section>

  <aside class="side">
    <section class="card">
      <h2>前方距离</h2>
      <div class="body">
        <div class="big"><span id="tofCenter">--</span><small>mm</small></div>
        <div class="meta">
          <span>最近 <b id="tofMin">--</b></span>
          <span>最远 <b id="tofMax">--</b></span>
          <span>有效格 <b id="tofValid">--</b>/64</span>
          <span>帧龄 <b id="tofAge">--</b>ms</span>
        </div>
      </div>
    </section>

    <section class="card">
      <h2>ToF 8×8 阵列</h2>
      <div class="body">
        <canvas id="heat" width="256" height="256"></canvas>
        <div class="legend">
          <span><i style="background:#f85149"></i>近</span>
          <span><i style="background:#d29922"></i>中</span>
          <span><i style="background:#3fb950"></i>远</span>
          <span><i style="background:#1b2733"></i>无效</span>
        </div>
      </div>
    </section>

    <section class="card">
      <h2>控制输出</h2>
      <div class="body">
        <div class="row"><span>前进</span><b id="forwardVal">0.00</b></div>
        <div class="bar"><span id="forwardBar"></span></div>
        <div class="row"><span>转向</span><b id="yawVal">0.00</b></div>
        <div class="bar"><span id="yawBar"></span></div>
      </div>
    </section>

    <section class="card">
      <h2>人脸识别</h2>
      <div class="body">
        <div class="controls">
          <button id="faceCam">打开摄像头</button>
          <button id="faceNew" class="ghost">＋ 新增识别对象</button>
          <button id="faceTest" class="ghost">测试识别</button>
        </div>
        <div class="controls" style="margin-top:8px">
          <input id="faceName" placeholder="输入称呼，例如爸爸"
                 style="flex:1;min-width:120px;background:#0b1319;border:1px solid #1d2c38;color:#e6edf3;border-radius:7px;padding:8px 10px">
          <button id="faceEnroll" disabled>登记当前画面</button>
        </div>
        <div id="faceResult" class="muted" style="margin-top:8px"></div>
        <div id="faceShots" class="row" style="margin-top:8px;flex-wrap:wrap;gap:8px"></div>
        <div id="faceList" style="margin-top:8px"></div>
      </div>
    </section>

    <section class="card">
      <h2>跟随控制</h2>
      <div class="body">
        <div class="controls">
          <button id="startPerson">跟随人</button>
          <button id="startBall" class="ghost">跟随球</button>
          <button id="stop" class="danger">停止</button>
        </div>
        <div id="msg"></div>
      </div>
    </section>
  </aside>
</main>
<script>
const $ = (id) => document.getElementById(id);
const PALETTE = [[400,'#f85149'],[800,'#d29922'],[1500,'#e3b341'],[2500,'#3fb950'],[99999,'#2f81f7']];
function color(mm){
  if(mm === null || mm === undefined || mm <= 0) return '#1b2733';
  for(const [limit,c] of PALETTE){ if(mm < limit) return c; }
  return '#2f81f7';
}
function drawHeat(grid){
  const c = $('heat'), ctx = c.getContext('2d');
  ctx.clearRect(0,0,c.width,c.height);
  const cell = c.width / 8, gap = 2;
  for(let r=0;r<8;r++) for(let col=0;col<8;col++){
    const v = grid && grid[r] ? grid[r][col] : null;
    ctx.fillStyle = color(v);
    ctx.fillRect(col*cell+gap/2, r*cell+gap/2, cell-gap, cell-gap);
  }
}
let streamMode = 'mjpeg';
function syncStream(tracking){
  if(tracking && streamMode !== 'mjpeg'){
    streamMode = 'mjpeg';
    $('stream').src = '/stream.mjpg?t=' + Date.now();
  }else if(!tracking && streamMode !== 'snapshot'){
    streamMode = 'snapshot';
  }
}
async function poll(){
  try{
    const r = await fetch('/status.json', {cache:'no-store'});
    const d = await r.json();
    const st = (d.state || 'unknown');
    syncStream(st === 'tracking');
    $('state').textContent = st === 'tracking' ? 'TRACKING' : st.toUpperCase();
    $('state').className = 'pill ' + (st === 'tracking' ? 'ok' : '');
    $('fps').textContent = (d.fps ?? 0) + ' fps';
    $('target').textContent = d.target === null || d.target === undefined ? '--' : ('#' + d.target);
    $('tracks').textContent = d.tracks ?? 0;
    const fwd = Number(d.forward ?? 0), yaw = Number(d.yaw ?? 0);
    $('forwardVal').textContent = fwd.toFixed(2);
    $('yawVal').textContent = yaw.toFixed(2);
    $('forwardBar').style.width = Math.min(100, Math.abs(fwd)*100) + '%';
    $('yawBar').style.width = Math.min(100, Math.abs(yaw)*100) + '%';
    const tof = d.tof;
    const center = tof ? tof.center_mm : d.tof_mm;
    $('tofCenter').textContent = center === null || center === undefined ? '--' : Math.round(center);
    $('tofMin').textContent = tof && tof.min_mm != null ? Math.round(tof.min_mm) : '--';
    $('tofMax').textContent = tof && tof.max_mm != null ? Math.round(tof.max_mm) : '--';
    $('tofValid').textContent = tof && tof.valid_zones != null ? tof.valid_zones : '--';
    $('tofAge').textContent = tof && tof.age_ms != null ? Math.round(tof.age_ms) : '--';
    drawHeat(tof ? tof.grid_mm : null);
    const ctl = d.control || {};
    $('startPerson').disabled = !!ctl.active && ctl.target === 'person';
    $('startBall').disabled = !!ctl.active && ctl.target === 'ball';
    $('stop').disabled = !ctl.active;
  }catch(e){ $('state').textContent = 'OFFLINE'; $('state').className = 'pill bad'; }
}
async function control(action, target){
  $('msg').textContent = action === 'stop' ? '正在停止…' : '正在启动跟随…';
  try{
    const r = await fetch('/control', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({action, target})});
    const d = await r.json();
    $('msg').textContent = d.active ? ('跟随中：' + (d.target || '默认目标')) : '已停止';
  }catch(e){ $('msg').textContent = '控制失败：' + e.message; }
}
$('startPerson').onclick = () => control('start','person');
$('startBall').onclick = () => control('start','ball');
$('stop').onclick = () => control('stop');
let faceCamOn = false;
$('faceCam').onclick = async () => {
  const path = faceCamOn ? '/faces/camera/stop' : '/faces/camera/start';
  try{
    const d = await (await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'})).json();
    if(d.error) throw new Error(d.error);
    faceCamOn = !faceCamOn;
    $('faceCam').textContent = faceCamOn ? '关闭摄像头' : '打开摄像头';
    $('faceEnroll').disabled = !faceCamOn;
    $('faceResult').textContent = faceCamOn
      ? '摄像头已打开，输入称呼后点「登记当前画面」'
      : '摄像头已关闭';
  }catch(e){ $('faceResult').textContent = '操作失败：' + e.message; }
};
$('faceNew').onclick = () => {
  $('faceName').value = '';
  $('faceName').focus();
  $('faceResult').textContent = '输入新成员的称呼，然后点「登记当前画面」';
};
function addShot(blob){
  const img = document.createElement('img');
  img.src = URL.createObjectURL(blob);
  img.style.cssText = 'width:72px;height:72px;object-fit:cover;border-radius:6px;border:1px solid #1d2c38';
  $('faceShots').prepend(img);
}
async function grabFrame(){
  const img = $('stream');
  if(!img.naturalWidth){
    const r = await fetch('/snapshot.jpg?t=' + Date.now(), {cache:'no-store'});
    if(!r.ok) throw new Error('摄像头还没准备好（板子需通电）');
    return await r.blob();
  }
  const c = document.createElement('canvas');
  c.width = img.naturalWidth; c.height = img.naturalHeight;
  c.getContext('2d').drawImage(img, 0, 0);
  return await new Promise(r => c.toBlob(r, 'image/jpeg', 0.85));
}
async function refreshFaces(){
  try{
    const d = await (await fetch('/faces/list', {cache:'no-store'})).json();
    const box = $('faceList');
    if(!d.people.length){ box.innerHTML = '<div class="muted">还没有登记人脸</div>'; return; }
    box.innerHTML = d.people.map(p =>
      `<div class="row"><span>${p.name} <span class="pill">${p.samples} 张</span></span>
       <span><button class="ghost" data-pick="${encodeURIComponent(p.name)}">追加画面</button>
       <button class="ghost" data-face="${encodeURIComponent(p.name)}">删除</button></span></div>`).join('');
    box.querySelectorAll('[data-face]').forEach(b => b.onclick = async () => {
      await fetch('/faces/' + b.dataset.face, {method:'DELETE'});
      refreshFaces();
    });
    box.querySelectorAll('[data-pick]').forEach(b => b.onclick = () => {
      const name = decodeURIComponent(b.dataset.pick);
      $('faceName').value = name;
      $('faceName').focus();
      if(!faceCamOn){ $('faceResult').textContent = '先点「打开摄像头」，再点「登记当前画面」追加 ' + name; }
      else{ $('faceResult').textContent = '正在为 ' + name + ' 追加画面，点「登记当前画面」'; }
    });
  }catch(e){}
}
async function postFace(path, blob){
  return await (await fetch(path, {method:'POST', headers:{'Content-Type':'image/jpeg'}, body:blob})).json();
}
$('faceEnroll').onclick = async () => {
  const name = $('faceName').value.trim();
  if(!name){ $('faceResult').textContent = '先填称呼'; return; }
  try{
    const blob = await grabFrame();
    addShot(blob);
    const d = await postFace('/faces/enroll?name=' + encodeURIComponent(name), blob);
    $('faceResult').textContent = d.error ? ('失败：' + d.error) : `已登记 ${d.name}（共 ${d.samples} 张）`;
    refreshFaces();
  }catch(e){ $('faceResult').textContent = '失败：' + e.message; }
};
$('faceTest').onclick = async () => {
  try{
    const blob = await grabFrame();
    const d = await postFace('/faces/identify', blob);
    $('faceResult').textContent = d.name ? `识别为 ${d.name}（${d.score}）` : '没有识别出已登记的人';
  }catch(e){ $('faceResult').textContent = '失败：' + e.message; }
};
refreshFaces();
setInterval(poll, 500); poll();
</script>
</body>
</html>
"""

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
                        time.sleep(1)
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
            if self.path in ("/", "/index.html"):
                body = PAGE_HTML.encode()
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
