/* Tailor resume (D-UI-120): the behavior HTMX does not give the page.
   The preview as one true-size Letter page, scaled and never re-flowed, patched in place when a
   line changes (no frame reload, no flash); hover links between a printed line, its card, what
   the role asks for and the posting, done by toggling attributes in place; the page-count guard;
   the confirm for a line that still needs a pick; and the toasts with Undo. Everything is
   delegated on the document, so it keeps working after a part is swapped. The page runs on the
   lifecycle (KUI.page, D-UI-210): this file only defines it, and mount starts every listener,
   timer and observer through its context, so leaving stops all of them and coming back starts
   one set. User-facing strings here are the guard's two sentences, the confirm's wording and the
   Undo answers. */
(function (root) {
  'use strict';
  function reduced() {
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }
  function smooth() { return reduced() ? 'auto' : 'smooth'; }
  var doc = root.document;
  if (!doc || !root.KUI || !root.KUI.page) return;

  var PAGE_W = 816;   // a Letter page at 96 dpi: the width the document is laid out at
  var PAGE_H = 1056;
  // Per visit: mount starts each of these afresh. cx is the mounted page's context (KUI.page).
  var zoom = 0;       // steps away from "Fit"
  var tab = 'prev';
  var openCards = {}; // cards the operator opened, kept across a swap
  var hlId = null;
  var gate = null;    // what the confirm is for: { kind: 'download' | 'use', href, n }
  var cx = null;
  var bound = { d: null, offs: [] };  // the preview frame's document and the listeners it holds

  function $(sel, scope) { return (scope || doc).querySelector(sel); }
  function $$(sel, scope) { return Array.prototype.slice.call((scope || doc).querySelectorAll(sel)); }
  function q(v) { return String(v).replace(/\\/g, '\\\\').replace(/"/g, '\\"'); }
  function frameDoc(frame) {
    try { return frame && frame.contentDocument && frame.contentDocument.body ? frame.contentDocument : null; }
    catch (err) { return null; }
  }
  function toast(msg, opts) { if (root.KUI && root.KUI.toast) return root.KUI.toast(msg, opts); return null; }
  function pageEl() { return $('.tl-page'); }
  /* A server message is shown only when the server sent it as text/plain, and only ever through
     textContent in the toast; HTML responses never reach a toast. */
  function plain(text, type) {
    if (String(type || '').toLowerCase().indexOf('text/plain') !== 0) return '';
    return String(text || '').trim();
  }

  /* ------------------------------------------------------------------ the scaled preview */
  function fit(page) {
    if (!page) return;
    var scale = $('[data-tl-scale]', page);
    var frame = $('iframe', page);
    if (!scale || !frame) return;
    var width = page.clientWidth || PAGE_W;
    var k = Math.min(1, width / PAGE_W);
    var inModal = !!page.closest('.k-modal');
    if (!inModal && zoom) k = Math.max(0.5, Math.min(1.3, k + zoom * 0.1));
    var h = PAGE_H;
    var d = frameDoc(frame);
    // Measure from one page tall, so a shorter document can shrink the frame again.
    if (d && d.documentElement) {
      frame.style.height = PAGE_H + 'px';
      h = Math.max(PAGE_H, d.documentElement.scrollHeight);
    }
    frame.style.height = h + 'px';
    var off = Math.max(0, (width - PAGE_W * k) / 2);
    scale.style.transform = 'translateX(' + off + 'px) scale(' + k + ')';
    // The box's height has room for its own border, capped or not: the whole page fits when it
    // can, with nothing left to scroll (a page drawn at 1114.58 px in a box that counted its
    // border inside its height overflowed its content by the border and scrolled 2 px).
    var edge = 2 * page.clientTop;
    var box = Math.ceil(h * k) + edge;
    page.style.height = box + 'px';
    // A transform does not change the room an element takes, so the box would count the page at
    // full size and, where it scrolls, run on into empty space past the last line. The margin
    // makes the page take the height it is drawn at.
    scale.style.marginBottom = box - edge - h + 'px';
    page.style.overflowX = k * PAGE_W > width + 1 ? 'auto' : 'hidden';
    if (!inModal) {
      var zl = $('#tl-zl');
      if (zl) zl.textContent = zoom ? Math.round(k * 100) + '%' : 'Fit';
    }
    page.setAttribute('data-tl-k', k.toFixed(4));
    markScroll(page);
  }
  /* The preview box is a keyboard scroll region only while it scrolls (a wide window caps it):
     a tab stop with a name when part of the document waits below the box, no dead stop when it
     all shows. The name is the frame's own word. */
  function markScroll(page) {
    var oy = root.getComputedStyle(page).overflowY;
    var on = (oy === 'auto' || oy === 'scroll') && page.scrollHeight > page.clientHeight + 1;
    if (on) {
      page.tabIndex = 0;
      page.setAttribute('role', 'region');
      page.setAttribute('aria-label', 'Preview');
    } else {
      page.removeAttribute('tabindex');
      page.removeAttribute('role');
      page.removeAttribute('aria-label');
    }
  }
  function fitAll() { $$('[data-tl-page]').forEach(fit); }

  /* A page count from the preview: the frame's height against the printable height of a page.
     The saved count is the PDF's own, so it is only replaced once the picks have changed since
     (data-stale) or none was saved. */
  function estimatePages(d) {
    var narrow = d.body.getAttribute('data-margins') === 'narrow';
    var pad = (narrow ? 0.35 : 0.5) * 96 * 2;
    var h = d.documentElement.scrollHeight;
    return Math.max(1, Math.ceil((h - pad - 1) / (PAGE_H - pad)));
  }
  function updateGuard() {
    var g = $('#tl-guard');
    var d = frameDoc($('#tl-frame'));
    if (!g || !d) return;
    if (g.getAttribute('data-stale') !== '1' && g.getAttribute('data-saved') !== '') return;
    var n = estimatePages(d);
    var limit = parseInt(g.getAttribute('data-limit'), 10) || 1;
    var over = n > limit;
    g.classList.toggle('is-over', over);
    g.classList.toggle('is-ok', !over);
    var ok = $('.tl-pgw__ok', g), bad = $('.tl-pgw__over', g);
    if (ok) ok.hidden = over;
    if (bad) bad.hidden = !over;
    var okText = $('[data-tl-pgok]', g), badText = $('[data-tl-pgover]', g);
    if (okText) okText.textContent = 'Fits on ' + n + (n === 1 ? ' page.' : ' pages.');
    if (badText) badText.textContent = 'Runs to ' + n + ' pages. Your limit is ' + limit + '.';
  }

  /* --------------------------------------------------------------- hover links, in place */
  function mark(scopeDoc, sel, attr, on) {
    if (!scopeDoc) return;
    Array.prototype.forEach.call(scopeDoc.querySelectorAll(sel), function (el) {
      if (on) el.setAttribute(attr, ''); else el.removeAttribute(attr);
    });
  }
  function applyHl(id, on) {
    if (!id) return;
    var s = q(id);
    mark(frameDoc($('#tl-frame')), '[data-slot="' + s + '"]', 'data-hl', on);
    mark(doc, '.tl-slot[data-slot="' + s + '"]', 'data-hot', on);
    mark(doc, '.tl-req[data-req="' + s + '"], .tl-pq[data-req="' + s + '"]', 'data-hl', on);
  }
  function setHl(id) {
    id = id || null;
    if (id === hlId) return;
    if (hlId) applyHl(hlId, false);
    hlId = id;
    if (hlId) applyHl(hlId, true);
  }
  function onOver(e) {
    var t = e.target.closest ? e.target.closest('.tl-slot[data-slot], .tl-req[data-req], .tl-pq[data-req]') : null;
    setHl(t ? (t.getAttribute('data-slot') || t.getAttribute('data-req')) : null);
  }
  function onLeave() { setHl(null); }

  /* A line in the preview links back to its card and to what it answers. The frame's document is
     a new one whenever the preview is rebuilt, so the listeners on the one it had are released
     as the new one is bound. */
  function onFrameOver(e) {
    var t = e.target.closest ? e.target.closest('[data-slot]') : null;
    setHl(t ? t.getAttribute('data-slot') : null);
  }
  function bindFrame(frame) {
    var d = frameDoc(frame);
    if (!d || bound.d === d) return;
    bound.offs.forEach(function (off) { off(); });
    bound = { d: d, offs: [cx.on(d, 'mouseover', onFrameOver), cx.on(d, 'mouseleave', onLeave)] };
  }

  /* ------------------------------------------------- the frame patched without a reload */
  function textsBySlot(d) {
    var out = {};
    Array.prototype.forEach.call(d.querySelectorAll('[data-slot]'), function (el) {
      out[el.getAttribute('data-slot')] = (out[el.getAttribute('data-slot')] || '') + el.textContent;
    });
    return out;
  }
  function applySrc() {
    var src = $('#tl-src');
    var frame = $('#tl-frame');
    if (!src || !frame || !src.value) return;
    var d = frameDoc(frame);
    if (!d) { frame.srcdoc = src.value; return; }
    var next = new root.DOMParser().parseFromString(src.value, 'text/html');
    // The document's stylesheets are links to the app's copy of its print styles (D-SEC-59:
    // the frame has the page's policy, which refuses a <style>). A changed sheet loads beside
    // the old one, which goes only once the new one applies, so the page never paints bare.
    var olds = d.head.querySelectorAll('link[rel="stylesheet"]');
    var news = next.head.querySelectorAll('link[rel="stylesheet"]');
    if (olds.length !== news.length) { frame.srcdoc = src.value; return; }
    Array.prototype.forEach.call(news, function (s, i) {
      var href = s.getAttribute('href');
      if (olds[i].getAttribute('href') === href) return;
      var fresh = d.createElement('link');
      fresh.rel = 'stylesheet';
      fresh.href = href;
      var old = olds[i];
      fresh.addEventListener('load', function () { old.remove(); });
      fresh.addEventListener('error', function () { old.remove(); });
      old.after(fresh);
    });
    var before = textsBySlot(d);
    Array.prototype.slice.call(d.body.attributes).forEach(function (a) { d.body.removeAttribute(a.name); });
    Array.prototype.forEach.call(next.body.attributes, function (a) { d.body.setAttribute(a.name, a.value); });
    d.body.innerHTML = next.body.innerHTML;
    var flash = src.getAttribute('data-flash') || '';
    var after = textsBySlot(d);
    Array.prototype.forEach.call(d.querySelectorAll('[data-slot]'), function (el) {
      var key = el.getAttribute('data-slot');
      if (before[key] !== after[key] || key === flash) el.classList.add('tl-flash');
    });
    if (hlId) applyHl(hlId, true);
    fit($('[data-tl-page]'));
    updateGuard();
  }

  /* ------------------------------------------------------------ tabs, cards, small toggles */
  function applyTab() {
    $$('[data-tl-tab]').forEach(function (b) {
      var on = b.getAttribute('data-tl-tab') === tab;
      b.classList.toggle('is-on', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    var pane = $('[data-tl-previewpane]'), chg = $('#tl-chg');
    if (pane) pane.hidden = tab !== 'prev';
    if (chg) chg.hidden = tab !== 'chg';
    var z = $$('[data-tl-zoom], [data-tl-enlarge], #tl-zl');
    z.forEach(function (el) { el.hidden = tab !== 'prev'; });
  }
  function restoreCards() {
    Object.keys(openCards).forEach(function (k) {
      var c = $('.tl-slot[data-slot="' + q(k) + '"]');
      if (c) {
        c.classList.add('is-open');
        var b = $('[data-tl-more]', c);
        if (b) b.setAttribute('aria-expanded', 'true');
      }
    });
  }
  function showMe() {
    var el = $('.tl-slot.is-err');
    if (!el) return;
    el.classList.add('is-open');
    el.scrollIntoView({ behavior: smooth(), block: 'center' });
    if (el.animate && !reduced()) el.animate([{ transform: 'translateX(-6px)' }, { transform: 'translateX(6px)' }, { transform: 'none' }], { duration: 350, delay: 300 });
    var f = $('input[type="radio"]', el);
    if (f) cx.after(450, function () { f.focus({ preventScroll: true }); });
  }

  /* ----------------------------------------------------------- the confirm for open picks */
  function gateText(g) {
    var n = g.n;
    var title = n + (n === 1 ? ' line still needs your pick.' : ' lines still need your pick.');
    var verb = g.kind === 'download' ? 'Download anyway?' : 'Use it anyway?';
    return {
      title: title,
      body: 'Kestrel used your first wording there. ' + verb,
      anyway: g.kind === 'download' ? 'Download anyway' : 'Use anyway'
    };
  }
  function openGate(btn, kind) {
    var n = parseInt(btn.getAttribute('data-needs'), 10) || 0;
    gate = { kind: kind, href: btn.getAttribute('href') || '', n: n };
    var t = gateText(gate);
    var m = $('#tl-gate');
    if (!m) return;
    $('[data-tl-gate-title]', m).textContent = t.title;
    $('[data-tl-gate-body]', m).textContent = t.body;
    $('[data-tl-anyway]', m).textContent = t.anyway;
    if (root.KUI) root.KUI.openModal(m);
    var c = $('[data-tl-choose]', m);
    if (c) cx.after(60, function () { c.focus(); });
  }
  /* The PDF is fetched, so an error (no browser to make it, a missing file) is a message on this
     page and never replaces the app with an error line or saves it as a resume. */
  function saveFrom(url, name) {
    if (!root.fetch) return;  // every supported webview has fetch
    root.fetch(url, { credentials: 'same-origin' }).then(function (r) {
      if (!r.ok) {
        return r.text().then(function (t) {
          toast(plain(t, r.headers.get('Content-Type')).slice(0, 200) || 'Could not make the PDF.');
        });
      }
      return r.blob().then(function (blob) {
        var a = doc.createElement('a');
        a.href = root.URL.createObjectURL(blob);
        a.download = name || 'resume.pdf';
        doc.body.appendChild(a);
        a.click();
        // The download's own cleanup: it runs even if the page was left meanwhile, so it is not
        // the page's timer.
        root.setTimeout(function () { root.URL.revokeObjectURL(a.href); a.parentNode.removeChild(a); }, 1000);
      });
    }).catch(function () { toast('Could not make the PDF.'); });
  }
  function onGateClick(e) {
    var dl = e.target.closest ? e.target.closest('[data-tl-gate="download"]') : null;
    if (dl && !(parseInt(dl.getAttribute('data-needs'), 10) > 0)) {
      e.preventDefault();
      saveFrom(dl.getAttribute('href'), dl.getAttribute('data-name'));
      return;
    }
    var b = e.target.closest ? e.target.closest('[data-tl-gate]') : null;
    if (!b || !(parseInt(b.getAttribute('data-needs'), 10) > 0)) return;
    e.preventDefault();
    e.stopPropagation();
    openGate(b, b.getAttribute('data-tl-gate'));
  }

  function currentRender() { var p = pageEl(); return p ? p.getAttribute('data-render') : ''; }
  function goAnyway() {
    if (!gate) return;
    var id = currentRender();
    if (root.KUI) root.KUI.closeModal();
    if (gate.kind === 'download') {
      var nm = $('#tl-dl');
      saveFrom('/renders/' + id + '/download?anyway=1', nm ? nm.getAttribute('data-name') : '');
    } else if (root.htmx) {
      root.htmx.ajax('POST', '/renders/' + id + '/attach', { target: '#tl-head', swap: 'none', values: { anyway: '1' } });
    }
    gate = null;
  }
  function chooseNow() {
    gate = null;
    cx.after(200, showMe);
  }

  /* ----------------------------------------------------------------------- enlarge */
  function enlarge() {
    var frame = $('#tl-frame');
    var d = frameDoc(frame);
    var body = $('[data-tl-zoom-body]');
    if (!body || !d) return;
    mark(d, '[data-hl]', 'data-hl', false);
    var html = '<!doctype html>' + d.documentElement.outerHTML;
    body.innerHTML = '';
    var page = doc.createElement('div');
    page.className = 'tl-pwrap';
    page.setAttribute('data-tl-page', '');
    var scale = doc.createElement('div');
    scale.className = 'tl-pscale';
    scale.setAttribute('data-tl-scale', '');
    var f = doc.createElement('iframe');
    f.className = 'tl-frame';
    f.title = 'Preview, full size';
    f.addEventListener('load', function () { fit(page); });
    f.srcdoc = html;
    scale.appendChild(f);
    page.appendChild(scale);
    body.appendChild(page);
    if (root.KUI) root.KUI.openModal('#tl-zoom');
    root.requestAnimationFrame(function () { fit(page); });
    cx.after(400, function () { fit(page); });
  }

  /* ------------------------------------------------------------------- click delegation */
  function onClick(e) {
    var t = e.target;
    if (!t.closest) return;
    var n;
    if ((n = t.closest('[data-tl-more]'))) {
      var card = n.closest('.tl-slot');
      var on = card.classList.toggle('is-open');
      n.setAttribute('aria-expanded', on ? 'true' : 'false');
      var key = card.getAttribute('data-slot');
      if (on) openCards[key] = true; else delete openCards[key];
      return;
    }
    if ((n = t.closest('[data-tl-tab]'))) { tab = n.getAttribute('data-tl-tab'); applyTab(); fitAll(); return; }
    if ((n = t.closest('[data-tl-zoom]'))) {
      zoom = Math.max(-5, Math.min(8, zoom + parseInt(n.getAttribute('data-tl-zoom'), 10)));
      fitAll();
      return;
    }
    if ((n = t.closest('[data-tl-enlarge]'))) { enlarge(); return; }
    if ((n = t.closest('.tl-pwrap')) && !n.closest('.k-modal') && !t.closest('a, button')) { enlarge(); return; }
    if (t.closest('[data-tl-show]')) { showMe(); return; }
    if ((n = t.closest('[data-tl-details]'))) {
      var m = $('#tl-model');
      if (m) {
        m.hidden = !m.hidden;
        n.textContent = m.hidden ? 'Show details' : 'Hide details';
        n.setAttribute('aria-expanded', m.hidden ? 'false' : 'true');
      }
      return;
    }
    if ((n = t.closest('[data-tl-look]'))) {
      var form = $('#tl-look-form');
      var input = form && form.querySelector('input[name="' + n.getAttribute('data-tl-look') + '"]');
      if (!input || input.value === n.value) return;
      input.value = n.value;
      if (root.htmx) root.htmx.trigger(form, 'tl-look');
      return;
    }
    if (t.closest('[data-tl-anyway]')) { goAnyway(); return; }
    if (t.closest('[data-tl-choose]')) { chooseNow(); return; }
    if ((n = t.closest('[data-tl-sug-edit]'))) { slEdit(n.closest('.tl-sug__row'), true); return; }
    if ((n = t.closest('[data-tl-sug-cancel]'))) { slEdit(n.closest('.tl-sug__row'), false); }
  }

  /* Suggested lines from stories (issue 242): Edit opens the line's text box in place; Use this line
     posts it, Cancel puts the buttons back. Nothing reaches the resume until it is used. */
  function slEdit(row, on) {
    if (!row) return;
    var form = row.querySelector('[data-tl-sug-form]'), acts = row.querySelector('[data-tl-sug-acts]');
    if (!form || !acts) return;
    form.hidden = !on; acts.hidden = on;
    var shown = on ? form : acts;
    if (shown.animate && !reduced()) {
      shown.animate([{ opacity: 0, transform: 'translateY(-3px)' }, { opacity: 1, transform: 'none' }],
        { duration: 180, easing: 'cubic-bezier(.22,.8,.3,1)' });
    }
    if (on) { var ta = form.querySelector('textarea'); if (ta) ta.focus(); }
    else { var b = row.querySelector('[data-tl-sug-edit]'); if (b) b.focus(); }
  }

  /* ------------------------------------------------------------------ toasts and Undo */
  function refresh() {
    if (!root.htmx || !$('#tl-body')) return;
    root.htmx.ajax('GET', root.location.pathname + root.location.search, { target: '#tl-body', swap: 'innerHTML' });
  }
  function onToast(e) {
    var d = e.detail || {};
    var msg = d.message || d.value || '';
    var url = d.undoUrl;
    var opts = {};
    if (url) {
      // The Undo outlives the page (a toast does), so its request is not tied to the page's
      // signal. It reloads the body only while the person is still on the page that raised it.
      var at = root.location.pathname + root.location.search;
      opts.undo = function () {
        if (!root.fetch) return;
        root.fetch(url, { method: 'POST', credentials: 'same-origin' })
          .then(function (r) { return r.text(); })
          .then(function (txt) {
            if (/data-ok="0"/.test(txt)) toast('This can no longer be undone.');
            if (root.location.pathname + root.location.search === at) refresh();
          })
          .catch(function () { toast('This can no longer be undone.'); });
      };
    }
    toast(msg, opts);
  }

  /* ------------------------------------------------------------------ htmx hooks */
  function onOobSwap(e) {
    var t = e.detail && e.detail.target;
    if (t && t.id === 'tl-src') applySrc();
  }
  function onAfterSwap(e) {
    var t = e.target;
    if (t && t.id === 'tl-dialog') {
      var dlg = $('.k-modal', t);
      if (dlg && root.KUI) root.KUI.openModal(dlg);
    }
  }
  function onAfterRequest(e) {
    var el = e.detail && e.detail.elt;
    if (el && el.hasAttribute && el.hasAttribute('data-tl-pickform') && root.KUI) root.KUI.closeModal();
  }
  function onAfterSettle() {
    applyTab();
    restoreCards();
    var frame = $('#tl-frame');
    if (frame) bindFrame(frame);
    fitAll();
    updateGuard();
  }
  function onResponseError(e) {
    var xhr = e.detail && e.detail.xhr;
    var path = String((e.detail && e.detail.pathInfo && e.detail.pathInfo.requestPath) || '');
    if (path.indexOf('/renders/') !== 0 || !xhr) return;
    var text = plain(xhr.responseText, xhr.getResponseHeader('Content-Type'));
    if (text && text.length < 240) { e.detail.kHandled = true; toast(text); }
  }

  function onFrameLoad(e) {
    var f = e.target;
    if (!f || f.id !== 'tl-frame') return;
    bindFrame(f);
    fitAll();
    updateGuard();
  }

  function init() {
    applyTab();
    var frame = $('#tl-frame');
    if (frame) {
      bindFrame(frame);
      if (frameDoc(frame) && frameDoc(frame).readyState === 'complete') { fitAll(); updateGuard(); }
    }
    fitAll();
    cx.on(root, 'resize', fitAll);
    if (root.ResizeObserver) {
      var wrap = $('.tl-wrap');
      if (wrap) cx.observe(new root.ResizeObserver(fitAll)).observe(wrap);
    }
  }

  root.KUI.page.define('tailor', {
    mount: function (main, ctx) {
      cx = ctx;
      zoom = 0; tab = 'prev'; openCards = {}; hlId = null; gate = null;
      bound = { d: null, offs: [] };
      ctx.on(doc, 'mouseover', onOver);
      ctx.on(doc, 'mouseleave', onLeave);
      ctx.on(doc, 'click', onGateClick, true);
      ctx.on(doc, 'click', onClick);
      ctx.on(doc, 'tl-toast', onToast);
      ctx.on(doc, 'htmx:oobAfterSwap', onOobSwap);
      ctx.on(doc, 'htmx:afterSwap', onAfterSwap);
      ctx.on(doc, 'htmx:afterRequest', onAfterRequest);
      ctx.on(doc, 'htmx:afterSettle', onAfterSettle);
      ctx.on(doc, 'htmx:responseError', onResponseError);
      ctx.on(doc, 'load', onFrameLoad, true);
      init();
    }
  });
})(window);
