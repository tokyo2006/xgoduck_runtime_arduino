"""Voiceprint enrollment page served by duck-vision.

Records from the browser microphone (16 kHz mono WAV built client-side, so the
container needs no audio tooling) and proxies register/identify/delete to the
voiceprint-api service.
"""

PAGE_VOICEPRINT_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>小鸭 · 声纹注册</title>
<style>
 :root{color-scheme:dark;--bg:#080f14;--card:#101a22;--line:#1d2c38;--text:#e6edf3;--muted:#8b98a5;--accent:#3fb950;--danger:#f85149}
 *{box-sizing:border-box}
 body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
 header{display:flex;align-items:center;gap:14px;padding:14px 20px;border-bottom:1px solid var(--line);flex-wrap:wrap}
 header h1{font-size:17px;margin:0;letter-spacing:.5px}
 header .sub{color:var(--muted);font-size:12px}
 .nav{display:flex;gap:6px;margin-left:auto}
 .nav a{color:var(--muted);text-decoration:none;border:1px solid var(--line);border-radius:999px;padding:4px 12px;font-size:12px}
 .nav a.on{color:var(--text);border-color:#2f81f7;background:rgba(47,129,247,.12)}
 main{max-width:760px;margin:0 auto;padding:18px 20px 40px;display:flex;flex-direction:column;gap:14px}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
 .card h2{font-size:13px;margin:0;padding:10px 12px;border-bottom:1px solid var(--line);color:var(--muted);font-weight:600}
 .body{padding:14px}
 .controls{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
 button{border:1px solid #2f81f7;background:#1f6feb;color:#fff;border-radius:7px;padding:9px 14px;font-size:13px;cursor:pointer}
 button.ghost{background:transparent;color:#58a6ff}
 button.danger{background:transparent;border-color:var(--danger);color:#ff7b72}
 button:disabled{opacity:.45;cursor:default}
 input{background:#0b1319;border:1px solid #1d2c38;color:#e6edf3;border-radius:7px;padding:9px 10px}
 .meter{height:10px;background:#0b1319;border-radius:5px;overflow:hidden;margin:12px 0 6px}
 .meter span{display:block;height:100%;width:0;background:linear-gradient(90deg,#2f81f7,#3fb950);transition:width .05s}
 .meta{display:flex;gap:14px;flex-wrap:wrap;color:var(--muted);font-size:12px}
 .meta b{color:var(--text)}
 .msg{min-height:20px;font-size:13px;color:var(--muted);margin-top:10px;white-space:pre-wrap}
 .ok{color:var(--accent)} .bad{color:var(--danger)}
 .list div{display:flex;justify-content:space-between;align-items:center;padding:6px 0;border-bottom:1px solid var(--line);font-size:13px}
 .list div:last-child{border-bottom:none}
 .big{font:600 28px/1.1 ui-monospace,SFMono-Regular,Menlo,monospace}
</style>
</head>
<body>
<header>
  <h1>DUCK VISION</h1>
  <span class="sub">声纹注册 · 3D-Speaker</span>
  <nav class="nav">
    <a href="/">跟踪</a>
    <a href="/faces">人脸</a>
    <a href="/voiceprint" class="on">声纹</a>
  </nav>
</header>
<main>
  <section class="card">
    <h2>录音</h2>
    <div class="body">
      <div class="controls">
        <button id="rec">开始录音（6 秒）</button>
        <button id="play" class="ghost" disabled>回放</button>
      </div>
      <div class="meter"><span id="lvl"></span></div>
      <div class="meta">
        <span>时长 <b id="dur">--</b></span>
        <span>电平 RMS <b id="rms">--</b></span>
        <span id="hint"></span>
      </div>
      <div id="msg" class="msg"></div>
    </div>
  </section>

  <section class="card">
    <h2>注册 / 测试</h2>
    <div class="body">
      <div class="controls">
        <input id="name" placeholder="称呼，例如 爸爸" style="flex:1;min-width:140px">
        <button id="enroll" disabled>注册这段录音</button>
        <button id="identify" class="ghost" disabled>测试识别</button>
      </div>
      <div id="result" class="msg"></div>
    </div>
  </section>

  <section class="card">
    <h2>已注册（本页记录）</h2>
    <div class="body list" id="list"></div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
const KEY = 'duck.voiceprint.people';
let blob = null, audioCtx = null, stream = null, node = null, bufs = [], recTimer = null;

function people(){
  try { return JSON.parse(localStorage.getItem(KEY) || '[]'); } catch(e){ return []; }
}
function setPeople(v){ localStorage.setItem(KEY, JSON.stringify(v)); renderList(); }
function renderList(){
  const box = $('list');
  const items = people();
  if(!items.length){ box.innerHTML = '<div style="color:#8b98a5">还没有记录</div>'; return; }
  box.innerHTML = items.map(n =>
    `<div><span>${n}</span><span><button class="ghost" data-test="${encodeURIComponent(n)}">测试</button>
     <button class="danger" data-del="${encodeURIComponent(n)}">删除</button></span></div>`).join('');
  box.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
    const name = decodeURIComponent(b.dataset.del);
    const r = await fetch('/voiceprint/' + encodeURIComponent(name), {method:'DELETE'});
    const d = await r.json().catch(() => ({}));
    setPeople(people().filter(x => x !== name));
    $('result').textContent = d.error ? ('删除失败：' + d.error) : ('已删除 ' + name);
  });
  box.querySelectorAll('[data-test]').forEach(b => b.onclick = () => {
    $('name').value = decodeURIComponent(b.dataset.test);
    $('result').textContent = '点「测试识别」用当前录音去比对';
  });
}

function downsample(input, inRate, outRate){
  if(outRate >= inRate) return input;
  const ratio = inRate / outRate, outLen = Math.floor(input.length / ratio);
  const out = new Float32Array(outLen);
  for(let i=0;i<outLen;i++){
    const start = Math.floor(i*ratio), end = Math.min(input.length, Math.floor((i+1)*ratio));
    let sum = 0;
    for(let j=start;j<end;j++) sum += input[j];
    out[i] = sum / Math.max(1, end-start);
  }
  return out;
}

function encodeWav(buffers, inRate){
  const merged = buffers.length === 1 ? buffers[0] : (() => {
    const total = buffers.reduce((n,b) => n + b.length, 0);
    const all = new Float32Array(total);
    let off = 0;
    for(const b of buffers){ all.set(b, off); off += b.length; }
    return all;
  })();
  const pcm = downsample(merged, inRate, 16000);
  const data = new DataView(new ArrayBuffer(44 + pcm.length*2));
  const w = (o, s) => { for(let i=0;i<s.length;i++) data.setUint8(o+i, s.charCodeAt(i)); };
  w(0,'RIFF'); data.setUint32(4, 36 + pcm.length*2, true); w(8,'WAVEfmt ');
  data.setUint32(16, 16, true); data.setUint16(20, 1, true); data.setUint16(22, 1, true);
  data.setUint32(24, 16000, true); data.setUint32(28, 32000, true);
  data.setUint16(32, 2, true); data.setUint16(34, 16, true);
  w(36,'data'); data.setUint32(40, pcm.length*2, true);
  let off = 44;
  for(let i=0;i<pcm.length;i++){
    const s = Math.max(-1, Math.min(1, pcm[i]));
    data.setInt16(off, s < 0 ? s*0x8000 : s*0x7fff, true); off += 2;
  }
  return new Blob([data], {type:'audio/wav'});
}

function rmsOf(buffers){
  let sum = 0, n = 0;
  for(const b of buffers){ for(let i=0;i<b.length;i++){ sum += b[i]*b[i]; n++; } }
  return n ? Math.sqrt(sum/n) : 0;
}

async function startRec(){
  $('msg').textContent = '';
  try{
    stream = await navigator.mediaDevices.getUserMedia({audio:{
      echoCancellation:false, noiseSuppression:false, autoGainControl:false}});
  }catch(e){ $('msg').textContent = '麦克风打不开：' + e.message; return; }
  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  const src = audioCtx.createMediaStreamSource(stream);
  node = audioCtx.createScriptProcessor(2048, 1, 1);
  bufs = [];
  node.onaudioprocess = (e) => {
    const d = e.inputBuffer.getChannelData(0);
    bufs.push(new Float32Array(d));
    let s = 0; for(let i=0;i<d.length;i++) s += d[i]*d[i];
    const rms = Math.sqrt(s / d.length);
    $('lvl').style.width = Math.min(100, rms * 400) + '%';
  };
  src.connect(node); node.connect(audioCtx.destination);
  $('rec').disabled = true;
  let left = 6;
  $('rec').textContent = '录音中… ' + left + 's';
  recTimer = setInterval(() => {
    left -= 1;
    $('rec').textContent = '录音中… ' + Math.max(0, left) + 's';
    if(left <= 0) stopRec();
  }, 1000);
}

function stopRec(){
  if(recTimer){ clearInterval(recTimer); recTimer = null; }
  if(node){ node.disconnect(); node.onaudioprocess = null; node = null; }
  if(stream){ stream.getTracks().forEach(t => t.stop()); stream = null; }
  const rate = audioCtx ? audioCtx.sampleRate : 48000;
  if(audioCtx){ audioCtx.close(); audioCtx = null; }
  $('rec').disabled = false;
  $('rec').textContent = '重新录（6 秒）';
  $('lvl').style.width = '0%';
  if(!bufs.length){ $('msg').textContent = '没有采到音频'; return; }
  const rms = rmsOf(bufs);
  blob = encodeWav(bufs, rate);
  const secs = (blob.size - 44) / 32000;
  $('dur').textContent = secs.toFixed(1) + 's';
  $('rms').textContent = rms.toFixed(3);
  const low = rms < 0.02;
  $('hint').textContent = low ? '电平偏低，建议靠近麦克风重录' : '电平正常';
  $('hint').className = low ? 'bad' : 'ok';
  $('play').disabled = false;
  $('enroll').disabled = low;
  $('identify').disabled = low;
  if(low) $('msg').textContent = '这段太轻了，声纹会不准，请重录。';
}

async function post(path, body){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'audio/wav'}, body});
  const d = await r.json().catch(() => ({error:'返回不是 JSON'}));
  if(d.error) throw new Error(d.error);
  return d;
}

$('rec').onclick = startRec;
$('play').onclick = () => { if(blob) new Audio(URL.createObjectURL(blob)).play(); };
$('enroll').onclick = async () => {
  const name = $('name').value.trim();
  if(!name){ $('result').textContent = '先填称呼'; return; }
  if(!blob){ $('result').textContent = '先录音'; return; }
  try{
    const d = await post('/voiceprint/register?name=' + encodeURIComponent(name), blob);
    if(!people().includes(name)) setPeople([...people(), name]);
    $('result').textContent = `已注册 ${name}`;
  }catch(e){ $('result').textContent = '注册失败：' + e.message; }
};
$('identify').onclick = async () => {
  if(!blob){ $('result').textContent = '先录音'; return; }
  try{
    const d = await post('/voiceprint/identify', blob);
    $('result').textContent = d.name
      ? `识别为 ${d.name}（相似度 ${d.score ?? '?'}）`
      : `没有匹配到已注册的人${d.best_score ? '（最高 ' + d.best_score + '）' : ''}`;
  }catch(e){ $('result').textContent = '识别失败：' + e.message; }
};
renderList();
</script>
</body>
</html>
"""
