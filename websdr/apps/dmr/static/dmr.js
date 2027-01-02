'use strict';
// DMR page.  Protocol: see app.py.  Everything that comes off the air goes through esc().
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const QS = new URLSearchParams(location.search), TOKEN = QS.get('token');
const withToken = u => TOKEN ? u + (u.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(TOKEN) : u;
const hms = t => new Date(t * 1000).toLocaleTimeString([], {hour12: false});
const dur = s => s < 60 ? s.toFixed(1) + ' s' : Math.floor(s / 60) + ':' + String(Math.floor(s % 60)).padStart(2, '0');
const mhz = f => (f / 1e6).toFixed(5);
const pct = v => v == null ? '—' : (v * 100).toFixed(v < 0.1 ? 1 : 0) + ' %';
const store = {get: k => { try { return localStorage.getItem('dmr.' + k); } catch (e) { return null; } },
               set: (k, v) => { try { localStorage.setItem('dmr.' + k, v); } catch (e) { /* private window */ } }};
const RASTER = 6250, MAX_CALLS = 1000, MAX_ROWS = 300;

const S = {ws: null, state: null, calls: new Map(), events: new Map(), msgs: new Map(), open: null, spec: null, listening: false, first: true,
           wait: 500, dirty: new Set(), asked: false, recs: new Map(), book: {names: {}, lengths: [], minutes: 30, bytes: 0, record: true},
           playing: null, recOpen: null, group: null};

// ------------------------------------------------------------------ connection
function send(m) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(m)); }
function connect() {
  const ws = S.ws = new WebSocket(new URL(withToken('ws'), location.href).href.replace(/^http/, 'ws'));
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    S.wait = 500; S.first = true;
    send({type: 'listen', slot: +$('slotSel').value});
    if (S.listening) send({type: 'audio', enabled: true});
  };
  ws.onmessage = e => typeof e.data === 'string' ? onJson(JSON.parse(e.data)) : onBinary(e.data);
  ws.onclose = () => {
    $('connDot').classList.remove('on'); $('connTxt').textContent = 'reconnecting…';
    S.state = null; mark('state', 'slots');
    setTimeout(connect, S.wait); S.wait = Math.min(8000, S.wait * 2);
  };
}
function onJson(m) {
  switch (m.type) {
    case 'state': return onState(m);
    case 'history':
      S.calls.clear(); S.events.clear(); S.msgs.clear();
      for (const c of [...m.calls, ...m.active]) S.calls.set(c.id, c);
      for (const e of m.events) S.events.set(e.id, e);
      for (const x of m.messages) S.msgs.set(x.id, x);
      return mark('calls', 'events', 'msgs');
    case 'call':
      S.calls.set(m.call.id, m.call); trim(S.calls, MAX_CALLS);
      if (S.state) {
        const s = S.state.slots[m.call.slot - 1];
        if (m.event !== 'end') s.call = m.call; else if (s.call && s.call.id === m.call.id) s.call = null;
      }
      return mark('calls', 'slots');
    case 'recordings':
      S.recs = new Map(m.recordings.map(r => [r.id, r])); S.book = m;
      if (S.playing && !S.recs.has(S.playing)) live();
      return mark('recs', 'calls', 'slots');
    case 'recording': S.recs.set(m.recording.id, m.recording); return mark('recs');
    case 'recordings_gone':
      for (const id of m.ids) S.recs.delete(id);
      if (m.ids.includes(S.playing)) live();
      return mark('recs');
    case 'book': S.book = m; return mark('recs', 'calls', 'slots');
    case 'event': S.events.delete(m.id); S.events.set(m.id, m); trim(S.events, 500); return mark('events');
    case 'message': S.msgs.set(m.id, m); trim(S.msgs, 500); return mark('msgs');
    case 'cleared': S.calls.clear(); S.events.clear(); S.msgs.clear(); return mark('calls', 'events', 'msgs');
    case 'error': return note(m.message);
  }
}
function trim(map, n) { while (map.size > n) map.delete(map.keys().next().value); }
let noteTimer = 0;
function note(t) { $('note').textContent = t; $('note').classList.remove('hidden'); clearTimeout(noteTimer); noteTimer = setTimeout(() => $('note').classList.add('hidden'), 6000); }
function onState(m) {
  S.state = m;
  if (S.first && m.running) {                       // ?freq= always; the remembered channel only when nobody else is listening
    S.first = false;
    const want = S.asked ? 0 : +(QS.get('freq') || (m.clients <= 1 && store.get('freq')) || 0);
    S.asked = true;
    if (want > 1e6 && want !== m.channel.freq_hz) tune(want);
  }
  mark('state', 'slots');
}

// ------------------------------------------------------------------ rendering, at most once per frame
function mark(...what) { if (!S.dirty.size) requestAnimationFrame(render); what.forEach(w => S.dirty.add(w)); }
function render() {
  const d = new Set(S.dirty); S.dirty.clear();
  if (d.has('state')) renderState();
  if (d.has('slots')) renderSlots();
  if (d.has('calls')) renderCalls();
  if (d.has('msgs')) renderMsgs();
  if (d.has('events')) renderEvents();
  if (d.has('recs')) renderRecs();
  if (d.has('spec')) drawSpec();
}
function renderState() {
  const m = S.state;
  if (!m) { $('syncDot').classList.remove('on'); return; }
  const g = m.signal, hw = m.hardware;
  $('connDot').classList.toggle('on', m.running);
  $('connTxt').textContent = m.running ? hw.name || 'receiving' : 'receiver stopped';
  $('demo').classList.toggle('hidden', !m.demo);
  $('err').classList.toggle('hidden', !m.error); $('errTxt').textContent = m.error || '';
  if (document.activeElement !== $('freq')) $('freq').value = mhz(m.channel.freq_hz);
  const auto = hw.gain == null;
  $('gainAuto').checked = auto; $('gain').disabled = auto;
  if (!auto && document.activeElement !== $('gain')) $('gain').value = hw.gain;
  $('gainV').textContent = auto ? 'auto' : Number(hw.gain).toFixed(1) + ' dB';
  $('syncDot').classList.toggle('on', g.locked);
  $('syncTxt').textContent = g.locked ? g.mode + (g.inverted ? ', inverted' : '') : 'no sync';
  $('sigBar').style.width = Math.max(0, Math.min(100, ((g.level_db ?? -130) + 80) / 70 * 100)) + '%';
  $('lvl').textContent = g.level_db == null ? '—' : g.level_db.toFixed(0);
  $('offs').textContent = g.offset_hz == null ? '—' : (g.offset_hz > 0 ? '+' : '') + g.offset_hz;
  $('cc').textContent = g.cc ?? '—'; $('ber').textContent = pct(g.ber); $('mer').textContent = g.mer_db == null ? '—' : g.mer_db.toFixed(0) + ' dB';
  const v = m.voice.available;
  $('audioBtn').disabled = !v; $('slotSel').disabled = !v; $('vol').disabled = !v;
  $('audioBtn').title = v ? 'Hear the calls that are not encrypted' : m.voice.reason;
  $('voiceNote').classList.toggle('hidden', v);
  $('voiceNote').textContent = v ? '' : '🔇 ' + m.voice.reason;
  const s = m.site, st = m.stats;
  $('site').textContent = (s ? `Site ${s.site}, network ${s.net} (${s.model}) · ` : '') + `${st.bursts} bursts, ${st.crc_ok} checks passed, ${st.crc_bad} failed`;
}
const DOING = {idle: 'idle', data: 'data packet', control: 'control signalling', voice: 'voice', '': 'no signal'};
const dest = c => c.dst == null ? '—' : (c.group ? 'TG ' : '') + (c.dst === 16777215 ? 'everyone' : c.dst);
// names the user gave ('g <group>', 'r <radio>') and the alias a radio sent ('a <radio>')
const given = (k, id) => id == null ? undefined : S.book.names[k + ' ' + id];
const radio = id => given('r', id) || given('a', id);
const destNamed = c => { const n = c.group ? given('g', c.dst) : given('r', c.dst); return dest(c) + (n ? ' ' + n : ''); };
const srcNamed = c => given('r', c.src) ? `${given('r', c.src)} (${c.src})` : c.src;
function flags(c) {
  return (c.emergency ? '<span class="flag sos">EMERGENCY</span>' : '') + (c.encrypted ? `<span class="flag enc">🔒 encrypted${c.alg ? ' ' + esc(c.alg) : ''}</span>` : '') +
    (c.broadcast ? '<span class="flag">broadcast</span>' : '');
}
function renderSlots() {
  $('slots').innerHTML = [0, 1].map(i => {
    const s = S.state ? S.state.slots[i] : {slot: i + 1, doing: '', call: null}, c = s.call;
    if (!c) return `<div class="slot s${i + 1}"><div class="top"><b>SLOT ${i + 1}</b><span>${esc(DOING[s.doing] ?? s.doing)}</span></div><div class="who muted">—</div></div>`;
    return `<div class="slot s${i + 1} talk"><div class="top"><b>SLOT ${i + 1}</b><span>${c.group === false ? 'private call' : c.group ? 'group call' : 'call'}</span><span class="dur">${dur(c.duration)}</span></div>
      <div class="who" title="${esc(c.alias)}">${esc(given('r', c.src) || c.alias || (c.src ?? 'identifying…'))}</div>
      <div class="to">${c.src == null ? '' : `${esc(c.src)} → <b>${esc(destNamed(c))}</b>`}${c.gps ? ` <span class="muted">· ${c.gps.lat.toFixed(4)}, ${c.gps.lon.toFixed(4)}</span>` : ''}</div>
      <div class="flags">${flags(c)}${c.late_entry ? '<span class="flag">joined late</span>' : ''}</div></div>`;
  }).join('');
}
function renderCalls() {
  const f = $('filter').value.trim().toLowerCase(), slot = +$('fSlot').value;
  const all = [...S.calls.values()].sort((a, b) => b.t_start - a.t_start || b.id - a.id);
  const list = all.filter(c => (!slot || c.slot === slot) &&
    (!f || `${srcNamed(c)} ${destNamed(c)} ${c.alias || ''} ${c.encrypted ? 'encrypted' : ''} ${c.emergency ? 'emergency' : ''}`.toLowerCase().includes(f)));
  $('nCalls').textContent = list.length === all.length ? all.length : `${list.length} of ${all.length}`;
  $('noCalls').classList.toggle('hidden', !!list.length);
  $('noCalls').textContent = all.length ? 'No call matches the filter.' : 'No calls heard yet. Tune to a DMR channel: click a signal in the spectrum or type its frequency.';
  $('rows').innerHTML = list.slice(0, MAX_ROWS).map(c =>
    `<tr class="c${c.end ? '' : ' live'}" data-id="${c.id}"><td>${hms(c.t_start)}</td><td class="ts${c.slot}">${c.slot}</td><td title="${esc(destNamed(c))}">${esc(destNamed(c))}</td><td title="${esc(srcNamed(c))}">${esc(srcNamed(c) ?? '—')}</td>
     <td title="${esc(c.alias)}">${esc(c.alias)}</td><td>${dur(c.duration)}</td><td>${c.emergency ? '<span title="Emergency">🆘</span>' : ''}${c.encrypted ? '<span title="Encrypted">🔒</span>' : ''}</td>
     <td>${c.level_db == null ? '—' : c.level_db.toFixed(0) + ' dB'}</td><td>${pct(c.ber)}</td></tr>` + (S.open === c.id ? more(c) : '')).join('');
}
function more(c) {
  const kv = [['Channel', mhz(c.freq_hz) + ' MHz'], ['Mode', c.mode], ['Colour code', c.cc], ['Type', c.group == null ? 'unknown' : c.group ? 'group call' : 'private call'],
    ['Encrypted', c.encrypted == null ? 'unknown' : c.encrypted ? `yes${c.alg ? ', ' + c.alg : ''}${c.key_id != null ? ', key ' + c.key_id : ''}` : 'no'],
    ['Late entry', c.late_entry ? 'yes' : 'no'], ['Offset', c.offset_hz + ' Hz'], ['Decoded audio', c.audio_s ? dur(c.audio_s) : 'none'], ['End', c.end || 'in progress']];
  if (c.gps) kv.push(['Position', `${c.gps.lat.toFixed(5)}, ${c.gps.lon.toFixed(5)}${c.gps.error_m ? ' (±' + c.gps.error_m + ' m)' : ''}`]);
  if (c.lc) kv.push(['Unreadable link control', c.lc]);
  return `<tr class="more"><td colspan="9">${kv.map(([k, v]) => `<span>${k} <b>${esc(v)}</b></span>`).join('')}<div>${nameButtons(c)}</div></td></tr>`;
}
function renderMsgs() {
  $('nMsg').textContent = S.msgs.size;
  $('msgs').innerHTML = [...S.msgs.values()].reverse().map(m =>
    `<div class="msg"><small>${hms(m.t)} · slot ${m.slot} · ${esc(m.src)} → ${esc(dest(m))}${m.n > 1 ? ' · ×' + m.n : ''}</small><p>${esc(m.text)}</p><small>${esc(m.format)}</small></div>`).join('') ||
    '<div class="pad muted">No text messages yet. They appear here when they are sent in the clear in a known format.</div>';
}
function renderEvents() {
  $('nEv').textContent = S.events.size;
  if ($('events').classList.contains('hidden')) return;
  $('events').innerHTML = [...S.events.values()].reverse().slice(0, 200).map(e =>
    `<div class="ln"><span class="tm">${hms(e.t_last)}</span><span class="ts${e.slot}">S${e.slot}</span><b>${esc(e.name)}</b>${e.n > 1 ? `<i>×${e.n}</i> ` : ''}${esc(e.text)}</div>`).join('') ||
    '<div class="pad muted">Control messages, data packets and unknown signalling are listed here.</div>';
}

// ------------------------------------------------------------------ spectrum
const cv = $('spec'), cx = cv.getContext('2d');
let avg = null;
function onBinary(buf) {
  const dv = new DataView(buf), kind = dv.getUint8(0);
  if (kind === 0x41) return play(buf, dv);
  if (kind !== 0x53) return;
  const f0 = dv.getFloat64(1, true), fs = dv.getFloat32(9, true), n = dv.getUint16(13, true), v = new Uint8Array(buf, 15, n);
  if (!avg || S.spec.f0 !== f0 || avg.length !== n) avg = Float32Array.from(v);
  else for (let i = 0; i < n; i++) avg[i] += 0.4 * (v[i] - avg[i]);
  S.spec = {f0, fs, n};
  mark('spec');
}
function drawSpec() {
  const dpr = window.devicePixelRatio || 1, w = cv.clientWidth, h = cv.clientHeight;
  if (!w || !h || !S.spec) return;
  if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); }
  cx.setTransform(dpr, 0, 0, dpr, 0, 0); cx.clearRect(0, 0, w, h);
  const {f0, fs, n} = S.spec, lo = f0 - fs / 2, X = f => (f - lo) / fs * w, H = h - 16;
  const sorted = Float32Array.from(avg).sort(), floor = sorted[n >> 1] - 12, span = Math.max(60, sorted[n - 1] - floor + 10);
  cx.font = '10px ui-monospace,monospace'; cx.textAlign = 'center';
  for (let f = Math.ceil(lo / 1e5) * 1e5; f < lo + fs; f += 1e5) {
    cx.fillStyle = '#ffffff12'; cx.fillRect(X(f), 0, 1, H);
    if (X(f) > 22 && X(f) < w - 22) { cx.fillStyle = '#8b97a8'; cx.fillText((f / 1e6).toFixed(1), X(f), h - 4); }
  }
  const ch = S.state && S.state.channel.freq_hz;
  if (ch) {
    const locked = S.state.signal.locked, a = X(ch - 6250), b = Math.max(6, X(ch + 6250) - a);
    cx.fillStyle = locked ? '#3ddc9740' : '#4cc2ff40'; cx.fillRect(a, 0, b, H);
    cx.fillStyle = locked ? '#3ddc97' : '#4cc2ff'; cx.fillRect(X(ch) - .5, 0, 1, H);
  }
  cx.beginPath();
  for (let i = 0; i < n; i++) { const y = H - (avg[i] - floor) / span * H; i ? cx.lineTo(i / n * w, y) : cx.moveTo(0, y); }
  cx.strokeStyle = '#7fd3ff'; cx.lineWidth = 1; cx.stroke();
  cx.lineTo(w, H); cx.lineTo(0, H); cx.fillStyle = '#4cc2ff18'; cx.fill();
}
const freqAt = e => { const r = cv.getBoundingClientRect(); return Math.round((S.spec.f0 + ((e.clientX - r.left) / r.width - .5) * S.spec.fs) / RASTER) * RASTER; };
cv.addEventListener('click', e => { if (S.spec) tune(freqAt(e)); });
cv.addEventListener('pointermove', e => {
  if (!S.spec) return;
  const t = $('tip'), r = cv.getBoundingClientRect(); t.classList.remove('hidden'); t.textContent = mhz(freqAt(e)) + ' MHz';
  t.style.left = Math.min(r.width - t.offsetWidth - 4, e.clientX - r.left + 10) + 'px';
});
cv.addEventListener('pointerleave', () => $('tip').classList.add('hidden'));
new ResizeObserver(() => mark('spec')).observe(cv);

// ------------------------------------------------------------------ audio
let actx = null, vol = null, nextT = 0;
function play(buf, dv) {
  if (!actx || !S.listening || S.playing) return;
  const rate = dv.getUint32(1, true), pcm = new Int16Array(buf.slice(6));
  const ab = actx.createBuffer(1, pcm.length, rate), d = ab.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) d[i] = pcm[i] / 32768;
  const src = actx.createBufferSource(); src.buffer = ab; src.connect(vol);
  if (nextT < actx.currentTime) nextT = actx.currentTime + 0.2;
  if (nextT > actx.currentTime + 2) return;                       // a stalled tab: do not build up delay
  src.start(nextT); nextT += pcm.length / rate;
}
$('audioBtn').onclick = () => {
  if (!actx) { actx = new (window.AudioContext || window.webkitAudioContext)(); vol = actx.createGain(); vol.gain.value = +$('vol').value; vol.connect(actx.destination); }
  S.listening = !S.listening; nextT = 0;
  if (S.listening) actx.resume(); else actx.suspend();
  $('audioBtn').classList.toggle('on', S.listening); $('audioBtn').textContent = S.listening ? '🔊 Listening' : '🔈 Listen';
  send({type: 'audio', enabled: S.listening});
};
$('slotSel').value = store.get('slot') || '0';
$('slotSel').onchange = () => { store.set('slot', $('slotSel').value); send({type: 'listen', slot: +$('slotSel').value}); };
$('vol').oninput = () => { if (vol) vol.gain.value = +$('vol').value; };

// ------------------------------------------------------------------ controls
function tune(f) { store.set('freq', f); send({type: 'channel', freq_hz: f}); }
$('freq').onchange = () => {
  let f = parseFloat($('freq').value.replace(',', '.')); if (f < 1e5) f *= 1e6;
  if (f >= 1e6 && f <= 6e9) { tune(Math.round(f)); } else { note('Type the channel frequency in MHz, for example 446.10625'); if (S.state) $('freq').value = mhz(S.state.channel.freq_hz); }
};
$('freq').onkeydown = e => { if (e.key === 'Enter') $('freq').blur(); };
$('down').onclick = () => S.state && tune(S.state.channel.freq_hz - 12500);
$('up').onclick = () => S.state && tune(S.state.channel.freq_hz + 12500);
const setGain = () => send({type: 'hardware', gain: $('gainAuto').checked ? null : +$('gain').value});
$('gainAuto').onchange = () => { $('gain').disabled = $('gainAuto').checked; setGain(); };
$('gain').onchange = setGain;
$('gain').oninput = () => { $('gainV').textContent = (+$('gain').value).toFixed(1) + ' dB'; };
$('resume').onclick = () => send({type: 'resume'});
$('clear').onclick = () => { if (confirm('Empty the call history, messages and event log for every viewer?')) send({type: 'clear'}); };
$('csv').href = withToken('api/calls?format=csv');
$('filter').oninput = $('fSlot').onchange = () => mark('calls');
$('rows').onclick = e => { const n = e.target.closest('[data-name]'); if (n) return askName(n.dataset.name); const r = e.target.closest('tr.c'); if (r) { S.open = S.open === +r.dataset.id ? null : +r.dataset.id; mark('calls'); } };
function tab(which) {
  for (const [t, p] of [['tabMsg', 'msgs'], ['tabEv', 'events'], ['tabRec', 'recs']]) {
    $(t).classList.toggle('on', p === which); $(p).classList.toggle('hidden', p !== which);
  }
  mark('events', 'recs');
}
$('tabMsg').onclick = () => tab('msgs'); $('tabEv').onclick = () => tab('events'); $('tabRec').onclick = () => tab('recs');

// ------------------------------------------------------------------ recordings
const au = $('audio');
S.recShown = MAX_ROWS;
$('live').after(speedPicker(au));
const later = (a, b) => a.t_start - b.t_start || a.id.localeCompare(b.id);
const when = t => new Date(t * 1000).toDateString() === new Date().toDateString() ? hms(t) : new Date(t * 1000).toLocaleDateString() + ' ' + hms(t);
const from = r => radio(r.src) ? `${radio(r.src)} (${r.src})` : r.src ?? 'unknown';
const to = r => r.dst == null ? 'unknown' : r.dst === 16777215 ? 'everyone' : r.group ? `TG ${r.dst}${given('g', r.dst) ? ' ' + given('g', r.dst) : ''}` :
  radio(r.dst) ? `${radio(r.dst)} (${r.dst})` : r.dst;
const wavUrl = id => withToken(`api/recordings/${id}.wav`);
const fileName = r => { const d = new Date(r.t_start * 1000), p = n => String(n).padStart(2, '0');
  return ['DMR', `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`, `${p(d.getHours())}-${p(d.getMinutes())}-${p(d.getSeconds())}`, 'S' + r.slot,
          r.dst != null ? 'to' + r.dst : null, r.src != null ? 'from' + r.src : null].filter(Boolean).join('_') + '.wav'; };
const canShare = (() => { try { return !!(navigator.canShare && navigator.canShare({files: [new File([new Uint8Array(1)], 'a.wav', {type: 'audio/wav'})]})); }
                          catch (e) { return false; } })();

function matches(r) {
  const slot = +$('rSlot').value, f = $('rText').value.trim().toLowerCase();
  if (slot && r.slot !== slot || S.group != null && r.dst !== S.group || $('rKept').classList.contains('on') && !r.kept || $('rUnheard').classList.contains('on') && r.heard) return false;
  return !f || [r.src, r.dst, r.alias, r.group ? given('g', r.dst) : null, radio(r.src), r.text].some(v => v != null && String(v).toLowerCase().includes(f));
}
function renderRecs() {
  $('nRec').textContent = S.recs.size;
  renderSetup();
  if ($('recs').classList.contains('hidden')) return;
  const b = S.book;
  $('recNote').textContent = (b.record === false ? 'Recording is off. ' : '') + (b.error ? b.error + '. ' : '') +
    `Recordings stay on this computer, in ${b.temporary ? 'a temporary folder (demo)' : b.folder}.`;
  $('rGroup').classList.toggle('hidden', S.group == null);
  $('rGroup').textContent = S.group == null ? '' : `Only ${given('g', S.group) || 'TG ' + S.group} ×`;
  $('rGroup').classList.add('on');
  const list = [...S.recs.values()].filter(r => r.id === S.playing || matches(r)).sort((x, y) => later(y, x));
  const shown = rowsHeld($('recList'), list.map(r => r.id), S.recShown), more = list.length - shown, rows = list.slice(0, shown).map(r => [r.id, recRow(r)]);
  if (more > 0) rows.push(['more', `<div class="pad"><button class="btn small" data-act="more">Older… (${more})</button></div>`]);
  if (!rows.length) rows.push(['', S.recs.size ?
    '<div class="pad muted">No call matches the filter<br><button class="btn small" data-act="clear">Clear filters</button></div>' :
    '<div class="pad muted">Clear calls will be recorded here, to be played again.</div>']);
  drawRows($('recList'), rows);
}
function recRow(r) {
  const here = r.id === S.playing, on = here && !au.paused;
  return `<div class="rec${here ? ' playing' : ''}${r.heard ? '' : ' new'}" data-id="${esc(r.id)}"><div class="head">
    <button class="bare play" data-act="play" title="${on ? 'Pause' : 'Play'}" aria-label="${on ? 'Pause' : 'Play'}">${on ? '❚❚' : '▶'}</button>
    <button class="bare what" data-act="open" aria-expanded="${S.recOpen === r.id}"><span>${esc(from(r))} → ${esc(to(r))}</span><small>${esc(when(r.t_start))} · S${+r.slot} · ${dur(r.audio_s)}${r.emergency ? ' · emergency' : ''}</small></button>
    <button class="bare star" data-act="keep" aria-pressed="${r.kept}" title="${r.kept ? 'Do not keep' : 'Keep'}" aria-label="${r.kept ? 'Do not keep' : 'Keep'}">${r.kept ? '★' : '☆'}</button>
    </div>${said(r)}${S.recOpen === r.id ? recInfo(r) : ''}</div>`;
}
const WAIT = {pending: 'transcribing…', unavailable: 'waiting for the speech model', dropped: 'not transcribed: too many at the same time', error: 'not transcribed: error', no_speech: 'no words recognised', filtered: 'no words recognised'};
const said = r => r.text ? `<div class="said">${esc(r.text)}</div>` : WAIT[r.stt_status] ? `<div class="said none" title="${esc(r.stt_reason)}">${WAIT[r.stt_status]}</div>` : '';
function nameButtons(c) {
  return (c.group && c.dst != null ? `<button class="btn small" data-name="g ${+c.dst}">Name the group</button>` : '') +
    (c.src != null ? `<button class="btn small" data-name="r ${+c.src}">Name the radio</button>` : '');
}
function recInfo(r) {
  const kv = [['Channel', r.freq_hz ? mhz(r.freq_hz) + ' MHz' : null], ['Mode', r.mode], ['Colour code', r.cc], ['Type', r.group ? 'group call' : 'private call'],
    ['From', r.src], ['To', r.dst], ['Alias', r.alias], ['Joined late', r.late_entry ? 'yes' : null], ['Bit errors', r.ber == null ? null : pct(r.ber)],
    ['Position', r.gps ? `${r.gps.lat.toFixed(5)}, ${r.gps.lon.toFixed(5)}` : null]];
  return `<div class="info">${kv.filter(([, v]) => v != null && v !== '').map(([k, v]) => `<span>${k} <b>${esc(v)}</b></span>`).join('')}
    <div class="acts"><a class="btn small" href="${esc(wavUrl(r.id) + (TOKEN ? '&' : '?') + 'download=1')}" download="${esc(fileName(r))}">Download</a>
    ${canShare ? '<button class="btn small" data-act="share">Share</button>' : ''}
    ${r.group && r.dst != null ? '<button class="btn small" data-act="group">Only this group</button>' : ''}${nameButtons(r)}
    <button class="btn small" data-act="again" title="Write down again what is said">Transcribe again</button>
    <button class="btn small" data-act="erase">Erase</button></div></div>`;
}
async function change(url, body, method = 'POST') {
  try {
    const r = await fetch(withToken(url), {method, headers: {'Content-Type': 'application/json'}, body: body && JSON.stringify(body)});
    if (!r.ok) note((await r.json().catch(() => ({}))).error || `Not done (${r.status})`);
  } catch (e) { note('Not done: the server does not answer'); }
}

// ---- the player: one after another, and the receiver is silent while a recording is being heard
function playRec(r) {
  S.playing = r.id; S.recs.get(r.id).heard = true;
  $('player').classList.remove('hidden');
  au.src = wavUrl(r.id);
  au.play().catch(() => {});                          // autoplay refused: the controls are there
  change(`api/recordings/${r.id}`, {heard: true});
  mark('recs');
}
function live() {
  if (!S.playing) return;
  S.playing = null; au.pause(); au.removeAttribute('src'); au.load();
  $('player').classList.add('hidden'); nextT = 0;
  mark('recs');
}
function step(dir) {
  const cur = S.recs.get(S.playing);
  if (!cur) return live();
  const list = [...S.recs.values()].filter(r => matches(r) && later(r, cur) * dir > 0).sort((x, y) => later(x, y) * dir);
  if (list.length) playRec(list[0]); else if (dir > 0) live();
}
au.onended = () => step(1);
au.onerror = () => { if (S.playing && au.getAttribute('src')) step(1); };
au.onplay = au.onpause = () => mark('recs');
$('prev').onclick = () => step(-1); $('next').onclick = () => step(1); $('live').onclick = live;

async function share(r) {
  try {
    const blob = await (await fetch(wavUrl(r.id))).blob();
    await navigator.share({files: [new File([blob], fileName(r), {type: 'audio/wav'})]});
  } catch (e) { if (e.name !== 'AbortError') note('It could not be shared'); }
}
$('recList').onclick = e => {
  const n = e.target.closest('[data-name]'); if (n) return askName(n.dataset.name);
  const b = e.target.closest('[data-act]'); if (!b) return;
  if (b.dataset.act === 'clear') {
    $('rSlot').value = '0'; $('rText').value = ''; S.group = null;
    for (const id of ['rKept', 'rUnheard']) chip(id, false);
    return mark('recs');
  }
  if (b.dataset.act === 'more') { S.recShown += MAX_ROWS; return mark('recs'); }
  const r = S.recs.get(b.closest('.rec').dataset.id); if (!r) return;
  switch (b.dataset.act) {
    case 'play': if (S.playing !== r.id) playRec(r); else if (au.paused) au.play(); else au.pause(); return;
    case 'open': S.recOpen = S.recOpen === r.id ? null : r.id; return mark('recs');
    case 'keep': return change(`api/recordings/${r.id}`, {kept: !r.kept});
    case 'share': return share(r);
    case 'again': return change(`api/recordings/${r.id}/transcribe`, {});
    case 'group': S.group = r.dst; return mark('recs');
    case 'erase': if (confirm(r.kept ? 'Erase this favourite recording?' : 'Erase this recording?')) change(`api/recordings/${r.id}`, null, 'DELETE');
  }
};
function chip(id, on) { $(id).classList.toggle('on', on); $(id).setAttribute('aria-pressed', on); }
for (const id of ['rKept', 'rUnheard']) $(id).onclick = () => { chip(id, !$(id).classList.contains('on')); mark('recs'); };
$('rGroup').onclick = () => { S.group = null; mark('recs'); };
$('rText').oninput = $('rSlot').onchange = () => mark('recs');

// ---- how long they are kept, and erasing them all (a second tap on the same button does it)
let asked = '';
const span = m => !m ? 'Never erase' : m < 60 ? `${m} min` : m <= 1440 ? `${m / 60} h` : `${m / 1440} days`;
$('recCsv').href = withToken('api/recordings?format=csv');
function renderSetup() {
  const b = S.book;
  $('recOn').checked = !!b.record;
  $('recSize').textContent = `⏱ ${span(b.minutes)} · ${Math.round(b.bytes / 1e6)} MB`;
  $('recMinutes').innerHTML = b.lengths.map(m => `<button type="button" class="btn small${m === b.minutes ? ' on' : ''}" aria-pressed="${m === b.minutes}" data-min="${+m}">${span(m)}</button>`).join('');
  $('eraseAll').classList.toggle('hidden', ![...S.recs.values()].some(r => r.kept));
  $('eraseSome').textContent = 'Erase all but ★' + (asked === 'eraseSome' ? '  ?' : '');
  $('eraseAll').textContent = 'Erase everything, ★ too' + (asked === 'eraseAll' ? '  ?' : '');
}
$('rSetup').onclick = () => { asked = ''; renderSetup(); $('recDlg').showModal(); };
$('openSpeech').onclick = () => { $('recDlg').close(); if (parent !== window && parent.openSpeech) parent.openSpeech(); else location.assign('../' + location.search + '#speech'); };
$('recOn').onchange = () => change('api/recordings/settings', {record: $('recOn').checked});
$('recMinutes').onclick = e => { const b = e.target.closest('[data-min]'); if (!b) return;
  const m = +b.dataset.min, now = S.book.minutes;
  if (m && (!now || m < now) && !confirm(`Recordings without ★ older than ${span(m)} will be erased now, with their text. Continue?`)) return;
  change('api/recordings/settings', {minutes: m}); };
for (const id of ['eraseSome', 'eraseAll']) $(id).onclick = () => {
  if (asked !== id) { asked = id; return renderSetup(); }
  asked = ''; live(); $('recDlg').close(); change('api/recordings/delete', {kept: id === 'eraseAll'});
};

// ---- names
let naming = '';
function askName(key) {
  naming = key;
  $('nameTitle').textContent = key[0] === 'g' ? 'Name the group' : 'Name the radio';
  $('nameNum').textContent = key.slice(2);
  $('nameText').value = S.book.names[key] || '';
  $('nameDlg').returnValue = '';
  $('nameDlg').showModal();
}
$('nameDlg').onclose = () => { if ($('nameDlg').returnValue === 'ok') change('api/names', {key: naming, name: $('nameText').value}); };
// Enter accepts: without this the browser would take the first button, Cancel
$('nameText').onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); $('nameDlg').close('ok'); } };

mark('state', 'slots', 'calls', 'msgs', 'events', 'recs');
connect();
