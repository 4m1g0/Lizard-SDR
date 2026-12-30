'use strict';
/* Lizard SDR · LoRa — keys, Meshtastic nodes, receiver options and presets. Vanilla JS.
   Keys are kept in localStorage (key 'lora-debug-keys') and sent to the local server only; the server keeps them in memory. */
(() => {
const $ = id => document.getElementById(id);
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const send = o => window.loraSend && window.loraSend(o);
const TOKEN = new URLSearchParams(location.search).get('token');
const tq = TOKEN ? '?token=' + encodeURIComponent(TOKEN) : '';
const LS = 'lora-debug-keys';
const D = {presets: null, keys: loadKeys(), mesh: null};
const DEMO = {devaddr: '26011BEF', nwk: '000102030405060708090a0b0c0d0e0f', app: '101112131415161718191a1b1c1d1e1f'};

function loadKeys() {
  try { const k = JSON.parse(localStorage.getItem(LS)); if (k) return Object.assign({lorawan: [], app_keys: [], mesh: []}, k); } catch (e) {}
  return {lorawan: [], app_keys: [], mesh: []};
}
const hex2 = n => n.toString(16).toUpperCase().padStart(2, '0');
const fmtT = t => new Date(t * 1000).toLocaleTimeString('en-GB');


/* ---------- messages from lora.js ---------- */
window.addEventListener('lora-msg', ev => {
  const m = ev.detail;
  switch (m.type) {
    case 'debug_update': if (m.keys) $('kStatus').textContent = 'Server: ' + m.keys.sessions.length + ' session(s), ' + m.keys.app_keys + ' AppKey(s), mesh channels: ' + (m.keys.mesh_channels.join(', ') || 'default only'); break;
    case 'mesh': D.mesh = m; renderMesh(); break;
    case 'state': onState(m); break;
  }
});
function onState(m) {
  if (m.phy) {
    $('oInv').checked = !!m.phy.iq_inverted;
    $('oLdro').value = m.phy.ldro == null ? 'auto' : m.phy.ldro ? 'on' : 'off';
    $('oImp').checked = !!m.phy.implicit;
    if (m.phy.implicit) { $('oLen').value = m.phy.implicit.length; $('oCr').value = m.phy.implicit.cr; $('oCrc').checked = m.phy.implicit.crc; }
  }
  if (m.fhss) $('oFh').checked = m.fhss.enabled;
  if (m.keys && !D.keysSent) { D.keysSent = true; if (D.keys.lorawan.length || D.keys.app_keys.length || D.keys.mesh.length) pushKeys(); }
  if (m.channel) { D.ch = m.channel; $('oSync').value = m.channel.sync_word == null ? '' : String(m.channel.sync_word); }
  renderPlanHint();
}

/* ---------- tabs ---------- */
document.querySelectorAll('#dbgTabs button').forEach(b => b.onclick = () => {
  document.querySelectorAll('#dbgTabs button').forEach(x => x.classList.toggle('on', x === b));
  document.querySelectorAll('.dbg .pane').forEach(p => p.classList.toggle('on', p.id === 'pane-' + b.dataset.p));
  if (b.dataset.p === 'mesh') send({type: 'mesh_get'});
});

/* ---------- keys ---------- */
function keyRow(cls, vals, ph, rm) {
  const d = document.createElement('div'); d.className = 'keyrow ' + cls;
  d.innerHTML = vals.map((v, i) => `<input type="text" spellcheck="false" placeholder="${ph[i]}" value="${esc(v)}">`).join('') + '<button class="btn small" title="Remove">✕</button>';
  d.querySelector('button').onclick = () => d.remove();
  return d;
}
function renderKeys() {
  const L = $('kLw'), A = $('kApp'), M = $('kMesh'); L.innerHTML = A.innerHTML = M.innerHTML = '';
  D.keys.lorawan.forEach(s => L.append(keyRow('', [s.devaddr, s.nwk_skey || '', s.app_skey || ''], ['DevAddr hex', 'NwkSKey (32 hex)', 'AppSKey (32 hex)'])));
  D.keys.app_keys.forEach(s => A.append(keyRow('app', [s.label || '', s.key], ['label', 'AppKey (32 hex)'])));
  D.keys.mesh.forEach(s => M.append(keyRow('mesh', [s.name, s.psk], ['channel name', 'PSK base64 or hex (AQ== = default)'])));
}
function collectKeys() {
  const rows = id => [...$(id).children].map(r => [...r.querySelectorAll('input')].map(i => i.value.trim()));
  D.keys = {lorawan: rows('kLw').filter(r => r[0]).map(r => ({devaddr: r[0], nwk_skey: r[1], app_skey: r[2]})),
    app_keys: rows('kApp').filter(r => r[1]).map(r => ({label: r[0], key: r[1]})), mesh: rows('kMesh').filter(r => r[0] || r[1]).map(r => ({name: r[0], psk: r[1]}))};
}
function pushKeys() { send(Object.assign({type: 'debug_keys'}, D.keys)); }
$('kSave').onclick = () => { collectKeys(); try { localStorage.setItem(LS, JSON.stringify(D.keys)); } catch (e) {} $('kStatus').textContent = 'Saving…'; pushKeys(); };
$('kAddLw').onclick = () => $('kLw').append(keyRow('', ['', '', ''], ['DevAddr hex', 'NwkSKey (32 hex)', 'AppSKey (32 hex)']));
$('kAddApp').onclick = () => $('kApp').append(keyRow('app', ['', ''], ['label', 'AppKey (32 hex)']));
$('kAddMesh').onclick = () => $('kMesh').append(keyRow('mesh', ['', ''], ['channel name', 'PSK base64 or hex (AQ== = default)']));
$('kDemo').onclick = () => { collectKeys(); D.keys.lorawan.push({devaddr: DEMO.devaddr, nwk_skey: DEMO.nwk, app_skey: DEMO.app}); renderKeys(); };
$('kClear').onclick = () => { D.keys = {lorawan: [], app_keys: [], mesh: []}; try { localStorage.removeItem(LS); } catch (e) {} renderKeys(); pushKeys(); };

/* ---------- mesh view ---------- */
function renderMesh() {
  const m = D.mesh; if (!m) return;
  $('mBody').innerHTML = m.nodes.map(n => `<tr><td>${esc(n.id)}</td><td>${esc(n.long_name || '')} ${n.short_name ? '<span class="dim">(' + esc(n.short_name) + ')</span>' : ''}</td><td>${esc(n.hw || '')}</td><td>${n.age_s}s</td><td>${n.hops_away == null ? '—' : n.hops_away}</td><td>${n.packets}</td><td>${n.pkts_per_min}</td><td>${n.snr_db != null ? n.snr_db.toFixed(1) : '—'}</td><td>${n.lat != null ? n.lat.toFixed(4) + ', ' + n.lon.toFixed(4) : ''}</td><td>${n.battery != null ? n.battery + '%' : ''}</td><td>${esc(n.last_port || '')}</td></tr>`).join('');
  $('mText').innerHTML = m.texts.slice().reverse().map(t => `<div><span class="dim">${fmtT(t.t)}</span> <b>${esc(t.from)}</b> → ${esc(t.to)}: ${esc(t.text)}</div>`).join('') || '<span class="muted">No text messages yet.</span>';
}
$('mReset').onclick = () => send({type: 'mesh_reset'});

/* ---------- receiver: presets, plans, PHY options ---------- */
function fillPresets() {
  fetch('api/debug/presets' + tq).then(r => r.json()).then(p => {
    D.presets = p;
    $('mRegion').innerHTML = Object.keys(p.meshtastic.regions).map(r => `<option>${r}</option>`).join('');
    $('mPreset').innerHTML = Object.keys(p.meshtastic.presets).map(r => `<option>${r}</option>`).join('');
    $('mRegion').value = 'EU_868'; $('mPreset').value = 'LongFast';
    $('lPlan').innerHTML = Object.entries(p.lorawan.plans).map(([k, v]) => `<option value="${k}">${esc(v.name)}</option>`).join('');
    fillLwChannels(); updMesh();
  }).catch(() => {});
}
function updMesh() {
  const p = D.presets; if (!p) return;
  const pr = p.meshtastic.presets[$('mPreset').value], r = p.meshtastic.regions[$('mRegion').value], f = r.default[$('mPreset').value];
  $('mSlot').max = f.num_slots; $('mSlot').value = f.slot;
  $('mInfo').textContent = `SF${pr.sf} · ${pr.bw / 1000} kHz · CR 4/${pr.cr} · sync 0x2B · preamble 16 · ${f.freq_hz / 1e6} MHz (slot ${f.slot}/${f.num_slots})` + (pr.note ? ' · ' + pr.note : '');
}
$('mRegion').onchange = $('mPreset').onchange = updMesh;
$('mSlot').onchange = () => {
  const p = D.presets, reg = p.meshtastic.regions[$('mRegion').value], pr = p.meshtastic.presets[$('mPreset').value];
  const slot = +$('mSlot').value, f = (reg.start_mhz + pr.bw / 2e6 + (slot - 1) * pr.bw / 1e6) * 1e6;
  $('mInfo').textContent = `slot ${slot}: ${(f / 1e6).toFixed(3)} MHz`; $('mSlot').dataset.f = f;
};
$('mApply').onclick = () => {
  const p = D.presets; if (!p) return;
  const pr = p.meshtastic.presets[$('mPreset').value], reg = p.meshtastic.regions[$('mRegion').value];
  const slot = +$('mSlot').value, f = Math.round((reg.start_mhz + pr.bw / 2e6 + (slot - 1) * pr.bw / 1e6) * 1e6);
  if (![125000, 250000, 500000].includes(pr.bw)) { $('mInfo').textContent = 'This preset uses ' + pr.bw / 1000 + ' kHz which the receiver does not support.'; return; }
  send({type: 'channel', freq_hz: f, bw: pr.bw}); send({type: 'sf', sf: pr.sf}); send({type: 'sync', sync_word: 0x2B});
  $('mInfo').textContent = `Receiver set to ${(f / 1e6).toFixed(3)} MHz, SF${pr.sf}, ${pr.bw / 1000} kHz, sync 0x2B`;
};
function fillLwChannels() {
  const p = D.presets && D.presets.lorawan.plans[$('lPlan').value]; if (!p) return;
  const opts = [];
  (p.default_up || []).forEach((f, i) => opts.push([f, 'default uplink ' + i + ' · ' + (f / 1e6).toFixed(4)]));
  (p.channels || []).forEach((f, i) => opts.push([f, 'channel · ' + (f / 1e6).toFixed(4)]));
  if (p.rx2) opts.push([p.rx2[0], 'RX2 · ' + (p.rx2[0] / 1e6).toFixed(4)]);
  if (p.up125) for (let i = 0; i < 64; i++) opts.push([p.up125[0] + i * p.up125[1], `UL ch ${i} (sub-band ${(i >> 3) + 1}) · ${((p.up125[0] + i * p.up125[1]) / 1e6).toFixed(1)}`]);
  if (p.down500) for (let i = 0; i < 8; i++) opts.push([p.down500[0] + i * p.down500[1], `DL ch ${i} (500k) · ${((p.down500[0] + i * p.down500[1]) / 1e6).toFixed(1)}`]);
  $('lCh').innerHTML = opts.map(o => `<option value="${Math.round(o[0])}">${esc(o[1])}</option>`).join('');
  $('lDr').innerHTML = Object.entries(p.dr).map(([d, x]) => `<option value="${d}" data-sf="${x[0]}" data-bw="${x[1]}">DR${d} · SF${x[0]}/${x[1]}</option>`).join('');
}
$('lPlan').onchange = fillLwChannels;
$('lApply').onclick = () => {
  const o = $('lDr').selectedOptions[0]; if (!o) return;
  send({type: 'channel', freq_hz: +$('lCh').value, bw: +o.dataset.bw * 1000}); send({type: 'sf', sf: +o.dataset.sf}); send({type: 'sync', sync_word: 0x34});
};
$('oSync').onchange = () => send({type: 'sync', sync_word: $('oSync').value === '' ? null : +$('oSync').value});
const sendPhy = () => send({type: 'phy_options', iq_inverted: $('oInv').checked, ldro: $('oLdro').value === 'auto' ? null : $('oLdro').value === 'on',
  implicit: $('oImp').checked ? {length: +$('oLen').value, cr: +$('oCr').value, crc: $('oCrc').checked} : null});
['oInv', 'oLdro', 'oImp', 'oLen', 'oCr', 'oCrc'].forEach(id => $(id).onchange = sendPhy);
$('oFh').onchange = () => send({type: 'fhss', enabled: $('oFh').checked});
function renderPlanHint() {
  const c = D.ch; if (!c || !D.presets) return;
  const f = c.freq_hz; let h = '';
  for (const [k, v] of Object.entries(D.presets.lorawan.plans)) {
    const lo = (v.default_up || []).concat(v.channels || [], v.rx2 ? [v.rx2[0]] : []);
    if (lo.some(x => Math.abs(x - f) < 5e3)) h += `LoRaWAN ${v.name} channel. `;
  }
  for (const [r, v] of Object.entries(D.presets.meshtastic.regions)) for (const [n, x] of Object.entries(v.default)) if (Math.abs(x.freq_hz - f) < 5e3 && x.bw === c.bw) h += `Meshtastic ${r}/${n} default slot. `;
  $('planHint').textContent = h ? 'Current channel matches: ' + h : '';
}

$('oSync').innerHTML = '<option value="">any (auto)</option><option value="18">0x12 private</option><option value="52">0x34 LoRaWAN public</option><option value="43">0x2B Meshtastic</option>';
renderKeys(); fillPresets();
window.addEventListener('lora-open', () => { D.keysSent = false; send({type: 'debug_list'}); });
})();
