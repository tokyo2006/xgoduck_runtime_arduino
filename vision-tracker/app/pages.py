"""Static pages for the duck-vision cockpit.

Two screens share one stylesheet: the YOLOv8n/IoU tracking cockpit, and the
face recognition console. Splitting them keeps the tracking page free of the
enrollment controls and lets the face page run without starting the tracker.
"""

_CSS = r"""
 :root{color-scheme:dark;--bg:#080f14;--card:#101a22;--line:#1d2c38;--text:#e6edf3;--muted:#8b98a5;--accent:#3fb950;--warn:#d29922;--danger:#f85149}
 *{box-sizing:border-box}
 body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
 header{display:flex;align-items:center;gap:14px;padding:14px 20px;border-bottom:1px solid var(--line);flex-wrap:wrap}
 header h1{font-size:17px;margin:0;letter-spacing:.5px}
 header .sub{color:var(--muted);font-size:12px}
 .nav{display:flex;gap:6px;margin-left:auto;order:9}
 .nav a{color:var(--muted);text-decoration:none;border:1px solid var(--line);border-radius:999px;padding:4px 12px;font-size:12px}
 .nav a.on{color:var(--text);border-color:#2f81f7;background:rgba(47,129,247,.12)}
 .pill{border:1px solid var(--line);border-radius:999px;padding:3px 10px;font-size:12px;color:var(--muted)}
 .pill.ok{color:var(--accent);border-color:rgba(63,185,80,.4)}
 .pill.bad{color:var(--danger);border-color:rgba(248,81,73,.4)}
 main{display:grid;grid-template-columns:minmax(0,2fr) minmax(280px,1fr);gap:14px;padding:14px 20px 30px;max-width:1280px;margin:0 auto}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
 .card h2{font-size:13px;margin:0;padding:10px 12px;border-bottom:1px solid var(--line);color:var(--muted);font-weight:600;letter-spacing:.4px}
 .stream-wrap{position:relative;background:#000;min-height:240px}
 .stream-wrap img{display:block;width:100%;height:auto;min-height:240px;object-fit:contain}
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
 .row{display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:12px;color:var(--muted)}
 .row b{color:var(--text)}
 .controls{display:flex;gap:8px;flex-wrap:wrap}
 button{border:1px solid #2f81f7;background:#1f6feb;color:#fff;border-radius:7px;padding:8px 12px;font-size:13px;cursor:pointer}
 button.ghost{background:transparent;color:#58a6ff}
 button.danger{background:transparent;border-color:var(--danger);color:#ff7b72}
 button:disabled{opacity:.5;cursor:default}
 input{background:#0b1319;border:1px solid #1d2c38;color:#e6edf3;border-radius:7px;padding:8px 10px}
 #msg{color:var(--muted);font-size:12px;margin-top:8px;min-height:18px}
 .muted{color:var(--muted);font-size:12px}
 @media(max-width:820px){main{grid-template-columns:1fr}}
"""

_SHELL = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>__CSS__</style>
</head>
<body>
<header>
  <h1>DUCK VISION</h1>
  <span class="sub">__SUB__</span>
  <nav class="nav">
    <a href="/"__ON_TRACK__>跟踪</a>
    <a href="/faces"__ON_FACES__>人脸</a>
  </nav>
__PILLS__
</header>
<main>
__BODY__
</main>
<script>
__SCRIPT__
</script>
</body>
</html>
"""

_TRACK_BODY = r"""  <section class="card">
    <h2>实时画面</h2>
    <div class="stream-wrap">
      <img id="stream" src="/snapshot.jpg" alt="camera">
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
  </aside>"""

_TRACK_SCRIPT = r"""const $ = (id) => document.getElementById(id);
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
// The MJPEG stream only carries frames while the control loop runs, so the
// idle page polls stills and switches back to MJPEG once tracking starts.
let streamMode = 'snapshot';
let snapTimer = null;
function stopSnapshots(){ if(snapTimer){ clearInterval(snapTimer); snapTimer = null; } }
function startSnapshots(){
  stopSnapshots();
  const tick = () => { $('stream').src = '/snapshot.jpg?t=' + Date.now(); };
  tick();
  snapTimer = setInterval(tick, 500);
}
function syncStream(tracking){
  if(tracking && streamMode !== 'mjpeg'){
    streamMode = 'mjpeg';
    stopSnapshots();
    $('stream').src = '/stream.mjpg?t=' + Date.now();
  }else if(!tracking && streamMode !== 'snapshot'){
    streamMode = 'snapshot';
    startSnapshots();
  }
}
$('stream').onerror = () => {
  if(streamMode === 'mjpeg'){
    setTimeout(() => {
      if(streamMode === 'mjpeg') $('stream').src = '/stream.mjpg?t=' + Date.now();
    }, 1500);
  }
};
startSnapshots();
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
setInterval(poll, 500); poll();"""

_FACES_BODY = r"""  <section class="card">
    <h2>取景画面</h2>
    <div class="stream-wrap">
      <img id="stream" src="/snapshot.jpg" alt="camera">
      <div class="hud">
        <span class="tag">登记时以这一帧为准</span>
      </div>
    </div>
  </section>

  <aside class="side">
    <section class="card">
      <h2>人脸识别</h2>
      <div class="body">
        <div class="controls">
          <button id="faceNew" class="ghost">＋ 新增识别对象</button>
          <button id="faceTest" class="ghost">测试识别</button>
        </div>
        <div class="controls" style="margin-top:8px">
          <input id="faceName" placeholder="输入称呼，例如爸爸" style="flex:1;min-width:120px">
          <button id="faceEnroll" disabled>登记当前画面</button>
        </div>
        <div id="faceResult" class="muted" style="margin-top:8px;min-height:18px"></div>
        <div id="faceShots" class="row" style="margin-top:8px;flex-wrap:wrap;gap:8px"></div>
      </div>
    </section>

    <section class="card">
      <h2>已登记</h2>
      <div class="body"><div id="faceList"></div></div>
    </section>
  </aside>"""

_FACES_SCRIPT = r"""const $ = (id) => document.getElementById(id);
// The face page always polls stills: the board camera stays warm at 5 fps, and
// enrolling must capture the frame the operator is looking at.
$('stream').onerror = () => { setTimeout(() => { $('stream').src = '/snapshot.jpg?t=' + Date.now(); }, 800); };
setInterval(() => { $('stream').src = '/snapshot.jpg?t=' + Date.now(); }, 500);
async function grabFrame(){
  const r = await fetch('/snapshot.jpg?t=' + Date.now(), {cache:'no-store'});
  if(!r.ok) throw new Error('摄像头还没准备好（板子需通电）');
  return await r.blob();
}
function addShot(blob){
  const img = document.createElement('img');
  img.src = URL.createObjectURL(blob);
  img.style.cssText = 'width:72px;height:72px;object-fit:cover;border-radius:6px;border:1px solid #1d2c38';
  $('faceShots').prepend(img);
}
function setEnroll(enabled){ $('faceEnroll').disabled = !enabled; }
async function checkEngine(){
  try{
    const d = await (await fetch('/faces/available', {cache:'no-store'})).json();
    $('faceEngine').textContent = d.available ? '人脸引擎 就绪' : '人脸引擎 不可用';
    $('faceEngine').className = 'pill ' + (d.available ? 'ok' : 'bad');
    setEnroll(!!d.available);
  }catch(e){ $('faceEngine').textContent = '人脸引擎 离线'; $('faceEngine').className = 'pill bad'; setEnroll(false); }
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
      $('faceResult').textContent = '正在为 ' + name + ' 追加画面，点「登记当前画面」';
    });
  }catch(e){}
}
async function postFace(path, blob){
  return await (await fetch(path, {method:'POST', headers:{'Content-Type':'image/jpeg'}, body:blob})).json();
}
$('faceNew').onclick = () => {
  $('faceName').value = '';
  $('faceName').focus();
  $('faceResult').textContent = '输入新成员的称呼，然后点「登记当前画面」';
};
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
checkEngine(); refreshFaces(); setInterval(checkEngine, 5000);"""


def _render(title, subtitle, active, pills, body, script):
    html = _SHELL
    html = html.replace("__TITLE__", title)
    html = html.replace("__CSS__", _CSS)
    html = html.replace("__SUB__", subtitle)
    html = html.replace("__ON_TRACK__", ' class="on"' if active == "track" else "")
    html = html.replace("__ON_FACES__", ' class="on"' if active == "faces" else "")
    html = html.replace("__PILLS__", pills)
    html = html.replace("__BODY__", body)
    html = html.replace("__SCRIPT__", script)
    return html


PAGE_HTML = _render(
    "小鸭 · 视觉跟随",
    "YOLOv8n · IoU 跟踪 · 伺服控制律",
    "track",
    '  <span id="state" class="pill">连接中…</span>\n  <span id="fps" class="pill">-- fps</span>\n',
    _TRACK_BODY,
    _TRACK_SCRIPT,
)

PAGE_FACES_HTML = _render(
    "小鸭 · 人脸识别",
    "YuNet 检测 · SFace 特征 · 多人档案",
    "faces",
    '  <span id="faceEngine" class="pill">人脸引擎 …</span>\n',
    _FACES_BODY,
    _FACES_SCRIPT,
)
