/* Shared by the app pages: ⓘ explanations. `tip(text)` gives the button to put in generated HTML; `data-i="text"` adds it to an element of the page.
   A title alone is not enough: there is no hover on a touch screen, so a click shows the same text. */
(() => {
  'use strict';
  const esc = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
  window.tip = text => `<button type="button" class="i" data-tip="${esc(text)}" title="${esc(text)}" aria-label="${esc(text)}">ⓘ</button>`;
  for (const el of document.querySelectorAll('[data-i]')) el.insertAdjacentHTML('beforeend', ' ' + window.tip(el.dataset.i));
  const pop = document.createElement('div');
  pop.id = 'tipPop'; pop.className = 'tippop hidden'; pop.setAttribute('role', 'tooltip');
  document.body.appendChild(pop);
  let open = null;
  const hide = () => { pop.classList.add('hidden'); open = null; };
  document.addEventListener('click', e => {
    const b = e.target.closest && e.target.closest('.i[data-tip]');
    if (!b) { if (!pop.contains(e.target)) hide(); return; }
    e.preventDefault(); e.stopPropagation();                  // inside a label or a sortable header it must not act on them
    if (open === b.dataset.tip) { hide(); return; }
    open = pop.textContent = b.dataset.tip;
    pop.classList.remove('hidden');
    const r = b.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
    pop.style.left = Math.max(8, Math.min(r.left - 12, innerWidth - w - 8)) + 'px';
    pop.style.top = (r.bottom + h + 8 > innerHeight ? Math.max(8, r.top - h - 6) : r.bottom + 6) + 'px';
  }, true);
  addEventListener('keydown', e => { if (e.key === 'Escape') hide(); });
  addEventListener('scroll', hide, true);

  /* Rows of a list, changing only those that changed: drawing it all again makes the browser lose the place that is being read, and a finger that is
     scrolling is thrown somewhere else. `rows` = [[key, html of one element], ...]. */
  window.drawRows = (box, rows) => {
    const have = new Map(), t = document.createElement(box.tagName === 'TBODY' ? 'tbody' : 'div'), want = new Set(rows.map(r => String(r[0])));
    for (const el of [...box.children]) { if (el.rowKey !== undefined && want.has(el.rowKey) && !have.has(el.rowKey)) have.set(el.rowKey, el); else el.remove(); }
    let at = box.firstElementChild;
    for (const [k, html] of rows) {
      const key = String(k), old = have.get(key);
      if (old && old.rowHtml === html) { if (old === at) at = at.nextElementSibling; else box.insertBefore(old, at); continue; }
      t.innerHTML = html;
      const el = t.firstElementChild; el.rowKey = key; el.rowHtml = html;
      if (old && old === at) { at = at.nextElementSibling; old.replaceWith(el); } else { if (old) old.remove(); box.insertBefore(el, at); }
    }
  };

  /* How many rows of a list with the newest on top are shown: `n`, or more while its beginning is out of sight, because somebody is reading further down:
     dropping the last row for every new one would push them back to the end. `keys`: those of all the rows, in order. */
  window.rowsHeld = (box, keys, n) => {
    const first = box.firstElementChild;
    if (!first || !box.offsetParent) return n;
    let p = box;
    while (p && p !== document.body && !(p.scrollHeight > p.clientHeight && /auto|scroll/.test(getComputedStyle(p).overflowY))) p = p.parentElement;
    const top = p && p !== document.body ? Math.max(0, p.getBoundingClientRect().top) : 0;
    if (first.getBoundingClientRect().top >= top - 1) return n;
    const drawn = new Set([...box.children].map(e => e.rowKey));
    for (let i = keys.length; i > n; i--) if (drawn.has(String(keys[i - 1]))) return i;
    return n;
  };

  /* A form that is sent with a button while the server keeps telling its state: what has been changed and not sent yet is not overwritten.
     `busy(el)`: leave it alone.  `touch(el)`: changed by the page.  `clear()`: sent. */
  window.draft = (button, ...fields) => {
    const changed = new Set(), show = () => button.classList.toggle('pending', changed.size > 0);
    const touch = el => { changed.add(el); show(); };
    for (const el of fields) el.addEventListener('input', () => touch(el));
    return {touch, busy: el => changed.has(el) || document.activeElement === el, clear: () => { changed.clear(); show(); }};
  };

  /* How fast recordings are heard, with the voice at its pitch: a list to put next to an <audio>. One choice for every application, remembered. */
  window.speedPicker = audio => {
    const sel = document.createElement('select');
    sel.className = 'speed'; sel.title = 'Speed of the recordings'; sel.setAttribute('aria-label', sel.title);
    sel.innerHTML = [1, 1.5, 2, 3].map(v => `<option value="${v}">${v}×</option>`).join('');
    try { sel.value = localStorage.getItem('sdr.speed') || '1'; } catch (e) { /* private mode */ }
    if (!sel.value) sel.value = '1';
    const apply = () => { audio.defaultPlaybackRate = audio.playbackRate = +sel.value; };
    sel.onchange = () => { apply(); try { localStorage.setItem('sdr.speed', sel.value); } catch (e) { /* private mode */ } };
    apply();
    return sel;
  };
})();
