/* ⓘ explanations: `tip(text)` for generated HTML, `data-i="text"` in the page; a click shows the text (no hover on touch screens).
   A copy of websdr/static/ui.js: `tetra-sdr web` serves this folder alone. */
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
})();
