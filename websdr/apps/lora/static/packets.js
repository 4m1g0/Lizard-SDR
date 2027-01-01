'use strict';
/* Lizard SDR · LoRa — the packets: one list for LoRa and LR-FHSS, and everything about the selected one: what it says (LoRaWAN, Meshtastic or bytes)
   and how it was sent.  The pictures of the chirps are in chirps.js and the ones of the hops in fhss.js.  Vanilla JS. */
(() => {
const $ = id => document.getElementById(id);
const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const send = o => window.loraSend && window.loraSend(o);
const TOKEN = new URLSearchParams(location.search).get('token'), tq = TOKEN ? '?token=' + encodeURIComponent(TOKEN) : '';
const P = {all: new Map(), sel: null, detail: null, spec: null, stages: false, ignore: false};       // all: by key, "L12" or "H3"
const KEEP = 800, SHOW = 400;
const hops = p => p.modulation === 'lrfhss', key = p => (hops(p) ? 'H' : 'L') + p.id, lora = () => !!P.sel && !hops(P.sel);
const name = p => (hops(p) ? '#H' : '#') + p.id;
const hex2 = n => n.toString(16).toUpperCase().padStart(2, '0');
const badge = s => s === 'ok' ? '<span class="badge ok">MIC OK</span>' : s === 'bad' ? '<span class="badge bad">MIC bad</span>' : '<span class="badge unk">MIC unknown (no key)</span>';
window.loraPackets = () => [...P.all.values()];

/* ---------- messages from lora.js ---------- */
window.addEventListener('lora-msg', ev => {
  const m = ev.detail;
  switch (m.type) {
    case 'packet': case 'fhss_packet': add(m); renderList(); if (P.sel && key(m) === key(P.sel)) { P.sel = m; renderSheet(); } break;
    case 'debug_list': case 'fhss_list': m.packets.forEach(add); renderList(); if (P.sel && P.all.has(key(P.sel))) { P.sel = P.all.get(key(P.sel)); if (hops(P.sel)) ask(); renderSheet(); } break;
    case 'debug_update': m.items.forEach(i => { const p = P.all.get('L' + i.id); if (p) p.debug = i.debug; }); renderList(); if (lora()) ask(); break;
    case 'debug_detail': if (lora() && m.id === P.sel.id) { P.detail = m.debug; renderSheet(); } break;
    case 'fhss_detail': if (P.sel && hops(P.sel) && m.id === P.sel.id) { P.detail = m.packet.debug; renderSheet(); } break;
    case 'symbols': if (lora() && m.id === P.sel.id) { P.spec = spectra(m); renderSymbols(); } break;
    case 'debug_decode': onDecode(m); break;
    case 'debug_autotry': onTry(m); break;
    case 'cleared': case 'fhss_cleared': for (const [k, p] of P.all) if (hops(p) === (m.type === 'fhss_cleared')) P.all.delete(k); if (P.sel && !P.all.has(key(P.sel))) select(null); renderList(); break;
  }
});
window.addEventListener('lora-open', () => send({type: 'fhss_list'}));
function add(p) { P.all.set(key(p), p); while (P.all.size > KEEP) P.all.delete(P.all.keys().next().value); }

/* ---------- list ---------- */
const netOf = p => (p.debug && p.debug.network) || 'unknown';
const NET = {lorawan: 'LoRaWAN', meshtastic: 'Meshtastic'};
function passes(p) {
  const net = $('fNet').value, mod = $('fMod').value, q = $('fDev').value.trim().toLowerCase().replace(/^(0x|!)/, ''), d = p.debug || {};
  if (net !== 'all' && netOf(p) !== net || mod !== 'all' && (mod === 'lrfhss') !== hops(p) || $('fCrc').checked && !(p.decoded && p.decoded.crc_ok === true)) return false;
  if (!q) return true;
  const h = d.meshtastic && d.meshtastic.header, l = d.lorawan || {};
  return [l.devaddr, l.dev_eui, h && h.sender_str, h && h.dest_str].some(x => x && String(x).toLowerCase().includes(q));
}
function crcOf(p) {
  const d = p.decoded;
  return !d || !d.header_ok ? '<span class="dim">—</span>' : d.crc_ok === true ? '<span class="ok">✓</span>' : d.crc_ok === false ? '<span class="bad">✗</span>' : '<span class="dim">none</span>';
}
function status(p) {
  const d = p.debug || {};
  if (d.lorawan) return d.lorawan.mic_status === 'ok' ? ' <span class="ok" title="MIC correct">✓ MIC</span>' : d.lorawan.mic_status === 'bad' ? ' <span class="bad" title="The MIC is not the one of the key">✗ MIC</span>' : ' <span class="dim" title="MIC not checked: no key for this device">no key</span>';
  if (d.meshtastic) return d.meshtastic.decrypted ? '' : ' <span class="dim">encrypted</span>';
  return '';
}
function content(p) {
  const d = p.decoded, s = p.debug && p.debug.summary;
  if (!d) return '<span class="dim">not decoded</span>';
  if (!d.header_ok) return '<span class="dim">invalid header</span>';
  if (hops(p) && !d.crc_ok) return '<span class="dim">could not be corrected</span>';
  return esc((netOf(p) !== 'unknown' && s) || (/^[\x20-\x7e]{3,}$/.test(d.payload_ascii || '') && !/^\.+$/.test(d.payload_ascii) ? d.payload_ascii : d.payload_hex || ''));
}
const modOf = p => hops(p) ? `LR-FHSS ${p.data_rate ? p.data_rate.replace(/^\S+ /, '') : p.cr} · ${fx(p.bw_hz / 1000, 0)}k` : `LoRa SF${p.sf} · ${p.bw / 1000}k`;
function time(t) { const d = new Date(t * 1000); return d.toLocaleTimeString('en-GB') + '.' + Math.floor(d.getMilliseconds() / 100); }
let queued = 0;
function renderList() { if (!queued) queued = requestAnimationFrame(list); }
/* LoRaWAN devices heard, from the packets of the list (oldest first) */
function devices() {
  const all = new Map();
  for (const p of [...P.all.values()].sort((a, b) => a.t - b.t)) {
    const l = p.debug && p.debug.lorawan, id = l && (l.devaddr || l.dev_eui);
    if (!id || p.decoded && p.decoded.crc_ok === false) continue;
    const d = all.get(id) || {id, up: 0, down: 0, joins: 0, lost: 0, got: 0, fcnt: null};
    all.set(id, d); d.last = p;
    if (!l.devaddr) { d.joins++; continue; }
    if (!l.uplink) { d.down++; continue; }
    d.up++;
    const c = l.fcnt_track || {};
    if (!c.duplicate) { d.got++; d.lost += Math.max(0, c.gap || 0); d.fcnt = l.fcnt32 != null ? l.fcnt32 : l.fcnt16; }
  }
  $('lwBody').innerHTML = [...all.values()].sort((a, b) => b.last.t - a.last.t).map(d =>
    `<tr><td>${esc(d.id)}</td><td>${d.up}</td><td>${d.down}</td><td>${d.joins}</td><td>${fx(d.last.snr_db)} dB</td><td>${d.got ? d.lost + ' (' + Math.round(100 * d.lost / (d.got + d.lost)) + ' %)' : '—'}</td><td>${d.fcnt == null ? '—' : d.fcnt}</td><td>${time(d.last.t)}</td></tr>`).join('')
    || '<tr><td colspan="8" class="dim">No LoRaWAN devices heard yet.</td></tr>';
}
/* Meshtastic traceroutes in the packet list: a request grows on its way out, the reply carries both ways */
function routes() {
  const out = [];
  for (const p of [...P.all.values()].sort((a, b) => b.t - a.t)) {
    const m = p.debug && p.debug.meshtastic, x = m && m.data, r = x && x.portnum === 70 && x.decoded;
    if (!r) continue;
    const h = m.header || {}, from = h.sender_str || '?', to = h.dest_str || '?', reply = !!x.request_id;
    const path = (a, mid, b, snr) => [a, ...(mid || []), b].map((n, i) => esc(n) + (i && snr && snr[i - 1] != null && snr[i - 1] > -32 ? ` <span class="dim">(${fx(snr[i - 1])} dB)</span>` : '')).join(' → ');
    out.push(`<div><span class="dim">${time(p.t)} ${reply ? 'reply' : 'request'}</span> ${reply ? path(to, r.route, from, r.snr_towards_db) : path(from, r.route, '… ' + to, r.snr_towards_db)}` +
      (reply && (r.route_back || (r.snr_back_db || []).length) ? `<br><span class="dim">back</span> ${path(from, r.route_back, to, r.snr_back_db)}` : '') + '</div>');
  }
  $('mRoutes').innerHTML = out.slice(0, 50).join('') || '<span class="muted">No traceroutes heard yet.</span>';
}
function list() {
  queued = 0;
  devices();
  routes();
  const shown = [...P.all.values()].filter(passes).sort((a, b) => b.t - a.t), sel = P.sel && key(P.sel);
  $('pkBody').innerHTML = shown.slice(0, SHOW).map(p => `<tr data-k="${key(p)}" class="${key(p) === sel ? 'sel' : ''}"><td>${time(p.t)}</td><td>${(p.freq_hz / 1e6).toFixed(3)}${p.iq_inverted ? ' <span title="inverted IQ: from a gateway">↓</span>' : ''}</td>` +
    `<td><span class="${hops(p) ? 'm-fh' : 'm-lo'}">${modOf(p)}</span></td><td>${NET[netOf(p)] || '<span class="dim">—</span>'}${status(p)}</td><td>${fx(p.snr_db)} dB</td><td>${fx(p.rssi_dbfs)}</td><td>${fx(p.airtime_ms, 0)} ms</td>` +
    `<td>${p.decoded && p.decoded.header_ok ? p.decoded.length : '—'}</td><td>${crcOf(p)}</td><td class="ct">${content(p)}</td></tr>`).join('');
  $('pkCount').textContent = shown.length === P.all.size ? `${P.all.size} packets` : `${shown.length} of ${P.all.size} packets`;
  $('pkEmpty').classList.toggle('hidden', P.all.size > 0);
}
['fNet', 'fMod', 'fDev', 'fCrc'].forEach(id => $(id).addEventListener('input', renderList));
$('pkBody').addEventListener('click', e => { const tr = e.target.closest('tr'); if (tr) select(P.all.get(tr.dataset.k)); });
$('pkClear').onclick = () => send({type: 'clear'});
$('csvLink').href = 'api/packets?format=csv' + (TOKEN ? '&token=' + encodeURIComponent(TOKEN) : '');
$('jsonLink').href = 'api/debug/export.json' + tq;

/* ---------- the selected one ---------- */
function ask() { send(hops(P.sel) ? {type: 'fhss_get', id: P.sel.id, ignore_crc: P.ignore} : {type: 'debug_get', id: P.sel.id, ignore_crc: P.ignore}); }
function select(p) {
  P.sel = p || null; P.detail = P.spec = null; P.ignore = false;
  $('tryOut').innerHTML = $('decOut').innerHTML = '';
  if (p) {
    if (!hops(p)) { send({type: 'get_packet', id: p.id}); $('dLen').value = p.decoded && p.decoded.length || 20; $('dSf').value = p.sf; }
    ask();
  }
  window.dispatchEvent(new CustomEvent(p && hops(p) ? 'hops-select' : 'lora-select', {detail: {id: p ? p.id : null}}));
  if (p) diagram(hops(p) ? 'lrfhss' : 'lora'); else window.dispatchEvent(new CustomEvent('hops-select', {detail: {id: null}}));
  renderList(); renderSheet(); renderSymbols();
}
function diagram(v) {
  document.querySelectorAll('#diaMod button').forEach(b => b.classList.toggle('on', b.dataset.v === v));
  $('diaLora').classList.toggle('hidden', v !== 'lora'); $('kInfo').classList.toggle('hidden', v !== 'lora');
  $('diaHops').classList.toggle('hidden', v !== 'lrfhss'); $('fhInfo').classList.toggle('hidden', v !== 'lrfhss');
  window.dispatchEvent(new CustomEvent('hops-shown', {detail: {on: v === 'lrfhss'}}));
  window.dispatchEvent(new Event('resize'));
}
document.querySelectorAll('#diaMod button').forEach(b => b.onclick = () => diagram(b.dataset.v));

const fld = (k, v) => `<b>${esc(k)}</b><span>${v}</span>`;
const sub = t => `<div class="sub">${esc(t)}</div>`;
const yn = v => v === true ? 'yes' : v === false ? 'no' : '—';
const fx = (v, d = 1) => v == null ? '—' : (+v).toFixed(d);
function objRows(o, skip = []) {
  let h = '';
  for (const [k, v] of Object.entries(o || {})) {
    if (skip.includes(k) || k === '_unknown') continue;
    if (v && typeof v === 'object' && !Array.isArray(v)) h += sub(k) + objRows(v, skip);
    else h += fld(k, esc(Array.isArray(v) ? JSON.stringify(v) : v));
  }
  return h;
}
function hexView(hex, fields) {
  const n = hex.length / 2; if (!n) return '<span class="dim">no payload</span>';
  const cls = new Array(n).fill('none'), names = new Array(n).fill('');
  (fields || []).forEach(f => { for (let i = f.start; i < Math.min(f.end, n); i++) { cls[i] = f.cls; names[i] = f.name; } });
  let h = '';
  for (let i = 0; i < n; i++) h += `<i class="c-${cls[i]}" title="${esc(names[i])} [${i}]">${hex.substr(2 * i, 2)}</i>`;
  const names2 = [...new Set((fields || []).map(f => f.name))];
  const leg = (fields || []).length ? '<div class="legend">' + (fields || []).map(f => `<i class="c-${f.cls}">${esc(f.name)}</i>`).join('') + '</div>' : '';
  return `<div class="hex">${h}</div>${leg}`;
}
function renderSheet() {
  const p = P.sel, on = !!p;
  $('shHint').classList.toggle('hidden', on); $('shCols').classList.toggle('hidden', !on);
  if (!on) { $('shTitle').textContent = 'Packet'; $('shTools').innerHTML = ''; return; }
  const d = P.detail || p.debug || {}, dec = p.decoded || {}, net = NET[d.network], base = 'api/packets/' + p.id;
  $('shTitle').textContent = `Packet ${name(p)} · ${net || 'unknown protocol'} over ${hops(p) ? 'LR-FHSS' : 'LoRa'} · ${new Date(p.t * 1000).toLocaleTimeString('en-GB')}`;
  $('shTools').innerHTML = hops(p) ? `<a class="btn small" href="api/lrfhss/packets/${p.id}.json${tq}" download>JSON</a>`
    : `<a class="btn small" href="${base}/export.json${tq}" download>JSON</a> <a class="btn small" href="${base}/payload.hex${tq}" download="packet-${p.id}.hex">hex</a> <a class="btn small" href="${base}/iq.cu8${tq}" download>IQ</a>`;
  $('shNetName').textContent = net || 'Contents';
  let h = d.lorawan ? lorawanHtml(d.lorawan, d) : d.meshtastic ? meshHtml(d.meshtastic) : `<div class="note">${dec.crc_ok === false && !P.ignore ? 'The CRC failed, so the contents are not interpreted.' : 'Neither LoRaWAN nor Meshtastic: only the bytes are known.'}</div>`;
  if (dec.crc_ok === false) h += `<label class="tl"><input type="checkbox" id="shIgnore" ${P.ignore ? 'checked' : ''}> interpret it despite the CRC</label>`;
  if (d.note) h += `<div class="note">${esc(d.note)}</div>`;
  if (!d.lorawan && !d.meshtastic && d.meshtastic_probe) h += `<div class="note">Meshtastic: ${esc(d.meshtastic_probe.status)}</div>`;
  const hx = d.payload_hex || dec.payload_hex || '';
  h += '<h4>Bytes</h4>' + hexView(hx, d.fields) + (hx ? `<div class="note">"${esc(dec.payload_ascii)}"</div>` : '');
  $('shNet').innerHTML = h;
  if ($('shIgnore')) $('shIgnore').onchange = e => { P.ignore = e.target.checked; ask(); };
  $('shPhyName').textContent = 'Physical layer: ' + (hops(p) ? 'LR-FHSS' : 'LoRa');
  $('shPhy').innerHTML = hops(p) ? hopsPhy(p, dec) : loraPhy(p, d, dec);
  if (!hops(p)) {
    $('shSyms').innerHTML = symbolsHtml(p, d);
    $('stageBtn').onclick = () => { P.stages = !P.stages; renderSheet(); };
    $('symCopy').onclick = () => navigator.clipboard && navigator.clipboard.writeText((p.symbols || []).join(' ')).catch(() => {});
  }
}
function loraPhy(p, d, dec) {
  const ph = d.phy || {};
  let h = '<div class="fld">' +
    fld('Frequency / BW / SF', `${(p.freq_hz / 1e6).toFixed(4)} MHz · ${p.bw / 1000} kHz · SF${p.sf}`) +
    fld('SNR / RSSI', `${fx(ph.snr_db)} dB / ${fx(ph.rssi_dbfs)} dBFS`) +
    fld('CFO', `${fx(ph.cfo_hz, 0)} Hz` + (ph.cfo_ppm != null ? ` (${fx(ph.cfo_ppm)} ppm)` : '')) +
    fld('Timing offset (STO)', ph.sto_bins == null ? '—' : `${fx(ph.sto_bins, 2)} bins (${fx(ph.sto_us, 1)} µs)`) +
    fld('Sampling clock offset', ph.sfo_ppm == null ? '—' : `${fx(ph.sfo_ppm, 1)} ppm`) +
    fld('Preamble up-chirps', ph.preamble_upchirps) +
    fld('Sync word', ph.sync ? `${ph.sync.sync_word == null ? '?' : '0x' + hex2(ph.sync.sync_word)} → ${esc(ph.sync.label)}` + (ph.sync.symbols ? ` (symbols ${ph.sync.symbols.join(', ')})` : '') : '—') +
    fld('Header checksum', ph.header_checksum_ok == null ? 'implicit / n.a.' : ph.header_checksum_ok ? '<span class="ok">OK</span>' : '<span class="bad">FAILED</span>') +
    fld('Length / CR / CRC', dec.header_ok ? `${dec.length} B · 4/${dec.cr + 4} · CRC ${dec.crc_present ? 'present' : 'absent'} · LDRO ${yn(dec.ldro)}` : '<span class="bad">invalid header</span>') +
    fld('CRC', dec.crc_ok === true ? `<span class="ok">OK</span> (0x${(dec.crc_rx || 0).toString(16)})` : dec.crc_ok === false ? `<span class="bad">bad</span> rx 0x${(dec.crc_rx || 0).toString(16)} calc 0x${(dec.crc_calc || 0).toString(16)}` : '—') +
    fld('Hamming', `${dec.corrected || 0} corrected, ${dec.uncorrectable || 0} uncorrectable`) +
    fld('Symbols', `${ph.n_symbols}` + (ph.n_symbols_expected ? ` of ${ph.n_symbols_expected} expected` : '') + (ph.truncated ? ' <span class="bad">truncated</span>' : '')) + '</div>';
  if (ph.symbol_hints && ph.symbol_hints.length)
    h += '<h4>Symbol-error hints</h4><div class="note">' + ph.symbol_hints.slice(0, 12).map(x => `#${x.index} (=${x.value}): ${esc(x.hints.join('; '))}`).join('<br>') + (ph.symbol_hints.length > 12 ? `<br>… ${ph.symbol_hints.length - 12} more` : '') + '</div>';
  return h;
}
function hopsPhy(p, d) {
  const fr = p.hops.filter(o => o.kind === 'data');
  return '<div class="fld">' + fld('Channel', `${(p.freq_hz / 1e6).toFixed(4)} MHz · ${fx(p.bw_hz / 1000)} kHz · grid ${fx(p.grid_hz / 1000)} kHz`) +
    fld('Data rate / coding', `${esc(p.data_rate || 'not a LoRaWAN one')} · ${p.cr}`) + fld('SNR / RSSI', `${fx(p.snr_db)} dB (in 488 Hz) / ${fx(p.rssi_dbfs)} dBFS`) +
    fld('Hop sequence', p.hopping ? p.hop_id : 'hopping off') + fld('Headers', `${p.headers_ok} decoded of ${p.headers}`) +
    fld('Fragments', d.crc_ok ? `${fr.filter(o => o.ok).length} good of ${fr.length}` : fr.length) +
    fld('Offset', `${fx(p.offset_hz, 0)} Hz = device offset ${p.device_offset} and ${fx(p.cfo_hz, 0)} Hz of error, if the error is small`) +
    (p.clock_ppm != null ? fld('Bit clock', `${fx(p.clock_ppm, 0)} ppm from ours`) : '') + fld('Airtime', `${fx(p.airtime_ms, 0)} ms`) + fld('Length', d.length + ' B') +
    fld('CRC', d.crc_ok ? `<span class="ok">OK</span> (0x${d.crc_rx.toString(16)})` : `<span class="bad">bad</span> rx 0x${d.crc_rx.toString(16)} calc 0x${d.crc_calc.toString(16)}`) +
    (d.corrected != null ? fld('Corrected bits', d.corrected) : '') + (p.recovery ? fld('Recovered with', esc(p.recovery)) : '') + '</div>';
}
function lorawanHtml(l, d) {
  let h = '<div class="fld">' + sub('LoRaWAN MAC') + fld('MType / Major', `${esc(l.mtype)} · v${l.major}`) +
    fld('Direction', l.uplink ? 'uplink' : 'downlink') + fld('MIC', badge(l.mic_status) + (l.mic_status === 'bad' && l.mic_expected ? ` expected ${l.mic_expected}, got ${l.mic}` : ` ${l.mic || ''}`));
  if (l.devaddr) {
    const i = l.devaddr_info || {};
    h += fld('DevAddr', `<b style="color:var(--text)">${l.devaddr}</b> · type ${i.type} (prefix ${i.prefix}) · NwkID ${i.nwk_id} · NetID ${i.net_id}${l.net_name ? ' (' + esc(l.net_name) + ')' : ''}`);
  }
  if (l.fctrl) h += fld('FCtrl', `ADR ${yn(l.fctrl.adr)} · ACK ${yn(l.fctrl.ack)} · ` + (l.uplink ? `ADRACKReq ${yn(l.fctrl.adr_ack_req)} · ClassB ${yn(l.fctrl.class_b)}` : `FPending ${yn(l.fctrl.fpending)}`) + ` · FOptsLen ${l.fctrl.fopts_len}`);
  if (l.fcnt16 != null) {
    const t = l.fcnt_track || {}, fl = [t.duplicate && 'duplicate', t.reset && 'RESET', t.rollover && 'rollover', t.gap > 0 && ('gap ' + t.gap)].filter(Boolean);
    h += fld('FCnt', `${l.fcnt16} (16-bit) → ${l.fcnt32} (32-bit, ${esc(l.fcnt_source)})` + (fl.length ? ' <span class="badge unk">' + fl.join(', ') + '</span>' : ''));
    h += fld('FPort / confirmed', `${l.fport == null ? '—' : l.fport} · ${l.confirmed ? 'confirmed' : 'unconfirmed'}`);
  }
  if (l.join_eui) h += fld('JoinEUI / DevEUI', `${l.join_eui} / ${l.dev_eui}`) + fld('DevNonce', l.dev_nonce);
  if (l.join_accept) h += sub('Join-accept (decrypted)') + objRows(l.join_accept) + fld('Session keys', l.session_keys_derived ? 'derived and stored (server memory)' : esc(l.note || 'not derived'));
  if (l.fopts_commands) h += sub('FOpts MAC commands') + macHtml(l.fopts_commands);
  if (l.mac_commands) h += sub('FPort 0 MAC commands') + macHtml(l.mac_commands);
  if (l.frm_payload_hex) {
    h += sub('FRMPayload') + fld('Encrypted', l.frm_payload_hex);
    if (l.frm_payload_plain_hex != null) h += fld('Decrypted', `${l.frm_payload_plain_hex}<br>"${esc(l.frm_payload_ascii)}"`);
    else h += fld('Decrypted', '<span class="dim">need ' + (l.mic_status === 'bad' ? 'correct keys' : 'AppSKey') + '</span>');
  }
  if (l.plans && l.plans.length) h += sub('Regional plan') + l.plans.slice(0, 3).map(p => fld(p.name, `${p.channel ? esc(p.channel.kind) + (p.channel.index != null ? ' #' + p.channel.index : '') + (p.channel.sub_band ? ' (sub-band ' + p.channel.sub_band + ')' : '') : 'off the default channels'}${p.data_rate != null ? ' · DR' + p.data_rate : ''}`)).join('');
  return h + '</div>';
}
function macHtml(cmds) {
  return cmds.map(c => fld(`0x${hex2(c.cid)} ${c.name}`, c.fields ? esc(JSON.stringify(c.fields)) : `<span class="dim">${esc(c.raw || '(no payload)')}${c.truncated ? ' truncated' : ''}${c.unknown ? ' unknown' : ''}</span>`)).join('');
}
function meshHtml(m) {
  const h = m.header; let o = '<div class="fld">' + sub('Meshtastic header') +
    fld('From → To', `${h.sender_str} → ${h.dest_str}`) + fld('Packet ID', `${h.packet_id} (0x${h.packet_id.toString(16)})`) +
    fld('Flags', `hop_limit ${h.hop_limit} · hop_start ${h.hop_start}` + (h.hops_away != null ? ` (${h.hops_away} hop${h.hops_away === 1 ? '' : 's'} away)` : '') + ` · want_ack ${yn(h.want_ack)} · via_mqtt ${yn(h.via_mqtt)}`) +
    fld('Channel hash', '0x' + hex2(h.channel_hash)) + fld('next_hop / relay', `0x${hex2(h.next_hop)} / 0x${hex2(h.relay_node)} <span class="dim">(newer firmware; 0 on older)</span>`) +
    fld('Decryption', m.decrypted ? `<span class="ok">${esc(m.status)}</span>` : `<span class="bad">${esc(m.status)}</span>`);
  if (m.data) {
    const x = m.data; o += sub('Data protobuf') + fld('portnum', `${x.portnum} ${esc(x.portnum_name)}`) +
      fld('want_response / dest / source', `${yn(x.want_response)} / ${x.dest != null ? '!' + x.dest.toString(16).padStart(8, '0') : '—'} / ${x.source != null ? '!' + x.source.toString(16).padStart(8, '0') : '—'}`) +
      (x.request_id != null ? fld('request_id', x.request_id) : '') + (x.reply_id != null ? fld('reply_id', x.reply_id) : '') + (x.emoji != null ? fld('emoji', x.emoji) : '');
    o += sub('Payload') + (x.decoded.fields ? fieldTree(x.decoded.fields) + (x.decoded.note ? fld('note', esc(x.decoded.note)) : '') : objRows(x.decoded, ['latitude_i', 'longitude_i']));
    if (x.decoded._unknown) o += sub('Unknown fields') + fieldTree(x.decoded._unknown);
  }
  return o + '</div>';
}
function fieldTree(f, d = 0) {
  return f.map(x => fld('  '.repeat(d) + 'field ' + x.field + ' (' + x.wire + ')', x.text != null ? '"' + esc(x.text) + '"' : x.fields ? '' : esc(x.value != null ? x.value : x.hex)) + (x.fields ? fieldTree(x.fields, d + 1) : '')).join('');
}
function symbolsHtml(p, d) {
  const hints = new Map(((d.phy || {}).symbol_hints || []).map(h => [h.index, h]));
  let h = `<h4>Symbols <button class="btn small" id="symCopy">copy</button> <button class="btn small" id="stageBtn">${P.stages ? 'hide' : 'show'} Gray / Hamming / whitening stages</button></h4><div class="syms">`;
  (p.symbols || []).forEach((s, i) => { const k = hints.get(i); h += `<span class="${k ? (k.hints.some(x => /Hamming/.test(x)) ? 'e' : 'w') : ''}" title="${k ? esc(k.hints.join('; ')) : 'raw value'}">${s}</span>`; });
  h += '</div>';
  if (P.stages && d.stages) {
    h += '<h4>Stages (per block of symbols)</h4>' + d.stages.blocks.map(b =>
      `<div class="blk"><b>${b.kind} block ${b.index}</b> · CR 4/${b.cr + 4}${b.reduced_rate ? ' · reduced rate' : ''}<br>raw: ${b.symbols.join(' ')}<br>Gray(-1${b.reduced_rate ? ',/4' : ''}): ${b.gray.join(' ')}<br>codewords: ${b.codewords.join(' ')}<br>nibbles: ${b.nibbles.map((n, i) => n.toString(16) + (b.status[i] === 1 ? '*' : b.status[i] === 2 ? '!' : '')).join(' ')}</div>`).join('');
    const dc = (p.decoded || {});
    h += `<div class="note">* corrected, ! uncorrectable. Payload bytes are the nibbles low-first, then XORed with the whitening sequence${dc.payload_hex ? '; result: ' + dc.payload_hex : ''}.</div>`;
  }
  return h;
}


/* ---------- symbols of a LoRa packet ---------- */
const LUT = new Uint32Array(256);
(function () {
  const st = [[0, 8, 8, 28], [.14, 20, 40, 120], [.3, 20, 120, 200], [.45, 30, 200, 190], [.6, 110, 230, 80], [.78, 250, 220, 40], [.92, 250, 110, 30], [1, 255, 250, 235]];
  for (let i = 0; i < 256; i++) {
    const t = i / 255; let k = 0;
    while (k < st.length - 2 && t > st[k + 1][0]) k++;
    const a = st[k], b = st[k + 1], u = clamp((t - a[0]) / (b[0] - a[0]), 0, 1);
    const c = [1, 2, 3].map(j => Math.round(a[j] + (b[j] - a[j]) * u));
    LUT[i] = (255 << 24) | (c[2] << 16) | (c[1] << 8) | c[0];
  }
})();
function fitCanvas(c, ctx) {
  const dpr = window.devicePixelRatio || 1, r = c.getBoundingClientRect();
  const w = Math.max(1, Math.round(r.width * dpr)), h = Math.max(1, Math.round(r.height * dpr));
  if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return [r.width, r.height];
}
function spectra(m) {
  if (!m.spectra_u8_b64) return null;
  const bin = atob(m.spectra_u8_b64), u = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
  return {n: m.n_syms, bins: m.nbins, u};
}
function renderSymbols() {
  $('symRow').classList.toggle('hidden', !lora()); $('decBox').classList.toggle('hidden', !lora());
  if (!lora()) { $('shSyms').innerHTML = ''; return; }
  drawSymPlot(); drawHeat();
}
function drawHeat() {
  const sp = P.spec, c = $('heat');
  if (!sp) { c.width = c.width; return; }
  const img = new ImageData(sp.n, sp.bins), u32 = new Uint32Array(img.data.buffer);
  for (let s = 0; s < sp.n; s++) for (let b = 0; b < sp.bins; b++) u32[(sp.bins - 1 - b) * sp.n + s] = LUT[sp.u[s * sp.bins + b]];
  c.width = sp.n; c.height = sp.bins; c.getContext('2d').putImageData(img, 0, 0);
  c.style.imageRendering = 'pixelated';
}
const symplot = $('symplot'), spx = symplot.getContext('2d'), hist = $('hist'), hx = hist.getContext('2d');
function drawSymPlot() {
  const p = lora() ? P.sel : null, syms = (p && p.symbols) || [];
  let [w, h] = fitCanvas(symplot, spx);
  spx.fillStyle = '#05070a'; spx.fillRect(0, 0, w, h);
  const [w2, h2] = fitCanvas(hist, hx);
  hx.fillStyle = '#05070a'; hx.fillRect(0, 0, w2, h2);
  if (!p || !syms.length) return;
  const N = 1 << p.sf, X = i => 6 + i / Math.max(1, syms.length - 1) * (w - 12), Y = v => h - 6 - v / N * (h - 14);
  spx.strokeStyle = '#4cc2ff55'; spx.lineWidth = 1; spx.beginPath();
  syms.forEach((v, i) => i ? spx.lineTo(X(i), Y(v)) : spx.moveTo(X(i), Y(v))); spx.stroke();
  spx.fillStyle = '#ffb84d';
  syms.forEach((v, i) => { spx.beginPath(); spx.arc(X(i), Y(v), 2.2, 0, 7); spx.fill(); });
  const NB = 32, bins = new Array(NB).fill(0);
  syms.forEach(v => bins[Math.min(NB - 1, (v / N * NB) | 0)]++);
  const mx = Math.max(...bins, 1), bw = (w2 - 8) / NB;
  hx.fillStyle = '#4cc2ff';
  bins.forEach((c, i) => { const bh = c / mx * (h2 - 18); hx.fillRect(4 + i * bw, h2 - 4 - bh, Math.max(1, bw - 1), bh); });
}
window.addEventListener('resize', () => { if (lora()) drawSymPlot(); });

/* ---------- decode with other settings / auto-try ---------- */
$('dDecode').onclick = () => {
  if (!lora()) return;
  const o = {type: 'debug_decode', id: P.sel.id, explicit: $('dHdr').value === 'explicit', length: +$('dLen').value, cr: +$('dCr').value, crc: $('dCrcOn').checked,
    ldro: $('dLdro').value === 'auto' ? null : $('dLdro').value === 'on', inverted: $('dInv').checked, ignore_crc: P.ignore};
  const sf = +$('dSf').value; const p = P.sel; if (sf && p && sf !== p.sf) o.sf = sf;
  $('decOut').innerHTML = '<span class="muted">working…</span>'; send(o);
};
function onDecode(m) {
  if (!lora() || m.id !== P.sel.id) return;
  if (m.error) { $('decOut').innerHTML = `<span class="bad">${esc(m.error)}</span>`; return; }
  const d = m.decoded;
  let h = `<div class="note">${d.header_ok ? `header ok · ${d.length} B · CRC ${d.crc_ok === true ? '<span class="ok">OK</span>' : d.crc_ok === false ? '<span class="bad">bad</span>' : 'n.a.'}` : '<span class="bad">header invalid</span>'}</div>`;
  if (d.payload_hex) h += `<div class="hex" style="gap:0 6px">${esc(d.payload_hex)}</div><div class="note">"${esc(d.payload_ascii)}"</div>`;
  if (m.debug && m.debug.network !== 'unknown') h += `<div class="note">→ ${esc(m.debug.summary || m.debug.network)}${m.debug.lorawan ? ' · ' + badge(m.debug.lorawan.mic_status) : ''}</div>`;
  $('decOut').innerHTML = h;
}
$('dTry').onclick = () => { if (!lora()) return; $('tryOut').innerHTML = '<span class="muted">sweeping…</span>'; send({type: 'debug_autotry', id: P.sel.id, iq: $('dTryIq').checked}); };
function onTry(m) {
  if (!lora() || m.id !== P.sel.id) return;
  if (!m.results.length) { $('tryOut').innerHTML = '<span class="bad">No combination decodes (no valid header).</span>'; return; }
  const ok = m.results.filter(r => r.valid_crc);
  $('tryOut').innerHTML = `<div class="note">${ok.length ? `<span class="ok">${ok.length} combination(s) with valid CRC</span>` : '<span class="bad">no combination gives a valid CRC</span>'}</div>` +
    '<table class="try"><thead><tr><th>Settings</th><th>CRC</th><th>Len</th><th>Payload</th></tr></thead><tbody>' + m.results.map(r =>
      `<tr><td>${esc(r.label)}${r.default ? ' <span class="dim">(current)</span>' : ''}</td><td class="${r.valid_crc ? 'v' : ''}">${r.valid_crc ? '✓' : r.decoded.crc_ok === false ? '✗' : '–'}</td><td>${r.decoded.length}</td><td class="ct">${esc((r.decoded.payload_hex || '').slice(0, 48))}</td></tr>`).join('') + '</tbody></table>';
}


renderSheet();
})();
