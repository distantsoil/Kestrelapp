/* The run-choice dialogs, Run now and Score again (templates/partials/run_now_dialog.html and
   score_again_dialog.html): one script, so the step that asks before anything goes online is kept
   once (D-UI-40180). Each template loads it right after its dialog; inside an htmx swap it runs as
   the swap lands. What only one of them has is behind its element: the list of searches (Run now)
   and "Same model" (Score again). */
(function () {
  // The name of the usual model, from the template (no inline script, D-INST-8).
  const USUAL_NAME = document.currentScript.getAttribute('data-usual-name') || 'your usual model';
  const dlg = document.currentScript.previousElementSibling;
  if (!dlg || dlg.tagName !== 'DIALOG') return;
  // Every listener below belongs to this dialog and is tied to one controller kept on it
  // (D-UI-210): running this again on the same dialog replaces the set instead of doubling it,
  // and closing the dialog ends the set.
  if (dlg.kBound) dlg.kBound.abort();
  const ac = new AbortController();
  dlg.kBound = ac;
  const sig = { signal: ac.signal };
  const wrap = dlg.closest('.score-again');
  // Today's Run now has no score-again-btn class; aria-haspopup names it (review of 0e531dee).
  const OPENER = '.score-again-btn, [aria-haspopup="dialog"]';
  const opener = wrap ? wrap.querySelector(OPENER) : null;
  const form = dlg.querySelector('form');
  // The model picker is a combobox (D-UI-69): its hidden input carries the value and fires
  // change on a pick; a plain <select> is the no-JS fallback.
  const sel = dlg.querySelector('.ke-combo input[type="hidden"]') || dlg.querySelector('select');
  const pickBox = dlg.querySelector('.ke-combo [role="combobox"]') || sel;
  const other = dlg.querySelector('input[value="other"]');
  const same = dlg.querySelector('input[value="same"]');  // Score again's first choice
  const usual = same || dlg.querySelector('input[value="usual"]');  // Run now's
  // Which choice is on, by the names the server uses in data-asks: the choices that send a step
  // online, whichever step it is (D-UI-40200).
  const prefix = form ? (form.getAttribute('data-hosted-prefix') || 'hosted:') : 'hosted:';
  const asks = ((form && form.getAttribute('data-asks')) || '').split(' ');
  function choice() {
    if (!(other && other.checked)) return 'usual';
    return sel && sel.value.indexOf(prefix) === 0 ? 'hosted' : 'local';
  }
  // The plain page form: a box that some choices need is live only for those, and a tick given
  // for one choice is not carried to the next. A box only an online pick needs (its
  // data-consent-field) is already read that way by kestrel-ui.js.
  if (form && !form.hasAttribute('hx-post')) {
    const box = form.querySelector('[data-consent-box]:not([data-consent-field])');
    if (box) {
      const sync = () => { box.disabled = asks.indexOf(choice()) < 0; box.checked = false; };
      [usual, other, sel].forEach((el) => el && el.addEventListener('change', sync, sig));
      sync();
    }
    return;
  }
  // The tab stops, in order (#306): shown and enabled, no hidden inputs, one per radio group
  // (its checked radio, else its first). WebKit's own Tab skips buttons, so the dialog moves
  // focus itself and Tab reaches Start and Cancel there too.
  function focusables() {
    const seen = new Set();
    return Array.from(dlg.querySelectorAll('button, [href], input, select, textarea,'
      + ' [tabindex]')).filter((el) => {
      if (el.disabled || el.type === 'hidden' || el.getAttribute('tabindex') === '-1') return false;
      if (!el.getClientRects().length) return false;
      if (el.type !== 'radio' || !el.name) return true;
      if (seen.has(el.name)) return false;
      const group = Array.from(dlg.querySelectorAll('input[type="radio"]'))
        .filter((r) => r.name === el.name && !r.disabled && r.getClientRects().length);
      const pick = group.find((r) => r.checked) || group[0];
      if (pick !== el) return false;
      seen.add(el.name);
      return true;
    });
  }
  // Focus goes back to the opener on every way out; after a send that replaced it, to the first
  // control of what the send swapped in (an id target only).
  function returnFocus() {
    // The opener as it is now: a refresh of the button beside the slot may have replaced it.
    let to = opener && opener.isConnected ? opener : (wrap && wrap.isConnected
      ? wrap.querySelector(OPENER) : null);
    const tgt = form ? form.getAttribute('hx-target') : null;
    if (!to && tgt && /^#[\w-]+$/.test(tgt)) {
      const t = document.querySelector(tgt);
      to = t ? t.querySelector('button, [href], input:not([type="hidden"]), select, textarea') : null;
    }
    if (to && to.focus) to.focus();
  }
  // A send can refresh the page around the opener (Today swaps its top after a scan starts), which
  // drops focus to the page: put it back after each swap that leaves it there, for 5 s at most,
  // and never take it from anywhere else.
  function refocusAfterSwaps() {
    const again = () => {
      if (!document.activeElement || document.activeElement === document.body) returnFocus();
    };
    // htmx swaps settle; Today's strip morphs in place (kestrel-ui.js data-k-morph, k-morphed).
    const kinds = ['htmx:afterSettle', 'k-morphed'];
    kinds.forEach((k) => document.addEventListener(k, again));
    setTimeout(() => kinds.forEach((k) => document.removeEventListener(k, again)), 5000);
  }
  function close() {
    if (dlg.open) dlg.close();
    dlg.remove();
    ac.abort();
    returnFocus();
  }
  // The page behind holds still while the dialog is open, modal or not, and keeps its place
  // (review of 0e531dee: a wheel over the backdrop scrolled Today). Released when the dialog's
  // listeners end, which every way out does; kept while another of these dialogs is open.
  function holdScroll() {
    const html = document.documentElement;
    const main = document.querySelector('.k-win > .k-main');
    if (!html.classList.contains('k-dlg-held')) {
      html.kDlgAt = [window.scrollX, window.scrollY, main ? main.scrollTop : 0];
      html.classList.add('k-dlg-held');
    }
    ac.signal.addEventListener('abort', () => {
      if (document.querySelector('dialog.sf-dialog[open]')) return;
      html.classList.remove('k-dlg-held');
      const at = html.kDlgAt || [0, 0, 0];
      window.scrollTo(at[0], at[1]);
      if (main) main.scrollTop = at[2];
    });
  }
  const combo = dlg.querySelector('.ke-combo');
  function setPickDisabled(d) {
    if (!sel) return;
    if (combo && combo.kecombo) combo.kecombo.setDisabled(d);
    else { if (combo) combo.toggleAttribute('data-combo-disabled', d); sel.disabled = d; }
  }
  function syncPick() {
    setPickDisabled(!(other && other.checked));
  }
  syncPick();
  [usual, other].forEach((r) => r && r.addEventListener('change', syncPick, sig));
  if (sel) sel.addEventListener('change', () => { if (sel.value && other) { other.checked = true; } }, sig);
  dlg.querySelectorAll('[data-score-again-cancel]').forEach((b) => b.addEventListener('click', close, sig));
  // "Pick which ones": the list is live only while that choice is on, and the footer counts it.
  const scopeAll = dlg.querySelector('input[name="scope"][value="all"]');
  const scopePick = dlg.querySelector('input[name="scope"][value="pick"]');
  const list = dlg.querySelector('[data-sf-list]');
  const sum = dlg.querySelector('[data-sf-sum]');
  function syncScope() {
    if (!list) return;
    const picking = !!(scopePick && scopePick.checked);
    list.toggleAttribute('data-off', !picking);
    const boxes = Array.from(list.querySelectorAll('input[type="checkbox"]'));
    boxes.forEach((b) => { b.disabled = !picking; });
    if (!sum) return;
    const n = picking ? boxes.filter((b) => b.checked).length : Number(sum.dataset.total);
    sum.textContent = n + (n === 1 ? ' search' : ' searches');
  }
  [scopeAll, scopePick].forEach((r) => r && r.addEventListener('change', syncScope, sig));
  if (list) list.addEventListener('change', syncScope, sig);
  const mainStep = dlg.querySelector('[data-sf-main]');
  const confirmStep = dlg.querySelector('[data-sf-confirm]');
  const footMain = dlg.querySelector('[data-sf-foot-main]');
  const footConfirm = dlg.querySelector('[data-sf-foot-confirm]');
  const confirmed = dlg.querySelector('[data-sf-confirmed]');
  function showConfirm(on) {
    if (!confirmStep) return;
    confirmStep.hidden = !on; mainStep.hidden = on;
    footConfirm.hidden = !on; footMain.hidden = on;
    if (on) {
      const label = dlg.querySelector('.ke-combo [role="combobox"]');
      const name = dlg.querySelector('[data-sf-model]');
      if (name) {
        name.textContent = (usual && usual.checked) ? USUAL_NAME
                                                     : ((label && label.value) || (sel && sel.value) || '');
        confirmStep.querySelectorAll('[data-sf-picked]').forEach((n) => { n.textContent = name.textContent; });
      }
      // Only what the picked choice sends is named.
      const at = choice();
      confirmStep.querySelectorAll('[data-sf-ask]').forEach((n) => {
        n.hidden = n.getAttribute('data-sf-ask').split(' ').indexOf(at) < 0;
      });
      // Open at the heading, not on Send: a second Enter must not confirm, and in a short
      // window what is sent comes into view first (#306).
      const body = dlg.querySelector('.sf-body');
      if (body) body.scrollTop = 0;
      confirmStep.focus({ preventScroll: true });
      dlg.scrollTop += confirmStep.getBoundingClientRect().top - dlg.getBoundingClientRect().top;
    }
    if (confirmed) confirmed.disabled = true;
  }
  const sendBtn = dlg.querySelector('[data-sf-send]');
  if (sendBtn) sendBtn.addEventListener('click', () => { if (confirmed) confirmed.disabled = false; }, sig);
  const backBtn = dlg.querySelector('[data-sf-back]');
  if (backBtn) backBtn.addEventListener('click', () => showConfirm(false), sig);
  if (form) {
    // "A different model" needs a pick (the server refuses an empty one too). An online pick
    // asks first, and so does any choice that leaves a step online; only the confirm step's Send
    // posts confirmed=1.
    form.addEventListener('submit', (e) => {
      if (other && other.checked && sel && !sel.value) {
        e.preventDefault(); e.stopImmediatePropagation(); setPickDisabled(false); pickBox.focus();
      } else if (asks.indexOf(choice()) >= 0 && confirmed && confirmed.disabled) {
        e.preventDefault(); e.stopImmediatePropagation(); showConfirm(true);
      }
    }, { capture: true, signal: ac.signal });
    // Score again's "Same model" sends model=same; a disabled picker sends nothing.
    if (same) form.addEventListener('htmx:configRequest', (e) => {
      if (!(other && other.checked)) e.detail.parameters['model'] = 'same';
    }, sig);
    form.addEventListener('htmx:beforeRequest', () => { if (dlg.open) dlg.close(); }, sig);
    form.addEventListener('htmx:afterRequest', () => {
      dlg.remove(); ac.abort(); setTimeout(returnFocus, 0); refocusAfterSwaps();
    }, sig);
  }
  dlg.addEventListener('cancel', (e) => { e.preventDefault(); close(); }, sig);
  dlg.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    if (e.key === 'Tab') {
      const els = focusables();
      if (!els.length) return;
      e.preventDefault();
      const at = els.indexOf(document.activeElement);
      const step = e.shiftKey ? -1 : 1;
      const next = at < 0 ? (e.shiftKey ? els.length - 1 : 0) : (at + step + els.length) % els.length;
      els[next].focus();
    }
  }, sig);
  dlg.addEventListener('click', (e) => { if (e.target === dlg) close(); }, sig);
  // Never clipped, never stuck: when showModal is missing or throws, the dialog moves to <body>
  // and shows fixed in the viewport over a scrim of its own; one at a time.
  document.querySelectorAll('dialog.score-again-dialog[data-kfallback], .k-dlg-scrim').forEach((n) => {
    if (n === dlg) return;
    if (n.kBound) n.kBound.abort();
    n.remove();
  });
  holdScroll();
  // A refresh whose response lands while the dialog is open never swaps it out (review of
  // 14eb4299: a request already in flight when it opened). Capture phase, so it runs before the
  // in-place update of a data-k-morph region (kestrel-ui.js); a page-level swap (its target holds
  // the main area) still goes, and the observer below lets go of everything.
  document.addEventListener('htmx:beforeSwap', (e) => {
    const t = e.detail && e.detail.target;
    if (!dlg.open || !t || !t.contains || !t.contains(dlg)) return;
    const main = document.querySelector('.k-main');
    if (main && t.contains(main)) return;
    e.detail.shouldSwap = false;
  }, { capture: true, signal: ac.signal });
  // Taken out of the page by anything but its own close (a swap of its slot, a parent replaced):
  // end its listeners, scroll hold and scrim all the same (review of 4b3094f7), and give focus
  // back if it went with the dialog.
  const gone = new MutationObserver(() => {
    if (dlg.isConnected) return;
    ac.abort();
    if (!document.activeElement || document.activeElement === document.body) returnFocus();
  });
  gone.observe(document.body, { childList: true, subtree: true });
  ac.signal.addEventListener('abort', () => gone.disconnect());
  window.KDialog.watch(dlg);  // closed, it stays closed (D-UI-20312)
  let modal = false;
  if (typeof dlg.showModal === 'function') {
    try { dlg.showModal(); modal = true; } catch (err) { modal = false; }
  }
  if (!modal) {
    const scrim = document.createElement('div');
    scrim.className = 'k-dlg-scrim';
    scrim.addEventListener('click', close, sig);
    document.body.appendChild(scrim);
    document.body.appendChild(dlg);
    dlg.setAttribute('data-kfallback', '');
    dlg.setAttribute('open', '');
    ac.signal.addEventListener('abort', () => scrim.remove());
  }
  const first = dlg.querySelector('input[name="model_choice"]:checked') || focusables()[0];
  if (first) first.focus();
})();
