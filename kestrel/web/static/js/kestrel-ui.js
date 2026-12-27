/* Kestrel UI runtime (UI overhaul, Phase 1). Plain script, no build step, no dependencies.
   Works beside HTMX and Alpine: behavior is bound once, by delegation on the document, so
   nothing needs re-binding after a swap; init(root) only re-runs the parts that need a fresh
   look at new markup (scene bands). It runs again on htmx:load (the swapped content).

   Public API: window.KUI
     setTheme('light'|'dark'|'auto')  setScheme('indigo'|'teal'|'plum'|'graphite')  applyStored()
     toast(message, {undo: fn, undoUrl, timeout, tone, href})   dismissToasts()
     openFlyout(el|selector, {trigger})  closeFlyout()    right side, vertically centered
     openSlideOver(el|selector, {trigger})  closeSlideOver()   modal: focus trapped, page inert
     openModal(el|selector, {trigger})  closeModal()      closeAll()
     setText(el, text)  foldOut(el, done)  arrive(el)  prepend(list, el)  moveTo(el, list, opts)
     saved(el, {text, tick})  fold(details, open)  ink(tabsEl)  paneIn(el)   motion primitives
     frame.{init, wire, state, closing}   the frameless window's controls and closing screen
     page.{define, start, mount, unmount, current, _stats}   the page lifecycle (D-UI-210)
     go(url, {guarded})  navigate(url, {pop, replace})   in-place page changes (D-UI-210)
   Declarative hooks (data attributes), all delegated:
     data-k-theme="dark"   data-k-scheme="teal"
     data-k-flyout="#id"   data-k-slideover="#id"   data-k-modal="#id"
     data-k-close          closes the overlay it sits in
     data-k-stepper        on .k-stepper with min, max, step; buttons carry data-k-step="-1|1"
   A server can raise a toast with the HX-Trigger header {"k-toast": {"message": "...",
   "undoUrl": "/..."}}.

   User-facing strings here are limited to the toast Undo label and the dismiss label. */
(function (root) {
  'use strict';

  var doc = root.document || null;
  var SCHEMES = ['indigo', 'teal', 'plum', 'graphite', 'contrast'];
  var THEMES = ['light', 'dark', 'auto'];

  /* ------------------------------------------------------------------ small helpers */
  function lsGet(key) { try { return root.localStorage.getItem(key); } catch (e) { return null; } }
  function lsSet(key, value) { try { root.localStorage.setItem(key, value); } catch (e) { /* private window */ } }
  // The system setting or the app's own Reduce motion switch (Settings): every script asks this.
  function reduced() {
    var h = root.document && root.document.documentElement;
    return !!(root.matchMedia && root.matchMedia('(prefers-reduced-motion: reduce)').matches) ||
      !!h && h.getAttribute('data-reduce-motion') === '1';
  }
  function el$(ref) {
    if (!ref) return null;
    if (typeof ref === 'string') return doc ? doc.querySelector(ref) : null;
    return ref;
  }
  function focusable(container) {
    return Array.prototype.filter.call(
      container.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), ' +
        'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'),
      function (n) { return n.offsetParent !== null || n === doc.activeElement; });
  }

  /* ------------------------------------------------------------------- theme and scheme */
  function setTheme(value) {
    if (THEMES.indexOf(value) < 0) return;
    lsSet('kestrel-theme', value);
    // The desktop window keeps it too, so its next launch paints the right ground first.
    if (frameApi) call('window_set_theme', [value]);  // the desktop window only (frameInit)
    var h = doc.documentElement;
    if (value === 'auto') h.removeAttribute('data-theme'); else h.setAttribute('data-theme', value);
  }
  function setScheme(value) {
    if (SCHEMES.indexOf(value) < 0) return;
    lsSet('kestrel-scheme', value);
    doc.documentElement.setAttribute('data-scheme', value);
  }
  /* This browser's own choice wins over the server-rendered default; the theme is per browser. */
  function applyStored() {
    var t = lsGet('kestrel-theme');
    if (t === 'light' || t === 'dark') doc.documentElement.setAttribute('data-theme', t);
    var s = lsGet('kestrel-scheme');
    if (SCHEMES.indexOf(s) >= 0) doc.documentElement.setAttribute('data-scheme', s);
  }

  /* ------------------------------------------------------------------------- toasts */
  var MAX_TOASTS = 4;
  var CODE_RE = /^[A-Z]{3}-\d{3}$/;
  // The code an error answer names in its X-Error-Code header (kestrel/web/errors.py), or ''.
  function answerCode(r) {
    var c = '';
    try { c = r && (r.headers ? r.headers.get('X-Error-Code') : r.getResponseHeader('X-Error-Code')) || ''; } catch (err) { c = ''; }
    return CODE_RE.test(c) ? c : '';
  }
  function toastRegion() {
    var r = doc.getElementById('k-toasts');
    if (!r) {
      r = doc.createElement('div');
      r.id = 'k-toasts';
      r.className = 'k-toasts';
      r.setAttribute('role', 'status');
      r.setAttribute('aria-live', 'polite');
      doc.body.appendChild(r);
    }
    return r;
  }
  function undoRefusal(text) {
    if (!text || text.indexOf('data-undo-msg') < 0 || typeof root.DOMParser !== 'function') return '';
    var m = new root.DOMParser().parseFromString(text, 'text/html').querySelector('[data-undo-msg]');
    return m && m.getAttribute('data-ok') === '0' ? (m.textContent || '').trim() : '';
  }
  function toast(message, opts) {
    opts = opts || {};
    var region = toastRegion();
    var own = Array.prototype.filter.call(region.children, function (c) { return c.classList.contains('k-toast'); });
    while (own.length >= MAX_TOASTS) { var old = own.shift(); old.parentNode.removeChild(old); }
    var node = doc.createElement('div');
    node.className = 'k-toast';
    if (opts.tone) node.setAttribute('data-tone', opts.tone);
    var text = doc.createElement(opts.href ? 'a' : 'span');
    text.textContent = String(message || '');
    if (opts.href) text.setAttribute('href', String(opts.href));
    // An error's code (#174), on its own line under the sentence. Only a code's shape is shown,
    // so nothing else a caller passes can ride along.
    if (CODE_RE.test(String(opts.code || ''))) {
      // A link to the code's Help entry, unless the toast is itself a link (no link in a link).
      var codeEl = doc.createElement(opts.href ? 'span' : 'a');
      codeEl.className = 'k-toast__code' + (opts.href ? '' : ' k-code-link');
      codeEl.setAttribute('data-testid', 'toast-code');
      if (!opts.href) codeEl.setAttribute('href', '/help#' + String(opts.code).toLowerCase());
      codeEl.textContent = 'Code ' + opts.code;
      text.appendChild(codeEl);
    }
    node.appendChild(text);
    var timer = null;
    var gone = false;
    function dismiss() {
      if (gone) return;
      gone = true;
      clearTimeout(timer);
      node.classList.add('is-leaving');
      setTimeout(function () { if (node.parentNode) node.parentNode.removeChild(node); }, reduced() ? 0 : 380);
    }
    var hasUndo = typeof opts.undo === 'function' || !!opts.undoUrl;
    if (hasUndo) {
      var b = doc.createElement('button');
      b.type = 'button';
      b.className = 'k-toast__undo';
      b.textContent = opts.undoLabel || 'Undo';
      b.addEventListener('click', function () {
        if (typeof opts.undo === 'function') opts.undo();
        else if (root.fetch) {
          // Read the answer once: a failed request changes nothing and says so (no kestrel:undone);
          // an answer carrying <span data-undo-msg data-ok="0"> is a refused Undo, said as such.
          root.fetch(opts.undoUrl, { method: 'POST', credentials: 'same-origin' })
            .then(function (r) {
              if (!r.ok) throw new Error('undo failed');
              return r.text();
            })
            .then(function (text) {
              var refused = undoRefusal(text);
              if (refused) toast(refused, { tone: 'warn' });
              doc.dispatchEvent(new CustomEvent('kestrel:undone', { detail: opts }));
            })
            .catch(function () { toast('Could not undo. Nothing changed.', { tone: 'warn' }); });
        }
        doc.dispatchEvent(new CustomEvent('kestrel:undo', { detail: opts }));
        dismiss();
      });
      node.appendChild(b);
    }
    function arm() {
      clearTimeout(timer);
      // Test mode (the server sets data-test-mode): toasts stay until dismissed, so a slow
      // machine cannot lose one a test is about to press.
      if (doc.documentElement.dataset.testMode === '1') return;
      timer = setTimeout(dismiss, opts.timeout || (hasUndo ? 8000 : 2600));
    }
    node.addEventListener('mouseenter', function () { clearTimeout(timer); });
    node.addEventListener('mouseleave', arm);
    node.addEventListener('focusin', function () { clearTimeout(timer); });
    node.addEventListener('focusout', arm);
    region.appendChild(node);
    arm();
    return { el: node, dismiss: dismiss };
  }
  /* An answer whose sender left the page (#239, D-UI-870). htmx dispatches a response's
     HX-Trigger events (k-toast with its Undo, pl-gone, pipelineRefresh) on the element that sent
     the request. When a list refresh replaced that element while the request was in flight, the
     element is detached, the events never bubble to the document, and the answer is lost although
     the server already acted. So each request's sender is watched for its own beforeOnLoad (the
     moment just before htmx reads HX-Trigger): only when the sender is detached by then are the
     same events dispatched on the body, with the details htmx would have given them. A sender
     still on the page is left to htmx alone, so nothing is ever delivered twice. Only the events
     htmx itself sent to the sender are dispatched again (D-UI-871): once an event's detail names a
     `target`, htmx sends that event and every later one in the header to that live target, which
     already reaches the document, so those are left alone. */
  // The events of an HX-Trigger header that htmx 2.0.4 dispatches on the sender itself, in its
  // order. Its handleTriggerHeader starts on the sender and, at the first detail that names a
  // `target`, moves to that target for that event and every later one, so those are not listed.
  function senderEvents(raw) {
    var out = [];
    if (!raw) return out;
    if (raw.charAt(0) === '{') {
      var parsed;
      try { parsed = JSON.parse(raw); } catch (err) { return out; }
      var keys = Object.keys(parsed);
      for (var i = 0; i < keys.length; i++) {
        var v = parsed[keys[i]];
        var obj = v && typeof v === 'object' && !Array.isArray(v);
        if (obj && v.target !== undefined) break;
        out.push({ name: keys[i], detail: obj ? v : { value: v } });
      }
      return out;
    }
    raw.split(',').forEach(function (name) {
      name = name.trim();
      if (name) out.push({ name: name, detail: {} });
    });
    return out;
  }
  /* A refusal is told also when its dialog was closed (D-UI-20313). The server marks the element
     that holds its words with data-k-refused (a value there is a sentence said first). When the
     answer lands where nobody sees it, the same words come as a toast. An open the person pressed
     is not a save, so its GET is left alone. */
  function refusedWords(n) {
    return ((n.getAttribute('data-k-refused') || '') + ' ' + n.textContent).replace(/\s+/g, ' ').trim();
  }
  function onScreen(n) {
    return n.getClientRects().length > 0 && !n.closest('[aria-hidden="true"], dialog:not([open])');
  }
  function tellRefusal(d) {
    var html = d.xhr.responseText || '', rc = d.requestConfig || {};
    if (html.indexOf('data-k-refused') < 0 || d.xhr.status >= 400) return;  // `failed` says those
    if (rc.verb === 'get' && rc.triggeringEvent) return;
    var said = new root.DOMParser().parseFromString(html, 'text/html').querySelector('[data-k-refused]');
    if (!said) return;
    var words = refusedWords(said);
    setTimeout(function () {  // after the swap and the opening of its dialog
      var seen = Array.prototype.some.call(doc.querySelectorAll('[data-k-refused]'), function (n) {
        return refusedWords(n) === words && onScreen(n);
      });
      if (!seen) toast(words, { tone: 'warn', timeout: 8000 });
    }, 500);
  }
  // While an answer is handled, when its request was sent: what the answer closes was open by then
  // (closeKind), so a sheet the person opened since keeps its place and its text (D-UI-37505).
  var answering = 0;
  var PERSON = /^(click|submit|change|input|search|keyup|keydown|k-now)$/;
  // What the person worked to send this: the button of a submit, else what was pressed or changed.
  function workedBy(d) {
    var ev = (d.requestConfig || d).triggeringEvent;
    if (!ev || !PERSON.test(ev.type)) return null;
    var t = ev.target;
    return ev.submitter || (t.closest && t.closest('button, a, [role="button"]')) || t;
  }
  function tellNotSent() {
    toast('The page changed while you were pressing, so nothing was sent. Check it and press again.',
      { tone: 'warn', timeout: 8000 });
  }
  function redeliverWhenDetached(e) {
    var d = e.detail || {};
    var sender = d.elt, xhr = d.xhr, sentAt = root.performance.now();
    if (!sender || !xhr || e.target !== sender || !sender.addEventListener) return;
    sender.__kSentBy = workedBy(d);
    function onLoad(ev) {
      if (ev.target !== sender || !ev.detail || ev.detail.xhr !== xhr) return;
      sender.removeEventListener('htmx:beforeOnLoad', onLoad);
      answering = sentAt;
      tellRefusal(ev.detail);
      if (sender.isConnected || !root.htmx) return;
      senderEvents(xhr.getResponseHeader('HX-Trigger')).forEach(function (t) {
        root.htmx.trigger(doc.body, t.name, t.detail);
      });
    }
    // A failure said on a sender no longer in the document never reaches the document's listeners.
    function onFail(ev) {
      if (ev.target === sender && ev.detail && ev.detail.xhr === xhr && !sender.isConnected) failed(ev);
    }
    sender.addEventListener('htmx:beforeOnLoad', onLoad);
    sender.addEventListener('htmx:responseError', onFail);
    sender.addEventListener('htmx:sendError', onFail);
    // A request that ends with no answer (aborted, a network error) takes its watcher with it.
    xhr.addEventListener('loadend', function () {
      // The end of a request whose sender is gone reaches nobody, and the loading bar ran on.
      if (!sender.isConnected && !xhr.__kdone) {
        answering = sentAt;
        doc.body.dispatchEvent(new CustomEvent('htmx:afterRequest', { bubbles: true, detail: d }));
      }
      answering = 0;
      // Pressed or changed while this one was on its way, htmx kept it for afterwards and drops it
      // when the answer took its sender away. The same button again was the same press.
      var next = sender.__kNext;
      sender.__kNext = null;
      if (next && !sender.isConnected &&
          (next !== sender.__kSentBy || /^(INPUT|SELECT|TEXTAREA)$/.test(next.nodeName))) tellNotSent();
      sender.removeEventListener('htmx:beforeOnLoad', onLoad);
      sender.removeEventListener('htmx:responseError', onFail);
      sender.removeEventListener('htmx:sendError', onFail);
    });
  }

  /* A request a script makes, not an element's own hx-post (D-UI-39811). htmx.ajax with no
     `source` files every one of them under the page body, which keeps one waiting: a third press
     replaced the second without a word. Here the requests of one part of the page (`queue`, else
     the target, else the address) go one at a time in the order pressed, so all are sent, the
     last save wins and an older answer is never drawn over a newer one. Each has a sender of its
     own beside the page, which no answer takes away. A request belongs to the place it was made
     for (`placeOf`): when that has gone as its turn or its answer comes, a read is dropped and a
     write is sent but draws nothing. A write that fails is told (`failed`), and so is a request
     with no answer after `limit` seconds, which then lets the next one go. The promise settles
     when that request has ended.
     opts: target (a selector), swap, values, headers, queue, limit (seconds, 30), again() (asks
     once for what the server has when the limit is over, as the change may be saved: D-UI-39820),
     quiet (no word when there is no answer),
     shows() (what a target that stays on the page shows, such as its tab: another value is
     another place), replaces (a later one waiting with the same address makes this one moot). */
  var sends = {};
  // Whether what a request was made for is still there. An answer may have drawn the target again
  // (outerHTML), so it is known by the page and by the element around it.
  function placeOf(opts) {
    var at = opts.target ? doc.querySelector(opts.target) : null;
    var around = at && at.parentElement, page = nav.inst, shows = opts.shows && opts.shows();
    return function () {
      if (!opts.target) return true;
      return !!around && around.isConnected && (page === nav.inst || !around.closest('#main')) &&
        !!doc.querySelector(opts.target) && (!opts.shows || opts.shows() === shows);
    };
  }
  function send(method, url, opts) {
    opts = opts || {};
    var write = !/^get$/i.test(method), there = placeOf(opts);
    var key = opts.queue || opts.target || url, line = sends[key] || (sends[key] = []);
    return new Promise(function (resolve, reject) {
      function end(settle) {
        return function (v) {
          settle(v);
          if (going && settle === reject) sendWaiting();
          Promise.resolve().then(function () {  // after what the caller does with this answer
            line.shift();
            if (line.length) line[0].go(); else delete sends[key];
          });
        };
      }
      line.push({ write: write, method: method, url: url, values: opts.values, replaces: opts.replaces, go: function () {
        var target = opts.target && there() ? doc.querySelector(opts.target) : null;
        if (!root.htmx || (opts.target && !target && !write)) { end(resolve)(); return; }
        var el = doc.createElement('span');
        el.hidden = true;
        var quiet = el.__kQuiet = !!(opts.quiet || (opts.headers && opts.headers['X-Kestrel-Background']));
        el.__kWrite = write && !quiet;
        doc.body.appendChild(el);
        var late = setTimeout(function () {
          if (!quiet) toast('Kestrel is taking too long to answer. Check that your last change is there before you press again.',
            { tone: 'warn', timeout: 8000 });
          root.htmx.trigger(el, 'htmx:abort');  // an answer that still comes is dropped
          if (opts.again && there()) opts.again();
        }, (opts.limit || 30) * 1000);
        el.addEventListener('htmx:beforeOnLoad', function (e) {
          if (there()) return;
          e.detail.target.addEventListener('htmx:beforeSwap', function (s) {  // sent to the target only
            if (s.detail.xhr === e.detail.xhr) s.detail.shouldSwap = false;
          });
        });
        var done = function (settle) { return function (v) { clearTimeout(late); el.remove(); end(settle)(v); }; };
        // An answer that could not be drawn: htmx's promise never settles then.
        el.addEventListener('htmx:onLoadError', function (e) { done(reject)(e.detail.error); });
        root.htmx.ajax(method, url, { source: el, target: target || doc.body,
          swap: target ? opts.swap : 'none', values: opts.values, headers: opts.headers })
          .then(done(resolve), done(reject));
      } });
      if (line.length === 1) line[0].go();
    });
  }
  // The window loads another document. While a change waits for the one before it the browser asks
  // first: staying keeps their order. Leaving all the same, what still waits goes at once and
  // outlives the page; of changes that replace each other only the last. WebKit
  // ends the request under way as the load starts, long before `pagehide`, and would end each
  // next one too, so there it goes at that first failure. (`going` ends for a download, which
  // starts like a load and leaves the page here.)
  var going = false;
  function sendWaiting() {
    Object.keys(sends).forEach(function (key) {
      sends[key].splice(1).forEach(function (r, i, rest) {
        if (!r.write) return;
        if (r.replaces && rest.slice(i + 1).some(function (n) { return n.url === r.url; })) return;
        root.fetch(r.url, { method: r.method, credentials: 'same-origin', keepalive: true,
          headers: { 'HX-Request': 'true' }, body: new root.URLSearchParams(r.values || {})
        }).catch(function () {});
      });
    });
  }
  if (root.addEventListener) {
    root.addEventListener('beforeunload', function (e) {
      going = true;
      if (Object.keys(sends).some(function (key) {
        return sends[key].slice(1).some(function (r) { return r.write; });
      })) { e.preventDefault(); e.returnValue = true; }
      setTimeout(function () { going = false; }, 2000);
    });
    root.addEventListener('pagehide', sendWaiting);
  }

  function dismissToasts() {
    var r = doc.getElementById('k-toasts');
    if (r) Array.prototype.slice.call(r.querySelectorAll('.k-toast')).forEach(function (t) { t.parentNode.removeChild(t); });
  }

  /* --------------------------------------------------------------------- overlay stack */
  var stack = [];  // {el, kind, trigger, opener}
  function topmost() { return stack.length ? stack[stack.length - 1] : null; }

  function scrim() {
    var s = doc.getElementById('k-scrim');
    if (!s) {
      s = doc.createElement('div');
      s.id = 'k-scrim';
      s.className = 'k-scrim';
      s.setAttribute('aria-hidden', 'true');
      doc.body.appendChild(s);
    }
    return s;
  }
  function syncScrim() {
    var needs = stack.some(function (o) { return o.kind !== 'flyout'; });
    scrim().classList.toggle('is-on', needs);
  }
  function markTrigger(trigger, expanded) {
    if (trigger && trigger.setAttribute) trigger.setAttribute('aria-expanded', expanded ? 'true' : 'false');
  }

  /* A slide-over or modal is modal: the page behind it is inert (no focus, no clicks, hidden
     from assistive tech) while it is open. Flyouts above it stay live. The overlay may sit
     deep inside the page, so every sibling along its path to <body> is made inert, except the
     toast region and the scrim. */
  var inerted = [];
  function syncInert() {
    inerted.forEach(function (n) { n.inert = false; n.removeAttribute('data-k-inert'); });
    inerted = [];
    var m = -1;
    for (var i = stack.length - 1; i >= 0; i--) { if (stack[i].kind !== 'flyout') { m = i; break; } }
    if (m < 0) return;
    var keep = stack.slice(m).map(function (o) { return o.el; });
    var path = [];
    keep.forEach(function (k) { for (var n = k; n && n !== doc.documentElement; n = n.parentNode) path.push(n); });
    path.forEach(function (n) {
      if (!n.parentNode || !n.parentNode.children) return;
      Array.prototype.forEach.call(n.parentNode.children, function (sib) {
        if (path.indexOf(sib) >= 0 || sib.id === 'k-toasts' || sib.id === 'k-scrim') return;
        if (/^(SCRIPT|STYLE|LINK|META)$/.test(sib.tagName)) return;
        if (sib.inert) return;
        sib.inert = true;
        sib.setAttribute('data-k-inert', '');
        inerted.push(sib);
      });
    });
  }

  // A page section still playing its staggered arrival has a transform, which makes it the
  // containing block of a fixed overlay inside it: a sheet opened in the first second landed
  // below the window and then jumped (2026-10-29). Finish those arrivals before opening; the
  // overlay's backdrop covers the last few pixels of travel. Every finite animation on an
  // ancestor counts, not a list of names: the launch entrance (k-inUp) and a page's own arrivals
  // (card rises, a role's slide) did the same (2026-10-30). Endless ones (a spinner) stay.
  function settleArrival(el) {
    for (var p = el.parentElement; p && p !== doc.body; p = p.parentElement) {
      if (!p.getAnimations) return;
      p.getAnimations().forEach(function (a) {
        var t = a.effect && a.effect.getComputedTiming ? a.effect.getComputedTiming() : null;
        if (!t || !isFinite(t.endTime)) return;
        try { a.finish(); } catch (e) { /* already done or not finishable */ }
      });
    }
  }
  // A fixed overlay is placed against its containing block. Here that is not always the window:
  // a size container (.k-win, every page wrapper) or a transformed ancestor takes that role, so
  // on a long, scrolled page a "centered" sheet was centered on the whole page, off screen
  // (2026-10-29). anchor() measures that block and sets the overlay's offsets so it sits in the
  // window; it re-measures on scroll and resize while the overlay is open.
  function origin(el, side) {
    // Where the overlay's containing block puts top/left 0 (or right 0): measured, not guessed.
    var st = el.style, keep = [st.transition, st.transform, st.top, st.left, st.right];
    st.transition = 'none'; st.transform = 'none'; st.top = '0px';
    if (side === 'right') { st.left = 'auto'; st.right = '0px'; } else { st.left = '0px'; st.right = 'auto'; }
    var r = el.getBoundingClientRect();
    // Put everything back with transitions still off, settle styles, then restore transitions:
    // otherwise the overlay animates from the measuring position (it slid in off center).
    st.transform = keep[1]; st.top = keep[2]; st.left = keep[3]; st.right = keep[4];
    void el.offsetWidth;
    st.transition = keep[0];
    return r;
  }
  function anchor(el) {
    ['--k-ax', '--k-ay', '--k-ar'].forEach(function (v) { el.style.removeProperty(v); });
    var a = origin(el, 'left'), b = origin(el, 'right');
    var off = Math.abs(a.left) > 1 || Math.abs(a.top) > 1 || Math.abs(b.right - root.innerWidth) > 1;
    if (!off) return;  // the window is the containing block: the plain CSS is right
    el.style.setProperty('--k-ax', (root.innerWidth / 2 - a.left) + 'px');
    el.style.setProperty('--k-ay', (root.innerHeight / 2 - a.top) + 'px');
    el.style.setProperty('--k-ar', (b.right - root.innerWidth) + 'px');
  }
  // The page behind a modal or slide-over does not scroll (it is inert already); a page that
  // moved under an open sheet also moved the block the sheet is anchored to.
  function lockScroll() {
    var hold = stack.some(function (o) { return o.kind === 'modal' || o.kind === 'slideover'; });
    doc.documentElement.classList.toggle('k-scroll-held', hold);
  }
  var anchored = [];
  function reanchor() { anchored.forEach(anchor); }
  if (root.addEventListener) {
    root.addEventListener('scroll', reanchor, { passive: true });
    root.addEventListener('resize', reanchor);
  }
  /* ------------------------------------------------------------- the body-level layer
     A modal or slide-over is rendered inside its page (often deep, or swapped in by htmx), so
     an ancestor that makes a stacking context (a transform, a fill-forwards arrival, a size
     container) traps its z-index below the body-level scrim: the dialog looked dimmed and the
     mouse hit the scrim (#87). So an overlay is moved under <body> (#k-layer) when it opens,
     and goes back to a comment marker left at its place once its fade-out is done, or is
     removed if that place was swapped away meanwhile (#94). Any htmx swap into a container that
     holds the marker closes the overlay first. */
  var mounts = [];  // {el, mark, timer}
  var LAYER_MS = 400;  // a little longer than the .3s fade-out
  function layerEl() {
    var l = doc.getElementById('k-layer');
    if (!l) {
      l = doc.createElement('div');
      l.id = 'k-layer';
      l.className = 'k-layer';
      doc.body.appendChild(l);
    }
    return l;
  }
  function mountOf(el) {
    for (var i = 0; i < mounts.length; i++) if (mounts[i].el === el) return mounts[i];
    return null;
  }
  // htmx attributes (hx-target, hx-swap, hx-push-url ...) are inherited down the DOM. A form in
  // a modal that took its hx-target from a page wrapper would lose it in the layer, so the
  // modal carries what its old ancestors gave it for as long as it is out there.
  var HX_INHERITED = ['hx-target', 'hx-swap', 'hx-push-url', 'hx-replace-url', 'hx-select',
    'hx-select-oob', 'hx-indicator', 'hx-disabled-elt', 'hx-include', 'hx-headers', 'hx-vals',
    'hx-boost', 'hx-confirm', 'hx-sync', 'hx-ext', 'hx-encoding', 'hx-params', 'hx-prompt',
    'hx-history', 'hx-request'];
  // Attributes whose value can name an element relative to the one that carries it (htmx's
  // `this`, `closest`, `find`, `next`, `previous`). Moved with the modal they would point at the
  // modal's new neighbors, so they are resolved to the original element first.
  var HX_RELATIVE = ['hx-target', 'hx-include', 'hx-indicator', 'hx-disabled-elt'];
  var hxIds = 0;
  function idOf(node) {
    if (!node.id) node.id = 'k-hx-' + (++hxIds);
    return '#' + node.id;
  }
  function resolveOne(token, src) {
    var t = token.trim();
    var m = /^(closest|find|next|previous)\s+(.+)$/.exec(t);
    var node = null;
    if (t === 'this') node = src;
    else if (m && m[1] === 'closest') node = src.closest(m[2]);
    else if (m && m[1] === 'find') node = src.querySelector(m[2]);
    else if (m && (m[1] === 'next' || m[1] === 'previous')) {
      var all = Array.prototype.slice.call(doc.querySelectorAll(m[2]));
      var FOLLOWING = 4;  // Node.DOCUMENT_POSITION_FOLLOWING
      var after = all.filter(function (n) { return src.compareDocumentPosition(n) & FOLLOWING; });
      node = m[1] === 'next' ? after[0] : all.filter(function (n) { return after.indexOf(n) < 0 && n !== src; }).pop();
    } else return t;  // an ordinary selector (or window/document/body): already absolute
    return node ? idOf(node) : t;
  }
  function resolveRelative(value, src) {
    return value.split(',').map(function (tok) { return resolveOne(tok, src); }).join(', ');
  }
  function inheritHtmx(el) {
    var added = [];
    if (!el.parentElement || !el.parentElement.closest) return added;
    HX_INHERITED.forEach(function (a) {
      if (el.hasAttribute(a)) return;
      var src = el.parentElement.closest('[' + a + ']');
      if (!src) return;
      var value = src.getAttribute(a);
      if (HX_RELATIVE.indexOf(a) >= 0) value = resolveRelative(value, src);
      el.setAttribute(a, value);
      added.push(a);
    });
    return added;
  }
  // How a swap treats its target: the style from the HX-Reswap header, else the nearest hx-swap
  // (inherited attributes included), else htmx's default innerHTML. Only a style that replaces the
  // target's content (innerHTML, outerHTML, delete, or their morph forms) removes what is inside.
  function swapStyleOf(d) {
    var style = '';
    try { style = (d.xhr && d.xhr.getResponseHeader('HX-Reswap')) || ''; } catch (err) { style = ''; }
    if (!style && d.elt && d.elt.closest) {
      var host = d.elt.closest('[hx-swap]');
      style = host ? host.getAttribute('hx-swap') : '';
    }
    style = (style || 'innerHTML').trim().split(/\s+/)[0];
    if (style.indexOf('morph') === 0) style = style.indexOf(':') > 0 ? style.split(':')[1] : 'outerHTML';
    return style;
  }
  function replacesContainer(style) {
    return style === 'innerHTML' || style === 'outerHTML' || style === 'delete';
  }
  function mountInLayer(el) {
    var rec = mountOf(el);
    if (rec) { clearTimeout(rec.timer); rec.timer = 0; return rec; }
    el.removeAttribute('data-k-returned');
    if (!el.parentNode || !doc.body) return null;
    var layer = layerEl();
    if (el.parentNode === layer) return null;
    var mark = doc.createComment('k-overlay:' + (el.id || ''));
    var inherited = inheritHtmx(el);
    el.parentNode.insertBefore(mark, el);
    layer.appendChild(el);
    void el.offsetWidth;  // settle the hidden style here, so the open transition still runs
    // A modal that arrives inside an htmx answer opens from its own script, which runs while the
    // swap inserts it and BEFORE htmx walks the new content. Moved out to the layer by then, its
    // buttons and forms would never be processed, so a Send inside it did nothing. Process it
    // where it now is (a no-op for an overlay htmx already knows).
    // htmx keeps what it knows about a node under 'htmx-internal-data'; re-processing a known one
    // would re-initialize it after inheritHtmx changed its attributes.
    if (root.htmx && root.htmx.process && !el['htmx-internal-data']) root.htmx.process(el);
    rec = { el: el, mark: mark, timer: 0, inherited: inherited };
    mounts.push(rec);
    return rec;
  }
  function unmountFromLayer(rec) {
    clearTimeout(rec.timer);
    var i = mounts.indexOf(rec);
    if (i >= 0) mounts.splice(i, 1);
    var m = rec.mark;
    if (m.parentNode && m.isConnected) m.parentNode.insertBefore(rec.el, m);
    else if (rec.el.parentNode) rec.el.parentNode.removeChild(rec.el);
    if (m.parentNode) m.parentNode.removeChild(m);
    rec.inherited.forEach(function (a) { rec.el.removeAttribute(a); });
    rec.el.setAttribute('data-k-returned', '');
  }
  function sweepStale() {
    stack.slice().forEach(function (o) { if (!o.el.isConnected) close(o, true); });
  }
  function isOpenEl(el) { return stack.some(function (o) { return o.el === el; }); }
  function releaseSoon(el) {
    var rec = mountOf(el);
    if (!rec || isOpenEl(el)) return;
    clearTimeout(rec.timer);
    rec.timer = setTimeout(function () { if (!isOpenEl(rec.el)) unmountFromLayer(rec); }, LAYER_MS);
  }
  // Close every layered overlay now and give each back (page unmount).
  function flushLayer() {
    mounts.slice().forEach(function (rec) {
      stack.filter(function (o) { return o.el === rec.el; }).forEach(close);
      unmountFromLayer(rec);
    });
  }
  // A swap into a container that holds an overlay's marker would drop its place: close the
  // overlay first (it fades out in the layer, then is removed).
  function onBeforeSwapLayer(e) {
    var d = e.detail || {};
    var t = d.target;
    if (!t || d.shouldSwap === false || !t.contains) return;
    var reply = typeof d.serverResponse === 'string' ? d.serverResponse : '';
    var style = swapStyleOf(d);
    if (!replacesContainer(style)) return;  // none, beforeend, afterbegin ...: nothing is replaced
    mounts.slice().forEach(function (rec) {
      if (!rec.mark.parentNode || !t.contains(rec.mark)) return;
      var entries = stack.filter(function (o) { return o.el === rec.el; });
      if (entries.length && rec.el.id && reply.indexOf('id="' + rec.el.id + '"') >= 0) {
        // Replaced in place: the answer brings the same overlay back. It leaves at once and its
        // stack entry stays, so the scrim does not blink; the page opens the new one, which
        // closes the stale entry. If nobody does, the sweep below closes it.
        var i = mounts.indexOf(rec);
        if (i >= 0) mounts.splice(i, 1);
        clearTimeout(rec.timer);
        if (rec.el.parentNode) rec.el.parentNode.removeChild(rec.el);
        if (rec.mark.parentNode) rec.mark.parentNode.removeChild(rec.mark);
        setTimeout(sweepStale, 700);
        return;
      }
      entries.forEach(function (o) { close(o, true); });
      releaseSoon(rec.el);
    });
    // htmx settle copies class and style from a same-id element it finds in the target onto the
    // new one, which strips the new overlay's open state (#94). An overlay that was opened,
    // closed and handed back is dead weight in the target the swap replaces anyway: drop it.
    if (!t.querySelectorAll) return;
    Array.prototype.slice.call(t.querySelectorAll('[data-k-returned]')).forEach(function (el) {
      if (!isOpenEl(el) && el.parentNode) el.parentNode.removeChild(el);
    });
  }
  if (doc && doc.addEventListener) doc.addEventListener('htmx:beforeSwap', onBeforeSwapLayer);

  var pressed = null;  // the control pressed last
  if (doc && doc.addEventListener) {
    doc.addEventListener('click', function (e) {
      pressed = e.target.closest('button, a[href], summary, [role="button"]');
    }, true);
  }
  function open(kind, ref, opts) {
    var el = el$(ref);
    opts = opts || {};
    if (!el) return null;
    // One overlay of a kind at a time. A flyout opens over a slide-over or a modal and leaves
    // them open; closing it returns to them.
    // One drawn again in place has been open since the first.
    var since = root.performance.now();
    stack.slice().forEach(function (o) {
      if (o.kind !== kind) return;
      if (o.el === el || (el.id && o.el.id === el.id)) since = o.since;
      close(o, true);
    });
    // WebKit gives a clicked button no focus: then what was pressed last is the opener.
    var opener = doc.activeElement === doc.body && pressed ? pressed : doc.activeElement;
    var trigger = opts.trigger || null;
    var from = [];
    for (var n = trigger || opener; n && n !== doc.body; n = n.parentElement) from.push(n);
    if (kind === 'modal' || kind === 'slideover') mountInLayer(el);
    settleArrival(el);
    anchor(el);
    if (anchored.indexOf(el) < 0) anchored.push(el);
    el.setAttribute('aria-hidden', 'false');
    el.classList.add('is-open');
    markTrigger(trigger, true);
    stack.push({ el: el, kind: kind, trigger: trigger, opener: opener, from: from, since: since });
    lockScroll();
    syncScrim();
    syncInert();
    var items = focusable(el);
    var first = el.querySelector('[data-k-autofocus]') || items[0];
    if (!first) { el.setAttribute('tabindex', '-1'); first = el; }
    try { first.focus({ preventScroll: true }); } catch (e) { /* element gone */ }
    return el;
  }
  // `replaced`: another overlay takes its place, so nobody closed it (D-UI-20312).
  function close(entry, replaced) {
    if (!entry) return;
    if (replaced !== true) {
      var home = mountOf(entry.el);
      root.KDialog.closed(entry.el);
      if (home) root.KDialog.closed(home.mark.parentNode);
    }
    var i = stack.indexOf(entry);
    if (i >= 0) stack.splice(i, 1);
    entry.el.classList.remove('is-open');
    entry.el.setAttribute('aria-hidden', 'true');
    var ai = anchored.indexOf(entry.el);  // keeps its place while it fades out
    if (ai >= 0) anchored.splice(ai, 1);
    releaseSoon(entry.el);
    lockScroll();
    markTrigger(entry.trigger, false);
    syncScrim();
    syncInert();
    // Focus returns to what opened it, or, when the person closed it, to the first control beside
    // where that was. It stays where the person is if that is somewhere else.
    var at = doc.activeElement;
    var back = !at || at === doc.body || entry.el.contains(at) ? entry.trigger || entry.opener : null;
    if (back && !back.isConnected && replaced !== true) {
      back = entry.from.reduce(function (hit, p) {
        return hit || (p.isConnected && focusable(p)[0]) || null;
      }, null);
    }
    if (back && back.focus) {
      try { back.focus({ preventScroll: true }); } catch (e) { /* element gone */ }
    }
    entry.el.dispatchEvent(new CustomEvent('k-closed', { bubbles: true }));
  }
  function closeKind(kind) {
    stack.slice().forEach(function (o) {
      if (o.kind === kind && !(answering && o.since > answering)) close(o);
    });
  }
  function closeAll() { stack.slice().reverse().forEach(close); }

  /* Escape closes the top overlay; a click outside closes a flyout or slide-over; a click on
     the scrim closes a modal unless it is marked data-k-static. Tab stays inside a modal. */
  function onKey(e) {
    var t = topmost();
    if (!t) return;
    if (e.key === 'Escape') { e.preventDefault(); close(t); return; }
    // Already moved by a dialog or widget on top: leave it.
    if (e.key === 'Tab' && t.kind !== 'flyout' && !e.defaultPrevented) root.KDialog.tab(t.el, e);
  }
  function onOutside(e) {
    var t = topmost();
    if (!t) return;
    var target = e.target;
    if (t.el.contains(target)) return;
    if (t.trigger && t.trigger.contains && t.trigger.contains(target)) return;  // trigger toggles
    if (target.closest && target.closest('.k-toast')) return;
    if (t.kind === 'modal') {
      if (target.id === 'k-scrim' && t.el.getAttribute('data-k-static') === null) close(t);
      return;
    }
    close(t);
  }

  /* --------------------------------------------------------- in-place update helpers
     Rule: live updates never re-mount. Insert, update in place, fold out; anything moving
     between lists animates out, folds, and arrives. Reduced motion skips the animation. */
  function setText(node, text) {
    node = el$(node);
    if (!node) return false;
    text = String(text);
    if (node.textContent === text) return false;
    node.textContent = text;
    if (!reduced()) {
      node.classList.remove('k-pulse-once');
      void node.offsetWidth;  // restart the pop
      node.classList.add('k-pulse-once');
    }
    return true;
  }
  function arrive(node) {
    node = el$(node);
    if (!node || reduced()) return;
    node.classList.add('k-arrive');
    setTimeout(function () { node.classList.remove('k-arrive'); }, 3000);
  }
  function foldOut(node, done) {
    node = el$(node);
    if (!node) return;
    var finish = function () { if (done) done(node); };
    if (reduced()) { finish(); return; }
    node.style.maxHeight = node.offsetHeight + 'px';
    void node.offsetWidth;
    node.classList.add('k-item-out');
    setTimeout(finish, 480);
  }
  function prepend(list, node) {
    list = el$(list);
    if (!list || !node) return;
    list.insertBefore(node, list.firstChild);
    if (!reduced()) {
      node.classList.add('k-item-in');
      setTimeout(function () { node.classList.remove('k-item-in'); }, 600);
    }
  }
  function moveTo(node, dest, opts) {
    node = el$(node); dest = el$(dest); opts = opts || {};
    if (!node || !dest) return;
    foldOut(node, function () {
      node.classList.remove('k-item-out');
      node.style.maxHeight = '';
      dest.insertBefore(node, opts.before || dest.firstChild);
      arrive(node);
      var head = el$(opts.pulse);
      if (head && !reduced()) {
        head.classList.remove('k-pulse-once');
        void head.offsetWidth;
        head.classList.add('k-pulse-once');
      }
    });
  }

  /* ------------------------------------------------------------ delegated click hooks */
  function closest(target, attr) { return target.closest ? target.closest('[' + attr + ']') : null; }

  function onClick(e) {
    var t = e.target;
    var n;
    if ((n = closest(t, 'data-k-theme'))) { setTheme(n.getAttribute('data-k-theme')); return; }
    if ((n = closest(t, 'data-k-scheme'))) { setScheme(n.getAttribute('data-k-scheme')); return; }
    if ((n = closest(t, 'data-k-flyout'))) {
      var f = el$(n.getAttribute('data-k-flyout'));
      var cur = stack.filter(function (o) { return o.el === f; })[0];
      if (cur) close(cur); else open('flyout', f, { trigger: n });
      e.preventDefault();
      return;
    }
    if ((n = closest(t, 'data-k-slideover'))) {
      open('slideover', n.getAttribute('data-k-slideover'), { trigger: n });
      e.preventDefault();
      return;
    }
    if ((n = closest(t, 'data-k-modal'))) {
      open('modal', n.getAttribute('data-k-modal'), { trigger: n });
      e.preventDefault();
      return;
    }
    if ((n = closest(t, 'data-k-close'))) {
      var host = stack.filter(function (o) { return o.el.contains(n); })[0] || topmost();
      close(host);
      e.preventDefault();
      return;
    }
    if ((n = closest(t, 'data-pl-paste-open'))) {
      // Paste the description (issue #90): the form beside the button opens in place, eased.
      var box = n.closest('[data-pl-paste]');
      if (!box) return;
      var opening = !box.classList.contains('is-open');
      box.classList.toggle('is-open', opening);
      n.setAttribute('aria-expanded', opening ? 'true' : 'false');
      var ta = box.querySelector('textarea');
      if (opening && ta) setTimeout(function () { ta.focus(); }, reduced() ? 0 : 280);
      return;
    }
    if ((n = closest(t, 'data-k-step'))) { step(n); return; }
    if ((n = t.closest && t.closest('[data-k-seg] button'))) {
      var seg = n.closest('[data-k-seg]');
      Array.prototype.forEach.call(seg.querySelectorAll('button'), function (b) {
        b.classList.toggle('is-on', b === n);
        b.setAttribute('aria-pressed', b === n ? 'true' : 'false');
      });
      var hidden = seg.querySelector('input[type="hidden"]');
      if (hidden) { hidden.value = n.value; hidden.dispatchEvent(new Event('change', { bubbles: true })); }
      seg.dispatchEvent(new CustomEvent('k-seg-change', { bubbles: true, detail: { button: n } }));
    }
  }
  function step(btn) {
    var box = btn.closest('[data-k-stepper]');
    if (!box) return;
    var out = box.querySelector('output, input');
    if (!out) return;
    var min = parseFloat(box.getAttribute('min')); if (isNaN(min)) min = -Infinity;
    var max = parseFloat(box.getAttribute('max')); if (isNaN(max)) max = Infinity;
    var inc = parseFloat(box.getAttribute('step')) || 1;
    var cur = parseFloat(out.value !== undefined && out.tagName === 'INPUT' ? out.value : out.textContent);
    if (isNaN(cur)) cur = 0;
    var next = Math.min(max, Math.max(min, cur + inc * parseFloat(btn.getAttribute('data-k-step'))));
    if (out.tagName === 'INPUT') out.value = String(next); else out.textContent = String(next);
    Array.prototype.forEach.call(box.querySelectorAll('[data-k-step]'), function (b) {
      var d = parseFloat(b.getAttribute('data-k-step'));
      b.disabled = (d < 0 && next <= min) || (d > 0 && next >= max);
    });
    box.dispatchEvent(new CustomEvent('change', { bubbles: true, detail: { value: next } }));
  }

  /* ------------------------------------------------- the frameless desktop window (D-UI-88)
     The page reaches the desktop shell's WindowApi (kestrel/desktop/frame.py) over HTTP:
     POST /api/window/call/<name> for a control, and a long poll of /api/window/events for what
     the shell tells the page (maximized or not, the closing screen, the update dialog). Not
     pywebview's js_api or evaluate_js: both build code from strings in the page, which the
     app's policy refuses on WKWebView (D-SEC-61). Only inside the desktop window (pywebview's
     window.pywebview object is there; a browser tab, `kestrel serve`, never has it) does
     anything here run; elsewhere the controls stay hidden. With it: the controls appear at the top of the sidebar (Windows and
     Linux; on macOS the real traffic lights sit there), the empty top of the sidebar and of the
     page's top row drag the window, a double click there toggles maximize, and the edge
     handles resize. Close asks the shell first: to the tray, or a real quit with the closing
     screen. */
  var frameApi = null, frameOS = '';
  function closingScreen() {
    if (!doc || doc.getElementById('k-closing')) return;
    var o = doc.createElement('div');
    o.id = 'k-closing';
    o.className = 'k-closing';
    o.setAttribute('role', 'status');
    o.setAttribute('aria-live', 'assertive');
    var box = doc.createElement('div');
    box.className = 'k-closing__in';
    var mark = doc.createElement('img');
    mark.className = 'k-closing__mark';
    var brand = doc.querySelector('.k-brand__mark img');  // its URL carries the build version
    mark.src = brand ? brand.getAttribute('src') : '/static/icon.svg';
    mark.alt = '';
    var name = doc.createElement('div');
    name.className = 'k-closing__name';
    name.textContent = 'Closing Kestrel';
    var line = doc.createElement('div');
    line.className = 'k-closing__status';
    line.textContent = 'Your work is saved and picks up where it left off next time.';
    box.appendChild(mark); box.appendChild(name); box.appendChild(line);
    o.appendChild(box);
    doc.body.appendChild(o);
    if (!reduced()) {
      setTimeout(function () { doc.documentElement.classList.add('k-leaving'); }, 450);
    }
  }
  function frameState(maximized) {
    if (!doc) return;
    doc.documentElement.classList.toggle('k-maximized', !!maximized);
    var w = doc.getElementById('k-wctl');
    if (w) w.classList.toggle('is-max', !!maximized);
    var b = w && w.querySelector('[data-wc="max"]');
    if (b) {
      var label = maximized ? 'Restore' : 'Maximize';
      b.setAttribute('aria-label', label);
      b.setAttribute('title', label);
    }
  }
  function call(name, args) {
    if (!frameApi || !root.fetch) return Promise.resolve(null);
    return root.fetch('/api/window/call/' + name, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ args: args || [] })
    }).then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { return j ? j.value : null; })
      .catch(function () { return null; });
  }
  // What the shell tells this page (kestrel/desktop/channel.py APP_EVENTS), from now on: a page
  // that loads late never replays an old state or a closing screen. Stops on a 404 (no shell).
  var windowSeq = -1, windowPolling = false;
  var WINDOW_EVENTS = {
    state: function (v) { frameState(!!v); },
    closing: function () { closingScreen(); },
    open_update: function () {
      send('GET', '/updates/details', { target: '#update-modal', swap: 'innerHTML' });
    },
    // The extension stored a new role (issue #267, D-EXT-997): claim its notice now, the same
    // POST the status rail renders, whose answer raises the toast. A second window's claim
    // finds nothing (the server hands each notice out once).
    capture: function () {
      send('POST', '/notifications/captured/claim', { headers: { 'X-Kestrel-Background': '1' } });
    }
  };
  function pollWindow(misses) {
    if (!root.fetch) return;
    windowPolling = true;
    root.fetch('/api/window/events?after=' + windowSeq, { cache: 'no-store' })
      .then(function (r) {
        if (r.status === 404) { windowPolling = false; return null; }
        if (!r.ok) throw new Error('status ' + r.status);
        return r.json();
      })
      .then(function (j) {
        if (!j) return;
        (j.events || []).forEach(function (ev) {
          if (Object.prototype.hasOwnProperty.call(WINDOW_EVENTS, ev[0])) {
            WINDOW_EVENTS[ev[0]].apply(null, Array.isArray(ev[1]) ? ev[1] : []);
          }
        });
        if (typeof j.seq === 'number') windowSeq = j.seq;
        if (j.ending) { windowPolling = false; return; }  // the shell is shutting down: stop
        pollWindow(0);
      })
      .catch(function () {
        var n = (misses || 0) + 1;
        setTimeout(function () { pollWindow(n); }, Math.min(5000, 200 * n));
      });
  }
  function wireFrame(api, info) {
    frameApi = api;
    info = info || {};
    frameOS = info.os === 'mac' || info.os === 'linux' ? info.os : 'win';
    var w = doc.getElementById('k-wctl');
    if (!w) return false;
    w.hidden = false;
    w.classList.toggle('is-mac', frameOS === 'mac');
    doc.documentElement.setAttribute('data-k-frame', frameOS);
    // The next page draws the controls before its first paint (window_controls.html), so they
    // never blink out and back on a page change (owner round 13).
    try { sessionStorage.setItem('kestrel-frame', frameOS); } catch (e) { /* storage off */ }
    // Windows resizes natively, from a strip the window keeps around the page (frame.py); the
    // page's edge handles are for Linux only.
    if (frameOS === 'linux') {
      Array.prototype.forEach.call(doc.querySelectorAll('[data-k-rsz]'), function (h) { h.hidden = false; });
    }
    frameState(!!info.maximized);
    if (frameOS === 'win') watchStrip();
    return true;
  }
  // D-UI-196: on Windows the window keeps a thin resize strip around the page in the sidebar's
  // color (--frame-strip), painted by the window itself, so the page tells it the color now
  // and again whenever the theme or scheme changes.
  var stripSent = null, stripWatched = false;
  function stripColor() {
    var probe = doc.createElement('span');
    probe.style.cssText = 'position:absolute;width:0;height:0;background-color:var(--frame-strip)';
    doc.body.appendChild(probe);
    var c = getComputedStyle(probe).backgroundColor;
    probe.remove();
    return c;
  }
  function sendStrip() {
    var c = stripColor();
    if (c && c !== stripSent) { stripSent = c; call('window_set_frame_color', [c]); }
  }
  function watchStrip() {
    sendStrip();
    if (stripWatched) return;
    stripWatched = true;
    var later = function () { requestAnimationFrame(sendStrip); };
    new MutationObserver(later).observe(doc.documentElement,
      { attributes: true, attributeFilter: ['data-theme', 'data-scheme'] });
    if (root.matchMedia) {
      var mq = root.matchMedia('(prefers-color-scheme: dark)');
      if (mq.addEventListener) mq.addEventListener('change', later);
    }
  }
  // pywebview puts its window.pywebview object on the page after the page loads, and fires
  // pywebviewready once; the page's script can run either side of that. So look now, on the
  // event, and briefly poll, and wire once. Only its presence is used, never its API. The
  // controls exist only when the desktop shell rendered them (#k-wctl).
  var frameWired = false, framePolls = 0;
  function frameInit() {
    if (frameWired || !doc || !doc.getElementById('k-wctl')) return;
    if (!root.pywebview) {
      if (framePolls++ < 100) setTimeout(frameInit, 100);  // up to 10 s
      return;
    }
    frameWired = true;
    frameApi = true;
    call('window_info').then(function (info) {
      if (info) {
        // Tell the shell the channel works under the page's policy (bridge_check.py).
        call('bridge_check');
        wireFrame(true, info);
        var t = lsGet('kestrel-theme');
        if (t) call('window_set_theme', [t]);
        if (!windowPolling) pollWindow(0);
      } else { frameWired = false; frameApi = null; }
    });
  }
  function dragTarget(t) {
    // Only the empty part of a drag region: a control inside it stays a control.
    return t && t.hasAttribute && t.hasAttribute('data-k-drag') ? t : null;
  }
  // The resize band is measured from the window's own edges, not only from the handle
  // elements: the page's scrollbar sits in the right and bottom pixels, and a handle there was
  // never hit (hardware check, round 5). Corners take a larger square.
  var EDGE_PX = 6, CORNER_PX = 14;
  function edgeAt(x, y, w, h) {
    if (frameOS !== 'linux' || doc.documentElement.classList.contains('k-maximized')) return null;
    var onN = y < EDGE_PX, onS = y >= h - EDGE_PX, onW = x < EDGE_PX, onE = x >= w - EDGE_PX;
    if (!(onN || onS || onW || onE)) return null;
    var v = y < CORNER_PX ? 'n' : y >= h - CORNER_PX ? 's' : '';
    var z = x < CORNER_PX ? 'w' : x >= w - CORNER_PX ? 'e' : '';
    return (v + z) || (onN ? 'n' : onS ? 's' : onW ? 'w' : 'e');
  }
  function onFrameDown(e) {
    if (!frameApi || e.button !== 0) return;
    var t = e.target;
    var edge = (t && t.getAttribute && t.getAttribute('data-k-rsz')) ||
      edgeAt(e.clientX, e.clientY, root.innerWidth, root.innerHeight);
    if (edge) { e.preventDefault(); call('window_start_resize', [edge]); return; }
    // Windows drags natively (snap and Aero shake keep working); macOS and Linux use
    // pywebview's own drag region (.pywebview-drag-region), so nothing is sent from here.
    // The move starts only once the pointer has moved a few pixels with the button down:
    // Windows' move loop swallows the mouse-up, so a move started on the press meant the page
    // never saw a double click (hardware check, round 6). A press and release in place stays a
    // click, and two of them are the browser's own dblclick, which toggles maximize below.
    if (frameOS === 'win' && dragTarget(t)) {
      // The press point in physical screen pixels: the native move is anchored there.
      var r = root.devicePixelRatio || 1;
      pending = { x: e.clientX, y: e.clientY, sx: e.screenX * r, sy: e.screenY * r };
    }
  }
  var pending = null;
  var DRAG_PX = 3;
  function onFrameMove(e) {
    if (!pending) return;
    if (!(e.buttons & 1)) { pending = null; return; }
    if (Math.abs(e.clientX - pending.x) < DRAG_PX && Math.abs(e.clientY - pending.y) < DRAG_PX) return;
    var p = pending;
    pending = null;
    call('window_start_drag', [p.sx, p.sy]);
  }
  function onFrameUp() { pending = null; }
  function onFrameDbl(e) {
    if (!frameApi || !dragTarget(e.target)) return;
    pending = null;
    call('window_toggle_maximize').then(function (m) { if (m !== null) frameState(m); });
  }
  function onFrameClick(e) {
    var b = e.target.closest ? e.target.closest('[data-wc]') : null;
    if (!b || !frameApi) return false;
    var what = b.getAttribute('data-wc');
    if (what === 'min') call('window_minimize');
    else if (what === 'max') call('window_toggle_maximize').then(function (m) { if (m !== null) frameState(m); });
    else if (what === 'close') {
      call('window_close_intent').then(function (intent) {
        if (intent === 'quit') {
          closingScreen();
          setTimeout(function () { call('window_close'); }, reduced() ? 0 : 800);
        } else {
          call('window_close');
        }
      });
    }
    return true;
  }

  /* In-place update for a polled region marked data-k-morph (Today's status strip): the new
     markup is laid over the old node by node, so only the text and attributes that changed
     change, and nothing is removed and redrawn (owner round 16: the strip vanished and came back
     whenever its counts moved). A changed shape (another element where one was) replaces just
     that branch. The root's own hx-trigger changing (a scan starting or ending) is a real swap,
     so htmx picks up the new polling period. */
  function morphNode(cur, next) {
    if (cur.nodeType !== next.nodeType || cur.nodeName !== next.nodeName) {
      cur.parentNode.replaceChild(next.cloneNode(true), cur);
      return;
    }
    if (cur.nodeType === 3 || cur.nodeType === 8) {
      if (cur.nodeValue !== next.nodeValue) cur.nodeValue = next.nodeValue;
      return;
    }
    if (cur.nodeType !== 1) return;
    var i;
    for (i = cur.attributes.length - 1; i >= 0; i--) {
      var name = cur.attributes[i].name;
      if (!next.hasAttribute(name)) cur.removeAttribute(name);
    }
    for (i = 0; i < next.attributes.length; i++) {
      var at = next.attributes[i];
      if (cur.getAttribute(at.name) !== at.value) cur.setAttribute(at.name, at.value);
    }
    // A parsed copy carries data-k-style but not the style k-head.js applied from it, so the
    // loop above dropped that style: apply it again, in the same frame (D-SEC-57).
    if (cur.hasAttribute('data-k-style') && root.KStyle) root.KStyle.apply(cur);
    var a = Array.prototype.slice.call(cur.childNodes), b = Array.prototype.slice.call(next.childNodes);
    for (i = 0; i < b.length; i++) {
      if (i < a.length) morphNode(a[i], b[i]); else cur.appendChild(b[i].cloneNode(true));
    }
    for (i = b.length; i < a.length; i++) cur.removeChild(a[i]);
  }
  if (doc) {
    doc.addEventListener('htmx:beforeSwap', function (e) {
      var d = e.detail || {};
      var t = d.target;
      if (!t || !t.hasAttribute || !t.hasAttribute('data-k-morph') || !d.xhr || d.shouldSwap === false) return;
      if (d.xhr.status < 200 || d.xhr.status >= 300) return;
      var box = doc.createElement('div');
      box.innerHTML = d.xhr.responseText || '';
      var fresh = box.firstElementChild;
      if (!fresh || fresh.id !== t.id) return;
      if ((fresh.getAttribute('hx-trigger') || '') !== (t.getAttribute('hx-trigger') || '')) return;
      d.shouldSwap = false;
      morphNode(t, fresh);
      t.dispatchEvent(new CustomEvent('k-morphed', { bubbles: true }));
    });
  }

  /* A press on a control htmx has just put on the page is sent (issue 371): htmx binds new
     content in its settle step, 20 ms after the swap and later on a busy computer, and until then
     (class htmx-added) a press did nothing and a submit left the page, with what was typed in the
     address. Bound early: the control pressed, typed in or changed, and the form it sends, which
     can be elsewhere (form="..."). One that loads or polls by itself is not, or it would run
     twice. */
  if (doc) {
    var hxSel = function () { return '[' + NAV_HX.join('],[') + ']'; };
    var sendersOf = function (t) {
      if (!t || !t.closest) return [];
      var control = t.closest('button, input, select, textarea'), form = control && control.form;
      return [t.closest(hxSel()), form].filter(function (el, i, all) {
        return el && el.matches(hxSel()) && all.indexOf(el) === i;
      });
    };
    var bindEarly = function (e) {
      var t = e.target;
      if (!root.htmx) return;
      sendersOf(t).forEach(function (el) {
        if (!el.closest('.htmx-added')) return;
        if (/\b(every|load|revealed|intersect)\b/.test(el.getAttribute('hx-trigger') || '')) return;
        // `input changed` compares with the value htmx reads as it binds, and the first letter is
        // already in the field: for that moment the field reads as having none.
        var typed = e.type === 'input' && !(el['htmx-internal-data'] || {}).initHash;
        if (typed) Object.defineProperty(t, 'value', { configurable: true, value: undefined });
        try { root.htmx.process(el); } finally { if (typed) delete t.value; }
      });
    };
    ['click', 'change', 'input', 'submit'].forEach(function (n) { doc.addEventListener(n, bindEarly, true); });

    /* A field that waits a moment after the last letter (`input changed delay`) and names k-now in
       its hx-trigger is sent at once when the person leaves it, because the next press can take
       the field away before the wait ends. k-now also ends the wait, so it is sent once. */
    doc.addEventListener('input', function (e) {
      sendersOf(e.target).forEach(function (el) {
        if (/\bk-now\b/.test(el.getAttribute('hx-trigger') || '')) el.__kWaiting = true;
      });
    }, true);
    doc.addEventListener('htmx:trigger', function (e) { e.target.__kWaiting = false; });
    doc.addEventListener('focusout', function (e) {
      sendersOf(e.target).forEach(function (el) { if (el.__kWaiting) root.htmx.trigger(el, 'k-now'); });
    }, true);

    /* Enter in a form that saves on its own (no button, sent on change) is a browser submit: with
       no action it reloads the page with the field in the address. No form here means that. */
    doc.addEventListener('submit', function (e) {
      if (!e.target.hasAttribute('action') && e.target.getAttribute('method') !== 'dialog') e.preventDefault();
    });

    /* A press acts only on the very control that was pressed (D-UI-37504). Drawn again or taken
       away between down and up, that control gets no click, and its replacement may stand for
       something else, so nothing is pressed in its place: the person is told. */
    var PRESSED = 'button, summary, a[href], [role="button"], input[type="checkbox"], ' +
      'input[type="radio"], input[type="submit"], input[type="button"]';
    var held = null;
    // What the press works: a label works its tick box. Null when pressing it does nothing.
    var worked = function (c) {
      var n = c.nodeName === 'LABEL' ? c.control : c;
      return n && n.matches(PRESSED) && !n.matches(':disabled, [aria-disabled="true"]') &&
        !(n.type === 'radio' && n.checked) ? n : null;
    };
    doc.addEventListener('htmx:confirm', function (e) {
      var d = e.detail, el = d.elt;
      if (e.defaultPrevented || d.verb === 'get' || !(el['htmx-internal-data'] || {}).xhr) return;
      el.__kNext = workedBy(d) || el.__kNext;
    });
    var hold = function (e) {
      var c = e.target.closest(PRESSED + ', label'), n = c && worked(c);
      held = null;
      if (!c) return;  // a row or a card: its click stays as the browser has it
      // Pressed again while its first press is still on its way: that one is the press.
      held = { c: c, down: e, box: c.getBoundingClientRect(), quiet: !n || sendersOf(n).some(function (el) {
        return (el['htmx-internal-data'] || {}).xhr && (el === n || n.contains(el.__kSentBy));
      }) };
    };
    var lost = function (h) {
      if (!h.quiet) tellNotSent();
    };
    var letGo = function (e) {
      var h = held, b = h && h.box, finger = e.pointerType && e.pointerType !== 'mouse';
      if (!h) return;
      if (e.pointerType && (e.clientX < b.left || e.clientX > b.right || e.clientY < b.top ||
          e.clientY > b.bottom)) h.quiet = true;  // let go elsewhere
      // The browser's click, if any, comes with the release, and a little later from a finger.
      setTimeout(function () {
        if (held !== h) return;
        held = null;
        // Space canceled by a script was that script's press. A long touch makes no click.
        if (!(h.down.key && h.down.defaultPrevented) && !(finger && h.c.isConnected)) lost(h);
      }, finger ? 500 : 0);
    };
    doc.addEventListener('pointerdown', function (e) { if (e.button === 0) hold(e); else held = null; }, true);
    // The second press of a double press: its first was already sent.
    doc.addEventListener('mousedown', function (e) { if (held && e.detail > 1) held.quiet = true; }, true);
    doc.addEventListener('selectionchange', function () {
      if (held && !doc.getSelection().isCollapsed) held.quiet = true;
    });
    // A scroll, a drag or a menu took the press over.
    ['pointercancel', 'contextmenu'].forEach(function (n) {
      doc.addEventListener(n, function () { held = null; }, true);
    });
    // pointerup: a control disabled meanwhile gets no mouseup.
    doc.addEventListener('pointerup', letGo, true);
    doc.addEventListener('keydown', function (e) {
      if (e.repeat) return;
      if (e.key === ' ' && e.target.matches('button, summary, input')) hold(e); else held = null;
    }, true);
    doc.addEventListener('keyup', function (e) { if (e.key === ' ') letGo(e); }, true);
    // On the window, so before every other click listener.
    root.addEventListener('click', function (e) {
      var h = held;
      if (!h || !e.isTrusted) return;
      held = null;
      if (!h.c.isConnected) {  // a finger's click goes to whatever is there now
        e.preventDefault();
        e.stopImmediatePropagation();
        lost(h);
      } else if (h.c.nodeName === 'LABEL' && !worked(h.c)) lost(h);
    }, true);
  }

  /* A poll that brings back exactly what is on screen changes nothing: no swap, so no reflow and
     no flicker every few seconds (owner round 15: Profile's Save bar shook with the suggestions
     poll). Only polled swaps; anything a person clicked always swaps. */
  if (doc) {
    doc.addEventListener('htmx:beforeSwap', function (e) {
      var d = e.detail || {};
      var el = d.requestConfig && d.requestConfig.elt;
      var trig = el && el.getAttribute && el.getAttribute('hx-trigger');
      if (!trig || !/\bevery\b/.test(trig) || !d.xhr || !d.target) return;
      var norm = function (h) { return String(h || '').replace(/\s+/g, ' ').trim(); };
      var swap = (el.getAttribute('hx-swap') || 'innerHTML').split(' ')[0];
      // Compared as the server sent it: the style k-head.js applied from a data-k-style value is
      // a style attribute in the live markup but not in the answer (D-SEC-57), so a copy drops it.
      var copy = d.target.cloneNode(true);
      [copy].concat(Array.prototype.slice.call(copy.querySelectorAll('[data-k-style]')))
        .forEach(function (n) { if (n.hasAttribute('data-k-style')) n.removeAttribute('style'); });
      var now = swap === 'outerHTML' ? copy.outerHTML : copy.innerHTML;
      if (norm(now) === norm(d.xhr.responseText)) d.shouldSwap = false;
    });
    // A request a person made that fails (an error answer, or no answer) always says so: htmx
    // swaps nothing on an error, so without this a press looked like it did nothing (issue #50).
    // Only a press, a submit, a change, a key or a write a script sends for one (`send`) counts:
    // polls, lazy loads and background requests stay quiet. A page that explains its own failure sets detail.kHandled.
    var FAILED_CODE = 'APP-002';  // kestrel/error_codes.py: "An action did not go through"
    var failed = function (e) {
      var d = e.detail || {};
      var ev = d.requestConfig && d.requestConfig.triggeringEvent;
      if (!(e.target && e.target.__kWrite) && (!ev || !PERSON.test(ev.type))) return;
      // An error answer that carries its own toast (HX-Trigger k-toast, e.g. the "busy saving"
      // 503) has already said what happened: a second, generic toast would double it (#89).
      var hdr = d.xhr && d.xhr.getResponseHeader ? d.xhr.getResponseHeader('HX-Trigger') : '';
      if (hdr && hdr.indexOf('k-toast') >= 0) d.kHandled = true;
      setTimeout(function () {
        if (d.kHandled) return;
        if (e.type === 'htmx:sendError') {
          toast('Kestrel did not answer, so nothing changed. Try again in a moment.', { tone: 'warn' });
          return;
        }
        // The answer's own code, or this toast's own (D-ERR-17402): it always shows one.
        toast('That did not go through, so nothing changed. Try again; if it keeps happening, report it with a diagnostics file from Settings.',
          { tone: 'warn', code: answerCode(d.xhr) || FAILED_CODE });
      }, 0);
    };
    doc.addEventListener('htmx:responseError', failed);
    doc.addEventListener('htmx:sendError', failed);
    // I applied (issue #129): the shared form on the Role page and in the Pipeline side panel.
    // Today and Yesterday fill the applied date; the follow-up follows it (a week later) until
    // the person sets the follow-up themselves.
    var oaDays = function (iso, n) {
      var d = new Date(iso + 'T00:00:00');
      if (isNaN(d.getTime())) return '';
      d.setDate(d.getDate() + n);
      var m = String(d.getMonth() + 1), day = String(d.getDate());
      return d.getFullYear() + '-' + (m.length < 2 ? '0' : '') + m + '-' + (day.length < 2 ? '0' : '') + day;
    };
    var oaSync = function (form) {
      var a = form.querySelector('[data-oa-applied]'), f = form.querySelector('[data-oa-follow]');
      if (!a || !f || f.getAttribute('data-touched') === '1' || !a.value) return;
      var next = oaDays(a.value, 7);
      if (next) f.value = next;
    };
    doc.addEventListener('click', function (e) {
      var pick = e.target && e.target.closest ? e.target.closest('[data-oa-pick]') : null;
      var form = pick && pick.closest('form'), a = form && form.querySelector('[data-oa-applied]');
      if (!a) return;
      a.value = pick.getAttribute('data-oa-pick');
      oaSync(form);
    });
    doc.addEventListener('input', function (e) {
      var t = e.target;
      if (!t || !t.matches) return;
      if (t.matches('[data-oa-follow]')) t.setAttribute('data-touched', '1');
      else if (t.matches('[data-oa-applied]') && t.form) oaSync(t.form);
    });
    // A click on a page in the sidebar moves the highlight at once, so the click visibly lands
    // while the next page loads (owner round 15: a lag read as a missed click).
    doc.addEventListener('click', function (e) {
      var a = e.target && e.target.closest ? e.target.closest('.side .mainnav > a[href]') : null;
      if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
      Array.prototype.forEach.call(doc.querySelectorAll('.side .mainnav > a'), function (n) {
        n.classList.toggle('active', n === a);
        if (n === a) n.setAttribute('aria-current', 'page'); else n.removeAttribute('aria-current');
      });
      doc.documentElement.classList.add('k-going');
    });
    // Any other link to another page (a role's full details, a card, a breadcrumb): the link
    // shows it was pressed and the pointer shows progress until the page arrives.
    doc.addEventListener('click', function (e) {
      var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
      if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
      if (a.target === '_blank' || a.hasAttribute('download') || a.hasAttribute('hx-get') ||
          a.hasAttribute('hx-post') || a.hasAttribute('hx-boost')) return;
      var href = a.getAttribute('href') || '';
      if (!href || href.charAt(0) === '#' || /^(mailto|tel|javascript):/i.test(href)) return;
      var url;
      try { url = new URL(a.href, root.location.href); } catch (err) { return; }
      if (url.origin !== root.location.origin) return;
      if (url.pathname === root.location.pathname && url.search === root.location.search) return;
      a.classList.add('k-pressed-going');
      doc.documentElement.classList.add('k-going');
    });
    // Back to a page from the history cache: no navigation is on its way any more.
    root.addEventListener('pageshow', function () {
      doc.documentElement.classList.remove('k-going');
      Array.prototype.forEach.call(doc.querySelectorAll('.k-pressed-going'), function (n) {
        n.classList.remove('k-pressed-going');
      });
    });
  }

  /* The document import's two sends (the consent dialog's "Send and import", and the processing
     form that starts on load) share one progress panel and one failure message (D-IMPORT-7).
     The panel shows in #import-proposal the moment a send starts: a spinner, the seconds
     elapsed, and after a minute a "taking longer" line. Any failure (an error answer, no answer,
     a timeout, or an empty answer) ends the spinner and writes a plain message with Try again.
     A second send while one runs is ignored. The client gives up just above the server's worst
     case for a proposal. */
  var IMPORT_PATH = '/api/documents/import';
  var IMPORT_TIMEOUT_MS = root.__kImportTimeoutMs || 15 * 60 * 1000;  // the override is for tests
  var IMPORT_LONG_S = 60;
  var importRun = null;

  function importPath(d) {
    var p = (d.pathInfo && d.pathInfo.requestPath) || (d.requestConfig && d.requestConfig.path) || '';
    return String(p).split('?')[0] === IMPORT_PATH;
  }
  function importArea() { return doc.getElementById('import-proposal'); }
  function importClear(area) {
    Array.prototype.forEach.call(area.querySelectorAll('[data-k-import-panel]'), function (n) {
      n.remove();
    });
  }
  function importPanel(area, kind) {
    importClear(area);
    var box = doc.createElement('div');
    box.setAttribute('data-k-import-panel', kind);
    area.insertBefore(box, area.firstChild);
    return box;
  }
  function importProgress(area) {
    var box = importPanel(area, 'working');
    box.className = 'import-wait';
    box.setAttribute('role', 'status');
    box.setAttribute('aria-live', 'polite');
    box.setAttribute('data-testid', 'import-working');
    var spin = doc.createElement('span');
    spin.className = 'spin';
    spin.setAttribute('aria-hidden', 'true');
    var text = doc.createElement('span');
    var b = doc.createElement('b');
    b.textContent = 'Processing.';
    var rest = doc.createElement('span');
    rest.textContent = ' Mapping roles and bullets, one role at a time. This usually takes under a minute. ';
    var secs = doc.createElement('span');
    secs.className = 'muted import-elapsed';
    secs.setAttribute('data-testid', 'import-elapsed');
    secs.textContent = '0 s';
    var long = doc.createElement('span');
    long.className = 'import-long';
    long.setAttribute('data-testid', 'import-long');
    long.hidden = true;
    long.textContent = ' This is taking longer than usual. A long resume or a slow model can take a few minutes; it is still working.';
    text.appendChild(b); text.appendChild(rest); text.appendChild(secs); text.appendChild(long);
    box.appendChild(spin); box.appendChild(text);
    var started = Date.now();
    return root.setInterval(function () {
      var n = Math.max(0, Math.round((Date.now() - started) / 1000));
      secs.textContent = n + ' s';
      if (n >= IMPORT_LONG_S) long.hidden = false;
    }, 1000);
  }
  function importFailure(area, message, retry) {
    var box = importPanel(area, 'failed');
    box.className = 'warnbox import-fail';
    box.setAttribute('role', 'alert');
    box.setAttribute('data-testid', 'import-error');
    var msg = doc.createElement('span');
    msg.textContent = message + ' ';
    box.appendChild(msg);
    if (retry) {
      var btn = doc.createElement('button');
      btn.type = 'button';
      btn.className = 'btn';
      btn.setAttribute('data-testid', 'import-retry');
      btn.textContent = 'Try again';
      btn.addEventListener('click', retry);
      box.appendChild(btn);
    }
  }
  function importEnd() {
    if (!importRun) return null;
    var run = importRun;
    importRun = null;
    root.clearInterval(run.timer);
    var area = importArea();
    if (area) {
      Array.prototype.forEach.call(area.querySelectorAll('[data-k-import-panel="working"]'),
        function (n) { n.remove(); });
    }
    return run;
  }
  function importRetryFor(elt) {
    return function () {
      // Clear the failure message only when there is something to restart; otherwise the
      // person would be left with an empty area and nothing to press.
      var start = doc.getElementById('import-form');
      var isForm = !!(elt && elt.tagName === 'FORM');
      if (isForm ? !elt.isConnected : !(start && start.requestSubmit)) return;
      var area = importArea();
      if (area) importClear(area);
      if (isForm) {
        root.htmx.ajax('POST', IMPORT_PATH, {
          source: elt, target: elt.closest('.import-result') || '#import-proposal',
          swap: 'innerHTML'
        });
      } else {
        // The send came from the online consent dialog. Never press its Send again: that would
        // post with confirmed=1 and no dialog. Start over from Propose import, whose answer
        // shows the consent dialog again (D-SEC-7).
        start.requestSubmit();
      }
    };
  }
  var IMPORT_PLAIN = {
    error: 'The import did not go through. Nothing was saved.',
    send: 'Kestrel did not answer, so the import did not run. Nothing was saved.',
    timeout: 'The import took too long and was stopped. Nothing was saved.',
    empty: 'The import came back with nothing to show. Nothing was saved.'
  };
  if (doc && root.htmx) {
    doc.addEventListener('htmx:beforeRequest', function (e) {
      var d = e.detail || {};
      if (!importPath(d)) return;
      var area = importArea();
      if (!area) return;
      if (importRun) { e.preventDefault(); return; }  // one at a time
      importRun = { elt: d.elt, timer: importProgress(area) };
      // A send from the consent dialog (it lives in the body-level layer, not in the import
      // area): the dialog shows its busy text until ITS request completes, then closes, so a
      // failure's Try again is not blocked by the scrim. Never on a timer (D-SEC-7).
      var dialog = d.elt && d.elt.closest && d.elt.closest('.k-modal');
      if (dialog && root.KUI) {
        var sender = d.elt;
        sender.addEventListener('htmx:afterRequest', function done(ev) {
          if (ev.target !== sender) return;
          sender.removeEventListener('htmx:afterRequest', done);
          root.KUI.closeOverlay(dialog);  // this dialog only, whatever the outcome
        });
      }
    });
    doc.addEventListener('htmx:beforeSend', function (e) {
      var d = e.detail || {};
      if (importRun && importPath(d) && d.xhr) d.xhr.timeout = IMPORT_TIMEOUT_MS;
    });
    var importFailed = function (kind) {
      return function (e) {
        var d = e.detail || {};
        if (!importPath(d) || !importRun) return;
        d.kHandled = true;  // this message replaces the generic toast
        var run = importEnd();
        var area = importArea();
        if (area) importFailure(area, IMPORT_PLAIN[kind], importRetryFor(run.elt));
      };
    };
    doc.addEventListener('htmx:xhr:abort', function (e) {
      var d = e.detail || {};
      if (importRun && (!d.pathInfo || importPath(d))) importEnd();  // cancelled: just clear it
    });
    doc.addEventListener('htmx:responseError', importFailed('error'));
    doc.addEventListener('htmx:sendError', importFailed('send'));
    doc.addEventListener('htmx:timeout', importFailed('timeout'));
    doc.addEventListener('htmx:afterRequest', function (e) {
      var d = e.detail || {};
      if (!importPath(d) || !importRun) return;
      var status = d.xhr ? d.xhr.status : 0;
      var empty = d.successful && (status === 204 || !(d.xhr && d.xhr.responseText));
      if (d.successful && !empty) { importEnd(); return; }
      // Whatever the outcome, the run must not outlive its request: once this tick (and the
      // error events that fire around it) is over, a run still open is ended with a message.
      var open = importRun;
      root.setTimeout(function () {
        if (importRun !== open) return;
        importEnd();
        var left = importArea();
        if (left) importFailure(left, IMPORT_PLAIN.error, importRetryFor(open.elt));
      }, 0);
      if (empty) {  // an answer with nothing in it swaps nothing: say so
        var run = importEnd();
        var area = importArea();
        if (area) importFailure(area, IMPORT_PLAIN.empty, importRetryFor(run.elt));
      }
      // Error, send error and timeout have their own events (above); they end the run.
    });
  }

  /* Sidebar memory (owner report 2026-10-26): after each poll, keep the counts and the readout
     so the next page paints them at once (base.html restores them before first paint). */
  function keepSide() {
    try {
      var c = {};
      Array.prototype.forEach.call(doc.querySelectorAll('[id^="nav-count-"]'), function (el) {
        c[el.id] = el.textContent;
      });
      var ring = doc.getElementById('nav-ring');
      if (ring) c['nav-ring'] = ring.hidden ? '0' : '1';
      sessionStorage.setItem('kestrel-side-counts', JSON.stringify(c));
      var rail = doc.getElementById('rail');
      if (rail && rail.querySelector('[data-rail]')) sessionStorage.setItem('kestrel-side-rail', rail.innerHTML);
    } catch (e) {}
  }
  if (doc) {
    doc.addEventListener('htmx:afterSettle', keepSide);
    doc.addEventListener('htmx:oobAfterSwap', keepSide);
  }

  /* ------------------------------------------------------------ shell motion (mockups)
     <html> carries .k-intro (the one launch entrance) or .k-page-in (an in-app page change),
     decided before first paint by base.html's head script. Here each nav item and section
     label gets its stagger index, and the page's top-level blocks after the scene band get
     .k-rise with theirs. The classes come off once the motion is over. */
  /* The top row's native tooltips become in-page ones (components.css .k-tools [data-k-tip]),
     right-aligned so none is clipped at the window edge. */
  function topTips() {
    Array.prototype.forEach.call(doc.querySelectorAll('.k-tools [title]'), function (el) {
      el.setAttribute('data-k-tip', el.getAttribute('title'));
      if (!el.getAttribute('aria-label')) el.setAttribute('aria-label', el.getAttribute('title'));
      el.removeAttribute('title');
    });
  }
  var motionTimer = 0;
  function motionTargets() {
    var h = doc.documentElement;
    if (!h.classList.contains('k-intro') && !h.classList.contains('k-page-in')) return;
    var n = 0;
    Array.prototype.forEach.call(doc.querySelectorAll('.side .k-sec, .side .mainnav > a'), function (el) {
      el.style.setProperty('--i', String(n++));
    });
    var main = doc.querySelector('main.container');
    if (main) {
      var scene = main.querySelector('.k-scene');
      var block = scene;
      // The scene's own wrapper (Today's hero) counts as the band, not as a block that rises.
      while (block && block.parentElement && block.parentElement !== main &&
             block.parentElement.children.length === 1) block = block.parentElement;
      var host = block ? block.parentElement : main;
      var i = 0;
      Array.prototype.forEach.call(host ? host.children : [], function (el) {
        if (el === block || el.hidden || /^(SCRIPT|STYLE|TEMPLATE|DIALOG)$/.test(el.tagName)) return;
        if (el.classList.contains('k-slideover') || el.classList.contains('k-flyout') ||
            el.classList.contains('k-modal')) return;
        el.classList.add('k-rise');
        el.style.setProperty('--i', String(i++));
      });
    }
    // An in-place page change restarts the arrival: one clean-up, for the latest arrival.
    if (motionTimer) clearTimeout(motionTimer);
    motionTimer = setTimeout(function () {
      motionTimer = 0;
      h.classList.remove('k-intro', 'k-page-in', 'k-from-today');
      Array.prototype.forEach.call(doc.querySelectorAll('.k-rise'), function (el) {
        el.classList.remove('k-rise');
      });
    }, 2200);
  }

  /* Scroll cues (pipeline-mockup-locked.html :404-408, :922-943): a round arrow at the top or
     bottom centre of a scroller while there is more to see in that direction, hidden while it
     scrolls and at its ends; a click pages it. The page column gets them on every page
     (the document scrolls there); KUI.cue(el) adds them to any other scroller. */
  var CHEV = { down: '<path d="M6 9l6 6 6-6"/>', up: '<path d="M6 15l6-6 6 6"/>' };
  var cueSets = [];
  function cueEl(dir, fixed) {
    var d = doc.createElement('button');
    d.type = 'button';
    d.className = 'k-cue k-cue--' + dir + (fixed ? ' k-cue--fixed' : '');
    d.setAttribute('aria-label', dir === 'down' ? 'Scroll down' : 'Scroll up');
    d.setAttribute('tabindex', '-1');
    d.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' + CHEV[dir] + '</svg>';
    return d;
  }
  /* The page cues are fixed over the viewport, so content can sit under one. Content must never
     be covered: when a cue would show, it looks for a spot along its edge with nothing under it
     (the page centre first, then outward) and stays hidden when there is none. "Nothing" means
     no text, and no control or media either: a link, button, field, label, image, icon, video,
     frame. The scan runs when the page comes to rest after a scroll, on a resize and when the
     content itself changes (a debounced observer), never on a timer; it samples a coarse grid
     and gives up after a few candidate spots. Its motion and the reduced-motion rule are
     unchanged. */
  var CUE_BLOCKING = 'a, button, input, select, textarea, label, img, svg, video, iframe, ' +
    '[role="button"]';
  var CUE_GRID = 3, CUE_STEP = 48, CUE_TRIES = 14;
  function cueTextUnder(l, t, w, h) {
    var seen = new Set(), rg = doc.createRange(), pad = 3;
    for (var i = 0; i < CUE_GRID; i++) for (var j = 0; j < CUE_GRID; j++) {
      var els = doc.elementsFromPoint(l + w * i / (CUE_GRID - 1), t + h * j / (CUE_GRID - 1));
      for (var k = 0; k < els.length; k++) seen.add(els[k]);
    }
    var found = false;
    seen.forEach(function (e) {
      if (found || e === doc.documentElement || e === doc.body) return;
      if (e.closest('.k-cue')) return;
      if (e.matches(CUE_BLOCKING)) { found = true; return; }  // a control or media (a frame's text too)
      for (var c = e.firstChild; c && !found; c = c.nextSibling) {
        if (c.nodeType !== 3 || !c.nodeValue.trim()) continue;
        rg.selectNodeContents(c);
        var rs = rg.getClientRects();
        for (var q = 0; q < rs.length; q++) {
          var b = rs[q];
          if (b.right > l - pad && b.left < l + w + pad && b.bottom > t - pad && b.top < t + h + pad) {
            found = true;
            break;
          }
        }
      }
    });
    return found;
  }
  function cueFreeX(dir, mid, lo, hi) {
    var size = 34, t = dir === 'up' ? 8 : root.innerHeight - 8 - size, tried = [mid];
    for (var d = CUE_STEP; tried.length < CUE_TRIES && (mid - d >= lo || mid + d <= hi); d += CUE_STEP) {
      if (mid - d >= lo) tried.push(mid - d);
      if (mid + d <= hi) tried.push(mid + d);
    }
    for (var i = 0; i < tried.length; i++) {
      if (!cueTextUnder(tried[i] - size / 2, t, size, size)) return tried[i];
    }
    return null;
  }
  function cueUpdate(cs) {
    var page = !cs.el;
    var top = page ? (root.scrollY || doc.documentElement.scrollTop) : cs.el.scrollTop;
    var more = page ? doc.documentElement.scrollHeight - root.innerHeight
                    : cs.el.scrollHeight - cs.el.clientHeight;
    if (page) {
      var main = doc.querySelector('.k-main');
      if (!main) return;
      var r = main.getBoundingClientRect();
      cs.up.style.left = cs.down.style.left = (r.left + r.width / 2) + 'px';
    } else if (!cs.el.isConnected) {
      cs.up.remove(); cs.down.remove(); return;
    } else if (!cs.inline) {
      var er = cs.el.getBoundingClientRect(), hr = cs.host.getBoundingClientRect();
      cs.up.style.left = cs.down.style.left = (er.left - hr.left + er.width / 2) + 'px';
      cs.up.style.top = (er.top - hr.top + 8) + 'px';
      cs.down.style.top = (er.bottom - hr.top - 42) + 'px';
    }
    // The row cue covers nothing, so it stays put while the dialog scrolls; the floating ones
    // step aside while their scroller moves.
    var still = cs.inline || !cs.moving;
    var showUp = still && more > 4 && top > 8;
    var showDown = still && more > 4 && top < more - 8;
    if (page) {
      var m = doc.querySelector('.k-main').getBoundingClientRect();
      var lo = Math.max(m.left, 0) + 24, hi = Math.min(m.right, root.innerWidth) - 24;
      // The same page at the same place answers the same: the scan reruns only when this key
      // changes, or when the content changed (cueContentChanged clears the key).
      var key = [Math.round(top), Math.round(more), root.innerWidth, root.innerHeight,
                 Math.round(m.left), Math.round(m.width), showUp, showDown].join('|');
      if (cs.key !== key) {
        cs.key = key;
        cs.xs = {
          up: showUp ? cueFreeX('up', m.left + m.width / 2, lo, hi) : null,
          down: showDown ? cueFreeX('down', m.left + m.width / 2, lo, hi) : null
        };
      }
      if (cs.xs.up === null) showUp = false; else cs.up.style.left = cs.xs.up + 'px';
      if (cs.xs.down === null) showDown = false; else cs.down.style.left = cs.xs.down + 'px';
    }
    cs.up.classList.toggle('is-show', showUp);
    cs.down.classList.toggle('is-show', showDown);
    // Tests read "checked at rest, no cue" from this count instead of sleeping.
    if (cs.el && !cs.moving) cs.el.dataset.kCueChecked = (+(cs.el.dataset.kCueChecked || 0) + 1);
  }
  /* opts.host (D-UI-3307): the down cue alone goes inside that element, as the first item of
     its row, instead of floating over the scroller. A short-window dialog uses its pinned button
     row, so the cue sits beside the buttons and never over the text it scrolls. */
  function cue(el, opts) {
    el = el ? el$(el) : null;
    if (el && el._kCues) return el._kCues;
    if (!el && cueSets.some(function (c) { return !c.el; })) return null;
    var inline = !!(el && opts && opts.host);
    var host = inline ? opts.host : el ? el.parentElement : doc.body;
    if (el && !inline && root.getComputedStyle(host).position === 'static') {
      host.style.position = 'relative';
    }
    var cs = { el: el, host: host, up: cueEl('up', !el), down: cueEl('down', !el), moving: false,
               t: 0, inline: inline };
    if (inline) {
      cs.down.classList.add('k-cue--inline');
      // A press pages the dialog and leaves focus on the control the person was using.
      cs.down.addEventListener('mousedown', function (e) { e.preventDefault(); });
      host.insertBefore(cs.down, host.firstChild);
    } else {
      host.appendChild(cs.up);
      host.appendChild(cs.down);
    }
    var scroller = el || root;
    [['up', -1], ['down', 1]].forEach(function (p) {
      cs[p[0]].addEventListener('click', function () {
        var h = el ? el.clientHeight : root.innerHeight;
        scroller.scrollBy({ top: p[1] * h * 0.8, behavior: reduced() ? 'auto' : 'smooth' });
      });
    });
    scroller.addEventListener('scroll', function () {
      cs.moving = true; cueUpdate(cs); clearTimeout(cs.t);
      cs.t = setTimeout(function () { cs.moving = false; cueUpdate(cs); }, 650);
    }, { passive: true });
    if (el) el._kCues = cs;
    // A neighbor that grows (the sidebar's status readout, loading late) resizes this box and
    // nothing else cueWatch sees, so each box is watched too.
    if (el && root.ResizeObserver) new root.ResizeObserver(cueContentChanged).observe(el);
    cueSets.push(cs);
    if (inline && root.ResizeObserver) {  // content that grows or a window that changes size
      var ro = new root.ResizeObserver(function () { cueUpdate(cs); });
      ro.observe(el);
      if (el.firstElementChild) ro.observe(el.firstElementChild);
    }
    cueUpdate(cs);
    return cs;
  }

  /* Short-window dialogs (#306, D-UI-3306, D-UI-3307). Under 480 px tall a dialog.sf-dialog
     scrolls as one column with its button row pinned (surfaces.css). Every one of them, however
     it was opened (showModal, the open attribute, the no-showModal fallback):
     - opens at the top with its title in view. Opening focuses a control (Run now its chosen
       option, the first-run break its button in the pinned row) and the browser scrolled to it;
       focus stays where it was, only the scroll goes back to the top;
     - gets the down cue in its button row while there is more below. */
  function dialogOpened(d) {
    if (d.__kOpenSeen) return;
    d.__kOpenSeen = true;
    var foot = d.querySelector('.sf-foot');
    d.scrollTop = 0;
    d.__kHeld = true;
    // WebKit scrolls the focused control into view a rendering update later, so the top is held
    // until the person first acts on the dialog (wheel, touch, key, press), never by a timer.
    if (!d.__kHoldWired) {
      d.__kHoldWired = true;
      var free = function () { d.__kHeld = false; };
      ['wheel', 'touchstart', 'keydown', 'pointerdown'].forEach(function (t) {
        d.addEventListener(t, free, { passive: true, capture: true });
      });
      d.addEventListener('scroll', function () {
        if (d.__kHeld && d.scrollTop !== 0) d.scrollTop = 0;
      }, { passive: true });
    }
    if (foot && !d._kCues) cue(d, { host: foot });
  }
  function dialogClosed(d) { d.__kOpenSeen = false; d.__kHeld = false; }
  function watchDialogs() {
    var check = function (d) {
      if (!d.matches || !d.matches('dialog.sf-dialog')) return;
      if (d.open) dialogOpened(d); else dialogClosed(d);
    };
    Array.prototype.forEach.call(doc.querySelectorAll('dialog.sf-dialog'), check);
    if (!root.MutationObserver) return;
    new root.MutationObserver(function (list) {
      list.forEach(function (m) {
        if (m.type === 'attributes') { check(m.target); return; }
        Array.prototype.forEach.call(m.addedNodes, function (n) {
          if (n.nodeType !== 1) return;
          check(n);
          if (n.querySelectorAll) Array.prototype.forEach.call(n.querySelectorAll('dialog.sf-dialog'), check);
        });
      });
    }).observe(doc.documentElement, { attributes: true, attributeFilter: ['open'], childList: true,
                                       subtree: true });
  }
  function refreshCues() { cueSets.forEach(cueUpdate); }
  // The content changed (htmx swap, late load, something opened): scan again once it settles.
  var cueDebounce = 0;
  function cueContentChanged() {
    clearTimeout(cueDebounce);
    cueDebounce = setTimeout(function () {
      cueSets.forEach(function (cs) { cs.key = null; });
      refreshCues();
    }, 150);
  }
  function cueWatch() {
    root.addEventListener('resize', cueContentChanged);
    if (root.ResizeObserver) {
      var ro = new root.ResizeObserver(cueContentChanged);
      ro.observe(doc.body);
      var main = doc.querySelector('.k-main');
      if (main) ro.observe(main);
    }
    var main2 = doc.querySelector('.k-main');
    if (root.MutationObserver && main2) {  // the main content only: the side rail polls
      new root.MutationObserver(cueContentChanged).observe(main2, { childList: true, subtree: true });
    }
  }

  /* Shared motion primitives (components.css "Shared motion primitives"). */
  function saved(el, opts) {
    el = el$(el);
    if (!el || reduced()) return;
    el.classList.remove('k-saved-flash');
    void el.offsetWidth;
    el.classList.add('k-saved-flash');
    setTimeout(function () { el.classList.remove('k-saved-flash'); }, 1500);
    if (opts && opts.tick === false) return;
    var tick = doc.createElement('span');
    tick.className = 'k-saved-tick';
    tick.setAttribute('role', 'status');
    tick.textContent = (opts && opts.text) || 'Saved';
    el.insertAdjacentElement('afterend', tick);
    setTimeout(function () { tick.classList.add('is-leaving'); }, 1600);
    setTimeout(function () { if (tick.parentNode) tick.parentNode.removeChild(tick); }, 2100);
  }
  /* Fade a block out and collapse its height, then hide it (the plain-writing marks, once the
     person edits the text). Reduced motion hides it at once. */
  function fadeOut(el) {
    el = el$(el);
    if (!el || el.hidden) return;
    if (reduced()) { el.hidden = true; return; }
    el.style.maxHeight = el.scrollHeight + 'px';
    void el.offsetWidth;
    el.classList.add('k-fadeout');
    setTimeout(function () { el.hidden = true; }, 320);
  }
  function fold(details, open) {
    details = el$(details);
    if (!details) return;
    var want = open === undefined ? !details.open : !!open;
    if (want || reduced()) { details.open = want; return; }
    details.classList.add('is-folding');
    setTimeout(function () { details.classList.remove('is-folding'); details.open = false; }, 200);
  }
  function ink(tabs, from) {
    tabs = el$(tabs);
    if (!tabs) return;
    var on = tabs.querySelector('[aria-selected="true"], .is-on, .active');
    var bar = tabs.querySelector('.k-tabink');
    if (!bar) {
      bar = doc.createElement('span');
      bar.className = 'k-tabink';
      bar.setAttribute('aria-hidden', 'true');
      if (root.getComputedStyle(tabs).position === 'static') tabs.style.position = 'relative';
      tabs.appendChild(bar);
    }
    if (!on) { bar.style.width = '0'; return; }
    // A swap that rebuilds the tabs passes where the bar was, so it slides from there.
    if (from && !reduced()) {
      bar.style.transition = 'none';
      bar.style.left = from.left + 'px';
      bar.style.width = from.width + 'px';
      void bar.offsetWidth;
      bar.style.transition = '';
    }
    bar.style.left = on.offsetLeft + 'px';
    bar.style.width = on.offsetWidth + 'px';
  }
  function inkPos(tabs) {
    tabs = el$(tabs);
    var bar = tabs && tabs.querySelector('.k-tabink');
    if (!bar || !bar.style.width) return null;
    return { left: parseFloat(bar.style.left) || 0, width: parseFloat(bar.style.width) || 0 };
  }
  function paneIn(el) {
    el = el$(el);
    if (!el || reduced()) return;
    el.classList.remove('k-pane-in');
    void el.offsetWidth;
    el.classList.add('k-pane-in');
    setTimeout(function () { el.classList.remove('k-pane-in'); }, 400);
  }
  function onFoldClick(e) {
    var sum = e.target.closest ? e.target.closest('details[data-k-fold] > summary') : null;
    if (!sum) return false;
    e.preventDefault();
    fold(sum.parentElement);
    return true;
  }

  /* ------------------------------------------------------------- page lifecycle (D-UI-210)
     A page script defines its page and starts nothing at top level:
       KUI.page.define('today', { mount: function (root, ctx) { ... }, unmount: function () {} });
     mount(root, ctx) gets the page root (<main data-k-page="today">) and a context that owns
     everything the page starts, so leaving ends all of it and coming back starts exactly one set:
       ctx.signal                         aborted at unmount (pass it to fetch, too)
       ctx.on(target, type, fn, options)  addEventListener tied to ctx.signal
       ctx.every(ms, fn) / ctx.after(ms, fn)   setInterval / setTimeout, cleared at unmount;
                                          both return the timer id, and ctx.clear(id) stops one
       ctx.observe(observer)              observer.disconnect() at unmount; returns the observer
                                          (a disconnect() before then lets it go early)
       ctx.onUnmount(fn)                  any other cleanup, run last to first
     base.html mounts the document's page once, after every deferred page script has run.
     KUI.page.mount() and unmount() are the same steps for the navigation controller and the
     leak tests; current() names the mounted page and _stats() counts what it holds. */
  var pageDefs = {};
  var mounted = null;

  function report(err) {  // a page's own error surfaces as before; it never stops the rest
    root.setTimeout(function () { throw err; }, 0);
  }
  function pageCtx(m) {
    var ac = new root.AbortController();
    var ls = m.listeners, ts = m.timers, os = m.observers, us = m.cleanups;
    function live() { return !ac.signal.aborted; }
    function drop(list, item) { var i = list.indexOf(item); if (i >= 0) list.splice(i, 1); }
    m.abort = function () { ac.abort(); ls.length = 0; };
    return {
      signal: ac.signal,
      on: function (target, type, fn, options) {
        if (!target || !target.addEventListener || !live()) return function () {};
        var obj = options && typeof options === 'object';
        var cap = obj ? !!options.capture : !!options;
        var once = obj && !!options.once;
        // The browser ignores a second identical registration, so it is counted once too.
        for (var i = 0; i < ls.length; i++) {
          var x = ls[i];
          if (x.t === target && x.type === type && x.fn === fn && x.cap === cap) return x.off;
        }
        var rec = { t: target, type: type, fn: fn, cap: cap };
        var h = once ? function (e) { drop(ls, rec); return fn.call(this, e); } : fn;
        var o = { capture: cap, signal: ac.signal };
        if (obj && options.passive !== undefined) o.passive = options.passive;
        if (once) o.once = true;
        rec.off = function () {
          if (ls.indexOf(rec) < 0) return;
          drop(ls, rec);
          target.removeEventListener(type, h, cap);
        };
        ls.push(rec);
        target.addEventListener(type, h, o);
        return rec.off;
      },
      // Rewrite this page's own address without a new history entry (a chosen tab), only while
      // the page is mounted, so a page that is leaving never writes over the next one's entry.
      replaceUrl: function (url) {
        if (!live() || !root.history || !url || url === root.location.href) return;
        root.history.replaceState(root.history.state, '', url);
      },
      every: function (ms, fn) {
        if (!live()) return 0;
        var id = root.setInterval(fn, ms);
        ts.push({ id: id, every: true });
        return id;
      },
      after: function (ms, fn) {
        if (!live()) return 0;
        var t = { id: null, every: false };
        t.id = root.setTimeout(function () { drop(ts, t); fn(); }, ms);
        ts.push(t);
        return t.id;
      },
      clear: function (id) {
        for (var i = 0; i < ts.length; i++) {
          if (ts[i].id !== id) continue;
          if (ts[i].every) root.clearInterval(id); else root.clearTimeout(id);
          ts.splice(i, 1);
          return;
        }
      },
      // A page that is done with an observer early calls its disconnect(), which lets it go here.
      observe: function (observer) {
        if (!observer) return observer;
        if (!live()) { observer.disconnect(); return observer; }
        if (os.indexOf(observer) >= 0) return observer;
        var stop = observer.disconnect;
        observer.disconnect = function () { drop(os, observer); return stop.apply(observer, arguments); };
        os.push(observer);
        return observer;
      },
      onUnmount: function (fn) {
        if (typeof fn !== 'function') return;
        if (live()) { us.push(fn); return; }
        try { fn(); } catch (e) { report(e); }
      }
    };
  }
  function pageRoot() { return doc ? doc.querySelector('[data-k-page]') : null; }
  function pageUnmount() {
    var m = mounted;
    if (!m) return false;
    mounted = null;
    try { if (m.def.unmount) m.def.unmount(m.root, m.ctx); } catch (e) { report(e); }
    flushLayer();  // an overlay the page left open goes back with it
    m.abort();  // every ctx.on listener, and any fetch that was given ctx.signal
    m.timers.splice(0).forEach(function (t) {
      if (t.every) root.clearInterval(t.id); else root.clearTimeout(t.id);
    });
    m.observers.splice(0).forEach(function (o) { try { o.disconnect(); } catch (e) { report(e); } });
    m.cleanups.splice(0).reverse().forEach(function (fn) { try { fn(); } catch (e) { report(e); } });
    return true;
  }
  // mount() mounts the page the document names; mount(name, root) a given one. Whatever was
  // mounted is unmounted first, so there is only ever one page running.
  function pageMount(name, el) {
    if (name && typeof name !== 'string') { el = name; name = null; }
    el = el || pageRoot();
    name = name || (el && el.getAttribute ? el.getAttribute('data-k-page') : null);
    pageUnmount();
    var def = name ? pageDefs[name] : null;
    if (!def || !el) return false;
    var m = { name: name, def: def, root: el, listeners: [], timers: [], observers: [],
              cleanups: [] };
    m.ctx = pageCtx(m);
    mounted = m;
    try { def.mount(el, m.ctx); } catch (e) { report(e); }
    return true;
  }
  var page = {
    define: function (name, def) {
      if (!name || !def || typeof def.mount !== 'function') {
        throw new TypeError('KUI.page.define(name, { mount(root, ctx), unmount() })');
      }
      pageDefs[name] = def;
    },
    // base.html's ready path: the document's page, once. A page already mounted stays as is.
    start: function () { return mounted ? false : pageMount(); },
    mount: pageMount,
    unmount: pageUnmount,
    current: function () { return mounted ? mounted.name : null; },
    _stats: function () {
      var m = mounted;
      return { name: m ? m.name : null, listeners: m ? m.listeners.length : 0,
               timers: m ? m.timers.length : 0, observers: m ? m.observers.length : 0 };
    }
  };

  /* ---------------------------------------------------- in-place navigation (D-UI-210, D-UI-220)
     A link to another page changes the page in place: the window, the sidebar, the top row and
     the scene art stay, and only the content under them is swapped, so WebView2 never shows its
     bare background between two documents (the intermittent grey window, owner round 21). One
     transaction per page change:
       leave guard (root.kLeaveGuard) -> fetch the whole page (Accept text/html, no HX-Request,
       so every route answers with its full page) -> load its stylesheets without applying them
       and its page scripts (definitions only) -> commit in one frame: the old page's overlays,
       requests and lifecycle end, the stylesheets change, the content, title and sidebar
       highlight change, history and scroll move, the arrival motion starts, the page mounts.
     The old page stays on screen until all of that is ready; nothing is ever shown blank.
     Anything this cannot do safely the window does the classic way, a full page load: a link
     marked data-k-reload (or inside such a container), Settings > Preferences > Classic page
     loads (data-k-nav="0" on <html>), a reply that is not a Kestrel page, another build of the
     app, another set of sidebar pages (a track change), a failed fetch.
     History: every entry this document makes carries kNav {inst, idx, kind}. inst names the page
     instance that made it; kind is 'doc' (a page shown here), 'hx' (an htmx hx-push-url entry)
     or 'page' (the page's own pushState, Pipeline's ?open=). Back or Forward to an entry of the
     page on screen is that page's business; anything else is shown again, in place. */
  var nav = { inst: 0, idx: 0, seq: 0, ctl: null, shown: '', pushing: '', suppress: 0,
              hp: null, hr: null, at: {}, scripts: {}, armed: false, leaving: false, here: '',
              side: null, from: 0, scrollStop: null };
  var NAV_HX = ['hx-get', 'hx-post', 'hx-put', 'hx-patch', 'hx-delete', 'hx-boost'];
  function navOn() {
    return !!(nav.armed && doc.documentElement.getAttribute('data-k-nav') === '1' &&
      doc.querySelector('#main main.container[data-k-page]'));
  }
  function navKey(href) {
    try { var u = new URL(href, root.location.href); return u.pathname + u.search; } catch (e) { return ''; }
  }
  function navNow() { return root.performance && root.performance.now ? root.performance.now() : Date.now(); }
  function navFallback(href) { var e = new Error('classic page load'); e.kNavUrl = href; return e; }
  // Only the app's pages: never a file, an API answer or a download (a missed one still works:
  // a reply that is not a page falls back to the classic load).
  function navPage(url) {
    var p = url.pathname;
    if (/^\/(static|api)\//.test(p) || p === '/sw.js') return false;
    return !/\.[a-z0-9]{2,5}$/i.test(p) && !/\/(download|export)[^/]*(\/|$)/i.test(p);
  }

  /* History entries: stamped as they are made, by anyone (this controller, htmx, a page). */
  function navState(state, kind) {
    if (state !== null && state !== undefined && typeof state !== 'object') return state;
    var s = {};
    if (state) Object.keys(state).forEach(function (k) { s[k] = state[k]; });
    if (s.htmx) { delete s.htmx; kind = 'hx'; }  // htmx's own history restore stands down
    s.kNav = { inst: nav.inst, idx: nav.idx, kind: kind };
    return s;
  }
  function navStamp(state, kind) {
    var s = navState(state, kind);
    if (s && s.kNav && s.kNav.kind !== 'page') nav.shown = navKey(root.location.href);
    return s;
  }
  function navWrap() {
    var H = root.history;
    nav.hp = H.pushState; nav.hr = H.replaceState;
    H.pushState = function (state, title, url) {
      // Back or Forward already moved the address; the page still on screen is leaving and its
      // own history writes would land on the entry it is leaving for.
      if (nav.leaving && !nav.pushing) return;
      if (!nav.pushing) nav.at[nav.idx] = root.scrollY || 0;  // a commit saved it before the swap
      nav.idx += 1;
      var s = navState(state, nav.pushing || 'page');
      nav.hp.call(H, s, title || '', url);
      nav.here = navKey(root.location.href);
      if (s && s.kNav && s.kNav.kind !== 'page') nav.shown = nav.here;
    };
    H.replaceState = function (state, title, url) {
      if (nav.leaving && !nav.pushing) return;
      var cur = H.state && H.state.kNav;
      var s = navState(state, nav.pushing || (cur && cur.kind) || 'doc');
      nav.hr.call(H, s, title || '', url);
      nav.here = navKey(root.location.href);
      if (s && s.kNav && s.kNav.kind !== 'page') nav.shown = nav.here;
    };
    nav.hr.call(H, navState(H.state, 'doc'), '', root.location.href);
    nav.shown = nav.here = navKey(root.location.href);
    navSideSave();
    // Scroll positions are this controller's to restore, after the content is in place.
    try { H.scrollRestoration = 'manual'; } catch (e) { /* older engine */ }
    // htmx keeps no copies of pages in localStorage: Back never restores a stale snapshot.
    if (root.htmx && root.htmx.config) root.htmx.config.historyCacheSize = 0;
  }
  // A jump to #section within the page makes a browser entry of its own, with no state.
  function navHash() {
    var H = root.history;
    nav.here = navKey(root.location.href);
    if (H.state && H.state.kNav) return;
    nav.idx += 1;
    nav.hr.call(H, navState(H.state, 'page'), '', root.location.href);
  }
  function navPop(e) {
    if (nav.suppress) { nav.suppress -= 1; e.stopImmediatePropagation(); return; }
    var k = e.state && e.state.kNav;
    var here = navKey(root.location.href);
    var was = nav.here;
    nav.here = here;
    // A page change still loading is overtaken: Back or Forward has the last word.
    if (nav.ctl) {
      if (nav.leaving) nav.idx = nav.from;  // the cancelled entry was never shown
      nav.ctl.abort(); nav.ctl = null; nav.seq += 1; nav.leaving = false; navSettle(true);
    }
    if ((k && k.inst === nav.inst && (k.kind === 'page' || here === nav.shown)) ||
        (!k && here === nav.shown)) {
      nav.at[nav.idx] = root.scrollY || 0;
      if (k) nav.idx = k.idx;
      // Only the #section changed: back to where that entry was, as the browser would.
      if (was === here) navScrollEntry(k);
      return;  // the page on screen restores its own entry (its own popstate listener)
    }
    // The page being left must not act on an entry it no longer owns.
    e.stopImmediatePropagation();
    if (root.kLeaveGuard && !root.kLeaveGuard()) {
      // Unsaved changes: back to where this page was, and its Save bar says why.
      if (k && k.idx !== nav.idx) { nav.suppress += 1; root.history.go(nav.idx - k.idx); }
      return;
    }
    nav.at[nav.idx] = root.scrollY || 0;
    nav.from = nav.idx;
    if (k) nav.idx = k.idx;
    nav.leaving = true;
    navigate(root.location.href, { pop: true });
  }

  /* The fetched page: what it needs and whether this window can show it in place. */
  function navBuild(d) {
    var s = d.querySelector('script[src*="/static/js/kestrel-ui.js"]');
    return s ? s.getAttribute('src') : '';
  }
  function navLinks(d) {
    var out = [];
    Array.prototype.forEach.call(d.querySelectorAll('#sidebar .mainnav > a'), function (a) {
      out.push(a.getAttribute('href') + '|' + (a.getAttribute('title') || ''));
    });
    var ts = d.querySelector('#sidebar .track-switch');
    return out.join('\n') + '\n' + (ts ? ts.getAttribute('data-track') : '');
  }
  function navAbs(href) { return new URL(href, root.location.href).href; }
  function navSheets(d) {
    Array.prototype.forEach.call(doc.querySelectorAll('link[data-k-pending]'), function (l) { l.remove(); });
    var have = Array.prototype.slice.call(doc.head.querySelectorAll('link[rel="stylesheet"]'));
    var haveKeys = have.map(function (l) { return navAbs(l.getAttribute('href')); });
    var keep = [], add = [], waits = [], prev = null;
    // The head's sheets, then any a partial in the page content brings (the Score again page's
    // dialog): a page load applies those as it reaches them, so they are ready before the swap.
    var want = Array.prototype.slice.call(d.head.querySelectorAll('link[rel="stylesheet"][href]'))
      .concat(Array.prototype.slice.call(
        d.querySelectorAll('#main main.container link[rel="stylesheet"][href]')));
    want.forEach(function (w) {
      var href = navAbs(w.getAttribute('href'));
      var i = haveKeys.indexOf(href);
      if (i >= 0) { if (keep.indexOf(have[i]) < 0) keep.push(have[i]); prev = have[i]; return; }
      if (add.some(function (l) { return l.href === href; })) return;
      var l = doc.createElement('link');
      l.rel = 'stylesheet';
      l.setAttribute('data-k-pending', w.getAttribute('media') || '');
      l.media = 'print';  // fetched now, applied at the commit
      waits.push(new Promise(function (ok) { l.onload = ok; l.onerror = ok; }));
      l.href = href;
      // The cascade keeps its order: right after the sheet before it in the new page.
      if (prev) prev.parentNode.insertBefore(l, prev.nextSibling);
      else if (have[0]) have[0].parentNode.insertBefore(l, have[0]);
      else doc.head.appendChild(l);
      add.push(l);
      prev = l;
    });
    return { add: add, drop: have.filter(function (h) { return keep.indexOf(h) < 0; }),
             ready: Promise.all(waits) };
  }
  function navScripts(d, sel) {
    var out = [];
    Array.prototype.forEach.call(doc.querySelectorAll('script[src]'), function (s) {
      nav.scripts[navAbs(s.getAttribute('src'))] = true;
    });
    Array.prototype.forEach.call(d.querySelectorAll(sel), function (s) {
      var src = navAbs(s.getAttribute('src'));
      if (!nav.scripts[src] && out.indexOf(src) < 0) out.push(src);
    });
    return out;
  }
  function navLoad(list, dest) {
    return list.reduce(function (chain, src) {
      return chain.then(function () {
        return new Promise(function (ok, bad) {
          var s = doc.createElement('script');
          s.async = false;
          s.onload = function () { nav.scripts[src] = true; ok(); };
          s.onerror = function () { s.remove(); bad(navFallback(dest)); };
          s.src = src;
          doc.head.appendChild(s);
        });
      });
    }, Promise.resolve());
  }
  function navPrepare(res, opts) {
    var d = new DOMParser().parseFromString(res.text, 'text/html');
    var main = d.querySelector('#main main.container[data-k-page]');
    if (!main) res.notPage = true;  // a bare error page or other document: not one of ours
    if (!main || !doc.querySelector('#main main.container[data-k-page]')) return null;
    if (navBuild(d) !== navBuild(doc) || navLinks(d) !== navLinks(doc)) return null;
    var name = main.getAttribute('data-k-page') || 'page';
    var js = navScripts(d, 'head script[src]');
    // A page script not on the lifecycle would start itself as it loads, over this page.
    if (js.length && name === 'page') return null;
    // A script a partial in the content loads (the model picker's) is loaded ahead as well, so
    // it is there when the content arrives; it runs again as it lands, as on a page load.
    var body = navScripts(d, '#main main.container script[src]').filter(function (src) {
      return js.indexOf(src) < 0;
    });
    return { d: d, main: main, name: name, url: res.url, title: d.title, js: js, body: body,
             css: navSheets(d), pop: !!opts.pop, replace: !!opts.replace };
  }

  /* The commit, in one frame. */
  function navScript(old) {
    var type = (old.getAttribute('type') || '').toLowerCase();
    if (type && !/^(text|application)\/javascript$|^module$/.test(type)) return old;  // data
    var s = doc.createElement('script');
    Array.prototype.forEach.call(old.attributes, function (a) { s.setAttribute(a.name, a.value); });
    if (s.src) s.async = false;
    s.text = old.text;
    return s;
  }
  // A parsed document's scripts never run; inline ones are made anew so they run as they land,
  // in order, as they would in a fresh document.
  function navAdopt(from) {
    return Array.prototype.map.call(from.childNodes, function (n) {
      var live = doc.importNode(n, true);
      if (live.nodeType !== 1) return live;
      if (live.tagName === 'SCRIPT') return navScript(live);
      Array.prototype.forEach.call(live.querySelectorAll('script'), function (o) {
        var s = navScript(o);
        if (s !== o) o.parentNode.replaceChild(s, o);
      });
      return live;
    });
  }
  function navShell(d) {
    // The sidebar, the phone bar and the More sheet: the highlight moves, nothing is redrawn.
    ['#sidebar .mainnav > a', '.bottombar a', 'nav[aria-label="All pages"] a'].forEach(function (sel) {
      var a = doc.querySelectorAll(sel), b = d.querySelectorAll(sel);
      if (a.length !== b.length) return;
      for (var i = 0; i < a.length; i++) {
        if (a[i].className !== b[i].className) a[i].className = b[i].className;
        var cur = b[i].getAttribute('aria-current');
        if (cur) a[i].setAttribute('aria-current', cur); else a[i].removeAttribute('aria-current');
      }
    });
    // Preferences the server renders on <html> (a save in Settings shows on the next page).
    var h = doc.documentElement, nh = d.documentElement;
    ['data-text-size', 'data-reduce-motion', 'data-k-nav'].forEach(function (n) {
      var v = nh.getAttribute(n);
      if (v !== null && h.getAttribute(n) !== v) h.setAttribute(n, v);
    });
    // The data epoch the import draft belongs to (#310, D-UI-998 amendment 3): a page of data a
    // restore or a reset replaced must not keep its old epoch here, or the old draft comes back.
    var ep = nh.getAttribute('data-k-epoch');
    if (ep !== null && root.kDraftEpoch) root.kDraftEpoch(ep);
    var own = null;
    try { own = root.localStorage.getItem('kestrel-scheme'); } catch (e) { /* storage off */ }
    var sc = nh.getAttribute('data-scheme');
    if (!own && sc && h.getAttribute('data-scheme') !== sc) h.setAttribute('data-scheme', sc);
  }
  // moveBefore keeps a node's running animations through the move; insertBefore restarts them.
  function navMove(parent, node, ref) {
    if (parent.moveBefore) {
      try { parent.moveBefore(node, ref); return; } catch (e) { /* not movable here */ }
    }
    parent.insertBefore(node, ref);
  }
  function navArtKey(el) { return (el.getAttribute('data-scene') || '') + '|' + (el.getAttribute('data-touch') || ''); }
  // The scene art stays when the next page draws the same scene and touch: the drawing (and its
  // running animation) moves into the next band instead of being redrawn.
  function navHoldArt(cur, next) {
    var a = cur.querySelector('.k-scene'), b = next.querySelector('.k-scene');
    if (!a || !b || navArtKey(a) !== navArtKey(b) || a.getAttribute('data-rendered') !== navArtKey(a)) return null;
    var art = Array.prototype.filter.call(a.children, function (n) { return n.classList.contains('k-scene__art'); });
    if (!art.length) return null;
    art.forEach(function (n) { navMove(cur.parentNode, n, cur); });  // out of the content, still live
    return { art: art, key: navArtKey(a) };
  }
  function navPlaceArt(held, cur) {
    if (!held) return;
    var b = cur.querySelector('.k-scene');
    if (!b || navArtKey(b) !== held.key) { held.art.forEach(function (n) { n.remove(); }); return; }
    var first = b.firstChild;
    held.art.forEach(function (n) { navMove(b, n, first); });
    b.setAttribute('data-rendered', held.key);
  }
  function navScrollEntry(k) {
    if (k && nav.at[k.idx] !== undefined) { root.scrollTo(0, nav.at[k.idx]); return; }
    var id = root.location.hash ? decodeURIComponent(root.location.hash.slice(1)) : '';
    var t = id ? doc.getElementById(id) : null;
    if (t && t.scrollIntoView) t.scrollIntoView();
  }
  // Back to a page whose sections load after it arrives (Today, About): the saved position is
  // put back again as they settle, until it is reached, the person scrolls, or a moment passes.
  function navScrollLater(y) {
    if (nav.scrollStop) nav.scrollStop();
    if (!y || (root.scrollY || 0) >= y - 2) return;
    var stop = function () {
      nav.scrollStop = null;
      doc.removeEventListener('htmx:afterSettle', again);
      ['wheel', 'touchstart', 'keydown', 'mousedown'].forEach(function (t) {
        root.removeEventListener(t, stop, true);
      });
      root.clearTimeout(timer);
    };
    var again = function () {
      root.scrollTo(0, y);
      if ((root.scrollY || 0) >= y - 2) stop();
    };
    var timer = root.setTimeout(stop, 2000);
    nav.scrollStop = stop;
    doc.addEventListener('htmx:afterSettle', again);
    ['wheel', 'touchstart', 'keydown', 'mousedown'].forEach(function (t) {
      root.addEventListener(t, stop, true);
    });
  }
  // The sidebar highlight moves on the click (a click visibly lands); a page change that does
  // not happen puts it back.
  function navSideSave() {
    nav.side = Array.prototype.map.call(doc.querySelectorAll('#sidebar .mainnav > a'), function (a) {
      return [a, a.className, a.getAttribute('aria-current')];
    });
  }
  function navScroll(p) {
    if (p.pop) {
      root.scrollTo(0, nav.at[nav.idx] || 0);
      navScrollLater(nav.at[nav.idx] || 0);
      return;
    }
    var id = p.url.hash ? decodeURIComponent(p.url.hash.slice(1)) : '';
    var t = id ? doc.getElementById(id) : null;
    if (t && t.scrollIntoView) t.scrollIntoView(); else root.scrollTo(0, 0);
  }
  function navSettle(undo) {
    if (undo && nav.side) {
      nav.side.forEach(function (x) {
        x[0].className = x[1];
        if (x[2]) x[0].setAttribute('aria-current', x[2]); else x[0].removeAttribute('aria-current');
      });
    }
    doc.documentElement.classList.remove('k-going');
    Array.prototype.forEach.call(doc.querySelectorAll('.k-pressed-going'), function (n) {
      n.classList.remove('k-pressed-going');
    });
  }
  function navApply(p) {
    if (p.seq !== nav.seq) return;
    nav.ctl = null;
    if (nav.scrollStop) nav.scrollStop();
    var cur = doc.querySelector('#main main.container[data-k-page]');
    var from = root.location.pathname;
    var href = p.url.pathname + p.url.search + p.url.hash;
    p.t2 = navNow();
    if (!p.pop) nav.at[nav.idx] = root.scrollY || 0;  // where the page being left was
    var moved = p.pop;  // the address is already the new page's
    try {
      // The page being left: its overlays (the page behind them is live again), its open
      // requests (their replies have nowhere to go), its lifecycle.
      closeAll();
      if (root.htmx) {
        Array.prototype.forEach.call(cur.querySelectorAll('[' + NAV_HX.join('],[') + ']'), function (el) {
          root.htmx.trigger(el, 'htmx:abort');
        });
      }
      pageUnmount();
      // The new page's stylesheets apply and the old page's go, in the same frame.
      p.css.add.forEach(function (l) {
        var m = l.getAttribute('data-k-pending');
        if (m) l.media = m; else l.removeAttribute('media');
        l.removeAttribute('data-k-pending');
      });
      p.css.drop.forEach(function (l) { l.remove(); });
      doc.title = p.title || doc.title;
      navShell(p.d);
      var held = navHoldArt(cur, p.main);
      // An element whose trigger listens "from:" the document or the window leaves through
      // htmx, which lets go of that listener; htmx drops nothing else outside the element.
      if (root.htmx && root.htmx.swap) {
        Array.prototype.forEach.call(
          cur.querySelectorAll('[hx-trigger*="from:"], [data-hx-trigger*="from:"]'), function (el) {
            if (el.isConnected) {
              root.htmx.swap(el, '', { swapStyle: 'delete', swapDelay: 0, settleDelay: 0,
                                       transition: false });
            }
          });
      }
      cur.setAttribute('data-k-page', p.name);
      cur.replaceChildren.apply(cur, navAdopt(p.main));
      navPlaceArt(held, cur);
      // History and position.
      nav.inst += 1;
      if (p.pop) {
        nav.hr.call(root.history, navState(root.history.state, 'doc'), '', href);
        nav.shown = nav.here = navKey(root.location.href);
      } else {
        nav.pushing = 'doc';
        try {
          if (p.replace) root.history.replaceState(null, '', href);
          else root.history.pushState(null, '', href);
          moved = true;
        } finally { nav.pushing = ''; }
      }
      nav.leaving = false;  // the page that was leaving has unmounted; history is the new page's
      navScroll(p);
      // The arrival (the same motion as a page load), then the page itself.
      var h = doc.documentElement;
      h.classList.remove('k-intro', 'k-from-today');
      h.classList.add('k-page-in');
      if (from === '/' && p.url.pathname !== '/') h.classList.add('k-from-today');
      motionTargets();
      if (root.KSceneBand) root.KSceneBand.renderAll(cur);
    } catch (err) {
      report(err);
      // Halfway is worse than a fresh document; the address already says where it goes.
      if (moved) root.location.replace(href); else root.location.assign(href);
      return null;
    }
    navSideSave();
    navSettle();
    // The rest in the order a page load has it: Alpine starts the new content's components
    // (its observer runs first in this microtask queue), then the page mounts, then htmx
    // processes the content and announces it.
    return Promise.resolve().then(function () {
      if (p.seq !== nav.seq) return;
      pageMount(p.name, cur);
      var h1 = cur.querySelector('h1');
      var ae = doc.activeElement;
      // Never from what the person is using (the palette, a toast, the bell) or from what the
      // page focused as it mounted; only from the link that was pressed, or from nothing.
      var free = !ae || ae === doc.body || ae === cur || !ae.isConnected ||
        !!(ae.closest && ae.closest('#sidebar, .bottombar, nav[aria-label="All pages"]'));
      if (h1 && free) {
        if (!h1.hasAttribute('tabindex')) h1.setAttribute('tabindex', '-1');
        h1.setAttribute('data-k-landing', '');
        try { h1.focus({ preventScroll: true }); } catch (e) { /* not focusable here */ }
      }
      if (root.htmx) {
        root.htmx.process(cur);
        // Announced before the new page is painted: whatever upgrades content on htmx:load
        // (the model picker) does so before anyone sees the plain version.
        root.htmx.trigger(cur, 'htmx:load');
      } else {
        init(cur);
      }
      navDiag(p, from);
    }).catch(report);
  }
  function navCommit(p) {
    p.vt = false;
    if (doc.startViewTransition && !reduced() && !doc.hidden) {
      try {
        // The same cross-fade as a page load (components.css): the sidebar and the art hold
        // still, the page column fades in over the old one.
        var vt = doc.startViewTransition(function () { return navApply(p); });
        p.vt = true;
        [vt.ready, vt.finished, vt.updateCallbackDone].forEach(function (pr) {
          if (pr && pr.catch) pr.catch(function () { /* a skipped transition still commits */ });
        });
        return;
      } catch (e) { p.vt = false; }
    }
    navApply(p);
  }
  // The page-change recorder (D-UI-204), desktop window only: one log line per change.
  function navDiag(p, from) {
    try {
      if (doc.documentElement.getAttribute('data-k-desktop') !== '1' || !root.navigator.sendBeacon) return;
      var rec = { to: root.location.pathname, came_from: from, vt: p.vt, inplace: true,
        fetch_ms: Math.round(p.t1 - p.t0), swap_ms: Math.round(navNow() - p.t2), hidden: doc.hidden };
      root.navigator.sendBeacon('/api/diag/page', new Blob([JSON.stringify(rec)], { type: 'application/json' }));
    } catch (e) { /* diagnostics never get in the way */ }
  }

  /* D-UI-947: a reply that is not a Kestrel page (a bare 404, a JSON answer, a file) is loaded
     the classic way, and that document does not opt in to the cross-document cross-fade
     (components.css @view-transition). Chromium with RenderDocument (stock Chrome) then starts
     the transition from this page and skips it in the new one, whose promise rejects there with
     "Transition was skipped": an uncaught rejection in a document that runs none of our script,
     so the D-UI-872 pageswap catch cannot reach it. So this page skips the transition itself
     when it hands over to that one address (pageswap below; the rejections then land here,
     where k-head.js catches them). Only that load: the address is kept for the load it was set
     for, and any other load, a Kestrel page by a data-k-reload link or a form included, keeps
     its fade. A download leaves this page in place and never swaps; the address it leaves set
     can only match another load of that same file. */
  var navNoFadeTo = '';
  function navBare(href) {
    try { var u = new URL(href, root.location.href); u.hash = ''; return u.href; }
    catch (e) { return ''; }
  }
  function navNoCrossFade(href) { navNoFadeTo = navBare(href); }
  // The one decision: does handing over to this address skip the cross-fade? The pageswap
  // listener asks it, and so do the tests, which need the answer also in a browser that runs
  // no cross-document transition at all (Playwright's default flags, D-TEST-898).
  function navSkipsFade(href) { return !!navNoFadeTo && navBare(href) === navNoFadeTo; }
  if (root.addEventListener) {
    root.addEventListener('pageswap', function (e) {
      var vt = e.viewTransition;
      var act = e.activation && e.activation.entry;
      if (!vt || !act || !navSkipsFade(act.url)) return;
      navNoFadeTo = '';
      vt.skipTransition();
    });
  }

  /* navigate(url, {pop, replace, guarded}): the one way to another page. */
  function navigate(href, opts) {
    opts = opts || {};
    var url;
    try { url = new URL(href, root.location.href); } catch (e) { return Promise.resolve(false); }
    var classic = function (to) {
      if (opts.pop) root.location.replace(to); else root.location.assign(to);
      return false;
    };
    if (!navOn() || url.origin !== root.location.origin) return Promise.resolve(classic(url.href));
    if (!opts.pop && !opts.guarded && root.kLeaveGuard && !root.kLeaveGuard()) {
      navSettle(true);
      return Promise.resolve(false);
    }
    if (nav.ctl) nav.ctl.abort();
    if (!opts.pop) nav.leaving = false;
    // KUI.go to the page on screen (a toast's link) shows it again in the same entry.
    if (opts.replace === undefined && !opts.pop) {
      opts.replace = navKey(url.href) === navKey(root.location.href);
    }
    var ctl = nav.ctl = new AbortController();
    var p = { seq: ++nav.seq, t0: navNow() };
    doc.documentElement.classList.add('k-going');
    // The page on screen is about to be left: a save it was holding back goes out now, before
    // the next page is read (Sources' switch).
    try { doc.dispatchEvent(new CustomEvent('k-page-leave', { detail: { url: url.href } })); }
    catch (e) { report(e); }
    return root.fetch(url.href, { headers: { Accept: 'text/html' }, credentials: 'same-origin',
                                  signal: ctl.signal })
      .then(function (r) {
        var final = new URL(r.url || url.href);
        final.hash = url.hash;  // a redirect keeps the link's #section
        if (final.origin !== root.location.origin ||
            !/text\/html/i.test(r.headers.get('content-type') || '')) {
          ctl.abort();  // a file or another site: not read here, the classic way gets it
          var f = navFallback(final.href);
          f.kNavFile = true;
          throw f;
        }
        return r.text().then(function (text) { return { text: text, url: final }; });
      })
      .then(function (res) {
        if (p.seq !== nav.seq) return false;
        p.t1 = navNow();
        var prep = navPrepare(res, opts);
        if (!prep) {
          var nf = navFallback(res.url.href);
          nf.kNotPage = !!res.notPage;
          throw nf;
        }
        Object.keys(prep).forEach(function (k) { p[k] = prep[k]; });
        var timer = 0;
        var late = new Promise(function (ok, bad) {
          timer = root.setTimeout(function () { bad(navFallback(res.url.href)); }, 8000);
        });
        return Promise.race([Promise.all([p.css.ready, navLoad(p.js.concat(p.body), res.url.href)]), late]).then(function () {
          root.clearTimeout(timer);
          if (p.seq !== nav.seq) return false;
          if (p.js.length && !pageDefs[p.name]) throw navFallback(res.url.href);
          // Edited while it loaded: the guard has the last word.
          if (!opts.pop && root.kLeaveGuard && !root.kLeaveGuard()) {
            nav.ctl = null;
            navSettle(true);
            return false;
          }
          navCommit(p);
          return true;
        }, function (err) { root.clearTimeout(timer); throw err; });
      })
      .catch(function (err) {
        if (p.seq !== nav.seq || (err && err.name === 'AbortError')) return false;
        nav.ctl = null;
        nav.leaving = false;
        if (err && err.kNavFile) navSettle(true);  // a download: this page stays
        else if (!opts.pop && root.kLeaveGuard && !root.kLeaveGuard()) { navSettle(true); return false; }
        var to = err && err.kNavUrl ? err.kNavUrl : url.href;
        if (err && (err.kNotPage || err.kNavFile)) navNoCrossFade(to);
        return classic(to);
      });
  }
  // KUI.go(url): what a page script calls instead of location.href = url.
  function navGo(href, opts) {
    if (navOn()) return navigate(href, opts);
    root.location.assign(href);
    return Promise.resolve(false);
  }
  function navClick(e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a || !navOn()) return;
    if ((a.target && a.target !== '_self') || a.hasAttribute('download') || a.closest('[data-k-reload]')) return;
    for (var i = 0; i < NAV_HX.length; i++) {
      if (a.hasAttribute(NAV_HX[i]) || a.hasAttribute('data-' + NAV_HX[i])) return;
    }
    var raw = a.getAttribute('href') || '';
    if (!raw || raw === '#' || (/^[a-z][a-z0-9+.-]*:/i.test(raw) && !/^https?:/i.test(raw))) return;
    var url;
    try { url = new URL(a.href, root.location.href); } catch (err) { return; }
    if (url.origin !== root.location.origin || !navPage(url)) return;
    var same = navKey(url.href) === navKey(root.location.href);
    if (same && url.hash) {  // a jump within this page
      nav.at[nav.idx] = root.scrollY || 0;
      if (url.hash === root.location.hash) {
        // The browser would replace the entry with one that has no state; scroll instead.
        var t = doc.getElementById(decodeURIComponent(url.hash.slice(1)));
        if (t && t.scrollIntoView) { e.preventDefault(); t.scrollIntoView(); }
      }
      return;
    }
    e.preventDefault();
    navigate(url.href, { replace: same });
  }
  function navStart() {
    if (!doc || !root.fetch || !root.DOMParser || !root.history || !root.history.pushState ||
        !root.AbortController || !root.Promise) return;
    if (doc.documentElement.getAttribute('data-k-nav') !== '1') return;
    nav.armed = true;
    navWrap();
    doc.addEventListener('click', navClick);
    root.addEventListener('popstate', navPop);
    root.addEventListener('hashchange', navHash);
  }

  /* -------------------------------------------------------------------------- init */
  function init(scope) {
    if (!doc) return;
    topTips();  // an out-of-band swap (the avatar) can bring a native title back
    if (root.KSceneBand) root.KSceneBand.renderAll(scope || doc);
    sweepStale();  // a swapped-out overlay must not hold the page
    syncScrim();
  }

  var KUI = {
    setTheme: setTheme, setScheme: setScheme, applyStored: applyStored,
    toast: toast, dismissToasts: dismissToasts, answerCode: answerCode, send: send, reduced: reduced,
    openFlyout: function (r, o) { return open('flyout', r, o); },
    closeFlyout: function () { closeKind('flyout'); },
    openSlideOver: function (r, o) { return open('slideover', r, o); },
    closeSlideOver: function () { closeKind('slideover'); },
    openModal: function (r, o) { return open('modal', r, o); },
    closeModal: function () { closeKind('modal'); },
    closeOverlay: function (el) { stack.filter(function (o) { return o.el === el; }).forEach(close); },
    closeAll: closeAll,
    setText: setText, foldOut: foldOut, arrive: arrive, prepend: prepend, moveTo: moveTo,
    init: init, SCHEMES: SCHEMES.slice(), THEMES: THEMES.slice(),
    frame: { init: frameInit, wire: wireFrame, state: frameState, closing: closingScreen, edgeAt: edgeAt },
    saved: saved, fadeOut: fadeOut, fold: fold, ink: ink, inkPos: inkPos, paneIn: paneIn, cue: cue,
    page: page, go: navGo, navigate: navigate, skipsFade: navSkipsFade
  };
  root.KUI = KUI;
  if (typeof module !== 'undefined' && module.exports) module.exports = KUI;

  /* Ask-first send buttons (D-UI-240). A button marked data-consent-send stays at full strength.
     Pressed while its panel's box (data-consent-box) is unticked, it sends nothing: the hint
     beside the box fades in and focus moves to the box. Ticking clears the hint. The server
     refuses an unconfirmed post as well, whatever this does. Runs in the capture phase, so the
     htmx request, the form submit and a modal close never see the press. */
  function consentBoxFor(btn) {
    // Only the button's own panel counts: its form, an element marked data-consent-scope, or the
    // dialog it sits in, whichever is nearest. A neighbouring panel's box is never borrowed.
    var scope = btn.closest('form, [data-consent-scope], [role="dialog"], dialog');
    return scope ? scope.querySelector('[data-consent-box]') : null;
  }
  // A box needed only for some picks (data-consent-field) is needed when that form field equals
  // the box's own value, or starts with data-consent-prefix. Absent: always needed.
  function consentNeeded(box) {
    var name = box.getAttribute('data-consent-field');
    if (!name) return true;
    var form = box.closest('form');
    var el = form && form.elements ? form.elements[name] : null;
    // Two controls with one name (a picker's disabled <select> and its enabled hidden input)
    // come back as a list: the enabled one is what the form sends.
    if (el && !el.tagName && el.length !== undefined) {
      el = Array.prototype.filter.call(el, function (x) { return !x.disabled; })[0] || null;
    }
    if (!el || el.disabled) return false;
    var v = String(el.value || '');
    var prefix = box.getAttribute('data-consent-prefix');
    return prefix !== null ? (v !== '' && v.indexOf(prefix) === 0) : v === box.value;
  }
  function consentHint(box) {
    var row = box.closest('[data-consent-row]');
    return row ? row.querySelector('[data-consent-hint]') : null;
  }
  function onConsentClick(e) {
    var t = e.target, btn = t && t.closest ? t.closest('[data-consent-send]') : null;
    if (!btn) return;
    var box = consentBoxFor(btn);
    if (!box || box.checked || box.disabled || box.closest('[hidden]') || !consentNeeded(box)) return;
    e.preventDefault(); e.stopPropagation();
    var hint = consentHint(box);
    if (hint) { hint.classList.remove('is-on'); void hint.offsetWidth; hint.classList.add('is-on'); }
    box.focus();
  }
  function onConsentChange(e) {
    var t = e.target;
    if (!t || !t.matches || !t.matches('[data-consent-box]') || !t.checked) return;
    var hint = consentHint(t);
    if (hint) {
      // Fade out from where it is: the class's animation holds opacity at 1 and a transition
      // does not start from an animated value, so pin the value for one style change first.
      var o = getComputedStyle(hint).opacity;
      hint.style.opacity = o;
      hint.classList.remove('is-on');
      void hint.offsetWidth;
      hint.style.opacity = '';
    }
  }

  if (doc && doc.addEventListener) {
    doc.addEventListener('click', onConsentClick, true);
    doc.addEventListener('change', onConsentChange);
    doc.addEventListener('click', function (e) { if (!onFrameClick(e) && !onFoldClick(e)) onClick(e); });
    // In-place navigation (D-UI-210): its popstate listener goes in now, ahead of htmx's.
    navStart();
    doc.addEventListener('mousedown', onFrameDown, true);  // first, before any drag region
    doc.addEventListener('dblclick', onFrameDbl);
    doc.addEventListener('mousemove', onFrameMove);
    doc.addEventListener('mouseup', onFrameUp);
    root.addEventListener('pywebviewready', frameInit);
    doc.addEventListener('keydown', onKey);
    doc.addEventListener('pointerdown', onOutside, true);
    doc.addEventListener('k-toast', function (e) {
      var d = e.detail || {};
      toast(d.message || d.value || '', d);
    });
    doc.addEventListener('htmx:beforeRequest', redeliverWhenDetached);
    // A setting changed while a run is working: the run keeps what it was confirmed on, with a
    // Stop button (the toast's action button posts to /runs/stop).
    doc.addEventListener('k-run-notice', function (e) {
      var d = e.detail || {};
      toast(d.message || d.value || '', d);
    });
    // htmx swaps new markup in: look at it again (scene bands, centered panels).
    // htmx:load fires for the swapped content (and once for the page); afterSwap would run twice.
    doc.addEventListener('htmx:load', function (e) { init(e.target); });
    // Swapped-in content never replays the page's arrival (components.css, data-k-late). Set
    // synchronously after the swap, before the browser styles the new nodes.
    doc.addEventListener('htmx:afterSwap', function (e) {
      var t = e.detail && e.detail.target;
      if (!t || !t.querySelectorAll) return;
      if (t.classList && t.classList.contains('k-rise')) t.setAttribute('data-k-late', '');
      Array.prototype.forEach.call(t.querySelectorAll('.k-rise'), function (n) {
        n.setAttribute('data-k-late', '');
      });
    });
    var ready = function () {
      applyStored(); motionTargets(); topTips(); init(doc); frameInit();
      watchDialogs();
      if (doc.querySelector('.k-main')) {
        cue(null);
        var nav = doc.querySelector('.side .mainnav');
        if (nav) cue(nav);  // a short window scrolls the menu above the status readout
        cueWatch();  // content that loads in later changes the length: observed, not polled
      }
      doc.documentElement.dataset.kuiReady = '1';  // tests wait on this, not on a sleep
    };
    if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', ready); else ready();
  }
})(typeof window !== 'undefined' ? window : globalThis);
