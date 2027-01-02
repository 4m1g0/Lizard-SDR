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
