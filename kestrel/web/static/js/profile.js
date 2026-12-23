/* Profile (D-UI-21, D-UI-119): the Save bar and its tab-switch nudge, Undo, title chips, the
   document Look, and the document preview as one true-size page that is scaled and never
   re-flowed (D-UI-126). Plain script,
   delegated, so nothing needs re-binding after an htmx swap. The page runs on the lifecycle
   (KUI.page, D-UI-210): this file defines the page "profile" and KProfile.mount, which onboarding
   (the same chips, Save bar and leave guard) mounts inside its own page. Every listener, timer and
   observer starts in mount through the page's context, so leaving stops all of them. */
(function (root) {
  'use strict';
  var doc = root.document;
  if (!doc || !root.KUI || !root.KUI.page) return;
  var PAGE_W = 816;      // a Letter page at 96 dpi: the width the document is laid out at
  var PAGE_H = 1056;
  // Per visit: mount starts each of these afresh. cx is the mounted page's context (KUI.page).
  var cx = null;
  var folding = null;    // Save bars whose saved confirmation is folding away
  var watched = null;    // preview boxes the ResizeObserver below already watches
  var ro = null;
  var frames = [];       // preview frames whose load this visit listens for (bindFrame)

  /* ------------------------------------------------------------ the near-floor hint
     The hint under the margin control is rendered for the saved stop; it follows the control. */
  function onSegChange(e) {
    var box = e.target && e.target.closest ? e.target.closest('.pf-margin') : null;
    if (!box) return;
    var hint = box.querySelector('[data-pf-margin-hint]');
    var text = box.querySelector('[data-pf-margin-text]');
    var hidden = box.querySelector('input[type="hidden"]');
    if (!hint || !text || !hidden) return;
    var what = hint.getAttribute('data-what') || 'pay floor';
    text.textContent = hidden.value === '0'
      ? 'Off: a role whose posted pay tops out below your ' + what + ' is set aside.'
      : 'Roles within ' + hidden.value + '% below your ' + what + ' stay in, marked "Just under your pay floor".';
  }

  // The switch: off posts Exact (0) and folds the stops away; on opens them at 5.
  function onMarginSwitch(e) {
    var sw = e.target && e.target.closest ? e.target.closest('[data-pf-margin-on]') : null;
    if (!sw) return;
    var box = sw.closest('[data-pf-margin]');
    var hidden = box && box.querySelector('[data-pf-margin-value]');
    var fold = box && box.querySelector('[data-pf-margin-fold]');
    if (!hidden || !fold) return;
    var stops = box.querySelectorAll('[data-k-seg] button');
    var pick = sw.checked ? (hidden.dataset.last || '5') : '0';
    if (!sw.checked && hidden.value !== '0') hidden.dataset.last = hidden.value;
    hidden.value = pick;
    Array.prototype.forEach.call(stops, function (b) {
      b.classList.toggle('is-on', b.value === pick);
      b.setAttribute('aria-pressed', b.value === pick ? 'true' : 'false');
      if (sw.checked) b.removeAttribute('tabindex'); else b.setAttribute('tabindex', '-1');
    });
    fold.classList.toggle('is-open', sw.checked);
    hidden.dispatchEvent(new Event('change', { bubbles: true }));
    box.querySelector('[data-k-seg]').dispatchEvent(new CustomEvent('k-seg-change', { bubbles: true }));
  }

  /* ------------------------------------------------------------------ the Save bar */
  function dirtyForms() { return doc.querySelectorAll('form[data-pf-form][data-dirty]'); }

  // After a save the bar arrives still shown, contents and all (is-closing), then slides away on
  // its own, as the mockup's mark() does; the toast is the one confirmation. An edit before then
  // turns it back into the bar.
  function foldSaved(scope) {
    Array.prototype.forEach.call((scope || doc).querySelectorAll('[data-pf-savebar].is-closing'),
      function (bar) {
        if (folding.has(bar)) return;
        folding.add(bar);
        cx.after(60, function () {
          folding.delete(bar);
          if (!bar.classList.contains('is-closing')) return;
          bar.removeAttribute('data-shown');
          cx.after(400, function () { bar.classList.remove('is-closing'); });
        });
      });
  }
  function onSettleFold(e) { foldSaved(e.target); watchBar(); }

  // The toasts rise above the bar by its measured height (--pf-savebar-h, read in profile.css).
  // The bar is swapped with its form, so each settle looks for the new one.
  var watchedBars = [];
  function watchBar() {
    if (!ro) return;
    // A swapped-out bar is no longer in the page: stop observing it, so saves never pile up.
    watchedBars = watchedBars.filter(function (b) {
      if (b.isConnected) return true;
      ro.unobserve(b);
      return false;
    });
    Array.prototype.forEach.call(doc.querySelectorAll('[data-pf-savebar]'), function (b) {
      if (watchedBars.indexOf(b) === -1) { ro.observe(b); watchedBars.push(b); }
    });
    measureBar();
  }
  function measureBar() {
    var b = doc.querySelector('[data-pf-savebar]');
    if (b) doc.documentElement.style.setProperty('--pf-savebar-h',
      Math.round(b.getBoundingClientRect().height) + 'px');
  }

  // #318 A focused control comes to rest above the showing Save bar, never behind it. The CSS
  // scroll padding (profile.css) asks the browser for that. WebKit at times does not scroll a
  // Tab target into view at all (seen above and below the window in a Shift+Tab walk), and a
  // control changed where the bar then rises has nothing to reveal it, so both are corrected
  // here. The bar's resting top is its box less any slide still under way.
  var CLEAR_GAP = 8;
  function shownBar() {
    var b = doc.querySelector('[data-pf-savebar]');
    if (!b || b.classList.contains('is-closing')) return null;
    var form = b.closest('form[data-pf-form]');
    if (!b.hasAttribute('data-shown') && !(form && form.hasAttribute('data-dirty'))) return null;
    return b;
  }
  function barRestTop(b) {
    var t = root.getComputedStyle(b).transform, dy = 0;
    if (t && t !== 'none' && root.DOMMatrixReadOnly) dy = new root.DOMMatrixReadOnly(t).m42;
    return b.getBoundingClientRect().top - dy;
  }
  function keepClear(el) {
    var b = shownBar();
    if (!b || !el || !el.isConnected || el === doc.body || b.contains(el)) return;
    // Only the form's own controls: a help flyout or a dialog that takes focus sits over the
    // page, and scrolling the page behind it would only move what it covers.
    var form = b.closest('form[data-pf-form]');
    if (!form || !form.contains(el) || el.closest('dialog, [role="dialog"]')) return;
    var r = el.getBoundingClientRect();
    if (!r.width && !r.height) return;
    var top = CLEAR_GAP, foot = barRestTop(b) - CLEAR_GAP;
    var dy = 0;
    if (r.top < top) dy = r.top - top;  // above the window: bring its top in
    else {
      // Below the room above the bar: bring its foot up, but a control taller than the room
      // keeps its top in the window.
      dy = Math.min(r.bottom - foot, r.top - top);
      if (dy <= 0) return;
    }
    root.scrollBy(0, dy);
  }
  // #329 While a pointer is held, a scroll slides the control out from under it and the click
  // is lost (a tick box stays unticked), so the focus it gave is revealed on release. Only
  // that focus: a click in a field already focused must not move the page.
  var pressed = false, held = null;
  function onPress() { pressed = true; held = null; }
  function onPressCancel() { pressed = false; held = null; }  // a touch scroll moves the page
  function onPressEnd() {
    var el = held;
    pressed = false; held = null;
    // The click fires after pointerup and before the next frame.
    if (el) root.requestAnimationFrame(function () { if (doc.activeElement === el) keepClear(el); });
  }
  // WebKit on macOS gives a clicked tick box no focus, so it would never be revealed.
  function onTickClick(e) {
    var el = e.target;
    if ((el.type === 'checkbox' || el.type === 'radio') && el.closest('form[data-pf-form]')
        && doc.activeElement !== el) el.focus({ preventScroll: true });
  }
  function onFocusClear(e) {
    var el = e.target;
    if (pressed) { held = el; return; }
    keepClear(el);
    // After the browser's own focus scroll, which some engines make after this event.
    root.requestAnimationFrame(function () { if (doc.activeElement === el) keepClear(el); });
  }

  function markDirty(form, changed) {
    var sb = form.querySelector('[data-pf-savebar].is-closing');
    if (sb) sb.classList.remove('is-closing');
    if (form.hasAttribute('data-dirty')) return;
    form.setAttribute('data-dirty', '');
    var msg = form.querySelector('[data-pf-msg]');
    if (msg) msg.textContent = 'Unsaved changes';
    // The bar is rising: the control just changed stays above it. A field being typed in also
    // has its caret revealed by the browser, but a tick box or a list has no caret. It is the
    // control the edit came from when focus stays on the page (a click on a tick box in WebKit on
    // macOS). Where another control has focus (a phone number is formatted after its field is
    // left), that one is kept clear (#362).
    var on = doc.activeElement;
    // Not mid-press: a scroll would slide the pressed control away and lose the click (#329).
    if (!pressed) keepClear(on && on !== doc.body ? on : changed);
  }

  // A control that saves on its own (the photo, the privacy card) or only helps type a chip
  // never makes the profile form look unsaved.
  function formOf(el) {
    if (!el || !el.closest || el.closest('[data-pf-nodirty], [data-pf-chip-input]')) return null;
    return el.closest('form[data-pf-form]');
  }
  function onEdit(e) {  // input and change
    var form = formOf(e.target);
    if (form) markDirty(form, e.target);
  }

  function nudge(form, leaving) {
    var bar = form.querySelector('[data-pf-savebar]');
    var msg = form.querySelector('[data-pf-msg]');
    if (msg) {
      msg.textContent = leaving ? 'Save or discard your changes before you leave this page.'
        : 'Save or discard your changes before you switch tabs.';
    }
    if (!bar) return;
    bar.classList.remove('is-nudge');
    void bar.offsetWidth;   // restart the animation
    bar.classList.add('is-nudge');
    cx.after(700, function () { bar.classList.remove('is-nudge'); });
  }

  function onSaveRefused(e) {
    var form = e.target.closest && e.target.closest('form[data-pf-form]');
    if (!form) return;
    markDirty(form);
    var msg = form.querySelector('[data-pf-msg]');
    if (!msg) return;
    var problem = doc.createElement('span');
    problem.className = 'pf-problem';
    problem.setAttribute('role', 'alert');
    problem.setAttribute('data-testid', 'profile-problem');
    problem.textContent = 'Not saved: ' + e.detail.message;
    // The code the server chose with the sentence (#174), on its own line under it.
    if (/^[A-Z]{3}-\d{3}$/.test(String(e.detail.code || ''))) {
      // A link to the code's entry in Help, the same markup the server builds (errors.code_tag).
      var code = doc.createElement('a');
      code.className = 'k-err-code k-code-link';
      code.setAttribute('data-testid', 'error-code');
      code.setAttribute('href', '/help#' + String(e.detail.code).toLowerCase());
      code.textContent = 'Code ' + e.detail.code;
      problem.appendChild(code);
    }
    msg.replaceChildren(problem);
  }

  function onTitleAccepted(e) {
    var box = doc.querySelector('[data-pf-chips="target_titles"]');
    if (!box || !e.detail.title) return;
    var form = box.closest('form[data-pf-form]');
    var dirty = form && form.hasAttribute('data-dirty');
    addChip(box, e.detail.title);
    // Accept already persisted this title. Other draft edits still need Save.
    if (form && !dirty) form.removeAttribute('data-dirty');
  }

  /* ----------------------------------------------------- the Suggest titles box
     The button opens the suggestions inside the Titles you want card. The open state lives on
     the wrapper, which htmx never swaps, so the 5 second refresh cannot close it. */
  function onSuggToggle(e) {
    var btn = e.target.closest ? e.target.closest('[data-pf-sugg-toggle]') : null;
    if (!btn) return;
    var wrap = btn.closest('[data-pf-sugg]');
    if (!wrap) return;
    var open = !wrap.classList.contains('is-open');
    setSugg(wrap, open);
    if (!open) wrap.setAttribute('data-pf-sugg-closed', '');  // the person closed it
  }
  function setSugg(wrap, open) {
    wrap.classList.toggle('is-open', open);
    var b = wrap.querySelector('[data-pf-sugg-toggle]');
    if (b) b.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
  // Suggestions waiting for an answer (or a request in flight, or the ask-first panel) open the
  // box on their own, so a finished background request is seen, unless the person closed it.
  function onSettleSugg() {
    var wrap = doc.querySelector('[data-pf-sugg]');
    if (!wrap || wrap.hasAttribute('data-pf-sugg-closed') || wrap.classList.contains('is-open')) return;
    if (wrap.querySelector('[data-testid="title-accept"]')) {
      setSugg(wrap, true);
    }
  }

  /* ------------------------------------------------------------- the document preview */
  /* Pagination. The document is laid out as one tall column; the PDF breaks it into Letter pages
     with a margin on each. Here the same breaks are drawn: a unit that would cross the bottom
     margin (or leave a heading alone) moves to the top of the next page, using a spacer, and a
     gap is drawn between sheets. Only spacing changes; no text is touched. document.html asks
     the PDF for the same breaks (break-inside: avoid on a bullet, break-after: avoid on a
     heading and a role header). */
  var UNITS = 'header.doc, h2.section-heading, .role .row, .role .context, ul.bullets > li, ' +
              '.summary, .skills .group, .entry';
  var KEEP_NEXT = 'h2.section-heading, .role .row';

  // A unit still crossing a page edge after a pass (a font or image that changed the layout
  // mid-pass): paginate again, at most twice (owner round 13: a bullet split across pages).
  function straddles(frame) {
    var d = frame.contentDocument, win = frame.contentWindow;
    var m = parseFloat(win.getComputedStyle(d.body).paddingTop) || 48;
    return Array.prototype.some.call(d.querySelectorAll(UNITS), function (el) {
      var r = el.getBoundingClientRect();
      var pg = Math.floor(Math.max(0, r.top) / PAGE_H);
      return r.bottom > (pg + 1) * PAGE_H - m + 1 && r.bottom - r.top <= PAGE_H - 2 * m;
    });
  }
  function paginate(page, frame, again) {
    var d = null;
    try { d = frame.contentDocument; } catch (err) { d = null; }
    if (!d || !d.body) return;
    var win = frame.contentWindow;
    // The frame is one page tall while it measures; a scrollbar inside it (Windows draws a solid
    // one) would narrow the text, so the lines would re-wrap wider once the frame grows and the
    // breaks would land mid-bullet (owner round 13). The page never scrolls inside the frame.
    d.documentElement.style.overflow = 'hidden';
    Array.prototype.forEach.call(d.querySelectorAll('[data-pf-spacer]'), function (n) { n.remove(); });
    frame.style.height = PAGE_H + 'px';
    var m = parseFloat(win.getComputedStyle(d.body).paddingTop) || 48;
    var units = Array.prototype.slice.call(d.querySelectorAll(UNITS));
    var gap = function (i) { return units[i].getBoundingClientRect(); };
    var end = 0;
    for (var i = 0; i < units.length; i++) {
      var el = units[i];
      var r = gap(i);
      var top = r.top, bottom = r.bottom;
      var j = i;
      while (j + 1 < units.length && units[j].matches(KEEP_NEXT)) {   // keep with the next unit
        j++;
        bottom = Math.max(bottom, gap(j).bottom);
      }
      var pg = Math.floor(Math.max(0, top) / PAGE_H);
      var limit = (pg + 1) * PAGE_H - m;
      if (bottom > limit && bottom - top <= PAGE_H - 2 * m) {
        var target = (pg + 1) * PAGE_H + m;
        var sp = d.createElement('div');
        sp.setAttribute('data-pf-spacer', '');
        sp.style.height = Math.max(0, target - top) + 'px';
        el.parentNode.insertBefore(sp, el);
        var off = el.getBoundingClientRect().top - target;   // a margin the spacer did not absorb
        if (Math.abs(off) > 0.5) sp.style.height = Math.max(0, target - top - off) + 'px';
      }
      end = Math.max(end, gap(i).bottom);
    }
    var pages = Math.max(1, Math.ceil((end + m) / PAGE_H));
    frame.style.height = pages * PAGE_H + 'px';
    frame.__pfPages = pages;
    var scale = page.querySelector('[data-pf-scale]');
    Array.prototype.forEach.call(scale.querySelectorAll('.pf-page__gap'), function (n) { n.remove(); });
    for (var k = 1; k < pages; k++) {
      var band = doc.createElement('div');
      band.className = 'pf-page__gap';
      band.setAttribute('aria-hidden', 'true');
      band.style.top = k * PAGE_H + 'px';
      band.textContent = 'PAGE ' + (k + 1);
      scale.appendChild(band);
    }
    page.setAttribute('data-pf-pages', String(pages));
    if ((again || 0) < 2 && straddles(frame)) paginate(page, frame, (again || 0) + 1);
  }

  function fit(page) {
    if (!page) return;
    var scale = page.querySelector('[data-pf-scale]');
    var frame = page.querySelector('iframe');
    if (!scale || !frame) return;
    var width = page.clientWidth || PAGE_W;
    var k = Math.min(1, width / PAGE_W);
    var h = frame.__pfPages ? frame.__pfPages * PAGE_H : PAGE_H;
    if (!frame.__pfPages) {
      try {
        var d = frame.contentDocument;
        if (d && d.documentElement) h = Math.max(PAGE_H, d.documentElement.scrollHeight);
      } catch (err) { /* a frame that is not readable keeps one page */ }
    }
    frame.style.height = h + 'px';
    var off = Math.max(0, (width - PAGE_W * k) / 2);   // centered when there is room
    scale.style.transform = 'translateX(' + off + 'px) scale(' + k + ')';
    page.style.height = Math.ceil(h * k) + 'px';
    page.setAttribute('data-pf-scale-k', k.toFixed(4));
  }

  // Each preview frame this visit listens to, once; a frame that left the page (a refreshed
  // preview, a closed Enlarge) is let go, listener and all.
  function bindFrame(p, frame) {
    frames = frames.filter(function (f) {
      if (f.frame.isConnected) return true;
      f.off();
      return false;
    });
    for (var i = 0; i < frames.length; i++) if (frames[i].frame === frame) return;
    var signal = cx.signal;
    frames.push({ frame: frame, off: cx.on(frame, 'load', function () {
      frame.__pfPages = 0;
      paginate(p, frame);
      fit(p);
      var fonts = null;
      try { fonts = frame.contentDocument.fonts; } catch (err) { fonts = null; }
      if (fonts && fonts.ready) {
        fonts.ready.then(function () { if (!signal.aborted) { paginate(p, frame); fit(p); } });
      }
    }) });
  }
  function fitAll(scope) {
    Array.prototype.forEach.call((scope || doc).querySelectorAll('[data-pf-page]'), function (p) {
      var frame = p.querySelector('iframe');
      if (frame) bindFrame(p, frame);
      if (frame && !frame.__pfPages) {
        try {
          if (frame.contentDocument && frame.contentDocument.readyState === 'complete' &&
              frame.contentDocument.body) paginate(p, frame);
        } catch (err) { /* not readable yet: the load event paginates */ }
      }
      fit(p);
    });
  }

  function enlarge() {
    var src = doc.querySelector('#preview [data-pf-page]');
    var body = doc.getElementById('pf-enlarge-body');
    if (!body) return;
    // The same markup, so the same frame at the same layout width: only the scale differs.
    // A copy of the nodes, not of their HTML: the sizes fitAll set are style attributes now,
    // which the policy refuses in parsed markup (D-INST-8); fitAll sets them again below.
    if (src) {
      var copy = src.cloneNode(true);
      [copy].concat(Array.prototype.slice.call(copy.querySelectorAll('[style]')))
        .forEach(function (el) { el.removeAttribute('style'); });
      body.replaceChildren(copy);
    } else {
      body.innerHTML = '<p class="pf-hint">Nothing to show yet. Refresh the preview first.</p>';
    }
    if (root.KUI && root.KUI.openModal) root.KUI.openModal('#pf-enlarge');
    root.requestAnimationFrame(function () { fitAll(body); });
    // The modal is still easing in: fit again once it has its final width.
    cx.after(400, function () { fitAll(body); });
    if (root.ResizeObserver && !watched.has(body)) {
      watched.add(body);
      cx.observe(new root.ResizeObserver(function () { fitAll(body); })).observe(body);
    }
  }

  /* ------------------------------------------------------------------------ title chips
     The chips are the display; a hidden textarea carries one phrase per line, which is what the
     save route reads. Enter, the Add button or a semicolon adds what was typed (commas stay inside a chip, so "Austin, TX" is one place); the x removes a chip. */
  var X_ICON = '<svg class="k-ic k-ic--sm" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M6 6l12 12M18 6L6 18"/></svg>';

  function chipValues(box) {
    return Array.prototype.map.call(box.querySelectorAll('[data-pf-chip] > span'), function (n) {
      return n.textContent;
    });
  }
  function syncChips(box) {
    var area = box.querySelector('[data-pf-chips-value]');
    if (!area) return;
    area.value = chipValues(box).join('\n');
    var form = box.closest('form[data-pf-form]');
    if (form) markDirty(form);
  }
  function addChip(box, raw) {
    var text = String(raw || '').replace(/\s+/g, ' ').trim();
    if (!text) return false;
    var have = chipValues(box).map(function (v) { return v.toLowerCase(); });
    if (have.indexOf(text.toLowerCase()) >= 0) return true;   // already there: nothing to add
    var li = doc.createElement('li');
    li.className = 'pf-chip' + (box.querySelector('.pf-chip--skip') ? ' pf-chip--skip' : '');
    li.setAttribute('data-pf-chip', '');
    var span = doc.createElement('span');
    span.textContent = text;
    var x = doc.createElement('button');
    x.type = 'button';
    x.className = 'pf-chip__x';
    x.setAttribute('data-pf-chip-remove', '');
    x.setAttribute('aria-label', 'Remove ' + text);
    x.innerHTML = X_ICON;
    li.appendChild(span);
    li.appendChild(x);
    var add = box.querySelector('.pf-chipadd');
    add.parentNode.insertBefore(li, add);
    syncChips(box);
    return true;
  }
  // One or more chips from typed or pasted text: a semicolon or a line break ends a chip.
  function addChips(box, raw) {
    var ok = false;
    String(raw || '').split(/[;\n]+/).forEach(function (part) { if (addChip(box, part)) ok = true; });
    return ok;
  }
  function onChipRemove(e) {
    var remove = e.target.closest && e.target.closest('form[data-pf-form] [data-pf-chip-remove]');
    if (!remove) return;
    var box = remove.closest('[data-pf-chips]');
    var chip = remove.closest('[data-pf-chip]');
    if (box && chip) { chip.remove(); syncChips(box); }
  }
  function onChipKey(e) {
    var input = e.target.closest && e.target.closest('[data-pf-chip-input]');
    if (!input) return;
    if (e.key === 'Enter' || e.key === ';') {
      e.preventDefault();   // Enter must not submit the profile form
      var box = input.closest('[data-pf-chips]');
      if (box && addChips(box, input.value)) input.value = '';
    } else if (e.key === 'Backspace' && !input.value) {
      var box2 = input.closest('[data-pf-chips]');
      var last = box2 && box2.querySelectorAll('[data-pf-chip]');
      if (last && last.length) { last[last.length - 1].remove(); syncChips(box2); }
    }
  }
  function onChipBlur(e) {
    var input = e.target.closest && e.target.closest('[data-pf-chip-input]');
    if (!input || !input.value.trim()) return;
    var box = input.closest('[data-pf-chips]');
    if (box && addChips(box, input.value)) input.value = '';
  }
  function onChipPaste(e) {
    var input = e.target.closest && e.target.closest('[data-pf-chip-input]');
    var text = input && e.clipboardData && e.clipboardData.getData('text');
    if (!text || !/[;\n]/.test(text)) return;   // plain text pastes into the field as usual
    var box = input.closest('[data-pf-chips]');
    if (!box) return;
    e.preventDefault();
    addChips(box, input.value + text);
    input.value = '';
  }

  /* ---------------------------------------------------------------------- the document Look
     Swatches set the hidden accent (a preset color, or "custom"); the color picker is the
     custom one. The form around them saves on change (POST /documents/{id}/look). */
  function pickAccent(box, value, which) {
    var hidden = box.querySelector('#accent');
    if (!hidden) return;
    hidden.value = value;
    Array.prototype.forEach.call(box.querySelectorAll('.pf-swatch'), function (b) {
      var on = b === which;
      b.classList.toggle('is-on', on);
      if (b.tagName === 'BUTTON') b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    hidden.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function onSwatch(e) {
    var sw = e.target.closest && e.target.closest('[data-pf-swatches] button.pf-swatch');
    if (sw) pickAccent(sw.closest('[data-pf-swatches]'), sw.getAttribute('data-accent') || '', sw);
  }
  // Registered in the capture phase (mount).
  function onCustomAccent(e) {
    var t = e.target;
    if (t && t.id === 'accent_custom') {
      var box = t.closest('[data-pf-swatches]');
      if (box) {
        e.stopPropagation();   // the accent change below saves and redraws once
        pickAccent(box, 'custom', t.closest('.pf-swatch'));
      }
    }
  }

  /* --------------------------------------------------------------------------------- Undo
     A save raises "pf-saved" with the stamp of the file it wrote. Undo sends that stamp back,
     so a toast from an earlier save cannot restore the wrong version, and any failure says so in
     plain words instead of silently reloading. Undo goes back one save. The toast outlives the
     page, so its Undo is never tied to the page's signal. */
  var UNDO_FAILED = 'Could not undo. Your saved profile is unchanged.';
  var STALE = 'Undo is no longer available';

  function say(message, code) {
    if (root.KUI && root.KUI.toast) root.KUI.toast(message, { tone: 'bad', code: code });
  }
  function undo(detail) {
    var body = new root.URLSearchParams();
    body.set('token', detail.token || '');
    root.fetch(detail.undoUrl || '/profile/undo', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: body.toString()
    }).then(function (r) {
      if (r.ok) { root.location.reload(); return null; }
      return r.text().then(function (t) {
        // The refusal's code (#174) rides in its header, chosen with the refusal on the server.
        say(r.status === 409 && t.indexOf(STALE) === 0 ? t : UNDO_FAILED,
            root.KUI && root.KUI.answerCode ? root.KUI.answerCode(r) : '');
      });
    }).catch(function () { say(UNDO_FAILED); });
  }
  function onSaved(e) {
    var d = e.detail || {};
    if (!root.KUI || !root.KUI.toast) return;
    // One confirmation per save: the one before it, if still up, makes way for this one.
    if (savedToast) savedToast.dismiss();
    savedToast = root.KUI.toast(d.message || 'Saved', { undo: function () { undo(d); } });
    savedToast.el.setAttribute('data-testid', 'profile-saved');
  }
  var savedToast = null;

  /* ------------------------------------------------------------------------------ stories */
  function onStorySaved(e) {
    var el = e.detail && e.detail.elt;
    if (!el || el.id !== 'pf-story-form' || !e.detail.successful) return;
    el.reset();
    if (root.KUI && root.KUI.closeModal) root.KUI.closeModal();
  }

  /* ----------------------------------------------------------------------------- corrections
     Profile > Corrections (D-UI-291). The cards are server-rendered; this opens the pencil panel,
     filters as you type, folds a removed card away before its request, and shows the toast with
     Undo. Undo posts the exact snapshot the server gave and puts the answer back in its place.
     Nothing here sends anything online: a rescore only ever opens /rescore/choose. */
  function crReduced() {
    return !!(root.matchMedia && root.matchMedia('(prefers-reduced-motion: reduce)').matches) ||
      doc.documentElement.getAttribute('data-reduce-motion') === '1';
  }
  function crList() { return doc.getElementById('pf-cr-list'); }
  function crCards() {
    var l = crList();
    return l ? Array.prototype.slice.call(l.querySelectorAll(':scope > .pf-cr')) : [];
  }
  // Fold a card's height away (hide) or back (show). Reduced motion is instant.
  var CR_FOLD_MS = 420;
  function crNow() { return root.performance ? root.performance.now() : Date.now(); }
  function crFold(card, hide, done) {
    if (crReduced()) {
      if (!done) card.classList.toggle('is-filtered', hide);
      else if (!hide) card.classList.remove('is-filtered', 'is-in');
      if (done) done();
      return;
    }
    card.classList.add('is-folding');
    var end = function () {
      card.classList.remove('is-folding');
      if (!hide) card.style.maxHeight = '';
      if (done) done();
    };
    if (hide) {
      card.style.maxHeight = card.offsetHeight + 'px';
      void card.offsetWidth;
      card.classList.add(done ? 'is-out' : 'is-filtered');
      cx.after(CR_FOLD_MS, end);
    } else {
      card.classList.remove('is-filtered', 'is-in');
      card.style.maxHeight = card.scrollHeight + 'px';
      cx.after(CR_FOLD_MS, end);
    }
  }
  function crSync() {
    var wrap = doc.getElementById('pf-corrections');
    if (!wrap) return;
    var cards = crCards();
    var shown = cards.filter(function (c) { return !c.classList.contains('is-filtered'); }).length;
    var none = doc.getElementById('pf-cr-none');
    var nomatch = doc.getElementById('pf-cr-nomatch');
    var q = doc.getElementById('pf-crq');
    if (none) none.hidden = cards.length > 0;
    if (nomatch) nomatch.hidden = !(cards.length > 0 && shown === 0);
    var qn = doc.querySelector('[data-pf-cr-q]');
    if (qn && q) qn.textContent = q.value.trim();
    wrap.setAttribute('data-pf-cr-total', String(cards.length));
    var tab = doc.querySelector('.pf-tabs a[data-tab="corrections"]');
    if (tab) {
      var b = tab.querySelector('.pf-tabs__n');
      if (cards.length && !b) {
        b = doc.createElement('b');
        b.className = 'pf-tabs__n';
        b.setAttribute('data-testid', 'pf-corr-n');
        tab.appendChild(b);
      }
      if (b && !cards.length) b.parentNode.removeChild(b);
      else if (b) b.textContent = String(cards.length);
      var tabs = doc.querySelector('.pf-tabs');
      if (tabs && root.KUI) root.KUI.ink(tabs);
    }
  }
  function crApplyFilter(animate) {
    var q = doc.getElementById('pf-crq');
    var words = (q ? q.value : '').toLowerCase().split(/\s+/).filter(Boolean);
    crCards().forEach(function (card) {
      var hay = card.getAttribute('data-hay') || '';
      var match = words.every(function (w) { return hay.indexOf(w) >= 0; });
      var off = card.classList.contains('is-filtered');
      if (match && off) {
        if (animate) crFold(card, false); else card.classList.remove('is-filtered');
      } else if (!match && !off) {
        if (animate) crFold(card, true); else card.classList.add('is-filtered');
      }
    });
    crSync();
  }
  function onCrInput(e) {
    if (e.target && e.target.matches && e.target.matches('[data-pf-cr-search]')) crApplyFilter(true);
  }
  function onCrSubmit(e) {
    if (e.target && e.target.matches && e.target.matches('[data-pf-cr-searchform]')) e.preventDefault();
  }
  function crOpenPanel(card, on) {
    var pen = card.querySelector('[data-pf-cr-edit]');
    card.classList.toggle('is-open', on);
    if (pen) pen.setAttribute('aria-expanded', on ? 'true' : 'false');
    if (on) {
      var first = card.querySelector('.pf-cr__chip input:checked') ||
        card.querySelector('.pf-cr__chip input');
      if (first) first.focus({ preventScroll: true });
    } else {
      var f = card.querySelector('[data-pf-cr-form]');
      if (f) f.reset();   // an edit that was not saved is dropped
      if (pen && card.contains(doc.activeElement)) pen.focus({ preventScroll: true });
    }
  }
  function crCloseOthers(except) {
    crCards().forEach(function (c) {
      if (c !== except && c.classList.contains('is-open')) crOpenPanel(c, false);
    });
  }
  function crRemoveFail(btn) {
    var card = btn.closest('.pf-cr');
    if (!card) return;
    card.classList.remove('is-out');
    card.style.maxHeight = '';
    card.removeAttribute('data-fold-end');
    if (root.KUI && root.KUI.toast) root.KUI.toast('Could not remove it. Nothing changed.', { tone: 'warn' });
  }
  function onCrClick(e) {
    var t = e.target;
    if (!t.closest) return;
    var n;
    if ((n = t.closest('[data-pf-cr-edit]'))) {
      var card = n.closest('.pf-cr');
      var on = !card.classList.contains('is-open');
      if (on) crCloseOthers(card);
      crOpenPanel(card, on);
      return;
    }
    if ((n = t.closest('[data-pf-cr-cancel]'))) { crOpenPanel(n.closest('.pf-cr'), false); return; }
    if ((n = t.closest('[data-pf-cr-remove]'))) {
      // The request goes with the click (#229): a page timer is cleared when the page is left,
      // so a request sent from the fold's end could be lost. The card folds away meanwhile, its
      // answer is swapped in when the fold has run (onCrBefore), and a failure unfolds it again.
      var c2 = n.closest('.pf-cr');
      // One removal per card: a second press while it folds (two Enters) would send a second
      // request, answered "already gone" with a failure toast for a removal that worked.
      if (c2.hasAttribute('data-fold-end')) return;
      c2.classList.remove('is-open');
      n.addEventListener('htmx:beforeOnLoad', crAnswer, { once: true });
      c2.setAttribute('data-fold-end', String(crReduced() ? 0 : crNow() + CR_FOLD_MS));
      crFold(c2, true, function () {});
      if (root.htmx) root.htmx.trigger(n, 'pf-go');
      return;
    }
    if ((n = t.closest('[data-pf-cr-dismiss]'))) {
      var strip = n.closest('.pf-cr-offer');
      if (!strip) return;
      strip.classList.add('is-leaving');
      cx.after(crReduced() ? 0 : 320, function () {
        if (strip.parentNode) strip.parentNode.removeChild(strip);
      });
    }
  }
  /* A Remove's toast and Undo are raised when its answer arrives, whatever happens after (D-UI-917,
     owner item 72): the swap waits for the fold, and the person may leave the page before the
     fold ends or before the answer comes. The toast belongs to the window (D-UI-210), but the
     event htmx raises after the swap is the page's own (pf-corr-saved), heard only while the page
     is there. So the answer's toast is shown here, from a listener on the Remove button itself
     (it outlives the page), and its Undo token is remembered so the event after the swap
     (onCrSaved) does not show it a second time. When the page has already gone the swap is
     stopped too: there is no card left to swap. */
  var crRaised = {};  // Undo tokens whose toast the answer already showed (module-wide)
  function crAnswer(e) {
    var xhr = e.detail && e.detail.xhr;
    if (!xhr || xhr.status !== 200) return;
    var parsed = null;
    try { parsed = JSON.parse(xhr.getResponseHeader('HX-Trigger-After-Swap') || 'null'); }
    catch (err) { parsed = null; }
    var d = parsed && parsed['pf-corr-saved'];
    if (!d || typeof d !== 'object') return;
    crRaise(d);
    if (!e.target.isConnected) { e.preventDefault(); return; }
    if (d.undo) crRaised[d.undo] = true;
  }
  /* Leaving the page cancels the page's open requests (kestrel-ui.js, in-place navigation). A
     Remove already sent is let through: the server acts on it either way, and only its answer
     carries the toast and Undo, which belong to the window and outlive the page (D-UI-210).
     htmx cancels a request from its listener on the body, so stopping the event on its way down
     keeps this one; every other request of the page is cancelled as before. */
  function onCrAbort(e) {
    var t = e.target;
    if (!t || !t.matches || !t.matches('[data-pf-cr-remove]')) return;
    var card = t.closest('.pf-cr');
    if (card && card.hasAttribute('data-fold-end')) e.stopPropagation();
  }
  function onCrKey(e) {
    if (e.key !== 'Escape' || !e.target.closest) return;
    var card = e.target.closest('.pf-cr.is-open');
    if (card) { e.stopPropagation(); crOpenPanel(card, false); }
  }
  /* A Save replaces the whole card, and htmx gives focus back only to an element with an id: the
     keyboard would fall to the page. The card that had it gets it back on its pencil. */
  var crFocus = '';
  function onCrBefore(e) {
    var t = e.detail && e.detail.target;
    if (!t || !t.classList || !t.classList.contains('pf-cr')) return;
    // detail.elt is the swap target here (htmx sets it to the element the event fires on);
    // the element that sent the request is requestConfig.elt.
    var src = e.detail.requestConfig && e.detail.requestConfig.elt;
    if (src && src.matches && src.matches('[data-pf-cr-remove]')) {
      // A Remove answered before its card has folded away waits for the fold (htmx's own swap
      // delay, which no page change clears), so the card never vanishes mid-motion.
      var wait = Math.ceil(Number(t.getAttribute('data-fold-end') || 0) - crNow());
      if (wait > 0) e.detail.swapOverride = 'outerHTML swap:' + wait + 'ms';
    }
    var a = doc.activeElement;
    crFocus = a && t.contains(a) && !(a.matches && a.matches('[data-pf-cr-remove]')) ? t.id : '';
  }
  function crRefocus() {
    if (!crFocus) return;
    var card = doc.getElementById(crFocus), pen = card && card.querySelector('[data-pf-cr-edit]');
    crFocus = '';
    if (pen) pen.focus({ preventScroll: true });
  }
  function onCrError(e) {
    var elt = e.detail && e.detail.elt;
    if (!elt || !elt.matches) return;
    if (elt.matches('[data-pf-cr-remove]')) crRemoveFail(elt);
    else if (elt.matches('[data-pf-cr-form]')) {
      var xhr = e.detail && e.detail.xhr;
      say((xhr && xhr.responseText && xhr.responseText.length < 200 && xhr.responseText) ||
        'Could not save. Nothing changed.');
    }
  }
  // A card from Undo goes back where it was: newest first, then by id.
  function crPlace(html) {
    var parsed = new root.DOMParser().parseFromString(html, 'text/html').querySelector('.pf-cr');
    var list = crList();
    if (!parsed || !list) return false;
    var node = doc.importNode(parsed, true);
    var id = node.getAttribute('data-cr-id');
    var old = doc.getElementById('pf-cr-' + id);
    if (old) {
      old.parentNode.replaceChild(node, old);
      if (root.htmx) root.htmx.process(node);
      crApplyFilter(false);
      if (root.KUI) root.KUI.saved(node, { tick: false });
      return true;
    }
    var key = node.getAttribute('data-updated') || '';
    var before = null;
    crCards().some(function (c) {
      var k = c.getAttribute('data-updated') || '';
      var cid = Number(c.getAttribute('data-cr-id'));
      if (k < key || (k === key && cid < Number(id))) { before = c; return true; }
      return false;
    });
    var fold = !crReduced();
    if (fold) node.classList.add('is-in');
    list.insertBefore(node, before);
    if (root.htmx) root.htmx.process(node);
    crApplyFilter(false);
    if (fold && !node.classList.contains('is-filtered')) {
      void node.offsetWidth;
      crFold(node, false);
      if (root.KUI) root.KUI.arrive(node);
    } else node.classList.remove('is-in');
    return true;
  }
  var crToast = null;
  function crUndo(d) {
    var body = new root.URLSearchParams();
    body.set('undo', d.undo || '');
    body.set('stamp', d.stamp || '');
    root.fetch(d.undoUrl, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: body.toString()
    }).then(function (r) {
      return r.text().then(function (t) { return { ok: r.ok, text: t }; });
    }).then(function (res) {
      if (!res.ok) { say(res.text.indexOf('Undo is no longer') === 0 ? res.text : UNDO_CORR); return; }
      var offer = doc.querySelector('.pf-cr-offer');
      if (offer && offer.parentNode) offer.parentNode.removeChild(offer);
      crPlace(res.text);
      crSync();
      if (root.KUI && root.KUI.toast) root.KUI.toast('Undone. It is back as it was.');
    }).catch(function () { say(UNDO_CORR); });
  }
  var UNDO_CORR = 'Could not undo. Nothing changed.';
  function crRaise(d) {
    if (!root.KUI || !root.KUI.toast) return;
    if (crToast) crToast.dismiss();
    crToast = root.KUI.toast(d.message || 'Saved', { undo: function () { crUndo(d); } });
    crToast.el.setAttribute('data-testid', 'pf-cr-toast');
  }
  function onCrSaved(e) {
    var d = e.detail || {};
    if (!root.KUI || !root.KUI.toast) return;
    if (d.undo && crRaised[d.undo]) delete crRaised[d.undo];  // its answer showed it already
    else crRaise(d);
    var card = d.id ? doc.getElementById('pf-cr-' + d.id) : null;
    if (card && d.kind === 'change') root.KUI.saved(card, { tick: false });
    crSync();
  }

  /* Leaving the page with unsaved changes is held like a tab switch (owner round 13): any link
     to another page (the sidebar, a card, the command palette) nudges the Save bar instead. The
     guard is window.kLeaveGuard while the page is mounted, and released at unmount. */
  function leaveGuard() {
    var dirty = dirtyForms();
    if (!dirty.length) return true;
    nudge(dirty[0], true);
    return false;
  }
  // Registered in the capture phase (mount), ahead of the link's own click.
  function onLeaveClick(e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
    if (a.target === '_blank' || a.hasAttribute('download') || a.closest('.pf-tabs, .pf-track')) return;
    var href = a.getAttribute('href') || '';
    if (!href || href.charAt(0) === '#' || /^(mailto|tel|javascript):/i.test(href)) return;
    var url;
    try { url = new URL(a.href, root.location.href); } catch (err) { return; }
    if (url.origin !== root.location.origin) return;
    if (url.pathname === root.location.pathname && url.search === root.location.search) return;
    if (!leaveGuard()) { e.preventDefault(); e.stopPropagation(); }
  }

  /* ----------------------------------------------------------------------- the clicks */
  // Registered in the capture phase (mount).
  function onClick(e) {
    var t = e.target;
    if (!t.closest) return;
    var tab = t.closest('.pf-tabs a, .pf-track a');
    if (tab) {
      var dirty = dirtyForms();
      if (dirty.length) { e.preventDefault(); e.stopPropagation(); nudge(dirty[0]); }
      return;
    }
    if (t.closest('[data-pf-discard]')) { root.location.reload(); return; }
    if (t.closest('[data-pf-enlarge]')) { enlarge(); }
  }

  function onPreviewSwap(e) {
    var el = e.detail && e.detail.target;
    if (el && (el.id === 'preview' || (el.querySelector && el.querySelector('[data-pf-page]')))) {
      fitAll(el);
    }
  }
  // An edit to the document (a variant, a role, a bullet, the details) refreshes the preview.
  var refreshTimer = null;
  function onDocumentEdit(e) {
    var cfg = e.detail && e.detail.requestConfig;
    var path = (cfg && cfg.path) || '';
    if (!e.detail.successful || !cfg || cfg.verb !== 'post' || path.indexOf('/documents/') !== 0) return;
    if (/\/(preview|accent|look|assess)/.test(path)) return;
    var pv = doc.getElementById('preview');
    if (!pv || !root.htmx) return;
    cx.clear(refreshTimer);
    refreshTimer = cx.after(350, function () { root.htmx.trigger(pv, 'pf-refresh'); });
  }
  // One ResizeObserver per visit fits every preview box it is given (mount makes it).
  function watch() {
    if (!ro) return;
    Array.prototype.forEach.call(doc.querySelectorAll('.pf-preview'), function (n) {
      if (!watched.has(n)) { watched.add(n); ro.observe(n); }
    });
  }
  function onResizeFit() { fitAll(doc); measureBar(); }

  /* ------------------------------------------------------------------ tab ink and pane entry
     Each tab is its own page, so the ink under the active tab starts where it was on the page the
     person left (kept for a moment in sessionStorage) and slides to its own tab, as the mockup's
     ink does. The tab's body rises in with the shared pane entrance. */
  var INK_KEY = 'pfInk';
  function tabsInk() {
    var tabs = doc.querySelector('.pf-tabs');
    var KUI = root.KUI;
    if (!tabs || !KUI) return;
    var on = tabs.querySelector('a.active');
    if (!on) return;
    var prev = null;
    try {
      prev = JSON.parse(root.sessionStorage.getItem(INK_KEY) || 'null');
      root.sessionStorage.removeItem(INK_KEY);
    } catch (e) { prev = null; }
    KUI.ink(tabs);
    var bar = tabs.querySelector('.k-tabink');
    if (bar && prev && Date.now() - prev.t < 4000 && prev.left !== on.offsetLeft) {
      var left = on.offsetLeft, width = on.offsetWidth;
      bar.style.transition = 'none';
      bar.style.left = prev.left + 'px';
      bar.style.width = prev.width + 'px';
      void bar.offsetWidth;
      bar.style.transition = '';
      root.requestAnimationFrame(function () {
        bar.style.left = left + 'px';
        bar.style.width = width + 'px';
      });
    }
    KUI.paneIn(doc.querySelector('.k-layout__main'));
  }
  function onPageHide() {
    var on = doc.querySelector('.pf-tabs a.active');
    if (!on) return;
    try {
      root.sessionStorage.setItem(INK_KEY, JSON.stringify(
        { left: on.offsetLeft, width: on.offsetWidth, t: Date.now() }));
    } catch (e) { /* private window: the ink just appears under the new tab */ }
  }
  function onResizeInk() {
    var tabs = doc.querySelector('.pf-tabs');
    if (tabs && root.KUI) root.KUI.ink(tabs);
  }

  /* The pay card's floor and target marks follow the two numbers, as the mockup's pay bar does. */
  function payviz() {
    var box = doc.querySelector('[data-pf-payviz]');
    var fl = doc.getElementById('pe-cfloor'), tg = doc.getElementById('pe-ctarget');
    if (!box || !fl || !tg) return;
    var lo = 40000, hi = 220000;
    function pc(v) { return Math.max(2, Math.min(98, (v - lo) / (hi - lo) * 100)); }
    function num(el) { return Number(String(el.value).replace(/[^0-9.]/g, '')) || 0; }
    function set(which, v) {
      box.querySelectorAll('[data-pz="' + which + '"]').forEach(function (n) {
        n.style.left = (v ? pc(v) : 2) + '%';
      });
      box.querySelectorAll('[data-pz="' + which + '"]').forEach(function (n) { n.hidden = !v; });
    }
    // Labels never run off the bar's ends or into each other (owner report 2026-10-26): near
    // an end a label aligns inward, and two close labels align away from each other.
    function place() {
      var f = num(fl) ? pc(num(fl)) : null, t = num(tg) ? pc(num(tg)) : null;
      function shift(which, p, side) {
        var n = box.querySelector('.pf-payviz__lbl[data-pz="' + which + '"]');
        if (!n || p === null) return;
        if (!side) side = p > 88 ? 'left' : (p < 12 ? 'right' : '');
        n.style.transform = side === 'left' ? 'translateX(calc(-100% + 2px))'
          : side === 'right' ? 'translateX(-2px)' : '';
      }
      var close = f !== null && t !== null && Math.abs(t - f) < 14;
      shift('floor', f, close ? (f <= t ? 'left' : 'right') : '');
      shift('target', t, close ? (t >= f ? 'right' : 'left') : '');
    }
    function draw() { set('floor', num(fl)); set('target', num(tg)); place(); }
    cx.on(fl, 'input', draw); cx.on(tg, 'input', draw);
    draw();
  }

  /* ---------------------------------------------------------------------------- the mount
     The Profile page's own start, and the shared one onboarding runs inside its page (it loads
     this file first). The order is the order the listeners were added in before D-UI-210. */
  function mount(main, ctx) {
    cx = ctx;
    folding = new root.WeakSet();
    watched = new root.WeakSet();
    frames = [];
    refreshTimer = null;
    ctx.on(doc, 'k-seg-change', onSegChange);
    ctx.on(doc, 'change', onMarginSwitch);
    ctx.on(doc, 'htmx:afterSettle', onSettleFold);
    ctx.onUnmount(function () { doc.documentElement.style.removeProperty('--pf-savebar-h'); });
    foldSaved();
    ctx.on(doc, 'input', onEdit);
    ctx.on(doc, 'change', onEdit);
    pressed = false; held = null;
    ctx.on(doc, 'pointerdown', onPress, true);
    ctx.on(doc, 'pointerup', onPressEnd, true);
    ctx.on(doc, 'pointercancel', onPressCancel, true);
    ctx.on(doc, 'keydown', onPressCancel, true);  // a release the page never saw
    ctx.on(doc, 'focusin', onFocusClear);
    ctx.on(doc, 'click', onTickClick);
    ctx.on(doc, 'pf-save-refused', onSaveRefused);
    ctx.on(doc, 'pf-title-accepted', onTitleAccepted);
    ctx.on(doc, 'click', onSuggToggle);
    ctx.on(doc, 'htmx:afterSettle', onSettleSugg);
    ctx.on(doc, 'click', onChipRemove);
    ctx.on(doc, 'keydown', onChipKey);
    ctx.on(doc, 'focusout', onChipBlur);
    ctx.on(doc, 'paste', onChipPaste);
    ctx.on(doc, 'click', onSwatch);
    ctx.on(doc, 'change', onCustomAccent, true);
    ctx.on(doc, 'pf-saved', onSaved);
    ctx.on(doc, 'htmx:afterRequest', onStorySaved);
    ctx.on(doc, 'click', onCrClick);
    ctx.on(doc, 'htmx:abort', onCrAbort, true);
    ctx.on(doc, 'input', onCrInput);
    ctx.on(doc, 'submit', onCrSubmit);
    ctx.on(doc, 'keydown', onCrKey);
    ctx.on(doc, 'pf-corr-saved', onCrSaved);
    ctx.on(doc, 'htmx:afterSettle', crSync);
    ctx.on(doc, 'htmx:beforeSwap', onCrBefore);
    ctx.on(doc, 'htmx:afterSettle', crRefocus);
    ctx.on(doc, 'htmx:responseError', onCrError);
    ctx.on(doc, 'htmx:sendError', onCrError);
    crToast = null;
    crApplyFilter(false);
    root.kLeaveGuard = leaveGuard;
    ctx.onUnmount(function () { if (root.kLeaveGuard === leaveGuard) delete root.kLeaveGuard; });
    ctx.on(doc, 'click', onLeaveClick, true);
    ctx.on(doc, 'click', onClick, true);
    ctx.on(doc, 'htmx:afterSwap', onPreviewSwap);
    ctx.on(doc, 'htmx:afterRequest', onDocumentEdit);
    ro = root.ResizeObserver ? ctx.observe(new root.ResizeObserver(onResizeFit)) : null;
    if (ro) { ctx.on(doc, 'htmx:load', watch); watch(); }
    watchBar();
    ctx.on(root, 'resize', onResizeFit);
    ctx.on(root, 'pagehide', onPageHide);
    ctx.on(root, 'resize', onResizeInk);
    // The ink under the active tab is there from the start, as the locked mockup draws it
    // (before D-UI-210 the start ran ahead of kestrel-ui.js and missed it until a resize).
    tabsInk();
    // Measured again once the interface font is in (font-display: block on a page load).
    if (doc.fonts && doc.fonts.ready) {
      doc.fonts.ready.then(function () {
        var tabs = doc.querySelector('.pf-tabs');
        if (!ctx.signal.aborted && tabs && root.KUI) root.KUI.ink(tabs);
      });
    }
    payviz();
  }
  root.KProfile = { mount: mount };
  root.KUI.page.define('profile', { mount: mount });
})(window);
