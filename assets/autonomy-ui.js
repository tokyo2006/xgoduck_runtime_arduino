/* Free-exploration toggle.  Keeps its own polling independent of the
   joystick and action handlers so it cannot accidentally send a motion. */
(() => {
  const button = document.getElementById('exploreToggle');
  if (!button) return;
  const statusLine = document.getElementById('exploreStatus');
  let state = null;
  let busy = false;
  let stopped = false;

  const label = () => {
    if (state && state.mode === 'explore') return '停止探索 / Stop';
    return '自由探索 / Explore';
  };
  function render() {
    const armed = state && state.mode === 'explore';
    button.textContent = label();
    button.setAttribute('aria-pressed', String(!!armed));
    button.disabled = busy || (!armed && !(state && state.available));
    button.dataset.active = armed ? 'true' : 'false';
    if (!statusLine) return;
    let text = '';
    if (state) {
      if (armed) {
        text = state.suspended ? ('已暂停：' + (state.suspended_reason || '手动接管')) :
          (state.state ? ('探索中 · ' + state.state) : '探索中');
      } else if (!state.available) {
        text = state.block_reason || '';
      }
    }
    statusLine.textContent = text;
    statusLine.hidden = !text;
  }
  async function load() {
    try {
      const response = await fetch('/api/autonomy', {cache: 'no-store'});
      if (!response.ok) throw new Error('status ' + response.status);
      state = await response.json();
      render();
    } catch (_) {
      if (statusLine) { statusLine.textContent = ''; statusLine.hidden = true; }
    }
  }
  async function toggle() {
    if (busy) return;
    busy = true; render();
    try {
      if (window.DuckMotion) window.DuckMotion.release();
      const target = state && state.mode === 'explore' ? 'off' : 'explore';
      const response = await fetch('/api/autonomy', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Duck-Cockpit': '1'},
        body: JSON.stringify({mode: target}),
        signal: AbortSignal.timeout(4000),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || data.error || ('request failed (' + response.status + ')'));
      state = data;
    } catch (error) {
      state = state || {mode: 'off', available: false};
      state.block_reason = String(error.message || error);
    } finally {
      busy = false; render();
    }
  }
  button.addEventListener('click', toggle);
  window.addEventListener('duck-languagechange', render);
  document.addEventListener('visibilitychange', () => { if (document.hidden) stopped = true; else { stopped = false; load(); } });
  load();
  const timer = setInterval(() => { if (!document.hidden && !stopped) load(); }, 1000);
  window.addEventListener('pagehide', () => clearInterval(timer));
})();
