/* Equistar · Live overview.
 *
 * The shell is built once and patched in place from server-sent snapshots
 * (pushed as soon as new data lands, up to 4/s). Nothing reloads, nothing
 * re-renders wholesale.
 */
'use strict';

const COLORS = {
  up: '#2cc8ad', down: '#e0457f', upTxt: '#6fe3c9', downTxt: '#ff8fb1',
  amber: '#f2ca86', blue: '#93baf3', grid: '#22312a', axis: '#6f8478', text: '#9db0a4',
  ink: '#edf4ee', panel: '#151f1a', level: '#8aa093',
};
const TF = { '1m': 60, '5m': 300, '15m': 900, '1h': 3600 };
const CARDS = [
  ['SPX', 'SPX CASH'], ['SPY', 'SPY · ES'], ['QQQ', 'QQQ · NQ'], ['IWM', 'IWM · RTY'], ['VIX', 'VIX'],
];
const SECTOR_METRICS = {
  open: { key: 'from_open_pct', label: 'From open' },
  gap: { key: 'gap_pct', label: 'Gap' },
  prev: { key: 'from_prev_pct', label: 'From prev close' },
};

const state = {
  instrument: 'SPY', tf: '5m', order: 'weight', metric: 'prev', exchange: 'nyse',
  snap: null, error: null, built: false, offset: 0,
  sectorNodes: new Map(), calendarKey: null, lastPrices: {},
  chartGeo: null, hover: null, internalsGeo: {}, internalsHover: {}, lastTicks: {},
};

const $ = (id) => document.getElementById(id);
const main = $('dashboard');

/* ------------------------------------------------------------------ format */
const fmt = (n, k = 2) =>
  Number.isFinite(n) ? n.toLocaleString('en-US', { minimumFractionDigits: k, maximumFractionDigits: k }) : '—';
const signed = (n, k = 2, unit = '') =>
  Number.isFinite(n) ? `${n > 0 ? '+' : n < 0 ? '−' : ''}${Math.abs(n).toFixed(k)}${unit}` : '—';
const tone = (n) => (Number.isFinite(n) ? (n < 0 ? 'neg' : n > 0 ? 'pos' : '') : '');
const pct = (n, k = 2) => `<span class="${tone(n)}">${signed(n, k, '%')}</span>`;
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const etFmt = (opts) => new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour12: false, ...opts });
const HM = etFmt({ hour: '2-digit', minute: '2-digit' });
const HMS = etFmt({ hour: '2-digit', minute: '2-digit', second: '2-digit' });
const DAY = etFmt({ weekday: 'short', month: 'short', day: 'numeric' });
const DAYKEY = etFmt({ year: 'numeric', month: '2-digit', day: '2-digit' });
const SHORTDAY = etFmt({ month: 'short', day: 'numeric' });
const hm = (sec) => HM.format(new Date(sec * 1000));
const compact = (n) => {
  if (!Number.isFinite(n)) return '—';
  const a = Math.abs(n);
  if (a >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (a >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  return String(Math.round(n));
};
const serverNow = () => Date.now() / 1000 + state.offset;

/* ------------------------------------------------------------------ header */
function paintHeader() {
  $('clock').textContent = `${HMS.format(new Date(serverNow() * 1000))} ET`;
  const s = state.snap;
  const pill = $('feed-state');
  let label = 'CONNECTING';
  let live = false;
  let lagText = '';
  if (s) {
    const session = s.session?.state;
    const feed = (s.feeds || [])[0] || {};
    const lag = s.last_tick ? Math.max(serverNow() - s.last_tick, 0) : null;
    if (session === 'open') {
      if (feed.replaying) label = 'SYNCING';
      else if (s.live && lag != null && lag < 15) { label = 'LIVE'; live = true; }
      else if (s.live) label = 'LIVE · QUIET';
      else label = s.lag_minutes == null ? 'WAITING' : `DELAYED ${Math.round(s.lag_minutes)}m`;
      if (lag != null && s.live) lagText = `last trade ${lag < 60 ? `${lag.toFixed(1)}s` : `${Math.round(lag / 60)}m`} ago`;
    } else if (session === 'pre') label = 'PRE-MARKET';
    else if (session === 'post') label = 'AFTER HOURS';
    else label = s.is_today ? 'CLOSED' : 'LAST SESSION';
    const u = s.usage || {};
    $('usage').textContent = `· ${u.requests || 0} historical requests · ${((u.bytes || 0) / 1e6).toFixed(1)} MB · ~$${(u.cost || 0).toFixed(3)} today`;
  }
  if (state.error) label = 'RECONNECTING';
  $('feed-label').textContent = label;
  pill.className = `pill${live && !state.error ? ' live' : ''}`;
  $('lag').textContent = lagText;
  paintCountdown();
  paintMarketClock();
  paintMiniHeader(label, live && !state.error);
}

/* ------------------------------------------------------------------- shell */
function cardMarkup(key, label) {
  return `<div class="card" id="card-${key}">
    <span class="ticker"><span id="card-${key}-label">${esc(label)}</span></span>
    <b class="num" id="card-${key}-price">—</b>
    <div class="chg" id="card-${key}-chg">Waiting for the feed</div>
    <div class="sub" id="card-${key}-sub"></div>
    <canvas class="spark" id="card-${key}-spark" aria-hidden="true"></canvas></div>`;
}

const btn = (key, value, text, pressed) =>
  `<button data-key="${key}" data-value="${value}" aria-pressed="${pressed}">${text}</button>`;

function buildShell() {
  main.innerHTML = `
    <div id="banner" class="banner" hidden></div>
    <div class="overview-head">
      <div>
        <h1>Live market overview</h1>
        <p class="intro">Benchmarks, participation and sector leadership since the U.S. cash open.</p>
      </div>
      <section class="panel mclock" id="mclock" aria-label="Market open and close countdown">
        <div class="top">
          <h2 id="mc-phase">Market clock</h2>
          <button type="button" id="mc-sound" class="mc-sound" aria-pressed="false"
            title="Sound alerts: opening / closing bell and 60 · 15 · 5 · 1-minute warnings">🔕 Sound</button>
        </div>
        <div class="mc-main">
          <b class="mc-count" id="mc-count" aria-live="off">--:--</b>
          <span class="mc-to" id="mc-to">—</span>
        </div>
        <div class="mc-track" id="mc-track" aria-hidden="true"><i class="mc-fill" id="mc-fill"></i><span id="mc-marks"></span></div>
        <small class="mc-meta" id="mc-meta">Waiting for the exchange clock</small>
      </section>
      <section class="panel sentiment" id="sentiment" tabindex="0" aria-label="Overall SPX sentiment"
        aria-describedby="sent-meta">
        <div class="top"><h2>Overall SPX sentiment</h2><strong id="sent-score" class="sent-score">—</strong></div>
        <div class="scale" id="sent-scale" role="meter" aria-valuemin="-100" aria-valuemax="100" aria-label="Sentiment score">
          <i class="z1"></i><i class="z2"></i><i class="z3"></i><i class="z4"></i><i class="z5"></i>
          <b id="sent-marker" hidden></b>
        </div>
        <div class="ends"><span>−100 bearish</span><span>0</span><span>+100 bullish</span></div>
        <small class="sent-meta" id="sent-meta">Waiting for market data</small>
      </section>
    </div>
    <div class="strip">
      ${CARDS.map(([k, l]) => cardMarkup(k, l)).join('')}
      <div class="card" id="card-TICK">
        <span class="ticker"><span title="Issues whose last trade was an uptick minus those on a downtick (TradingView USI:TICK / USI:TICKQ)">TICK</span><span id="mtick-badge"></span></span>
        <div class="tick-split">
          ${['ny', 'nq'].map((k) => `<div class="tick-side">
            <span class="tick-ex">${k === 'ny' ? 'NYSE' : 'NASDAQ'}</span>
            <b class="tick-val" id="mtick-${k}">—</b>
            <div class="tick-gauge" aria-hidden="true"><i class="tick-band" id="mtick-${k}-band"></i><i class="tick-zero"></i><i class="tick-mark" id="mtick-${k}-mark"></i></div>
            <span class="tick-hl" id="mtick-${k}-hl">H — · L —</span>
          </div>`).join('')}
        </div>
        <div class="sub" id="mtick-sub"></div>
      </div>
      <div class="card"><span class="ticker"><span>NEXT US EVENT</span><span id="event-impact"></span></span>
        <b class="num" id="event-time">—</b>
        <div class="chg" id="event-count">—</div>
        <div class="sub" id="event-title">Economic calendar loading</div></div>
    </div>

    <div class="grid">
      <section class="panel" aria-label="Cash-session candlestick chart">
        <div class="top"><h2 id="chart-title">SPY · cash session</h2>
          <div class="controls">
            ${['SPY', 'QQQ', 'IWM'].map((k) => btn('instrument', k, k, state.instrument === k)).join('')}
            <span class="sep"></span>
            ${Object.keys(TF).map((k) => btn('tf', k, k, state.tf === k)).join('')}
          </div>
        </div>
        <div class="ohlc" id="ohlc"></div>
        <div class="chart-wrap" id="chart-wrap">
          <canvas id="price" role="img" aria-label="Candlestick chart since the cash open"></canvas>
          <canvas id="price-overlay" aria-hidden="true"></canvas>
        </div>
        <p class="empty" id="chart-empty" hidden>Waiting for EQUS.MINI bars for this instrument.</p>
        <div class="legend">
          <span><i style="border-color:${COLORS.blue}"></i>Session VWAP</span>
          <span><i class="dash" style="border-color:${COLORS.amber}"></i><span id="or-legend">Opening range</span></span>
          <span><i class="dash" style="border-color:${COLORS.level}"></i>Prior high / low / close (official)</span>
          <span>Hollow = up candle · filled = down candle</span>
        </div>
      </section>

      <section class="panel" aria-label="Sector heatmap">
        <div class="top"><h2>Sector heatmap</h2>
          <div class="controls">
            <span class="lbl">Order</span>
            ${btn('order', 'weight', 'Weight', state.order === 'weight')}
            ${btn('order', 'perf', 'Performance', state.order === 'perf')}
            <span class="sep"></span>
            <span class="lbl">Bar</span>
            ${Object.entries(SECTOR_METRICS).map(([k, m]) => btn('metric', k, m.label, state.metric === k)).join('')}
          </div>
        </div>
        <p class="sub-note" id="sectors-sub">S&amp;P 500 sector weights</p>
        <div class="sector-scroll">
        <table>
          <thead><tr>
            <th scope="col">Sector</th><th scope="col">Wt %</th>
            <th scope="col" id="bar-head">Bar</th>
            <th scope="col">From open</th><th scope="col">Gap</th><th scope="col">From prev close</th>
            <th scope="col" title="Selected metric minus SPY">vs SPY</th>
            <th scope="col" title="Weight × change from prior close, in basis points of the S&P 500">Contrib</th>
          </tr></thead>
          <tbody id="sectors-body"></tbody>
        </table></div>
        <p class="empty" id="sectors-empty">Waiting for the sector feed.</p>
      </section>
    </div>

    <div class="grid">
      <section class="panel" aria-label="Market internals">
        <div class="top"><h2>Market internals <small id="internals-state"></small></h2>
          <div class="controls">${btn('exchange', 'nyse', 'NYSE', true)}${btn('exchange', 'nasdaq', 'Nasdaq', false)}</div></div>
        <div class="trio">
          <div><small>Net advance–decline</small>
            <div class="val" id="add-val">—</div>
            <div class="mini"><canvas id="add-line" role="img" aria-label="Net advance–decline trend"></canvas></div>
            <small id="add-sub">—</small></div>
          <div><small>Up / down volume share</small>
            <div class="val vol-pair" id="vol-val">—</div>
            <div class="mini"><canvas id="vol-line" role="img" aria-label="Up and down volume share per 5 minutes"></canvas></div>
            <small id="vol-sub">—</small></div>
          <div><small>TICK</small>
            <div class="val" id="tick-val">—</div>
            <div class="mini"><canvas id="tick-line" role="img" aria-label="TICK trend"></canvas></div>
            <small id="tick-sub">—</small></div>
        </div>
      </section>

      <section class="panel" aria-label="U.S. economic calendar">
        <div class="top"><h2>U.S. economic calendar</h2><small id="cal-source">ET</small></div>
        <div class="cal-scroll">
          <table class="calendar">
            <thead><tr><th scope="col">Time</th><th scope="col" style="text-align:left">Event</th><th scope="col">Impact</th><th scope="col">Fcst</th><th scope="col">Prev</th></tr></thead>
            <tbody id="cal-body"></tbody>
          </table>
        </div>
        <p class="empty" id="cal-empty" hidden>No U.S. events scheduled for the rest of this week.</p>
      </section>
    </div>
    <div class="tags" id="tags"></div>
    <div class="tip" id="tip" hidden></div>`;

  main.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-key]');
    if (!button) return;
    const { key, value } = button.dataset;
    state[key] = value;
    document.querySelectorAll(`button[data-key="${key}"]`).forEach((b) => {
      b.setAttribute('aria-pressed', String(b.dataset.value === value));
    });
    state.hover = null;
    if (state.snap) paint(state.snap);
  });

  const overlay = $('price-overlay');
  overlay.addEventListener('mousemove', (e) => {
    const r = overlay.getBoundingClientRect();
    state.hover = { x: e.clientX - r.left, y: e.clientY - r.top };
    drawCrosshair();
  });
  overlay.addEventListener('mouseleave', () => { state.hover = null; drawCrosshair(); });

  ['add', 'vol', 'tick'].forEach((name) => {
    const c = $(`${name}-line`);
    c.addEventListener('mousemove', (e) => lineTip(name, e));
    c.addEventListener('mouseleave', () => {
      hideTip();
      const geo = state.internalsGeo[name];
      state.internalsHover[name] = null;
      if (geo) drawLine(name, geo.points, geo.session);
    });
  });
  const gauge = $('sentiment');
  const showBreakdown = () => {
    const html = sentimentBreakdown(state.snap?.sentiment);
    if (!html) return;
    const r = gauge.getBoundingClientRect();
    showTip(html, r.left, r.bottom + 12);
    const tip = $('tip');   // below the panel, right-aligned with it
    tip.style.top = `${r.bottom + 6}px`;
    tip.style.left = `${Math.max(8, r.right - tip.offsetWidth)}px`;
  };
  gauge.addEventListener('mouseenter', showBreakdown);
  gauge.addEventListener('focus', showBreakdown);
  gauge.addEventListener('mouseleave', hideTip);
  gauge.addEventListener('blur', hideTip);
  $('mc-sound').addEventListener('click', () => sound.toggle());
  sound.paintButton();
  state.built = true;
}

/* ------------------------------------------------------------------- tooltip */
function showTip(html, x, y) {
  const tip = $('tip');
  tip.innerHTML = html;
  tip.hidden = false;
  const w = tip.offsetWidth, h = tip.offsetHeight;
  tip.style.left = `${Math.min(x + 14, window.innerWidth - w - 8)}px`;
  tip.style.top = `${Math.max(y - h - 10, 8)}px`;
}
function hideTip() { $('tip').hidden = true; }

/* -------------------------------------------------------------------- canvas */
function setupCanvas(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || !h) return null;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
  }
  const c = canvas.getContext('2d');
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.clearRect(0, 0, w, h);
  return { c, w, h };
}

function niceStep(span, target = 5) {
  const raw = span / target;
  const p = 10 ** Math.floor(Math.log10(raw));
  const n = raw / p;
  return (n < 1.5 ? 1 : n < 3 ? 2 : n < 7 ? 5 : 10) * p;
}

function roundRect(c, x, y, w, h, r) {
  const rr = Math.max(0, Math.min(r, Math.abs(w) / 2, Math.abs(h) / 2));
  c.beginPath();
  c.roundRect ? c.roundRect(x, y, w, h, rr) : c.rect(x, y, w, h);
}

/* ------------------------------------------------------------------- cards */
function sparkline(canvas, points, color) {
  const g = setupCanvas(canvas);
  if (!g || !points || points.length < 2) return;
  const { c, w, h } = g;
  const vals = points.map((p) => p[1]);
  const lo = Math.min(...vals), hi = Math.max(...vals);
  const y = (v) => 3 + ((hi - v) / ((hi - lo) || 1)) * (h - 6);
  c.strokeStyle = color; c.lineWidth = 1.5; c.lineJoin = 'round';
  c.beginPath();
  points.forEach((p, i) => {
    const x = (i / (points.length - 1)) * w;
    if (i === 0) c.moveTo(x, y(p[1])); else c.lineTo(x, y(p[1]));
  });
  c.stroke();
}

function flash(el, dir) {
  el.classList.remove('flash-up', 'flash-down');
  void el.offsetWidth; // restart the animation
  el.classList.add(dir > 0 ? 'flash-up' : 'flash-down');
}

function paintCards(snap) {
  const b = snap.benchmarks || {};
  CARDS.forEach(([key, label]) => {
    const d = b[key] || { price: null };
    const card = $(`card-${key}`);
    const priceEl = $(`card-${key}-price`);
    const prev = state.lastPrices[key];
    priceEl.textContent = Number.isFinite(d.price) ? fmt(d.price) : '—';
    if (Number.isFinite(prev) && Number.isFinite(d.price) && d.price !== prev) flash(card, d.price - prev);
    state.lastPrices[key] = d.price;

    $(`card-${key}-label`).textContent = d.label || label;

    const chg = $(`card-${key}-chg`);
    const sub = $(`card-${key}-sub`);
    if (!Number.isFinite(d.price)) {
      chg.textContent = d.computed ? 'Calculating…' : 'Waiting for the feed';
      sub.textContent = d.note || '';
    } else {
      chg.innerHTML = Number.isFinite(d.change)
        ? `<span class="${tone(d.change)}">${signed(d.change, 2)}</span> · ${pct(d.from_prev_pct)} <small>vs prev close</small>`
        : '<small>prior close pending</small>';
      if (key === 'VIX') {
        sub.textContent = `Prev ${fmt(d.prev_close)}${d.terms ? ` · ${d.terms}` : ''} · Cboe method`;
      } else if (key === 'SPX') {
        sub.textContent = `Prev ${fmt(d.prev_close)} · ${d.note || 'implied from SPX options'}`;
        sub.title = 'Put-call parity on the nearest-expiry SPX options; tracks the cash index to within about a point';
      } else {
        sub.textContent = `O ${fmt(d.open)} · H ${fmt(d.high)} · L ${fmt(d.low)} · gap ${signed(d.gap_pct, 2, '%')}`;
      }
    }
    const color = key === 'VIX'
      ? COLORS.blue
      : ((d.change ?? 0) >= 0 ? COLORS.up : COLORS.down);
    sparkline($(`card-${key}-spark`), d.points, color);
  });
}

function paintCountdown() {
  const s = state.snap;
  const ev = s?.calendar?.next;
  if (!ev || !$('event-count')) return;
  const secs = Math.round(new Date(ev.time).getTime() / 1000 - serverNow());
  let text;
  if (secs <= 0) text = 'released';
  else {
    const d = Math.floor(secs / 86400), h = Math.floor((secs % 86400) / 3600);
    const m = Math.floor((secs % 3600) / 60), sec = secs % 60;
    text = d ? `in ${d}d ${h}h ${m}m` : h ? `in ${h}h ${m}m` : `in ${m}m ${String(sec).padStart(2, '0')}s`;
  }
  $('event-count').textContent = text;
}

function paintEvent(snap) {
  const ev = snap.calendar?.next;
  if (!ev) {
    $('event-time').textContent = '—';
    $('event-count').textContent = '—';
    $('event-title').textContent = snap.calendar?.error ? 'Calendar unavailable' : 'No more U.S. events this week';
    $('event-impact').innerHTML = '';
    return;
  }
  const t = new Date(ev.time);
  $('event-time').textContent = `${HM.format(t)} ET`;
  $('event-title').textContent = `${DAY.format(t)} · ${ev.title}`;
  $('event-title').title = ev.title;
  $('event-impact').innerHTML = `<span class="impact ${esc(ev.impact)}"></span>${esc(ev.impact)}`;
  paintCountdown();
}

/* ------------------------------------------------------------ market clock */
/* Countdown to the opening bell (live MM:SS in the final hour) and to the close
   (power hour), on exchange time from the server (holidays / early closes come
   from the backend). Alerts fire only on a real-time crossing, never on page
   load, and at most once each. Sound is synthesised (no files) with WebAudio. */
const SOUND_KEY = 'equistar.sound';
const sound = {
  ctx: null,
  on: (() => { try { return localStorage.getItem(SOUND_KEY) === 'on'; } catch { return false; } })(),
  ready() { return Boolean(this.ctx && this.ctx.state === 'running'); },
  unlock() {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return false;
    if (!this.ctx) this.ctx = new AC();
    if (this.ctx.state === 'suspended') this.ctx.resume().then(() => this.paintButton()).catch(() => {});
    return true;
  },
  toggle() {
    this.on = !this.on;
    try { localStorage.setItem(SOUND_KEY, this.on ? 'on' : 'off'); } catch { /* private mode */ }
    if (this.on && this.unlock()) setTimeout(() => this.play('soft'), 60);   // confirmation chime
    this.paintButton();
  },
  paintButton() {
    const b = $('mc-sound');
    if (!b) return;
    const armed = this.on && this.ready();
    b.textContent = !this.on ? '🔕 Sound' : armed ? '🔔 Sound' : '🔔 Click to arm';
    b.title = !this.on ? 'Sound alerts off: click to enable (opening / closing bell, 60 · 15 · 5 · 1-minute warnings)'
      : armed ? 'Sound alerts on: click to mute' : 'The browser needs one click on the page before it can play sound';
    b.setAttribute('aria-pressed', String(this.on));
  },
  tone(freq, start, dur, gain, type = 'sine') {
    const c = this.ctx, o = c.createOscillator(), g = c.createGain();
    o.type = type; o.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, start);
    g.gain.exponentialRampToValueAtTime(gain, start + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, start + dur);
    o.connect(g).connect(c.destination);
    o.start(start); o.stop(start + dur + 0.05);
  },
  play(kind) {
    if (!this.on || !this.ready()) return;
    const t = this.ctx.currentTime + 0.02;
    if (kind === 'bell') {                                // opening / closing bell: three strikes
      [0, 0.5, 1.0].forEach((d) => { this.tone(1318.5, t + d, 1.3, 0.22, 'triangle'); this.tone(659.3, t + d, 1.3, 0.09); });
    } else if (kind === 'warn') {                         // countdown warning: two-tone chime
      this.tone(880, t, 0.35, 0.18); this.tone(660, t + 0.3, 0.55, 0.18);
    } else {
      this.tone(784, t, 0.45, 0.14);                      // soft notice
    }
  },
};
// a saved "on" needs one user gesture after a reload before the browser allows audio
document.addEventListener('pointerdown', () => { if (sound.on) sound.unlock(); }, { once: true });

const pad2 = (n) => String(n).padStart(2, '0');
const fmtCount = (s) => {                                  // H:MM:SS / MM:SS
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  return h ? `${h}:${pad2(m)}:${pad2(x)}` : `${pad2(m)}:${pad2(x)}`;
};
const fmtLong = (s) => {                                   // 2d 4h · 13h 05m
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d ? `${d}d ${h}h` : `${h}h ${pad2(m)}m`;
};

function clockAlerts(mk) {
  const O = mk.open_ts, C = mk.close_ts;
  return [
    [O - 3600, 'warn', 'Market opens in 60 minutes'],
    [O - 900, 'warn', '15 minutes to the opening bell'],
    [O - 300, 'warn', '5 minutes to the open'],
    [O - 60, 'warn', '1 minute to the open'],
    [O, 'bell', 'Opening bell · cash session open'],
    [O + 1800, 'soft', 'Opening range complete (first 30 min)'],
    [C - 3600, 'warn', 'Power hour · 60 minutes to the close'],
    [C - 900, 'warn', '15 minutes to the close'],
    [C - 600, 'soft', 'Closing imbalances (MOC) publish now'],
    [C - 300, 'warn', '5 minutes to the close'],
    [C - 60, 'warn', '1 minute to the close'],
    [C, 'bell', 'Closing bell · session closed'],
  ];
}

function fireClockAlert(kind, text, now) {
  state.clockAlert = { text, until: now + 15 };
  sound.play(kind);
  const box = $('mclock');
  box.classList.remove('alerting'); void box.offsetWidth;   // restart the flash
  box.classList.add('alerting');
}

function paintMarketClock() {
  const mk = state.snap?.market;
  const box = $('mclock');
  if (!mk || !box || !Number.isFinite(mk.open_ts)) return;
  const now = serverNow();
  const O = mk.open_ts, C = mk.close_ts;

  // alerts: real-time crossings only (the previous session is kept so the closing
  // bell is not lost when the server rolls "market" over to the next day)
  if (state.clockMk?.day !== mk.day) { state.clockPrevMk = state.clockMk; state.clockMk = mk; }
  const prev = state.clockPrev;
  state.clockPrev = now;
  state.clockFired = state.clockFired || new Set();
  if (prev != null && now > prev && now - prev < 30) {
    [mk, state.clockPrevMk].filter(Boolean).flatMap(clockAlerts).forEach(([t, kind, text]) => {
      if (prev < t && t <= now && !state.clockFired.has(t)) { state.clockFired.add(t); fireClockAlert(kind, text, now); }
    });
  }

  const sameDay = DAYKEY.format(new Date(O * 1000)) === DAYKEY.format(new Date(now * 1000));
  const marks = (list) => list.map(([p, label]) => `<b style="left:${(p * 100).toFixed(2)}%" title="${label}"></b>`).join('');
  let phase, tone, count, to, fill, markKey, markHtml, meta;
  if (now < O - 3600) {                                    // overnight / weekend / holiday
    phase = sameDay ? 'Pre-market' : 'Market closed';
    tone = 'calm';
    count = fmtLong(O - now);
    to = `to the open · ${sameDay ? 'today' : DAY.format(new Date(O * 1000))} ${hm(O)} ET`;
    const P = mk.prev_close_ts;
    fill = P && O > P ? (now - P) / (O - P) : 0;
    markKey = 'overnight'; markHtml = '';
    meta = `Live countdown + alerts from ${hm(O - 3600)} ET`;
  } else if (now < O) {                                    // final hour before the open
    const left = O - now;
    phase = 'Opening bell';
    tone = left <= 300 ? 'hot' : left <= 900 ? 'warn' : 'soon';
    count = fmtCount(left);
    to = `to the open (${hm(O)} ET)`;
    fill = (now - (O - 3600)) / 3600;
    markKey = 'pre'; markHtml = marks([[0.75, '15 min to open'], [55 / 60, '5 min to open']]);
    meta = 'Alerts at 60 · 15 · 5 · 1 min';
  } else if (now < C - 3600) {                             // regular session
    const tod = Number(HM.format(new Date(now * 1000)).replace(':', ''));   // HHMM, ET
    phase = now < O + 1800 ? 'Opening range' : tod < 1130 ? 'Morning session' : tod < 1330 ? 'Midday' : 'Afternoon';
    tone = 'open';
    count = fmtCount(C - now);
    to = `to the close (${hm(C)} ET)`;
    fill = (now - O) / (C - O);
    const span = C - O;
    markKey = `day${O}`;
    markHtml = marks([[1800 / span, `Opening range ends ${hm(O + 1800)}`], [(span - 3600) / span, `Power hour ${hm(C - 3600)}`],
      [(span - 600) / span, `MOC imbalances ${hm(C - 600)}`]]);
    meta = now < O + 1800 ? `Opening range ends ${hm(O + 1800)} ET`
      : `Power hour starts ${hm(C - 3600)} ET${mk.early_close ? ' · early close today' : ''}`;
  } else if (now < C) {                                    // power hour / closing cross
    const left = C - now;
    phase = now >= C - 600 ? 'Closing cross' : 'Power hour';
    tone = left <= 300 ? 'hot' : 'warn';
    count = fmtCount(left);
    to = `to the close (${hm(C)} ET)`;
    fill = (now - (C - 3600)) / 3600;
    markKey = 'ph'; markHtml = marks([[50 / 60, `MOC imbalances ${hm(C - 600)}`], [55 / 60, '5 min to close']]);
    meta = now < C - 600 ? `MOC imbalances publish ${hm(C - 600)} ET` : 'Closing auction · imbalances out';
  } else {
    phase = 'Market closed'; tone = 'calm'; count = '--:--'; to = 'session ended'; fill = 1;
    markKey = 'closed'; markHtml = ''; meta = 'Loading the next session…';
  }
  const alert = state.clockAlert && now < state.clockAlert.until ? state.clockAlert.text : null;
  $('mc-phase').textContent = phase;
  $('mc-count').textContent = count;
  $('mc-to').textContent = to;
  $('mc-fill').style.width = `${(Math.max(0, Math.min(1, fill)) * 100).toFixed(2)}%`;
  if (state.clockMarks !== markKey) { $('mc-marks').innerHTML = markHtml; state.clockMarks = markKey; }
  const metaEl = $('mc-meta');
  metaEl.textContent = alert ? `🔔 ${alert}` : meta;
  metaEl.classList.toggle('alert', Boolean(alert));
  box.dataset.tone = tone;
}

/* --------------------------------------------------------------- sentiment */
const sentTone = (score) => (score >= 25 ? 'pos' : score <= -25 ? 'neg' : 'amber');

function sentimentBreakdown(s) {
  if (!s || !Array.isArray(s.components)) return '';
  const rows = s.components.map((c) => `<tr>
      <td>${esc(c.name)}</td><td>${Math.round(c.weight)}%</td>
      <td class="${tone(c.score)}">${signed(c.score, 0)}</td>
      <td class="${tone(c.contribution)}">${signed(c.contribution, 1)}</td>
      <td class="d">${esc(c.detail)}</td></tr>`).join('');
  return `<table class="tip-table"><thead><tr><th>Component</th><th>Weight</th><th>Score</th><th>Pts</th><th>Inputs</th></tr></thead>
    <tbody>${rows}</tbody></table>
    <small>Score = Σ component × weight · each component −100…+100 · coverage ${s.coverage ?? 0}%</small>`;
}

function paintSentiment(snap) {
  const s = snap.sentiment;
  const scoreEl = $('sent-score');
  const marker = $('sent-marker');
  const meta = $('sent-meta');
  const scale = $('sent-scale');
  if (!s || !Number.isFinite(s.score)) {
    scoreEl.textContent = s?.label === 'Insufficient data' ? 'Insufficient data' : '—';
    scoreEl.className = 'sent-score';
    marker.hidden = true;
    scale.removeAttribute('aria-valuenow');
    meta.textContent = s ? `Coverage ${s.coverage ?? 0}% · waiting for inputs` : 'Waiting for market data';
    return;
  }
  scoreEl.textContent = `${signed(s.score, 0)} ${s.label}`;
  scoreEl.className = `sent-score ${sentTone(s.score)}`;
  marker.hidden = false;
  marker.style.left = `${(Math.max(-100, Math.min(100, s.score)) + 100) / 2}%`;
  scale.setAttribute('aria-valuenow', String(s.score));
  scale.setAttribute('aria-valuetext', `${signed(s.score, 0)} ${s.label}`);
  const change = Number.isFinite(s.change_5m)
    ? `<span class="${tone(s.change_5m)}">${signed(s.change_5m, 0)} pts</span> over 5 min`
    : '5-min change pending';
  const when = snap.is_today ? '' : ` · ${esc(SHORTDAY.format(new Date(`${snap.day}T12:00:00Z`)))} close`;
  meta.innerHTML = `${change} · ${s.coverage}% coverage${when}`;
  const tip = $('tip');
  const gauge = $('sentiment');
  if (!tip.hidden && (gauge.matches(':hover') || document.activeElement === gauge)) {
    tip.innerHTML = sentimentBreakdown(s);   // keep an open breakdown live
  }
}

/* --------------------------------------------------------- TICK NYSE | NQ */
/* Signed integer with thousands separators: +1,204 / −87 / 0. */
const sInt = (n) => (Number.isFinite(n)
  ? `${n > 0 ? '+' : n < 0 ? '−' : ''}${Math.abs(Math.round(n)).toLocaleString('en-US')}` : '—');
const toned = (n) => `<span class="${tone(n)}">${sInt(n)}</span>`;

function flashValue(el, key, value, live) {
  const prev = state.lastTicks[key];
  if (live && Number.isFinite(prev) && Number.isFinite(value) && prev !== value) {
    el.classList.remove('flash-up', 'flash-down');
    void el.offsetWidth;                           // restart the flash animation
    el.classList.add(value > prev ? 'flash-up' : 'flash-down');
  }
  state.lastTicks[key] = value;
}

/* Range gauge: centre = 0, ends = ±scale (at least ±1,200 so the ±1,000 extreme
   marks are always on it); faint band = session low..high, marker = current. */
function paintTickGauge(key, d) {
  const band = $(`mtick-${key}-band`), mark = $(`mtick-${key}-mark`), hl = $(`mtick-${key}-hl`);
  if (!d || !Number.isFinite(d.tick)) {
    band.style.width = '0'; mark.style.display = 'none'; hl.textContent = 'H — · L —';
    return;
  }
  const hi = Number.isFinite(d.tick_high) ? d.tick_high : d.tick;
  const lo = Number.isFinite(d.tick_low) ? d.tick_low : d.tick;
  const scale = Math.max(1200, Math.ceil(Math.max(Math.abs(hi), Math.abs(lo), Math.abs(d.tick)) / 100) * 100);
  const pos = (v) => 50 + (Math.max(-scale, Math.min(scale, v)) / scale) * 50;
  band.style.left = `${pos(lo)}%`;
  band.style.width = `${pos(hi) - pos(lo)}%`;
  mark.style.display = '';
  mark.style.left = `${pos(d.tick)}%`;
  mark.className = `tick-mark ${d.tick > 0 ? 'pos' : d.tick < 0 ? 'neg' : ''}`;
  hl.innerHTML = `H ${toned(d.tick_high)} · L ${toned(d.tick_low)}`;
}

function paintMarketTick(snap) {
  const i = snap.internals;
  const ny = i?.nyse, nq = i?.nasdaq;
  const card = $('card-TICK');
  const nyEl = $('mtick-ny'), nqEl = $('mtick-nq');
  const sub = $('mtick-sub'), badge = $('mtick-badge');
  if (!ny || !nq || !Number.isFinite(ny.tick)) {
    nyEl.textContent = '—'; nqEl.textContent = '—';
    badge.innerHTML = '';
    ['ny', 'nq'].forEach((k) => paintTickGauge(k, null));
    const u = i?.universe;
    sub.textContent = i?.status === 'error' ? 'Feed reconnecting'
      : `Waiting for the cash session${u ? ` · ${(u.nyse + u.nasdaq).toLocaleString('en-US')} issues` : ''}`;
    card.title = i?.message || '';
    state.lastTicks = {};
    return;
  }
  flashValue(nyEl, 'ny', ny.tick, i.live);
  flashValue(nqEl, 'nq', nq.tick, i.live);
  nyEl.innerHTML = toned(ny.tick);
  nqEl.innerHTML = toned(nq.tick);
  badge.innerHTML = i.replaying ? '<span class="badge">SYNC</span>' : '';   // only while rebuilding
  paintTickGauge('ny', ny);
  paintTickGauge('nq', nq);
  sub.innerHTML = `5-min avg ${toned(ny.tick_avg)} <span class="faint">|</span> ${toned(nq.tick_avg)}`
    + (snap.is_today ? '' : ` · ${snap.day} close`);
  const u = i.universe || {};
  card.title = [
    'TICK = issues whose last trade was an uptick − issues whose last trade was a downtick',
    `NYSE-listed: ${(u.nyse || 0).toLocaleString('en-US')} issues · Nasdaq-listed: ${(u.nasdaq || 0).toLocaleString('en-US')} issues`,
    `5-min average: NYSE ${sInt(ny.tick_avg)} · Nasdaq ${sInt(nq.tick_avg)}`,
    `Upticks / downticks: NYSE ${sInt(ny.upticks)} / ${sInt(ny.downticks)} · Nasdaq ${sInt(nq.upticks)} / ${sInt(nq.downticks)}`,
    `First trade vs ${i.reference || 'pre-market price'} · consolidated tape, 1-second bars`,
  ].join('\n');
}

/* ------------------------------------------------------------- aggregation */
function bucketStart(ts, openTs, tf) { return openTs + Math.floor((ts - openTs) / tf) * tf; }

function aggregateCandles(chart, openTs, tf) {
  const bars = [];
  let cur = null;
  for (const [t, o, h, l, c, v] of chart.candles || []) {
    const b = bucketStart(t, openTs, tf);
    if (!cur || cur.t !== b) {
      cur = { t: b, o, h, l, c, v };
      bars.push(cur);
    } else {
      cur.h = Math.max(cur.h, h); cur.l = Math.min(cur.l, l); cur.c = c; cur.v += v;
    }
  }
  const vwap = new Map();
  for (const [t, v] of chart.vwap || []) vwap.set(bucketStart(t, openTs, tf), v); // last in bucket wins
  return { bars, vwap };
}

/* ------------------------------------------------------------------- chart */
function drawChart(snap) {
  const chart = snap.charts?.[state.instrument];
  const canvas = $('price');
  const empty = $('chart-empty');
  $('chart-title').textContent = `${state.instrument} · cash session ${snap.is_today ? '' : `(${snap.day})`}`;
  empty.hidden = Boolean(chart);
  $('chart-wrap').style.display = chart ? 'block' : 'none';
  if (!chart) { state.chartGeo = null; return; }
  $('or-legend').textContent = `Opening range (${chart.or_minutes || 30}m)`;
  const g = setupCanvas(canvas);
  if (!g) return;
  const { c, w, h } = g;

  const tf = TF[state.tf];
  const openTs = snap.session.start_ts, endTs = snap.session.end_ts;
  const { bars, vwap } = aggregateCandles(chart, openTs, tf);
  const slots = Math.ceil((endTs - openTs) / tf);
  const m = { l: 6, r: 70, t: 10, b: 22 };
  const inner = w - m.l - m.r;
  const volH = Math.round((h - m.t - m.b) * 0.18);
  const priceH = h - m.t - m.b - volH - 8;
  const slotW = inner / slots;
  const xOf = (t) => m.l + ((t - openTs) / tf + 0.5) * slotW;

  // y range: candles + VWAP; levels only when reasonably close
  let lo = Infinity, hi = -Infinity;
  bars.forEach((b) => { lo = Math.min(lo, b.l); hi = Math.max(hi, b.h); });
  vwap.forEach((v) => { lo = Math.min(lo, v); hi = Math.max(hi, v); });
  const span0 = (hi - lo) || hi * 0.002 || 1;
  const levels = [
    ['PDH', chart.prev_high, COLORS.level], ['PDL', chart.prev_low, COLORS.level],
    ['PDC', chart.prev_close, COLORS.level],
    ['ORH', chart.or_high, COLORS.amber], ['ORL', chart.or_low, COLORS.amber],
  ].filter(([, v]) => Number.isFinite(v));
  const offscreen = [];
  levels.forEach(([name, v, col]) => {
    if (v >= lo - span0 * 0.6 && v <= hi + span0 * 0.6) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
    else offscreen.push([name, v, col]);
  });
  const pad = ((hi - lo) || 1) * 0.06;
  lo -= pad; hi += pad;
  const yOf = (v) => m.t + ((hi - v) / (hi - lo)) * priceH;
  const volTop = m.t + priceH + 8;
  const vmax = Math.max(1, ...bars.map((b) => b.v));
  const vy = (v) => volTop + volH - (v / vmax) * volH;

  c.font = '11px ui-monospace, Consolas, monospace';
  c.textBaseline = 'middle';
  // grid + price axis
  const step = niceStep(hi - lo);
  const decimals = step < 0.1 ? 3 : step < 1 ? 2 : 2;
  for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) {
    const y = Math.round(yOf(v)) + 0.5;
    c.strokeStyle = COLORS.grid; c.lineWidth = 1;
    c.beginPath(); c.moveTo(m.l, y); c.lineTo(w - m.r, y); c.stroke();
    c.fillStyle = COLORS.text; c.fillText(fmt(v, decimals), w - m.r + 8, y);
  }
  // time axis: 09:30 then each full hour
  c.textBaseline = 'alphabetic';
  const marks = [openTs];
  const firstHour = Math.ceil((openTs + 1) / 3600) * 3600;
  for (let t = firstHour; t <= endTs; t += 3600) marks.push(t);
  marks.forEach((t) => {
    const x = m.l + ((t - openTs) / (endTs - openTs)) * inner;
    c.strokeStyle = COLORS.grid;
    c.beginPath(); c.moveTo(Math.round(x) + 0.5, m.t); c.lineTo(Math.round(x) + 0.5, volTop + volH); c.stroke();
    c.fillStyle = COLORS.text;
    const label = hm(t);
    const tw = c.measureText(label).width;
    c.fillText(label, Math.min(Math.max(x - tw / 2, m.l), w - m.r - tw), h - 6);
  });

  // reference levels
  const tags = [];
  levels.forEach(([name, v, col]) => {
    if (offscreen.some((o) => o[0] === name)) return;
    const y = Math.round(yOf(v)) + 0.5;
    c.strokeStyle = col; c.lineWidth = 1; c.setLineDash(name === 'PDC' ? [2, 3] : [5, 4]);
    c.beginPath(); c.moveTo(m.l, y); c.lineTo(w - m.r, y); c.stroke();
    c.setLineDash([]);
    tags.push([name, v, y, col]);
  });

  // volume
  bars.forEach((b) => {
    const x = xOf(b.t);
    const bw = Math.max(1, slotW * 0.7);
    c.fillStyle = b.c >= b.o ? 'rgba(44,200,173,.38)' : 'rgba(224,69,127,.38)';
    c.fillRect(x - bw / 2, vy(b.v), bw, volTop + volH - vy(b.v));
  });

  // candles: hollow up, filled down (secondary encoding beyond colour)
  const bodyW = Math.max(1, Math.min(slotW * 0.72, 14));
  bars.forEach((b) => {
    const x = Math.round(xOf(b.t)) + 0.5;
    const up = b.c >= b.o;
    const col = up ? COLORS.up : COLORS.down;
    c.strokeStyle = col; c.lineWidth = 1;
    c.beginPath(); c.moveTo(x, yOf(b.h)); c.lineTo(x, yOf(b.l)); c.stroke();
    const top = yOf(Math.max(b.o, b.c)), bot = yOf(Math.min(b.o, b.c));
    const bh = Math.max(1, bot - top);
    if (up && bodyW >= 4) {
      c.fillStyle = COLORS.panel;
      c.fillRect(x - bodyW / 2, top, bodyW, bh);
      c.strokeRect(Math.round(x - bodyW / 2) + 0.5, Math.round(top) + 0.5, Math.round(bodyW) - 1, Math.max(1, Math.round(bh) - 1));
    } else {
      c.fillStyle = col;
      c.fillRect(x - bodyW / 2, top, bodyW, bh);
    }
  });

  // VWAP
  if (vwap.size > 1) {
    c.strokeStyle = COLORS.blue; c.lineWidth = 1.6; c.lineJoin = 'round';
    c.beginPath();
    let first = true;
    [...vwap.entries()].sort((a, b) => a[0] - b[0]).forEach(([t, v]) => {
      const x = xOf(t), y = yOf(v);
      if (first) { c.moveTo(x, y); first = false; } else c.lineTo(x, y);
    });
    c.stroke();
  }

  // right-axis tags: levels, then last price on top
  c.textBaseline = 'middle';
  const tag = (text, y, bg, fg) => {
    const tw = c.measureText(text).width + 10;
    roundRect(c, w - m.r + 2, y - 8, Math.min(tw, m.r - 4), 16, 3);
    c.fillStyle = bg; c.fill();
    c.fillStyle = fg; c.fillText(text, w - m.r + 7, y);
  };
  // level names sit inside the plot, just above their line (axis stays clean)
  c.textBaseline = 'alphabetic';
  tags.forEach(([name, v, y, col]) => {
    const text = `${name} ${fmt(v)}`;
    const tw = c.measureText(text).width;
    c.fillStyle = 'rgba(21,31,26,.85)';
    c.fillRect(w - m.r - tw - 10, y - 14, tw + 6, 12);
    c.fillStyle = col;
    c.fillText(text, w - m.r - tw - 7, y - 4);
  });
  c.textBaseline = 'middle';
  offscreen.forEach(([name, v, col]) => {
    const above = v > hi;
    const y = above ? m.t + 8 : m.t + priceH - 8;
    c.fillStyle = col;
    c.fillText(`${above ? '▲' : '▼'} ${name} ${fmt(v)}`, m.l + 6, y);
  });
  const last = bars[bars.length - 1];
  if (last) {
    const y = Math.round(yOf(last.c)) + 0.5;
    const col = last.c >= (chart.prev_close ?? last.o) ? COLORS.up : COLORS.down;
    c.strokeStyle = col; c.setLineDash([1, 2]);
    c.beginPath(); c.moveTo(m.l, y); c.lineTo(w - m.r, y); c.stroke(); c.setLineDash([]);
    tag(fmt(last.c), y, col, '#08110d');
  }

  state.chartGeo = { m, w, h, slotW, openTs, tf, bars, vwap, yOf, lo, hi, priceH, inner, chart };
  paintOhlc(null);
  drawCrosshair();
}

function paintOhlc(bar) {
  const geo = state.chartGeo;
  const el = $('ohlc');
  if (!geo || !geo.bars.length) { el.innerHTML = ''; return; }
  const b = bar || geo.bars[geo.bars.length - 1];
  const chg = b.c - b.o;
  const vw = geo.vwap.get(b.t);
  el.innerHTML = `<span>${hm(b.t)} ET · ${state.tf}</span>
    <span>O <b>${fmt(b.o)}</b></span><span>H <b>${fmt(b.h)}</b></span>
    <span>L <b>${fmt(b.l)}</b></span><span>C <b class="${tone(chg)}">${fmt(b.c)}</b></span>
    <span class="${tone(chg)}">${signed(chg, 2)} (${signed((chg / b.o) * 100, 2, '%')})</span>
    <span>Vol <b>${compact(b.v)}</b></span>${Number.isFinite(vw) ? `<span>VWAP <b>${fmt(vw)}</b></span>` : ''}`;
}

function drawCrosshair() {
  const overlay = $('price-overlay');
  const g = setupCanvas(overlay);
  const geo = state.chartGeo;
  if (!g || !geo) return;
  const { c, w } = g;
  const hv = state.hover;
  if (!hv || hv.x < geo.m.l || hv.x > w - geo.m.r) { paintOhlc(null); return; }
  const slot = Math.floor((hv.x - geo.m.l) / geo.slotW);
  const t = geo.openTs + slot * geo.tf;
  const bar = geo.bars.find((b) => b.t === t);
  const x = Math.round(geo.m.l + (slot + 0.5) * geo.slotW) + 0.5;
  c.strokeStyle = 'rgba(237,244,238,.35)'; c.lineWidth = 1; c.setLineDash([3, 3]);
  c.beginPath(); c.moveTo(x, geo.m.t); c.lineTo(x, geo.h - geo.m.b); c.stroke();
  if (hv.y >= geo.m.t && hv.y <= geo.m.t + geo.priceH) {
    const y = Math.round(hv.y) + 0.5;
    c.beginPath(); c.moveTo(geo.m.l, y); c.lineTo(w - geo.m.r, y); c.stroke();
    const price = geo.hi - ((hv.y - geo.m.t) / geo.priceH) * (geo.hi - geo.lo);
    c.setLineDash([]);
    c.font = '11px ui-monospace, Consolas, monospace'; c.textBaseline = 'middle';
    roundRect(c, w - geo.m.r + 2, y - 8, geo.m.r - 4, 16, 3);
    c.fillStyle = '#2b3d34'; c.fill();
    c.fillStyle = COLORS.ink; c.fillText(fmt(price), w - geo.m.r + 7, y);
  }
  c.setLineDash([]);
  c.font = '11px ui-monospace, Consolas, monospace'; c.textBaseline = 'middle';
  const label = hm(t);
  const tw = c.measureText(label).width + 10;
  roundRect(c, Math.min(Math.max(x - tw / 2, 0), w - tw), geo.h - 17, tw, 15, 3);
  c.fillStyle = '#2b3d34'; c.fill();
  c.fillStyle = COLORS.ink; c.fillText(label, Math.min(Math.max(x - tw / 2, 0), w - tw) + 5, geo.h - 9.5);
  paintOhlc(bar || null);
}

/* --------------------------------------------------------------- internals */
/* Series columns: [ts, ADD.NY, UVOL.NY, TICK.NY, ADD.NQ, UVOL.NQ, TICK.NQ]. */
const EXCHANGE = { nyse: { label: 'NYSE', col: 1 }, nasdaq: { label: 'Nasdaq', col: 4 } };
const INTERNAL_LINES = {
  add: { offset: 0, base: 0, fmt: (v) => sInt(v) },
  // balance chart: columns grow up from 50/50 when buyers lead, down when sellers lead
  vol: { offset: 1, base: 50, balance: true, fmt: (v) => `${v.toFixed(1)}%` },
  tick: { offset: 2, base: 0, fmt: (v) => sInt(v) },
};

const INTERNAL_BAR = 300;   // seconds per column: 5-minute bars aligned to 09:30

/* Minute rows -> 5-minute bars [start, close, high, low]; the close is the value
   at the end of the bar (the latest minute in it, so the last bar is live). */
function fiveMinute(points) {
  const bars = new Map();
  points.forEach(([t, v]) => {
    const start = Math.floor(t / INTERNAL_BAR) * INTERNAL_BAR;
    const b = bars.get(start);
    if (!b) bars.set(start, [start, v, v, v, t]);
    else {
      if (t >= b[4]) { b[1] = v; b[4] = t; }
      b[2] = Math.max(b[2], v); b[3] = Math.min(b[3], v);
    }
  });
  return [...bars.values()].sort((a, b) => a[0] - b[0]).map((b) => b.slice(0, 4));
}

/* Column chart: one 5-minute column per slot on a fixed 09:30–close axis, drawn
   from the reference level (0 for ADD / TICK, 50 % for up-volume share): above it
   green, below it pink. Value scale on the right, hourly time labels below; the
   live (last) column is full colour, the hovered one is highlighted. */
function drawLine(name, points, session, hoverIdx = null) {
  const spec = INTERNAL_LINES[name];
  const g = setupCanvas($(`${name}-line`));
  state.internalsGeo[name] = null;
  if (!g) return;
  const { c, w, h } = g;
  const m = { l: 2, r: spec.balance ? 46 : 38, t: 8, b: 18 };
  const plotH = h - m.t - m.b, innerW = w - m.l - m.r;
  // time axis: the whole session, so columns keep their width and position all day
  const t0 = session?.start_ts ?? points[0]?.[0];
  const tEnd = session?.end_ts ?? (points.length ? points[points.length - 1][0] + INTERNAL_BAR : null);
  if (!Number.isFinite(t0) || !Number.isFinite(tEnd) || tEnd <= t0) {
    c.strokeStyle = COLORS.grid; c.lineWidth = 1;
    c.beginPath(); c.moveTo(m.l, h / 2 + 0.5); c.lineTo(w - m.r, h / 2 + 0.5); c.stroke();
    return;
  }
  const slots = Math.max(Math.ceil((tEnd - t0) / INTERNAL_BAR), 1);
  const t1 = t0 + slots * INTERNAL_BAR;
  const x = (t) => m.l + ((t - t0) / (t1 - t0)) * innerW;
  // value axis: nice round steps that always include the reference level
  let lo, hi, stepV;
  if (spec.balance) {
    // symmetric around 50/50, zoomed to the day's range (at least ±10 pts) so a
    // few points of swing in the session share are clearly visible
    const dev = Math.max(...points.map((p) => Math.abs(p[1] - 50)), 0);
    const span = Math.max(10, Math.ceil((dev * 1.15) / 10) * 10);   // whole-number, symmetric labels
    lo = 50 - span; hi = 50 + span; stepV = span / 2;
  } else {
    const values = points.map((p) => p[1]).concat(spec.base);
    lo = Math.min(...values); hi = Math.max(...values);
    const pad = Math.max(hi - lo, 1) * 0.08; lo -= pad; hi += pad;
    stepV = niceStep(hi - lo, 4);
    lo = Math.floor(lo / stepV) * stepV; hi = Math.ceil(hi / stepV) * stepV;
  }
  const y = (v) => m.t + ((hi - v) / (hi - lo)) * plotH;
  c.font = '10px ui-monospace, Consolas, monospace'; c.textBaseline = 'middle';
  for (let v = lo; v <= hi + stepV / 2; v += stepV) {
    const yy = Math.round(y(v)) + 0.5;
    c.strokeStyle = COLORS.grid; c.lineWidth = 1;
    c.beginPath(); c.moveTo(m.l, yy); c.lineTo(w - m.r, yy); c.stroke();
    let label = sInt(v);
    if (spec.balance) {                              // trader terms: who holds the volume
      const r = Math.round(v);
      label = r === 50 ? '50/50' : r > 50 ? `${r}% up` : `${100 - r}% dn`;
      c.fillStyle = r === 50 ? COLORS.text : r > 50 ? COLORS.upTxt : COLORS.downTxt;
    } else {
      c.fillStyle = COLORS.axis;
    }
    c.fillText(label, w - m.r + 5, yy);
  }
  // hourly time labels
  c.textBaseline = 'alphabetic'; c.textAlign = 'center';
  for (let t = Math.ceil(t0 / 3600) * 3600; t <= t1; t += 3600) {
    const xx = x(t);
    if (xx < m.l + 12 || xx > w - m.r - 10) continue;
    c.strokeStyle = COLORS.grid; c.beginPath(); c.moveTo(Math.round(xx) + 0.5, m.t); c.lineTo(Math.round(xx) + 0.5, m.t + plotH); c.stroke();
    c.fillStyle = COLORS.axis; c.fillText(hm(t), xx, h - 4);
  }
  c.textAlign = 'left';
  // columns
  const slotW = innerW / slots;
  const gap = slotW >= 5 ? Math.max(1, Math.round(slotW * 0.18)) : slotW >= 3 ? 1 : 0;
  const baseY = Math.round(y(spec.base));
  const radius = slotW >= 5 ? 1.5 : 0;
  points.forEach(([t, v], i) => {
    const left = Math.round(x(t)), right = Math.round(x(t + INTERNAL_BAR));  // whole pixels
    const top = Math.round(y(v));
    const bw = Math.max(right - left - gap, 1), bh = Math.max(Math.abs(baseY - top), 1);
    const upBar = v >= spec.base;
    const last = i === points.length - 1, hovered = i === hoverIdx;
    c.globalAlpha = hovered || last ? 1 : 0.78;
    c.fillStyle = upBar ? COLORS.up : COLORS.down;
    if (radius) {                                    // rounded outer end of the column
      const yTop = upBar ? baseY - bh : baseY;
      roundRect(c, left, yTop, bw, bh, Math.min(radius, bh / 2));
      c.fill();
      c.fillRect(left, upBar ? baseY - Math.min(radius, bh) : baseY, bw, Math.min(radius, bh));
    } else {
      c.fillRect(left, Math.min(baseY, top), bw, bh);
    }
    if (hovered) {
      c.globalAlpha = 1; c.strokeStyle = COLORS.ink; c.lineWidth = 1;
      c.strokeRect(left - 0.5, Math.min(baseY, top) - 0.5, bw + 1, bh + 1);
    }
  });
  c.globalAlpha = 1;
  // reference level
  c.setLineDash([4, 4]); c.strokeStyle = COLORS.level; c.lineWidth = 1;
  c.beginPath(); c.moveTo(m.l, baseY + 0.5); c.lineTo(w - m.r, baseY + 0.5); c.stroke();
  c.setLineDash([]);
  state.internalsGeo[name] = { points, session, x, t0, t1, w, m };
}

function lineTip(name, e) {
  const geo = state.internalsGeo[name];
  if (!geo || !geo.points.length) return;
  const r = e.currentTarget.getBoundingClientRect();
  // 5-minute column under the pointer (each column spans [t, t + 300))
  const t = geo.t0 + ((e.clientX - r.left - geo.m.l) / (geo.w - geo.m.l - geo.m.r)) * (geo.t1 - geo.t0)
    - INTERNAL_BAR / 2;
  let idx = 0;
  geo.points.forEach((p, i) => { if (Math.abs(p[0] - t) < Math.abs(geo.points[idx][0] - t)) idx = i; });
  const best = geo.points[idx];
  if (state.internalsHover[name] !== idx) {          // highlight the hovered column
    state.internalsHover[name] = idx;
    drawLine(name, geo.points, geo.session, idx);
  }
  const spec = INTERNAL_LINES[name];
  const cls = (v) => (name === 'vol' ? (v >= 50 ? 'pos' : 'neg') : tone(v));
  const [start, close, high, low] = best;
  if (spec.balance) {                                // up / down share at the bar's close
    const lead = close - (100 - close);              // points by which up leads down
    const prev = idx > 0 ? geo.points[idx - 1][1] : null;
    const move = prev == null ? '' : `<br><small>vs prior bar</small> <span class="${tone(close - prev)}">${signed(close - prev, 1)} pts up-share</span>`;
    showTip(`<small>${hm(start)}–${hm(start + INTERNAL_BAR)} ET</small><br>`
      + `Up <b class="pos">${spec.fmt(close)}</b> · Down <b class="neg">${spec.fmt(100 - close)}</b>`
      + `<br>${lead >= 0 ? '<span class="pos">Buyers</span>' : '<span class="neg">Sellers</span>'} lead by ${Math.abs(lead).toFixed(1)} pts${move}`,
    e.clientX, e.clientY);
    return;
  }
  showTip(`<small>${hm(start)}–${hm(start + INTERNAL_BAR)} ET</small><br>`
    + `${{ add: 'ADD', vol: 'Up volume', tick: 'TICK' }[name]} <b class="${cls(close)}">${spec.fmt(close)}</b>`
    + `<br><small>H</small> <span class="${cls(high)}">${spec.fmt(high)}</span>`
    + ` <small>L</small> <span class="${cls(low)}">${spec.fmt(low)}</span>`,
  e.clientX, e.clientY);
}

function paintInternals(snap) {
  const i = snap.internals;
  const ex = EXCHANGE[state.exchange] || EXCHANGE.nyse;
  const d = i?.[state.exchange];
  const note = $('internals-state');
  if (!i || !d) {
    ['add', 'vol', 'tick'].forEach((n) => {
      $(`${n}-val`).textContent = '—'; $(`${n}-sub`).textContent = '—'; drawLine(n, []);
    });
    note.textContent = i?.status === 'error' ? '· feed reconnecting' : '· waiting for the cash session';
    return;
  }
  const issues = (i.universe || {})[state.exchange];
  note.textContent = i.replaying ? '· rebuilding the session…'
    : `· ${ex.label}${issues ? ` · ${issues.toLocaleString('en-US')} issues` : ''}${i.live ? '' : ' · last values'}`;
  $('add-val').innerHTML = toned(d.add);
  $('add-sub').textContent = Number.isFinite(d.advancers)
    ? `${d.advancers.toLocaleString('en-US')} adv · ${d.decliners.toLocaleString('en-US')} dec · ${d.unchanged.toLocaleString('en-US')} flat`
    : 'vs prior close';
  const up = d.up_volume_pct;
  if (Number.isFinite(up)) {
    const down = Number.isFinite(d.down_volume_pct) ? d.down_volume_pct : 100 - up;
    const lead = up >= down ? 'up' : 'down';           // the side in control is boxed
    $('vol-val').innerHTML = `<span class="vshare pos${lead === 'up' ? ' lead' : ''}"><small>UP</small>${up.toFixed(1)}%</span>`
      + `<span class="vshare neg${lead === 'down' ? ' lead' : ''}"><small>DOWN</small>${down.toFixed(1)}%</span>`;
    const gapPts = Math.abs(up - down);
    // momentum: change of the up-volume share over the last 30 minutes of the series
    const col = ex.col + 1;
    const hist = (i.series || []).filter((r) => Number.isFinite(r[col]));
    let momentum = '';
    if (hist.length > 1) {
      const lastTs = hist[hist.length - 1][0];
      const past = [...hist].reverse().find((r) => r[0] <= lastTs - 1800);
      if (past) {
        const chg = hist[hist.length - 1][col] - past[col];
        momentum = Math.abs(chg) < 0.05 ? ' · steady over 30 min'
          : ` · <span class="${tone(chg)}">${signed(chg, 1)}</span> up-share in 30 min`;
      }
    }
    $('vol-sub').innerHTML = (gapPts < 0.05 ? 'Volume evenly split'
      : `<span class="${lead === 'up' ? 'pos' : 'neg'}">${lead === 'up' ? 'Buyers' : 'Sellers'}</span> lead by ${gapPts.toFixed(1)} pts`)
      + momentum;
  } else {
    $('vol-val').textContent = '—';
    $('vol-sub').textContent = '—';
  }
  $('tick-val').innerHTML = toned(d.tick);
  $('tick-sub').innerHTML = `5-min avg ${Number.isFinite(d.tick_avg) ? toned(d.tick_avg) : '—'}`
    + (Number.isFinite(d.tick_high) ? ` · H ${toned(d.tick_high)} · L ${toned(d.tick_low)}` : '');
  const rows = i.series || [];
  Object.entries(INTERNAL_LINES).forEach(([name, spec]) => {
    const col = ex.col + spec.offset;
    drawLine(name, fiveMinute(rows.filter((r) => Number.isFinite(r[col])).map((r) => [r[0], r[col]])),
      snap.session, state.internalsHover[name]);
  });
}

/* ------------------------------------------------------------------ sectors */
function sectorRow(ticker, name) {
  const tr = document.createElement('tr');
  tr.innerHTML = `<td><strong>${esc(ticker)}</strong> <small>${esc(name)}</small></td>
    <td class="wt"></td>
    <td><div class="sector-track" aria-hidden="true"><i></i></div></td>
    <td class="heat open"></td><td class="heat gap"></td><td class="heat prev"></td>
    <td class="vs"></td><td class="contrib"></td>`;
  return {
    tr, bar: tr.querySelector('.sector-track i'), wt: tr.querySelector('.wt'),
    open: tr.querySelector('.open'), gap: tr.querySelector('.gap'), prev: tr.querySelector('.prev'),
    vs: tr.querySelector('.vs'), contrib: tr.querySelector('.contrib'),
  };
}

const heatBg = (v, scale) => {
  if (!Number.isFinite(v) || !scale) return 'transparent';
  const a = Math.min(Math.abs(v) / scale, 1) * 0.32;
  return v >= 0 ? `rgba(44,200,173,${a.toFixed(3)})` : `rgba(224,69,127,${a.toFixed(3)})`;
};

function paintSectors(snap) {
  const body = $('sectors-body');
  const rows = snap.sectors || [];
  const meta = snap.sector_meta || {};
  $('sectors-empty').hidden = rows.length > 0;
  if (!rows.length) { body.innerHTML = ''; state.sectorNodes.clear(); return; }

  const metric = SECTOR_METRICS[state.metric];
  const key = metric.key;
  $('bar-head').textContent = `▮ ${metric.label}`;
  const scaleOf = (k) => Math.max(0.25, ...rows.map((r) => Math.abs(r[k] ?? 0)));
  const scales = { from_open_pct: scaleOf('from_open_pct'), gap_pct: scaleOf('gap_pct'), from_prev_pct: scaleOf('from_prev_pct') };
  const barScale = Math.ceil(scales[key] * 10) / 10;
  const spyVal = meta.spy?.[key];
  const totalContrib = rows.reduce((s, r) => s + (r.contribution_bps ?? 0), 0);
  $('sectors-sub').textContent =
    `${(meta.top4 || []).join(' + ')} = ${fmt(meta.top4_weight, 1)}% of the S&P 500 · weights: ${meta.weights_source || '—'}${meta.weights_as_of ? `, ${meta.weights_as_of}` : ''}`
    + ` · bar scale ±${barScale.toFixed(1)}% · sector contribution ${signed(totalContrib, 0, ' bps')}`;

  rows.forEach((r) => {
    let node = state.sectorNodes.get(r.ticker);
    if (!node) { node = sectorRow(r.ticker, r.name); state.sectorNodes.set(r.ticker, node); }
    const v = r[key];
    const width = Number.isFinite(v) ? Math.min((Math.abs(v) / barScale) * 50, 50) : 0;
    node.bar.style.left = `${(v ?? 0) < 0 ? 50 - width : 50}%`;
    node.bar.style.width = `${width}%`;
    node.bar.className = tone(v);
    node.wt.textContent = Number.isFinite(r.weight) ? r.weight.toFixed(1) : '—';
    node.open.innerHTML = pct(r.from_open_pct);
    node.gap.innerHTML = pct(r.gap_pct);
    node.prev.innerHTML = pct(r.from_prev_pct);
    node.open.style.background = heatBg(r.from_open_pct, scales.from_open_pct);
    node.gap.style.background = heatBg(r.gap_pct, scales.gap_pct);
    node.prev.style.background = heatBg(r.from_prev_pct, scales.from_prev_pct);
    const rel = Number.isFinite(v) && Number.isFinite(spyVal) ? (v - spyVal) * 100 : null;
    node.vs.innerHTML = `<span class="${tone(rel)}">${signed(rel, 0, ' bps')}</span>`;
    node.contrib.innerHTML = `<span class="${tone(r.contribution_bps)}">${signed(r.contribution_bps, 1)}</span>`;
    node.tr.title = r.open_exact ? '' : 'Open estimated from the first available bar';
  });

  const ordered = [...rows];
  if (state.order === 'perf') ordered.sort((a, b) => (b[key] ?? -1e9) - (a[key] ?? -1e9));
  const top4 = new Set(meta.top4 || []);
  ordered.forEach((r, idx) => {
    const node = state.sectorNodes.get(r.ticker);
    node.tr.classList.toggle('top4-end', state.order === 'weight' && idx === 3 && top4.has(r.ticker));
    body.appendChild(node.tr);
  });
}

/* ----------------------------------------------------------------- calendar */
function paintCalendar(snap) {
  const cal = snap.calendar || {};
  const events = cal.upcoming || [];
  const nextTime = cal.next?.time;
  const key = JSON.stringify([events, nextTime]);
  $('cal-source').textContent = cal.source || 'ET';
  if (key === state.calendarKey) return;
  state.calendarKey = key;
  const body = $('cal-body');
  $('cal-empty').hidden = events.length > 0;
  let lastDay = null;
  const todayKey = DAYKEY.format(new Date(serverNow() * 1000));
  body.innerHTML = events.map((e) => {
    const t = new Date(e.time);
    const dk = DAYKEY.format(t);
    let head = '';
    if (dk !== lastDay) {
      lastDay = dk;
      head = `<tr class="day"><td colspan="5">${dk === todayKey ? 'TODAY · ' : ''}${esc(DAY.format(t).toUpperCase())}</td></tr>`;
    }
    const cls = e.released ? 'released' : (e.time === nextTime ? 'next' : '');
    return `${head}<tr class="${cls}">
      <td>${HM.format(t)}</td>
      <td class="title">${esc(e.title)}${e.released ? ' <small>· released</small>' : ''}</td>
      <td><span class="impact ${esc(e.impact)}"></span>${esc(e.impact)}</td>
      <td>${esc(e.forecast || '—')}</td><td>${esc(e.previous || '—')}</td></tr>`;
  }).join('');
}

/* --------------------------------------------------------------------- tags */
function paintTags(snap) {
  const tags = (snap.feeds || []).map((f) => {
    const src = f.source ? ` · ${f.source}` : '';
    const p = f.pipeline;
    const pipe = p && p.received
      ? ` · queue ${p.depth} · ${p.latency_ms < 1 ? '<1' : Math.round(p.latency_ms)} ms · ${Math.round(p.rate_per_s)}/s`
      : '';
    const title = p ? `${f.message || ''} — processed ${p.processed}, peak queue ${p.max_depth}, peak delay ${p.peak_latency_ms} ms` : (f.message || '');
    return `<span title="${esc(title)}">● ${esc(f.label)} · ${esc(f.status)}${esc(src)}${esc(pipe)}</span>`;
  });
  const s = snap.session || {};
  tags.push(`<span>Session ${esc(s.label || '—')}${snap.as_of ? ` · last bar ${esc(snap.as_of)} ET` : ''}</span>`);
  tags.push(`<span>Prior session: ${snap.reference === 'official' ? 'official EQUS.SUMMARY' : snap.reference === 'derived' ? 'derived from EQUS.MINI (official pending)' : 'pending'}</span>`);
  if (snap.rates) tags.push(`<span>Risk-free ${Number(snap.rates.r30).toFixed(2)}% · ${esc(snap.rates.source)}</span>`);
  if (Number.isFinite(snap.viewers)) tags.push(`<span>${snap.viewers} viewer${snap.viewers === 1 ? '' : 's'}</span>`);
  $('tags').innerHTML = tags.join('');
}

/* ---------------------------------------------------------- mini dashboard */
/* A small always-on-top window (Document Picture-in-Picture on Chrome / Edge;
   a regular pop-up elsewhere) with SPX sentiment, TICK, VIX and implied SPX.
   It computes nothing: every value is the snapshot the main page just painted;
   the one-line hints only translate those values into words for new traders. */
const MINI_SIZE = { width: 360, height: 372 };
const MINI_CSS = `
body.mini-body{margin:0;background:var(--bg);font-size:13px;overflow:hidden}
.mini-wrap{padding:10px 12px;display:flex;flex-direction:column;gap:8px;height:100vh;box-sizing:border-box}
.mini-head{display:flex;align-items:center;gap:8px;font:11px ui-monospace,Consolas,monospace}
.mini-brand{font:700 11px system-ui,"Segoe UI",sans-serif;letter-spacing:.08em;color:var(--muted);flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mini-head .pill{padding:3px 8px;font-size:10.5px}
.mini-clock{color:var(--txt)}
.mini-cap{font-size:10px;letter-spacing:.08em;color:var(--faint);font-weight:600;text-transform:uppercase}
.mini-sent{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:9px 11px}
.mini-row{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.mini-score{font-size:17px;font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}
.mini-sent .scale{margin:7px 0 4px}
.mini-hint{display:block;font-size:11px;color:var(--muted);margin-top:3px;line-height:1.35}
.mini-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;flex:1}
.mini-tile{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:8px 10px;display:flex;flex-direction:column;gap:1px;min-width:0}
.mini-tile b{font-size:20px;font-weight:700;font-variant-numeric:tabular-nums;line-height:1.15}
.mini-tile small{font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mini-foot{font-size:10px;color:var(--faint);text-align:center}`;
const mini = { win: null, doc: null };
const mq = (id) => mini.doc?.getElementById(id);

function miniMarkup() {
  return `<div class="mini-wrap">
    <div class="mini-head"><span class="mini-brand">EQUISTAR · MARKET PULSE</span>
      <span class="pill" id="m-pill"><i></i><span id="m-label">—</span></span><span class="mini-clock" id="m-clock">—</span></div>
    <section class="mini-sent" id="m-sent">
      <div class="mini-row"><span class="mini-cap">SPX sentiment</span><b class="mini-score" id="m-score">—</b></div>
      <div class="scale"><i class="z1"></i><i class="z2"></i><i class="z3"></i><i class="z4"></i><i class="z5"></i><b id="m-marker" hidden></b></div>
      <div class="ends"><span>−100 bearish</span><span>0</span><span>+100 bullish</span></div>
      <small class="mini-hint" id="m-sent-hint">Waiting for market data</small>
    </section>
    <div class="mini-grid">
      <div class="mini-tile" id="m-spx-tile"><span class="mini-cap">SPX · implied</span><b id="m-spx">—</b><small id="m-spx-chg"></small><small class="mini-hint" id="m-spx-hint"></small></div>
      <div class="mini-tile" id="m-vix-tile"><span class="mini-cap">VIX · fear gauge</span><b id="m-vix">—</b><small id="m-vix-chg"></small><small class="mini-hint" id="m-vix-hint"></small></div>
      <div class="mini-tile" id="m-tny-tile"><span class="mini-cap">TICK · NYSE</span><b id="m-tny">—</b><small id="m-tny-avg"></small><small class="mini-hint" id="m-tny-hint"></small></div>
      <div class="mini-tile" id="m-tnq-tile"><span class="mini-cap">TICK · Nasdaq</span><b id="m-tnq">—</b><small id="m-tnq-avg"></small><small class="mini-hint" id="m-tnq-hint"></small></div>
    </div>
    <div class="mini-foot" id="m-foot">Live from the main dashboard · keep it open in the background</div>
  </div>`;
}

const sentHint = (score) => (score >= 60 ? 'Strong, broad buying across the market'
  : score >= 25 ? 'Buyers in control: most of the market is rising'
    : score > -25 ? 'Mixed: no clear direction, be selective'
      : score > -60 ? 'Sellers in control: most of the market is falling'
        : 'Strong, broad selling across the market');
const tickHint = (t) => (t >= 1000 ? 'Extreme buying burst' : t >= 500 ? 'Buying pressure'
  : t > -500 ? 'Neutral' : t > -1000 ? 'Selling pressure' : 'Extreme selling burst');
const vixHint = (v, chg) => `${v < 15 ? 'Calm' : v < 20 ? 'Normal' : v < 30 ? 'Elevated fear' : 'High fear'}`
  + (Number.isFinite(chg) && chg !== 0 ? `, ${chg < 0 ? 'easing' : 'rising'}` : '');

function paintMiniButton() {
  const b = $('mini-btn');
  const open = Boolean(mini.win && !mini.win.closed);
  b.textContent = open ? '⧉ Close mini' : '⧉ Mini view';
  b.setAttribute('aria-pressed', String(open));
}

function closeMini() {
  mini.win = null; mini.doc = null;
  paintMiniButton();
}

async function toggleMini() {
  if (mini.win && !mini.win.closed) { mini.win.close(); closeMini(); return; }
  let win = null;
  try {   // always-on-top window (Chrome / Edge 116+); needs this click as the user gesture
    if (window.documentPictureInPicture) win = await window.documentPictureInPicture.requestWindow(MINI_SIZE);
  } catch { win = null; }
  if (!win) {
    win = window.open('', 'equistar-mini',
      `popup=yes,width=${MINI_SIZE.width},height=${MINI_SIZE.height + 40},resizable=yes`);
  }
  if (!win) {
    state.notice = { text: 'Mini view: the pop-up was blocked. Allow pop-ups for this site and click again.',
      until: Date.now() + 8000 };
    if (state.snap) paint(state.snap);
    setTimeout(() => { if (state.snap) paint(state.snap); }, 8100);
    return;
  }
  const doc = win.document;
  doc.title = 'Equistar · Mini';
  doc.head.innerHTML = '';
  const sheet = doc.createElement('link');
  sheet.rel = 'stylesheet';
  sheet.href = document.querySelector('link[rel="stylesheet"]').href;   // same versioned stylesheet
  const style = doc.createElement('style');
  style.textContent = MINI_CSS;
  doc.head.append(sheet, style);
  doc.body.className = 'mini-body';
  doc.body.innerHTML = miniMarkup();
  mini.win = win; mini.doc = doc; mini.last = {};
  win.addEventListener('pagehide', closeMini);
  paintMiniButton();
  if (state.snap) paintMini(state.snap);
  paintHeader();
}

function miniFlash(id, key, value) {
  const prev = mini.last[key];
  mini.last[key] = value;
  if (!Number.isFinite(prev) || !Number.isFinite(value) || prev === value) return;
  const el = mq(id);
  el.classList.remove('flash-up', 'flash-down');
  void el.offsetWidth;
  el.classList.add(value > prev ? 'flash-up' : 'flash-down');
}

function paintMiniHeader(label, live) {
  if (!mini.doc) return;
  if (!mini.win || mini.win.closed) { closeMini(); return; }
  mq('m-clock').textContent = `${HMS.format(new Date(serverNow() * 1000))} ET`;
  mq('m-label').textContent = label;
  mq('m-pill').className = `pill${live ? ' live' : ''}`;
}

function paintMini(snap) {
  if (!mini.doc) return;
  if (!mini.win || mini.win.closed) { closeMini(); return; }
  const s = snap.sentiment;
  if (s && Number.isFinite(s.score)) {
    mq('m-score').textContent = `${signed(s.score, 0)} ${s.label}`;
    mq('m-score').className = `mini-score ${sentTone(s.score)}`;
    mq('m-marker').hidden = false;
    mq('m-marker').style.left = `${(Math.max(-100, Math.min(100, s.score)) + 100) / 2}%`;
    const chg = Number.isFinite(s.change_5m) ? ` · ${signed(s.change_5m, 0)} pts in 5 min` : '';
    mq('m-sent-hint').textContent = `${sentHint(s.score)}${chg}`;
  } else {
    mq('m-score').textContent = s?.label === 'Insufficient data' ? 'Insufficient data' : '—';
    mq('m-score').className = 'mini-score';
    mq('m-marker').hidden = true;
    mq('m-sent-hint').textContent = 'Waiting for market data';
  }
  const b = snap.benchmarks || {};
  [['SPX', 'm-spx'], ['VIX', 'm-vix']].forEach(([key, id]) => {
    const d = b[key] || {};
    mq(id).textContent = Number.isFinite(d.price) ? fmt(d.price) : '—';
    mq(`${id}-chg`).innerHTML = Number.isFinite(d.change)
      ? `<span class="${tone(d.change)}">${signed(d.change, 2)}</span> · ${pct(d.from_prev_pct)}` : '';
    miniFlash(`${id}-tile`, key, d.price);
  });
  const spx = b.SPX || {};
  mq('m-spx-hint').textContent = Number.isFinite(spx.from_prev_pct)
    ? (spx.from_prev_pct > 0 ? 'Index up vs yesterday' : spx.from_prev_pct < 0 ? 'Index down vs yesterday' : 'Flat vs yesterday') : '';
  const vix = b.VIX || {};
  mq('m-vix-hint').textContent = Number.isFinite(vix.price) ? vixHint(vix.price, vix.change) : '';
  const i = snap.internals || {};
  [['nyse', 'm-tny'], ['nasdaq', 'm-tnq']].forEach(([ex, id]) => {
    const d = i[ex] || {};
    const ok = Number.isFinite(d.tick);
    mq(id).innerHTML = ok ? toned(d.tick) : '—';
    mq(`${id}-avg`).innerHTML = Number.isFinite(d.tick_avg) ? `5-min avg ${toned(d.tick_avg)}` : '';
    // no flash here: TICK changes every second, a constantly flickering tile is noise
    mq(`${id}-hint`).textContent = ok ? tickHint(d.tick) : (i.status === 'error' ? 'Feed reconnecting' : 'Waiting for the open');
  });
  mq('m-foot').textContent = snap.is_today
    ? 'Live from the main dashboard · keep the main tab open'
    : `${SHORTDAY.format(new Date(`${snap.day}T12:00:00Z`))} close · live again at the open`;
}

/* ------------------------------------------------------------------- render */
function paint(snap) {
  const warnings = [...(snap.warnings || [])];
  if (state.error) warnings.unshift(`Dashboard connection: ${state.error}`);
  if (state.notice && Date.now() < state.notice.until) warnings.unshift(state.notice.text);
  const banner = $('banner');
  banner.hidden = warnings.length === 0;
  banner.innerHTML = warnings.length ? `<b>Notice</b> · ${warnings.map(esc).join(' · ')}` : '';
  paintHeader();
  paintSentiment(snap);
  paintCards(snap);
  paintMarketTick(snap);
  paintEvent(snap);
  drawChart(snap);
  paintInternals(snap);
  paintSectors(snap);
  paintCalendar(snap);
  paintTags(snap);
  paintMini(snap);
}

function applySnapshot(snap) {
  if (Number.isFinite(snap.server_time)) {
    // server_time is stamped when the snapshot is built; delivery delay only
    // ever makes a sample too small, so the largest recent sample is the most
    // accurate (exchange time = browser time + offset)
    const samples = state.offsets || (state.offsets = []);
    samples.push(snap.server_time - Date.now() / 1000);
    if (samples.length > 30) samples.shift();
    state.offset = Math.max(...samples);
  }
  state.snap = snap;
  state.error = null;
  if (!state.built) buildShell();
  paint(snap);
}

/* --------------------------------------------------------------------- feed */
let source = null;

/* Upsert [ts, ...] rows of a per-second tail into the stored series. */
function upsertTail(series, tail) {
  if (!Array.isArray(series) || !Array.isArray(tail)) return;
  tail.forEach((row) => {
    for (let i = series.length - 1; i >= 0 && i >= series.length - 5; i -= 1) {
      if (series[i][0] === row[0]) { series[i] = row; return; }
    }
    if (!series.length || row[0] > series[series.length - 1][0]) series.push(row);
  });
}

/* Merge a small per-second tick into the last full snapshot. */
function mergeTick(tick) {
  const snap = state.snap;
  if (!snap) return null;   // a full payload always arrives first
  Object.entries(tick).forEach(([key, value]) => {
    if (key !== 'charts' && key !== 'internals' && key !== 'calendar' && key !== 'kind') snap[key] = value;
  });
  Object.entries(tick.charts || {}).forEach(([symbol, chart]) => {
    const base = snap.charts?.[symbol];
    if (!chart || !base) { snap.charts[symbol] = chart ? { ...chart } : base; return; }
    const { candles, vwap, ...rest } = chart;
    Object.assign(base, rest);
    upsertTail(base.candles, candles);
    if (vwap) { base.vwap = base.vwap || []; upsertTail(base.vwap, vwap); }
  });
  if (tick.internals && snap.internals) {
    const { series, ...rest } = tick.internals;
    Object.assign(snap.internals, rest);
    upsertTail(snap.internals.series, series);
  } else {
    snap.internals = tick.internals;
  }
  snap.calendar = { ...(snap.calendar || {}), next: tick.calendar?.next ?? null };
  return snap;
}

function connect() {
  if (source) source.close();
  if (typeof EventSource === 'undefined') return;
  source = new EventSource('/api/stream');
  source.onopen = () => {
    if (!state.error) return;
    state.error = null;
    if (state.snap) paint(state.snap); else paintHeader();
  };
  const handle = (fn) => (event) => {
    try {
      fn(JSON.parse(event.data));
    } catch (error) {
      state.error = String(error.message || error);
      paintHeader();
    }
  };
  source.addEventListener('full', handle((snap) => applySnapshot(snap)));
  source.addEventListener('tick', handle((tick) => {
    const merged = mergeTick(tick);
    if (merged) applySnapshot(merged);
  }));
  source.onerror = () => {
    state.error = 'stream interrupted — reconnecting';
    if (state.snap) paint(state.snap); else paintHeader();
  };
}

async function refreshOnce() {
  try {
    const response = await fetch('/api/snapshot', { cache: 'no-store' });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    applySnapshot(await response.json());
  } catch (error) {
    state.error = String(error.message || error);
    paintHeader();
  }
}

let resizeTimer = null;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => { if (state.snap) paint(state.snap); }, 120);
});
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refreshOnce();
});

$('mini-btn').addEventListener('click', toggleMini);
window.addEventListener('pagehide', () => { if (mini.win && !mini.win.closed) mini.win.close(); });

setInterval(paintHeader, 250);
/* Safety net: if the SSE pipe is down, keep polling so the desk is never stale. */
setInterval(() => {
  if (!source || source.readyState !== 1) refreshOnce();
}, 3000);

refreshOnce();
connect();
