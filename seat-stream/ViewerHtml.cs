namespace SeatStream
{
    internal static class ViewerHtml
    {
        public static string BuildPage(string tokenParam, bool compact, bool bare = false)
        {
            string qs = string.IsNullOrEmpty(tokenParam) ? "" : ("?token=" + tokenParam);
            string bodyClass = bare ? "bare compact" : (compact ? "compact" : "");
            return @"<!doctype html>
<html lang=""zh-CN"">
<head>
<meta charset=""utf-8"">
<meta name=""viewport"" content=""width=device-width,initial-scale=1"">
<title>SeatStream</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #101319;
    --panel: #171c25;
    --line: #28303e;
    --text: #e8edf5;
    --muted: #9aa5b5;
    --accent: #4aa3ff;
    --click: #ffa834;
    --ok: #3cd070;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    background: var(--bg);
    color: var(--text);
    font: 13px/1.4 -apple-system, ""Segoe UI"", ""Microsoft YaHei UI"", sans-serif;
    overflow: hidden;
  }
  .app {
    display: grid;
    grid-template-rows: 36px 1fr;
    grid-template-columns: 1fr 260px;
    width: 100%;
    height: 100%;
  }
  body.compact .app {
    grid-template-rows: 26px 1fr;
    grid-template-columns: 1fr;
  }
  body.bare .app {
    grid-template-rows: 1fr;
    grid-template-columns: 1fr;
  }
  body.bare header, body.bare aside {
    display: none;
  }
  header {
    grid-column: 1 / -1;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 0 10px;
    background: var(--panel);
    border-bottom: 1px solid var(--line);
    user-select: none;
  }
  .status {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
    white-space: nowrap;
  }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #6c7687;
    flex: none;
  }
  .dot.live { background: var(--ok); }
  .meta {
    color: var(--muted);
    font-variant-numeric: tabular-nums;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .actions {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  button {
    border: 1px solid var(--line);
    background: #202735;
    color: var(--text);
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 12px;
    cursor: pointer;
  }
  button:hover { background: #2a3345; }
  .stage {
    position: relative;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    background: #0b0e13;
  }
  #frame {
    max-width: 100%;
    max-height: 100%;
    display: block;
    user-select: none;
    -webkit-user-drag: none;
  }
  #overlay {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    pointer-events: none;
  }
  #toast {
    position: absolute;
    left: 10px;
    bottom: 10px;
    max-width: calc(100% - 20px);
    padding: 4px 9px;
    border-radius: 5px;
    background: rgba(16, 19, 25, 0.84);
    border: 1px solid rgba(255, 255, 255, 0.14);
    font-size: 12px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    opacity: 0;
    transition: opacity 0.2s;
    pointer-events: none;
  }
  #toast.show { opacity: 1; }
  aside {
    border-left: 1px solid var(--line);
    background: var(--panel);
    display: flex;
    flex-direction: column;
    min-height: 0;
  }
  body.compact aside { display: none; }
  #events {
    flex: 1;
    overflow-y: auto;
    padding: 8px;
    display: flex;
    flex-direction: column;
    gap: 5px;
  }
  .ev {
    padding: 5px 7px;
    border-radius: 4px;
    background: #121720;
    border: 1px solid #222a38;
    font-size: 12px;
  }
  .ev .top {
    display: flex;
    justify-content: space-between;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }
  .ev .kind { color: var(--accent); font-weight: 600; }
  .ev.click .kind, .ev.rightclick .kind, .ev.doubleclick .kind { color: var(--click); }
  .ev .lbl { margin-top: 2px; word-break: break-all; }
</style>
</head>
<body class=""" + bodyClass + @""">
<div class=""app"">
  <header>
    <div class=""status"">
      <span id=""dot"" class=""dot""></span>
      <strong id=""title"">SeatStream</strong>
      <span id=""meta"" class=""meta"">连接中</span>
    </div>
    <div class=""actions"">
      <button id=""toggleCompact"" type=""button"">" + (compact ? "展开" : "精简") + @"</button>
      <button id=""toggleTrail"" type=""button"">轨迹</button>
    </div>
  </header>
  <main class=""stage"" id=""stage"">
    <img id=""frame"" alt=""seat"" src=""/stream.mjpg" + qs + @""">
    <canvas id=""overlay""></canvas>
    <div id=""toast""></div>
  </main>
  <aside>
    <div id=""events""></div>
  </aside>
</div>
<script>
(() => {
  const qs = " + JsonUtil.Quote(qs) + @";
  const img = document.getElementById('frame');
  const canvas = document.getElementById('overlay');
  const ctx = canvas.getContext('2d');
  const dot = document.getElementById('dot');
  const meta = document.getElementById('meta');
  const title = document.getElementById('title');
  const toast = document.getElementById('toast');
  const eventsEl = document.getElementById('events');
  const stage = document.getElementById('stage');
  const toggleCompact = document.getElementById('toggleCompact');
  const toggleTrail = document.getElementById('toggleTrail');

  let showTrail = true;
  let srcW = 1280, srcH = 720;
  let hasCursor = false;
  let curX = 0, curY = 0, startX = 0, startY = 0, targetX = 0, targetY = 0;
  let moveStart = 0, moveDur = 180;
  let trail = [];
  let ripples = [];
  let toastTimer = 0;

  toggleCompact.addEventListener('click', () => {
    const c = document.body.classList.toggle('compact');
    toggleCompact.textContent = c ? '展开' : '精简';
    resizeCanvas();
  });
  toggleTrail.addEventListener('click', () => {
    showTrail = !showTrail;
    toggleTrail.style.opacity = showTrail ? '1' : '0.5';
  });

  function resizeCanvas() {
    const r = stage.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(r.width * dpr));
    canvas.height = Math.max(1, Math.round(r.height * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  window.addEventListener('resize', resizeCanvas);
  resizeCanvas();

  function showToast(text) {
    if (!text) return;
    toast.textContent = text;
    toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove('show'), 2200);
  }

  function addEventRow(ev) {
    if (ev.kind === 'move' && !ev.label) return;
    const el = document.createElement('div');
    el.className = 'ev ' + ev.kind;
    const d = new Date(ev.ts || Date.now());
    const tm = d.toTimeString().slice(0, 8);
    el.innerHTML = '<div class=""top""><span class=""kind""></span><span></span></div>' +
                   (ev.label ? '<div class=""lbl""></div>' : '');
    el.querySelector('.kind').textContent = ev.kind + ' (' + Math.round(ev.x) + ',' + Math.round(ev.y) + ')';
    el.querySelector('.top span:last-child').textContent = tm;
    if (ev.label) el.querySelector('.lbl').textContent = ev.label;
    eventsEl.prepend(el);
    while (eventsEl.children.length > 80) eventsEl.removeChild(eventsEl.lastChild);
  }

  function onEvent(ev) {
    const now = performance.now();
    const isPos = ev.kind === 'move' || ev.kind === 'click' || ev.kind === 'rightclick' || ev.kind === 'doubleclick';
    if (isPos) {
      if (!hasCursor) {
        hasCursor = true;
        curX = startX = targetX = ev.x;
        curY = startY = targetY = ev.y;
      } else {
        startX = curX;
        startY = curY;
        targetX = ev.x;
        targetY = ev.y;
      }
      moveStart = now;
      const dist = Math.hypot(targetX - startX, targetY - startY);
      moveDur = Math.max(80, Math.min(320, dist * 0.45));
    }
    if (ev.kind === 'click' || ev.kind === 'rightclick' || ev.kind === 'doubleclick') {
      ripples.push({ x: ev.x, y: ev.y, t: now });
    }
    if (ev.label) {
      showToast(ev.kind + '  ' + ev.label);
    } else if (ev.kind !== 'move') {
      showToast(ev.kind + '  ' + Math.round(ev.x) + ', ' + Math.round(ev.y));
    }
    addEventRow(ev);
  }

  async function pollState() {
    try {
      const res = await fetch('/api/state' + qs, { cache: 'no-store' });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const s = await res.json();
      srcW = s.sourceWidth || srcW;
      srcH = s.sourceHeight || srcH;
      const live = s.lastFrameAgeMs >= 0 && s.lastFrameAgeMs < 3000;
      dot.classList.toggle('live', live);
      title.textContent = s.source === 'desktop' ? '独立桌面' : ('会话 ' + s.sessionId);
      meta.textContent = (s.outputWidth || 0) + 'x' + (s.outputHeight || 0) + '  ' + (s.fps || 0).toFixed(1) + ' fps';
      if (!hasCursor && s.hasCursor) {
        onEvent({ kind: 'move', x: s.cursorX, y: s.cursorY, label: '', ts: Date.now() });
      }
    } catch {
      dot.classList.remove('live');
      meta.textContent = '已断开';
    }
  }
  pollState();
  setInterval(pollState, 1000);

  let reconnectTimer = 0;
  img.addEventListener('error', () => {
    dot.classList.remove('live');
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(() => {
      img.src = '/stream.mjpg' + qs + (qs ? '&' : '?') + 'r=' + Date.now();
    }, 1000);
  });

  const es = new EventSource('/api/events' + qs);
  es.onmessage = (m) => {
    try { onEvent(JSON.parse(m.data)); } catch {}
  };

  function draw() {
    const now = performance.now();
    const rw = stage.clientWidth;
    const rh = stage.clientHeight;
    ctx.clearRect(0, 0, rw, rh);

    if (showTrail && srcW > 0 && srcH > 0) {
      const ir = img.getBoundingClientRect();
      const sr = stage.getBoundingClientRect();
      if (ir.width > 4 && ir.height > 4) {
        const ox = ir.left - sr.left;
        const oy = ir.top - sr.top;
        const sx = ir.width / srcW;
        const sy = ir.height / srcH;

        if (hasCursor) {
          const p = Math.min(1, Math.max(0, (now - moveStart) / moveDur));
          const e = 1 - Math.pow(1 - p, 3);
          curX = startX + (targetX - startX) * e;
          curY = startY + (targetY - startY) * e;
          const last = trail[trail.length - 1];
          if (!last || Math.abs(last.x - curX) + Math.abs(last.y - curY) > 1.5) {
            trail.push({ x: curX, y: curY, t: now });
          }
          while (trail.length > 0 && (now - trail[0].t > 2000 || trail.length > 90)) {
            trail.shift();
          }
          for (let i = 1; i < trail.length; i++) {
            const a = Math.max(0, 1 - (now - trail[i].t) / 2000);
            ctx.strokeStyle = 'rgba(74,163,255,' + (a * 0.85).toFixed(3) + ')';
            ctx.lineWidth = 1.5 + a * 2.0;
            ctx.beginPath();
            ctx.moveTo(ox + trail[i - 1].x * sx, oy + trail[i - 1].y * sy);
            ctx.lineTo(ox + trail[i].x * sx, oy + trail[i].y * sy);
            ctx.stroke();
          }
        }

        ripples = ripples.filter((rp) => now - rp.t < 850);
        for (const rp of ripples) {
          const ratio = (now - rp.t) / 850;
          const rad = 5 + ratio * 24;
          ctx.strokeStyle = 'rgba(255,168,52,' + ((1 - ratio) * 0.92).toFixed(3) + ')';
          ctx.lineWidth = 2.4;
          ctx.beginPath();
          ctx.arc(ox + rp.x * sx, oy + rp.y * sy, rad, 0, Math.PI * 2);
          ctx.stroke();
        }

        if (hasCursor) {
          const cx = ox + curX * sx;
          const cy = oy + curY * sy;
          ctx.fillStyle = '#4aa3ff';
          ctx.strokeStyle = '#ffffff';
          ctx.lineWidth = 1.8;
          ctx.beginPath();
          ctx.arc(cx, cy, 5, 0, Math.PI * 2);
          ctx.fill();
          ctx.stroke();
        }
      }
    }
    requestAnimationFrame(draw);
  }
  requestAnimationFrame(draw);
})();
</script>
</body>
</html>";
        }
    }
}
