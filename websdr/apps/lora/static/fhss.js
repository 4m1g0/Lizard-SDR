'use strict';
/* Lizard SDR · LoRa — pictures of LR-FHSS: live hops around the channel, the hops of one packet, and one hop bit by bit.  Vanilla JS; the list and the
   fields are in packets.js, the messages come from lora.js. */
(() => {
const $ = id => document.getElementById(id);
const send = o => window.loraSend && window.loraSend(o);
const F = {sel: null, det: null, hot: -1, pick: 0, shown: false, live: false, lines: [], n: 0, lo: -110, hi: -60, range: false};
const fx = (v, d = 1) => v == null ? '—' : (+v).toFixed(d);
const mhz = (f, d = 4) => (f / 1e6).toFixed(d);
const COLOR = {head: '#4cc2ff', ok: '#3ddc97', fix: '#ffb84d', bad: '#ff6b6b'};
const kind = h => !h.ok ? 'bad' : h.kind === 'header' ? 'head' : h.errors ? 'fix' : 'ok';
const hopName = h => h.kind === 'header' ? 'header' + (h.index ? ` (${h.index} more after it)` : ' (the last one)') : 'data ' + (h.index + 1);

/* ---------- colours: as the rest of the page ---------- */
const LUT = new Uint32Array(256);
[[0, 8, 8, 28], [.14, 20, 40, 120], [.3, 20, 120, 200], [.45, 30, 200, 190], [.6, 110, 230, 80], [.78, 250, 220, 40], [.92, 250, 110, 30], [1, 255, 250, 235]].forEach((b, k, st) => {
  if (!k) return;
  const a = st[k - 1];
  for (let i = Math.round(a[0] * 255); i <= Math.round(b[0] * 255); i++) {
    const u = (i / 255 - a[0]) / (b[0] - a[0]), c = [1, 2, 3].map(j => Math.max(0, Math.min(255, Math.round(a[j] + (b[j] - a[j]) * u))));
    LUT[i] = (255 << 24) | (c[2] << 16) | (c[1] << 8) | c[0];
  }
});

/* ---------- what is shown ---------- */
window.addEventListener('lora-msg', ev => { const m = ev.detail; if (m.type === 'fhss_detail' && m.id === F.sel) { const same = F.det && F.det.id === m.id; F.det = m; if (!same) F.pick = first(m); show(); } });
window.addEventListener('hops-select', ev => { F.sel = ev.detail.id; F.det = null; F.hot = -1; F.live = F.sel == null; show(); });
window.addEventListener('hops-shown', ev => { F.shown = ev.detail.on; show(); });
window.addEventListener('lora-open', () => { F.sent = false; show(); });
document.querySelectorAll('#fhMode button').forEach(b => b.onclick = () => { F.live = b.dataset.m === 'live'; show(); });
function first(m) { const i = m.packet.hops.findIndex((h, k) => h.kind === 'data' && m.waves && m.waves[k]); return Math.max(0, i); }
function show() {
  const live = F.live || F.sel == null, want = F.shown && live;
  if (want !== !!F.sent) { F.sent = want; send({type: 'fhss_live', on: want}); }
  document.querySelectorAll('#fhMode button').forEach(b => { b.classList.toggle('on', (b.dataset.m === 'live') === live); b.disabled = b.dataset.m === 'packet' && F.sel == null; });
  $('fhLive').classList.toggle('hidden', !live); $('fhPacket').classList.toggle('hidden', live || !F.det); $('fhLegend').classList.toggle('hidden', live);
  $('fhInfo').textContent = live ? 'live' : F.det ? `${F.det.packet.hops.length} hops in ${fx(F.det.packet.airtime_ms / 1000, 2)} s · click one to look inside it` : '';
  if (live || !F.det) return;
  $('fhHops').innerHTML = F.det.packet.hops.map((o, i) => `<tr data-i="${i}"><td class="h-${kind(o)}">${o.kind === 'header' ? 'header' : 'data ' + (o.index + 1)}</td><td>${fx(o.t_ms, 0)} ms</td><td>${mhz(o.freq_hz)}</td><td>${o.snr_db == null ? '—' : fx(o.snr_db) + ' dB'}</td>` +
    `<td>${o.outside ? 'outside the capture' : !o.ok && o.kind === 'header' ? 'not decoded' : o.errors == null ? '—' : o.errors + ' of ' + (o.kind === 'header' ? 112 : o.bits)}</td></tr>`).join('');
  draw(); pick(F.pick);
}

/* ---------- live hops ---------- */
const wf = $('fhWf'), wx = wf.getContext('2d');
window.addEventListener('lora-hops', ev => {
  const dv = new DataView(ev.detail), n = dv.getUint16(17, true), lo = dv.getFloat64(1, true), hi = dv.getFloat64(9, true);
  if (ev.detail.byteLength < 19 + n) return;
  if (n !== F.n || lo !== F.f0 || hi !== F.f1) {
    F.n = n; F.f0 = lo; F.f1 = hi; F.range = false; F.lines = [];
    wf.width = n; wf.height = 200; wx.fillStyle = '#05070a'; wx.fillRect(0, 0, n, 200);
    $('fhLo').textContent = mhz(lo, 3); $('fhMid').textContent = mhz((lo + hi) / 2, 3) + ' MHz'; $('fhHi').textContent = mhz(hi, 3);
  }
  F.lines.push(new Uint8Array(ev.detail, 19, n));
  if (F.lines.length > 200) F.lines.shift();
});
function flush() {
  const ls = F.lines.splice(0), k = ls.length;
  if (k) {
    const s = Array.from(ls[k - 1]).sort((a, b) => a - b), fl = -130 + s[s.length >> 1] / 2, lo = fl + 2, hi = Math.max(fl + 26, -130 + s[s.length - 1] / 2);
    const g = F.range ? .05 : 1; F.lo += (lo - F.lo) * g; F.hi += (hi - F.hi) * g; F.range = true;
    const img = wx.createImageData(F.n, k), u = new Uint32Array(img.data.buffer);
    ls.forEach((v, r) => { for (let x = 0; x < F.n; x++) u[(k - 1 - r) * F.n + x] = LUT[Math.max(0, Math.min(255, ((-130 + v[x] / 2 - F.lo) / (F.hi - F.lo) * 255) | 0))]; });
    wx.drawImage(wf, 0, 0, F.n, 200 - k, 0, k, F.n, 200 - k); wx.putImageData(img, 0, 0);
  }
  requestAnimationFrame(flush);
}
requestAnimationFrame(flush);

/* ---------- the hops of one packet ---------- */
const mc = $('fhMap'), mx = mc.getContext('2d');
function geometry() {
  const p = F.det.packet, m = F.det.map, end = Math.max(...p.hops.map(h => h.t_ms + h.ms)), fs = p.hops.map(h => h.freq_hz);
  return m || {t0_ms: -100, t1_ms: end + 100, f0_hz: Math.min(...fs) - 5000, f1_hz: Math.max(...fs) + 5000};
}
function draw() {
  if (!F.det || !F.shown) return;
  const r = mc.getBoundingClientRect(), dpr = window.devicePixelRatio || 1, W = r.width, H = r.height, g = geometry(), m = F.det.map;
  if (!W) return;
  mc.width = W * dpr; mc.height = H * dpr; mx.setTransform(dpr, 0, 0, dpr, 0, 0);
  mx.fillStyle = '#05070a'; mx.fillRect(0, 0, W, H);
  if (m) {
    const bin = atob(m.u8_b64), im = new ImageData(m.cols, m.rows), u = new Uint32Array(im.data.buffer);
    for (let y = 0; y < m.rows; y++) for (let x = 0; x < m.cols; x++) u[(m.rows - 1 - y) * m.cols + x] = LUT[bin.charCodeAt(y * m.cols + x)];
    const c = document.createElement('canvas'); c.width = m.cols; c.height = m.rows; c.getContext('2d').putImageData(im, 0, 0);
    mx.imageSmoothingEnabled = false; mx.drawImage(c, 0, 0, W, H);
  }
  const X = t => (t - g.t0_ms) / (g.t1_ms - g.t0_ms) * W, Y = f => H - (f - g.f0_hz) / (g.f1_hz - g.f0_hz) * H;
  F.det.packet.hops.forEach((h, i) => {
    const hh = Math.max(9, 900 / (g.f1_hz - g.f0_hz) * H);
    mx.strokeStyle = COLOR[kind(h)]; mx.lineWidth = i === F.hot || i === F.pick ? 3 : 1.3;
    mx.strokeRect(X(h.t_ms), Y(h.freq_hz) - hh / 2, X(h.t_ms + h.ms) - X(h.t_ms), hh);
  });
  mx.fillStyle = '#9fb0c4'; mx.font = '10px ui-monospace,Consolas,monospace';
  mx.textBaseline = 'top'; mx.fillText(mhz(g.f1_hz, 3) + ' MHz', 4, 3); mx.textBaseline = 'bottom'; mx.fillText(mhz(g.f0_hz, 3) + ' MHz', 4, H - 3);
  mx.textAlign = 'right'; mx.fillText(fx(g.t1_ms / 1000, 2) + ' s', W - 4, H - 3); mx.textAlign = 'left';
}
function at(e) {
  const r = mc.getBoundingClientRect(), g = geometry(), t = g.t0_ms + (e.clientX - r.left) / r.width * (g.t1_ms - g.t0_ms);
  return {r, t, f: g.f1_hz - (e.clientY - r.top) / r.height * (g.f1_hz - g.f0_hz), i: F.det.packet.hops.findIndex(h => t >= h.t_ms && t < h.t_ms + h.ms)};
}
mc.onpointermove = e => {
  if (!F.det) return;
  const {r, t, f, i} = at(e), o = F.det.packet.hops[i], tip = $('fhTip');
  hot(i);
  tip.classList.remove('hidden');
  tip.textContent = `${fx(t, 0)} ms · ${mhz(f)} MHz` + (o ? ` · ${o.kind === 'header' ? 'header' : 'data ' + (o.index + 1)} at ${mhz(o.freq_hz)}` : '');
  tip.style.left = Math.max(0, Math.min(e.clientX - r.left + 12, r.width - 260)) + 'px'; tip.style.top = Math.max(2, e.clientY - r.top - 26) + 'px';
};
mc.onpointerdown = mc.onpointermove;
mc.onclick = e => { if (F.det) { const {i} = at(e); if (i >= 0) pick(i); } };
mc.onpointerleave = e => { if (e.pointerType !== 'touch') { $('fhTip').classList.add('hidden'); hot(-1); } };
function hot(i) { if (i === F.hot) return; F.hot = i; [...$('fhHops').children].forEach((tr, k) => tr.classList.toggle('hot', k === i)); draw(); }
$('fhHops').onpointerover = e => { const tr = e.target.closest('tr'); if (tr) hot(+tr.dataset.i); };
$('fhHops').onpointerleave = () => hot(-1);
$('fhHops').onclick = e => { const tr = e.target.closest('tr'); if (tr) pick(+tr.dataset.i); };

/* ---------- one hop, bit by bit ---------- */
const bc = $('fhBits'), bx = bc.getContext('2d'), GAP = 40;
function pick(i) {
  if (!F.det) return;
  const hs = F.det.packet.hops;
  F.pick = Math.max(0, Math.min(hs.length - 1, i));
  const h = hs[F.pick];
  $('fhHopName').textContent = `${hopName(h)} · ${mhz(h.freq_hz)} MHz · ${F.pick + 1} of ${hs.length}`;
  $('fhPrev').disabled = F.pick === 0; $('fhNext').disabled = F.pick === hs.length - 1;
  [...$('fhHops').children].forEach((tr, k) => tr.classList.toggle('sel', k === F.pick));
  draw(); bits();
}
$('fhPrev').onclick = () => pick(F.pick - 1);
$('fhNext').onclick = () => pick(F.pick + 1);
/* The same bits sent without noise and received through the same filter (half a period of a cosine, two bits long). */
function ideal(b) {
  const n = 4 * b.length, ph = [0], out = {hz: [], deg: [0]}, taps = [-4, -3, -2, -1, 0, 1, 2, 3, 4].map(k => Math.cos(Math.PI * k / 8));
  for (let i = 0; i < n; i++) ph.push(ph[i] + (b[i >> 2] ? 1 : -1) * Math.PI / 8);
  const p = i => i < 0 ? ph[0] : i > n ? ph[n] : ph[i], z = [];
  for (let i = 0; i <= n; i++) z.push(taps.reduce((s, w, k) => [s[0] + w * Math.cos(p(i + k - 4)), s[1] + w * Math.sin(p(i + k - 4))], [0, 0]));
  for (let i = 0; i < n; i++) {
    const [a, c] = z[i], [d, e] = z[i + 1], st = Math.atan2(e * a - d * c, d * a + e * c);
    out.hz.push(st * 1953.125 / (2 * Math.PI)); out.deg.push(out.deg[i] + st * 180 / Math.PI);
  }
  return out;
}
function bits() {
  const r = bc.getBoundingClientRect(), dpr = window.devicePixelRatio || 1, W = r.width, H = r.height, c = bx;
  if (!W || !F.det) return;
  bc.width = W * dpr; bc.height = H * dpr; c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.fillStyle = '#05070a'; c.fillRect(0, 0, W, H);
  const h = F.det.packet.hops[F.pick], w = F.det.waves && F.det.waves[F.pick];
  if (!w) {
    c.fillStyle = '#8b97a8'; c.font = '13px system-ui'; c.textAlign = 'center';
    c.fillText(!F.det.waves ? 'The signal is only kept for the last 20 LR-FHSS packets' : h.outside ? 'This hop was outside the capture' : 'This hop was not received', W / 2, H / 2); return;
  }
  const rx = [0, 0, ...[...w.bits].map(Number)], tx = w.sent ? [0, 0, ...[...w.sent].map(Number)] : null, n = rx.length, id = ideal(tx || rx);
  const X = b => GAP + b / n * (W - GAP - 6), cell = X(1) - X(0), top = 16, row = 18, y1 = top + row + 6, h1 = (H - y1 - 20) * .52, y2 = y1 + h1 + 14, h2 = H - y2 - 6;
  c.textBaseline = 'middle'; c.textAlign = 'center';
  // parts of the hop
  const parts = h.kind === 'header' ? [[0, 2, 'guard'], [2, 42, 'coded'], [42, 74, 'sync word'], [74, 114, 'coded']] : [[0, 2, 'guard'], [2, n, 'coded data']];
  c.font = '10px system-ui';
  parts.forEach(([a, b, t], i) => {
    c.fillStyle = ['#8b97a8', '#4cc2ff', '#b48cff', '#4cc2ff'][i]; c.fillRect(X(a) + 1, 13, X(b) - X(a) - 2, 2);
    if (X(b) - X(a) > c.measureText(t).width + 4) c.fillText(t, (X(a) + X(b)) / 2, 7);
  });
  // bits: the brighter, the surer; a wrong one is red over all the picture
  for (let i = 0; i < n; i++) {
    const bad = tx && tx[i] !== rx[i], sure = i < 2 ? .4 : Math.min(1, .3 + w.soft[i - 2] / 12);
    if (bad) { c.fillStyle = '#ff6b6b33'; c.fillRect(X(i), y1, cell, H - y1); }
    c.globalAlpha = bad ? 1 : sure; c.fillStyle = bad ? '#ff6b6b' : rx[i] ? '#3ddc97' : '#2f5f8a'; c.fillRect(X(i) + .5, top, Math.max(1, cell - 1), row); c.globalAlpha = 1;
    if (cell > 7) { c.fillStyle = bad || rx[i] ? '#04202e' : '#cfe3f5'; c.font = '600 11px ui-monospace,Consolas,monospace'; c.fillText(rx[i], X(i + .5), top + row / 2 + 1); }
  }
  const Yf = v => y1 + h1 / 2 - Math.max(-1, Math.min(1, v / 200)) * h1 / 2;
  const mean = a => a.reduce((s, v) => s + v, 0) / a.length, off = mean(w.deg) - mean(id.deg);                  // the phase has no origin
  const dl = Math.min(...id.deg, ...w.deg.map(v => v - off)), dh = Math.max(...id.deg, ...w.deg.map(v => v - off)), Yp = v => y2 + h2 - (v - dl) / Math.max(90, dh - dl) * h2;
  c.lineWidth = 1; c.strokeStyle = '#ffffff14'; c.beginPath();
  for (let i = 0; i <= n; i++) { c.moveTo(X(i), y1); c.lineTo(X(i), H - 6); }
  c.stroke();
  c.setLineDash([3, 3]); c.strokeStyle = '#ffffff30'; c.beginPath(); [122, 0, -122].forEach(v => { c.moveTo(GAP, Yf(v)); c.lineTo(W - 6, Yf(v)); }); c.stroke(); c.setLineDash([]);
  c.textAlign = 'right'; c.fillStyle = '#9fb0c4'; c.font = '10px ui-monospace,Consolas,monospace';
  c.fillText('+122', GAP - 4, Yf(122)); c.fillText('Hz', GAP - 4, Yf(0)); c.fillText('−122', GAP - 4, Yf(-122));
  c.fillText(Math.round(dh / 360 * 10) / 10 + '', GAP - 4, y2 + 5); c.fillText('turns', GAP - 4, y2 + h2 / 2); c.fillText(Math.round(dl / 360 * 10) / 10 + '', GAP - 4, y2 + h2 - 5);
  const line = (v, x, y, col, wd) => { c.strokeStyle = col; c.lineWidth = wd; c.beginPath(); v.forEach((q, i) => i ? c.lineTo(x(i), y(q)) : c.moveTo(x(i), y(q))); c.stroke(); };
  line(w.hz, i => X((i + .5) / 4), Yf, '#4cc2ff', 2); line(id.hz, i => X((i + .5) / 4), Yf, '#ffffffb0', 1);
  line(w.deg, i => X(i / 4), v => Yp(v - off), '#ffb84d', 2); line(id.deg, i => X(i / 4), Yp, '#ffffffb0', 1);
  F.cells = {X, n, rx, tx, w};
}
bc.onpointermove = e => {
  if (!F.cells || !F.det || !F.det.waves || !F.det.waves[F.pick]) return;
  const r = bc.getBoundingClientRect(), {n, rx, tx, w} = F.cells, i = Math.floor((e.clientX - r.left - GAP) / (r.width - GAP - 6) * n), tip = $('fhBitTip');
  tip.classList.toggle('hidden', i < 0 || i >= n);
  if (i < 0 || i >= n) return;
  tip.textContent = `bit ${i + 1}: ${rx[i]}` + (tx && tx[i] !== rx[i] ? `, wrong: it was ${tx[i]}` : '') + ` · ${fx(i * 2.048, 0)} ms` + (i < 2 ? ' · guard' : ` · reliability ${fx(w.soft[i - 2])}`);
  tip.style.left = Math.max(0, Math.min(e.clientX - r.left + 12, r.width - 230)) + 'px'; tip.style.top = '38px';
};
bc.onpointerdown = bc.onpointermove;
bc.onpointerleave = e => { if (e.pointerType !== 'touch') $('fhBitTip').classList.add('hidden'); };
window.addEventListener('resize', () => { if (F.det && F.shown && !F.live) { draw(); bits(); } });
})();
