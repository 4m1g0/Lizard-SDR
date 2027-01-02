'use strict';
/* TETRA monitor front-end. */

const TOKEN = new URLSearchParams(location.search).get('token');
let WINDOW_S = 300;              // what the time bars show: the server says it, all that is kept
const $ = (id) => document.getElementById(id);

const S = {
  ws: null, retry: 0, state: null, stateAt: 0, skew: 0,
  ctx: null, gain: null, nextTime: 0, sources: [], gen: 0,
  cards: {}, sel: null,          // channel id -> card refs / segment pressed on the time line
  rows: [], more: true, total: 0, paging: false,      // the list of calls
  feed: [],
};

/* ---------- helpers ---------- */
const serverNow = () => Date.now() / 1000 + S.skew;
const pad = (n) => String(n).padStart(2, '0');
const fmtClock = (t) => { const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
const fmtDur = (s) => s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min` : s >= 60 ? `${Math.floor(s / 60)} min ${Math.round(s % 60)} s` : `${Math.round(s)} s`;
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const qs = (o) => { if (TOKEN) o.token = TOKEN; return new URLSearchParams(o).toString(); };
const num = (v) => (v === null || v === undefined) ? '—' : v;

/* ---------- websocket ---------- */
function connect() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  // relative URL: works at "/" and when mounted under "/tetra/"
  const u = new URL('ws' + (TOKEN ? '?' + qs({}) : ''), location.href);
  u.protocol = proto;
  const ws = new WebSocket(u.href);
  ws.binaryType = 'arraybuffer';
  S.ws = ws;
  ws.onopen = () => {
    S.retry = 0; setConn(true);
    if (speed() !== 1) send({ type: 'speed', speed: speed() });
    S.gen = 0;                                   // the server counts from the beginning for each connection: the old number would discard all the sound
    const p = S.state && S.state.player;         // it was connected before: go on with the same channel
    if (!p) return;
    send({ type: 'auto', enabled: !!p.auto, silence: p.auto_silence || 5 });
    if (p.channel) { send({ type: 'select', channel: p.channel, from: 'live' }); if (p.paused) send({ type: 'pause', paused: true }); } else send({ type: 'stop' });
  };
  ws.onclose = () => {
    if (S.ws !== ws) return;                     // already replaced by another
    setConn(false); flushAudio();
    const wait = Math.min(10000, 500 * 2 ** S.retry++);
    setTimeout(connect, wait);
  };
  ws.onerror = () => ws.close();
  S.heard = Date.now();
  ws.onmessage = (e) => {
    if (S.ws !== ws) return;
    S.heard = Date.now();
    if (typeof e.data !== 'string') return onAudio(e.data);
    const m = JSON.parse(e.data);
    if (m.type === 'state') onState(m);
    else if (m.type === 'event') onEvent(m);
    else if (m.type === 'flush') { S.gen = Math.max(S.gen, m.gen); flushAudio(); }
  };
}
const send = (o) => { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(o)); };

function setConn(on) {
  $('connDot').classList.toggle('on', on);
  $('connText').textContent = on ? 'Connected' : 'Reconnecting…';
}

/* ---------- audio ---------- */
function enableAudio() {
  if (!S.ctx) {
    S.ctx = new (window.AudioContext || window.webkitAudioContext)();
    S.gain = S.ctx.createGain();
    S.gain.gain.value = +$('vol').value;
    S.gain.connect(S.ctx.destination);
  }
  S.ctx.resume();
  updateAudioUi();
}

function flushAudio() {
  for (const s of S.sources) { try { s.onended = null; s.stop(); } catch (_) { /* already stopped */ } }
  S.sources = [];
  S.nextTime = 0;
}

function onAudio(buf) {
  const dv = new DataView(buf);
  if (dv.getUint8(0) !== 1) return;
  const gen = dv.getUint32(1, true);
  const idlen = dv.getUint8(13);
  const off = 14 + idlen;
  if (gen < S.gen) return;                       // stale chunk
  if (gen > S.gen) { S.gen = gen; flushAudio(); }
  if (!S.ctx || S.ctx.state !== 'running') return;
  const n = (buf.byteLength - off) >> 1;
  if (n <= 0) return;
  const pcm = new Int16Array(buf.slice(off, off + n * 2));
  const ab = S.ctx.createBuffer(1, n, 8000);
  const ch = ab.getChannelData(0);
  for (let i = 0; i < n; i++) ch[i] = pcm[i] / 32768;
  const src = S.ctx.createBufferSource();
  src.buffer = ab;
  src.connect(S.gain);
  const t = Math.max(S.ctx.currentTime + 0.12, S.nextTime);
  src.start(t);
  S.nextTime = t + ab.duration;
  S.sources.push(src);
  src.onended = () => { const i = S.sources.indexOf(src); if (i >= 0) S.sources.splice(i, 1); };
}

function updateAudioUi() {
  const on = S.ctx && S.ctx.state === 'running';
  const b = $('audioBtn');
  b.textContent = on ? '🔊 Audio on' : '🔊 Enable audio';
  b.classList.toggle('primary', !on);
  b.classList.toggle('pulse', !on);
  b.classList.toggle('on', !!on);
  const playing = S.state && S.state.player && S.state.player.channel;
  $('audioHint').classList.toggle('hidden', on || !playing);
}

/* ---------- state ---------- */
function onState(m) {
  S.state = m; S.stateAt = Date.now() / 1000;
  S.skew = m.now - S.stateAt;
  WINDOW_S = m.span || 300;
  renderNet(m.net);
  renderChannels(m);
  renderPlayer(m);
  renderCalls(m.calls || []);
  updateAudioUi();
}

// The chips are made once and only their values change: they are refreshed many times a second and their ⓘ must stay clickable.
const NET = [                                                          // [group, key, label, explanation]
  ['Reception', 'status', 'Status', 'synced: the receiver follows the signal and decodes it. searching: nothing recognised yet on this frequency.'],
  ['Reception', 'quality', 'Quality', 'Share of radio bursts received without bit errors (the bit error check). Above 90 % is good.'],
  ['Reception', 'error', 'Freq. error', 'How far the signal is from the tuned frequency. If it stays above 1500 Hz, set the ppm correction.'],
  ['Network', 'mode', 'Mode', 'TMO: trunked mode, through a network of base stations. DMO: direct mode, handheld to handheld.'],
  ['Network', 'mcc', 'Country / network (MCC/MNC)', 'Mobile Country Code and Mobile Network Code: which country and which network this is.'],
  ['Network', 'cc', 'Colour code', 'Number that tells apart neighbouring cells or groups of handhelds sharing a frequency.'],
  ['Network', 'la', 'Location area', 'Area of the network this base station belongs to.'],
  ['Network', 'enc', 'Cell encryption', 'Whether the cell encrypts its traffic, and the security class if it is known. Class 2: fixed keys, the same for everybody. Class 3: keys that change, and one for each radio. Encrypted calls cannot be heard.'],
  ['Network', 'alg', 'Algorithm', 'Encryption algorithm (KSG number): TEA1 to TEA7 or a proprietary one. In direct mode every transmission says it. A network only says it in some registration messages, so it can take hours to appear, or never do. Once seen it is remembered for this network.'],
  ['Network', 'slots', 'Voice slots received', 'Time slots carrying speech received since the start.'],
  ['Network', 'source', 'Source', null],
];
function netChip(key) {
  let c = S.net && S.net[key];
  if (c) return c;
  S.net = {};
  const box = $('net'), groups = {};
  box.innerHTML = '';
  for (const [group, k, label, why] of NET) {
    if (!groups[group]) {
      box.insertAdjacentHTML('beforeend', `<div class="grp"><span class="lbl">${group}</span><div class="row"></div></div>`);
      groups[group] = box.lastChild.querySelector('.row');
    }
    groups[group].insertAdjacentHTML('beforeend', `<span class="chip hidden">${label} <b></b>${why ? ' ' + tip(why) : ''}</span>`);
    const el = groups[group].lastChild;
    S.net[k] = { el, b: el.querySelector('b') };
  }
  return S.net[key];
}
function seenAt(t) {                                                  // only if it was not now
  const d = new Date(t * 1000);
  return !t || Date.now() - d < 600e3 ? '' : ` (seen ${d.toLocaleString([], { dateStyle: 'short', timeStyle: 'short' })})`;
}
function renderNet(n) {
  const chip = (key, val, cls = '') => {
    const c = netChip(key), show = val !== null && val !== undefined;
    c.el.className = `chip ${cls}${show ? '' : ' hidden'}`;
    if (show && c.b.textContent !== String(val)) c.b.textContent = val;
  };
  const tot = n.bursts_ok + n.bursts_bad;
  const q = tot ? Math.round(100 * n.bursts_ok / tot) : null;
  const fe = Math.abs(n.freq_error_hz || 0);
  chip('status', n.synced ? 'synced' : 'searching…', n.synced ? 'good' : 'warn');
  chip('mode', n.mode || '?');
  chip('mcc', n.mcc === null || n.mcc === undefined ? null : `${n.mcc}/${num(n.mnc)}`);
  chip('cc', n.cc);
  chip('la', n.la);
  chip('enc', n.encryption === null || n.encryption === undefined ? null : n.encryption ? 'yes' + (n.security_class ? ` · class ${n.security_class}` : '') : 'no', n.encryption ? 'bad' : 'good');
  chip('alg', !n.encryption ? null : n.algorithm ? n.algorithm + (n.mode === 'DMO' && n.key_number ? ` · key ${n.key_number}` : '') + seenAt(n.ksg_time) : 'not seen yet', n.algorithm ? 'bad' : '');
  chip('quality', q === null ? '—' : q + ' %', q === null ? '' : q >= 90 ? 'good' : q >= 60 ? 'warn' : 'bad');
  chip('error', `${Math.round(n.freq_error_hz || 0)} Hz`, fe < 1500 ? 'good' : fe < 3000 ? 'warn' : 'bad');
  chip('slots', n.traffic_slots);
  chip('source', n.source || null);
  $('carrier').textContent = n.carrier || (n.freq_hz ? (n.freq_hz / 1e6).toFixed(4) + ' MHz' : '—');
}

/* ---------- channel cards ---------- */
const COLORS = { TS1: '#4f9dff', TS2: '#3ddc97', TS3: '#ffb84d', TS4: '#f27ad0' };
const color = (id) => COLORS[id] || '#8b97a8';
const findCh = (m, id) => id === 'ALL' ? { id, label: 'All channels' } : m.channels.find((c) => c.id === id);
function listen(channel, from) {
  send({ type: 'select', channel, from });
  if (S.state.player && S.state.player.paused) send({ type: 'pause', paused: false });
}
function makeCard(id) {
  const el = document.createElement('div');
  el.className = 'card';
  el.innerHTML = `
    <div class="card-h"><span class="led"></span><span class="cname"></span><span class="who"></span><span class="badges"></span></div>
    <div class="card-b">
      <button class="btn primary small listen">▶ Listen</button>
      <button class="btn small golive">⏭ Go live</button>
    </div>`;
  const c = { el, led: el.querySelector('.led'), name: el.querySelector('.cname'),
              who: el.querySelector('.who'), badges: el.querySelector('.badges') };
  c.name.style.color = color(id);
  el.querySelector('.listen').onclick = () => { enableAudio(); send({ type: 'select', channel: id, from: 'backlog' }); };
  el.querySelector('.golive').onclick = () => { enableAudio(); send({ type: 'select', channel: id, from: 'live' }); };
  return c;
}

function renderChannels(m) {
  const box = $('channels');
  const ids = m.channels.map((c) => c.id);
  if (ids.length && box.querySelector('.empty')) box.innerHTML = '';
  for (const ch of m.channels) {
    if (!S.cards[ch.id]) { S.cards[ch.id] = makeCard(ch.id); }
  }
  // keep DOM order = server order
  ids.forEach((id, i) => { if (box.children[i] !== S.cards[id].el) box.insertBefore(S.cards[id].el, box.children[i] || null); });
  $('chanCount').textContent = ids.length ? `(${ids.length})` : '';
  const playing = m.player && m.player.channel;
  for (const ch of m.channels) {
    const c = S.cards[ch.id];
    c.el.classList.toggle('active', !!ch.active);
    c.el.classList.toggle('playing', playing === ch.id || playing === 'ALL');
    c.name.textContent = ch.label || ch.id;
    const call = ch.call;
    let who = '';
    if (call && (call.group || call.talker)) {
      who = `${call.group ? 'Group <b>' + esc(call.group) + '</b>' : ''}${call.group && call.talker ? ' · ' : ''}${call.talker ? 'talker <b>' + esc(call.talker) + '</b>' : ''}`;
    } else if (ch.active) who = 'Unidentified call';
    else who = '<span style="opacity:.6">silent</span>';
    c.who.innerHTML = who;
    let b = '';
    if (call && call.encrypted) b += '<span class="badge enc">🔒 encrypted</span> ';
    if (playing === ch.id || playing === 'ALL') b += '<span class="badge live">▶ listening</span> ';
    if (ch.unheard >= 0.5) b += `<span class="badge unheard">${fmtDur(ch.unheard)} unheard</span>`;
    c.badges.innerHTML = b;
  }
  renderLegend(ids);
}

/* ---------- time line: one for all the channels, each with its colour ---------- */
const STEPS = [60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];
function renderLegend(ids) {
  $('tlBox').classList.toggle('hidden', !ids.length);
  const html = ids.map((id) => `<span><i class="sw" style="background:${color(id)}"></i>${esc(id)}</span>`).join('') + '<span class="muted"><i class="sw no"></i>cannot be heard</span>';
  if (html !== S.legend) { S.legend = html; $('tlLegend').innerHTML = html; }
}
function drawTimeline() {
  const cv = $('tl'), w = cv.clientWidth, h = 72, top = 8, tall = h - 24, dpr = window.devicePixelRatio || 1;
  if (!w) return;
  if (cv.width !== Math.round(w * dpr)) { cv.width = Math.round(w * dpr); cv.height = h * dpr; }
  const g = cv.getContext('2d');
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);
  const now = serverNow(), t0 = now - WINDOW_S;
  const X = (t) => (t - t0) / WINDOW_S * w;
  g.strokeStyle = '#243040'; g.fillStyle = '#8b97a8'; g.font = '10px system-ui'; g.lineWidth = 1;
  const step = STEPS.find((s) => WINDOW_S / s <= 5.5) || Math.ceil(WINDOW_S / 5 / 86400) * 86400;
  for (let s = step; s < WINDOW_S; s += step) {
    const x = X(now - s) | 0; g.beginPath(); g.moveTo(x + .5, 0); g.lineTo(x + .5, h); g.stroke();
    g.fillText(s < 3600 ? `-${s / 60} min` : s < 86400 ? `-${+(s / 3600).toFixed(1)} h` : `-${+(s / 86400).toFixed(1)} d`, x + 3, h - 4);
  }
  // column by column: those that talk at the same time share the height, so that none hides another
  const chs = S.state.channels, cols = Array.from({ length: Math.ceil(w) }, () => []);
  chs.forEach((ch, i) => {
    for (const s of ch.segments) {
      const a = Math.max(0, Math.floor(X(s.start))), b = Math.min(cols.length, Math.max(Math.ceil(X(s.end)), Math.floor(X(s.start)) + 2)), ok = s.ok && !s.encrypted;
      for (let x = a; x < b; x++) { const c = cols[x], l = c[c.length - 1]; if (l && l[0] === i) l[1] = l[1] || ok; else c.push([i, ok]); }
    }
  });
  cols.forEach((c, x) => c.forEach(([i, ok], k) => {
    const y = top + tall * k / c.length, hh = tall / c.length;
    g.fillStyle = color(chs[i].id);
    if (ok) g.fillRect(x, y, 1, hh); else for (let d = (4 - x % 4) % 4; d < hh; d += 4) g.fillRect(x, y + d, 1, Math.min(1.5, hh - d));      // stripes: cannot be heard
  }));
  if (S.sel) { const a = X(S.sel.start), b = Math.max(X(S.sel.end), a + 2); if (b > 0) { g.strokeStyle = '#fff'; g.lineWidth = 1.5; g.strokeRect(a - 1, top - 1, b - a + 2, tall + 2); } }
  g.fillStyle = '#4cc2ff'; g.fillRect(w - 2, 0, 2, h);          // "now" edge
  const p = S.state.player;
  if (!p || !p.channel) return;
  const cur = p.cursor + (p.playing && !p.paused ? Math.min(1.2, Date.now() / 1000 - S.stateAt) * (p.fast ? p.speed : 1) : 0);       // goes on between states
  if (cur > t0 && cur <= now + 1) {
    const x = X(cur);
    g.fillStyle = p.channel === 'ALL' ? '#fff' : color(p.channel);
    g.fillRect(x - 1, 0, 2, h);
    g.beginPath(); g.moveTo(x - 5, 0); g.lineTo(x + 5, 0); g.lineTo(x, 7); g.fill();
  }
}

function timelineClick(e) {
  if (!S.state) return;
  const r = e.currentTarget.getBoundingClientRect();
  let t = serverNow() - WINDOW_S + (e.clientX - r.left) / r.width * WINDOW_S;
  const near = Math.max(1, 6 / r.width * WINDOW_S), far = (s) => Math.max(s.start - t, t - s.end, 0);      // a finger is wider than a short call
  const seg = S.state.channels.flatMap((c) => c.segments.map((s) => ({ ...s, ch: c.id }))).filter((s) => s.ok && !s.encrypted && far(s) <= near).sort((a, b) => far(a) - far(b))[0];
  if (seg && t > seg.end - 0.5) t = seg.start;
  S.sel = seg && !(seg.n > 1) ? seg : null;
  const dl = $('tlDl');
  dl.classList.toggle('hidden', !S.sel);
  if (S.sel) {
    dl.href = 'api/wav?' + qs({ channel: seg.ch, start: seg.start, end: seg.end });
    dl.textContent = `⬇ WAV ${seg.ch} ${fmtClock(seg.start)} (${fmtDur(seg.end - seg.start)})`;
  }
  enableAudio();
  send({ type: 'seek', channel: 'ALL', t });
  listen('ALL', 'backlog');
}

/* ---------- player ---------- */
// One speed for the channels and for the recordings of the Transcript, shared with the players of the other applications.
const speed = () => +$('bSpeed').value || 1;
function setSpeed() { const a = $('trAudio'); a.defaultPlaybackRate = a.playbackRate = speed(); }
try { $('bSpeed').value = localStorage.getItem('sdr.speed') || '1'; } catch (e) { /* private mode */ }
if (!$('bSpeed').value) $('bSpeed').value = '1';
setSpeed();
$('bSpeed').onchange = () => { setSpeed(); send({ type: 'speed', speed: speed() }); try { localStorage.setItem('sdr.speed', $('bSpeed').value); } catch (e) { /* private mode */ } };
function renderPlayer(m) {
  const p = m.player || {};
  const ch = p.channel && findCh(m, p.channel);
  const who = (p.heard || []).filter((h) => h.group || h.talker).map((h) => `${p.channel === 'ALL' ? h.channel + ' ' : ''}${[h.group, h.talker].map((x) => x ?? '?').join(' ← ')}`).join(' · ');
  $('plTitle').textContent = ch ? `${p.paused ? '⏸' : '▶'} ${p.channel === 'ALL' && who ? who : (ch.label || ch.id) + (who ? ' · ' + who : '')}` : 'Not playing';
  $('plTitle').title = who ? 'Group ← radio that talks' : '';
  const sub = $('plSub');
  if (!ch) { sub.textContent = 'Pick a channel and press “Listen”'; sub.classList.remove('behind'); }
  else if (p.behind < 1.5) { sub.textContent = p.playing ? 'Live' : 'Live · waiting for audio…'; sub.classList.remove('behind'); }
  else { sub.textContent = `${fmtClock(p.cursor)} · ${fmtDur(p.behind)} behind live`; sub.classList.add('behind'); }
  const pause = p.paused ? '▶<span> Resume</span>' : '⏸<span> Pause</span>';
  if (S.pauseHtml !== pause) { S.pauseHtml = $('bPause').innerHTML = pause; $('bPause').setAttribute('aria-label', p.paused ? 'Resume' : 'Pause'); }
  for (const id of ['bPrev', 'bBack10', 'bPause', 'bFwd10', 'bNext', 'bLive', 'bStop']) $(id).disabled = !ch;
  if (document.activeElement !== $('autoSec')) $('autoSec').value = p.auto_silence || 5;
  $('autoOn').checked = !!p.auto;
}

// floating window of the shell: the channel, who talks and the last thing that was said
window.nowPlaying = () => {
  const p = S.state && S.state.player, ch = p && p.channel && findCh(S.state, p.channel), call = ch && ch.call;
  return [ch ? (ch.label || ch.id) + (call && call.group ? ` · ${call.group}` : '') : 'Waiting', window.lastSaid ? window.lastSaid() : ''];
};

/* ---------- calls & feed ---------- */
// The state brings the newest calls; the rest of what is kept is asked for as the list is scrolled.
function renderCalls(calls) {
  if (calls) {
    const edge = calls.length ? calls[calls.length - 1].t : Infinity, oldest = serverNow() - keepSeconds();
    const before = S.rows.filter((r) => r.t < edge && r.t >= oldest);
    if (S.rows.length && before.length === 0 && S.rows[0].t < edge && calls.length >= 30) S.more = true;       // it was away for so long that there is a hole
    S.rows = [...calls, ...before];
  }
  const p = S.state.player || {}, box = $('callsBox');
  const seen = new Map();
  const rows = S.rows.map((c) => {
    const on = c.play && p.playing && (p.channel === c.play.channel || p.channel === 'ALL') && p.cursor >= c.play.start && p.cursor <= c.play.end + 0.3;
    let key = `${c.t}_${c.tn}_${c.call_id}`;
    if (seen.has(key)) key += '_' + seen.size;
    seen.set(key, c);
    return [key, `<tr class="${c.play ? 'can' : ''}${on ? ' on' : ''}">
    <td>${c.t < serverNow() - 86400 ? new Date(c.t * 1000).toLocaleDateString([], { day: 'numeric', month: 'numeric' }) + ' ' : ''}${fmtClock(c.t)}</td><td>${c.tn ? `<i class="sw" style="background:${color('TS' + c.tn)}"></i>TS${c.tn}` : '—'}</td>
    <td>${num(c.group)}</td><td>${num(c.talker)}${c.encrypted ? ' 🔒' : ''}</td>
    <td class="st-${c.state}">${c.state === 'active' ? '● active' : 'ended'}</td>
    <td>${c.play ? `<button class="pb" title="Hear it again" aria-label="Hear it again">${on ? '🔊' : '▶'}</button>` : ''}</td></tr>`];
  });
  S.byKey = seen;
  drawRows(box.querySelector('tbody'), rows.length ? rows : [['', '<tr><td colspan="6" style="color:var(--mute)">No calls yet</td></tr>']]);
  $('callCount').textContent = S.total > S.rows.length ? `(${S.rows.length} of ${S.total})` : S.rows.length ? `(${S.rows.length})` : '';
  if (S.more) olderCalls();
}
const keepSeconds = () => (window.keepMinutes && window.keepMinutes() || 1e9) * 60;
async function olderCalls() {
  const box = $('callsBox');
  if (S.paging || !S.more || S.rows.length >= 60 && box.scrollTop + box.clientHeight < box.scrollHeight - 400) return;
  S.paging = true;
  try {
    const last = S.rows[S.rows.length - 1], r = await fetch('api/calls?' + qs(last ? { before: last.t } : {}));
    if (!r.ok) throw new Error(r.status);
    const j = await r.json(), from = S.rows.length ? S.rows[S.rows.length - 1].t : Infinity;
    S.rows.push(...j.calls.filter((c) => c.t < from)); S.more = j.more; S.total = j.total;
    renderCalls();
  } catch (e) { setTimeout(() => { S.paging = false; }, 3000); return; }
  S.paging = false;
}
window.callsChanged = () => { S.rows = []; S.more = true; if (S.state) renderCalls(S.state.calls || []); };       // some were deleted, or the time changed
$('callsBox').addEventListener('scroll', olderCalls);
$('calls').addEventListener('click', (e) => {
  const tr = e.target.closest('tr.can'), c = tr && S.byKey.get(tr.rowKey);
  if (!c || !c.play) return;
  enableAudio();
  send({ type: 'seek', channel: c.play.channel, t: c.play.start });
  listen(c.play.channel, 'backlog');
});

function onEvent(m) {
  S.feed.unshift(m);
  if (S.feed.length > 200) S.feed.pop();
  const ul = $('feed');
  const li = document.createElement('li');
  li.className = m.kind;
  li.innerHTML = `<span class="t">${fmtClock(m.t)}</span><span class="k">${esc(m.kind)}</span><span>${esc(m.text)}</span>`;
  ul.insertBefore(li, ul.firstChild);
  while (ul.children.length > 200) ul.removeChild(ul.lastChild);
}

/* ---------- wiring ---------- */
$('audioBtn').onclick = enableAudio;
// Browsers only allow sound after a gesture on the page: try right away (works if the site is already trusted) and
// otherwise turn the audio on with the very first click / key press / touch anywhere, so nothing specific has to be pressed.
function autoEnableAudio() {
  try { enableAudio(); } catch (e) { /* not allowed yet */ }
  const arm = () => {
    enableAudio();
    if (S.ctx && S.ctx.state === 'running') for (const ev of ['pointerdown', 'keydown', 'touchstart']) removeEventListener(ev, arm, true);
  };
  for (const ev of ['pointerdown', 'keydown', 'touchstart']) addEventListener(ev, arm, true);
}
addEventListener('load', () => setTimeout(autoEnableAudio));          // after the shell has put its mixer and its background player in this page
$('bBack10').onclick = () => send({ type: 'back', seconds: 10 });
$('bFwd10').onclick = () => send({ type: 'back', seconds: -10 });
$('bPrev').onclick = () => send({ type: 'step', direction: -1 });
$('bNext').onclick = () => send({ type: 'step', direction: 1 });
$('bLive').onclick = () => send({ type: 'live' });
$('bStop').onclick = () => send({ type: 'stop' });
$('bPause').onclick = () => send({ type: 'pause', paused: !(S.state && S.state.player && S.state.player.paused) });
$('bHeard').onclick = () => send({ type: 'mark_heard', channel: null });
$('plMore').onclick = () => $('plMore').setAttribute('aria-expanded', $('player').classList.toggle('open'));   // phones only
$('vol').oninput = (e) => { if (S.gain) S.gain.gain.value = +e.target.value; };
const sendAuto = () => send({ type: 'auto', enabled: $('autoOn').checked, silence: Math.max(1, +$('autoSec').value || 5) });
$('autoOn').onchange = sendAuto;
$('autoSec').onchange = sendAuto;

setInterval(() => { if (S.state) drawTimeline(); }, 250);
$('tl').onclick = timelineClick;
$('allLive').onclick = () => { enableAudio(); listen('ALL', 'live'); };
setInterval(updateAudioUi, 1000);
connect();
setInterval(() => {                              // the state comes every second: a long silence is a connection that died without notice
  if (S.ws.readyState !== 1 || Date.now() - S.heard < 12000) return;
  const old = S.ws; setConn(false); flushAudio(); connect(); old.close();
}, 3000);
// the player is fixed at the bottom and grows when it wraps: keep the end of the page reachable
new ResizeObserver(() => { document.body.style.paddingBottom = ($('player').offsetHeight + 16) + 'px'; }).observe($('player'));


/* ---------- start / stop panel (driven by api/status) ---------- */
const radio = { running: null, timer: 0 };

async function api(path, body) {
  const r = await fetch(path + (TOKEN ? '?' + qs({}) : ''), body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}

function showRadio(st) {
  radio.running = !!st.running;
  $('startPanel').classList.toggle('hidden', radio.running);
  $('stopRadio').classList.toggle('hidden', !radio.running);
  $('net').classList.toggle('hidden', !radio.running);   // the last readings would look live
  document.querySelector('main').classList.toggle('hidden', !radio.running);
  document.getElementById('player').classList.toggle('hidden', !radio.running);
  $('audioBtn').classList.toggle('hidden', !radio.running);
  if (radio.running && st.freq_mhz) $('carrier').textContent = `${st.freq_mhz.toFixed(3)} MHz`;
}

async function pollRadio() {
  try { showRadio(await api('api/status')); }
  catch (e) { /* standalone servers without api/status: behave as before (always running) */ if (radio.running === null) showRadio({ running: true }); }
}

async function startRadio() {
  const g = $('stGain').value;
  const f = parseFloat($('stFreq').value);
  if (!(f >= 30 && f <= 2000)) { $('stMsg').textContent = 'Enter the channel frequency (MHz).'; return; }
  $('stMsg').textContent = 'Starting…';
  try {
    showRadio(await api('api/start', {
      freq_mhz: f,
      gain: g === '' ? null : parseFloat(g),
      ppm: parseInt($('stPpm').value, 10) || 0,
    }));
    try { localStorage.setItem('tetra.freq', String(f)); } catch (e) {}
    $('stMsg').textContent = '';
  } catch (e) { $('stMsg').textContent = 'Could not start: ' + e.message; }
}

try { const last = localStorage.getItem('tetra.freq'); if (last) $('stFreq').value = last; } catch (e) {}   // last frequency used
{ const q = parseFloat(new URLSearchParams(location.search).get('freq')); if (q > 0) $('stFreq').value = (q / 1e6).toFixed(4); }   // deep link from the analyzer: ?freq=<Hz>
$('stGo').onclick = () => startRadio();
$('stopRadio').onclick = async () => {
  try { showRadio(await api('api/stop', {})); } catch (e) { alert('Could not stop: ' + e.message); }
};
pollRadio();
radio.timer = setInterval(pollRadio, 3000);
