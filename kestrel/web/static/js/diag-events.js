/* Local diagnostics events (D-DIAG-702): short codes and numbers only, posted to this computer's
   own server, which writes them to kestrel.log. No page text, input values, DOM text, error
   messages, file paths or addresses leave this file: the server keeps a value only when it is in
   its own closed list and writes the word "other" for anything else. */
(function () {
  'use strict';
  var sent = 0;
  var meta = document.querySelector('meta[name="kestrel-diag"]');
  var token = meta ? meta.getAttribute('content') || '' : '';
  function post(name, fields) {
    if (sent >= 60 || !token) return;
    sent += 1;
    try {
      fetch('/api/ui-event', {
        method: 'POST', keepalive: true,
        headers: { 'Content-Type': 'application/json', 'X-Kestrel-Diag': token },
        body: JSON.stringify({ name: name, fields: fields || {} })
      }).catch(function () {});
    } catch (e) { /* a diagnostic never breaks the page */ }
  }
  function errorCode(err, text) {
    var n = err && err.name;
    if (n === 'TypeError' && /fetch|network|load failed/i.test(String((err && err.message) || text || ''))) {
      return 'NetworkError';
    }
    return ['TypeError', 'ReferenceError', 'SyntaxError', 'RangeError'].indexOf(n) >= 0 ? n : 'other';
  }
  function baseName(src) {
    var s = String(src || '').split('?')[0].split('#')[0];
    return s.slice(s.lastIndexOf('/') + 1);
  }
  function pathOf(detail) {
    try { return String((detail && detail.pathInfo && detail.pathInfo.requestPath) || ''); } catch (e) { return ''; }
  }
  function dlgId(el) { return (el && el.getAttribute && el.getAttribute('data-testid')) || ''; }
  window.KDiag = { event: post };

  window.addEventListener('error', function (ev) {
    post('js_error', { error: errorCode(ev.error, ev.message), file: baseName(ev.filename), line: ev.lineno | 0 });
  });
  window.addEventListener('unhandledrejection', function (ev) {
    post('js_error', { error: errorCode(ev.reason, ''), file: '', line: 0 });
  });
  [['htmx:responseError', 'response'], ['htmx:sendError', 'send'], ['htmx:swapError', 'swap']]
    .forEach(function (p) {
      document.addEventListener(p[0], function (ev) {
        var d = ev.detail || {};
        post('htmx_error', { kind: p[1], path: pathOf(d), status: (d.xhr && d.xhr.status) | 0 });
      });
    });

  var proto = window.HTMLDialogElement && window.HTMLDialogElement.prototype;
  if (!proto || typeof proto.showModal !== 'function') {
    post('dialog_fallback', { dialog: '', why: 'showmodal_unavailable' });
  } else {
    var orig = proto.showModal;
    proto.showModal = function () {
      try {
        var out = orig.apply(this, arguments);
        post('dialog_opened', { dialog: dlgId(this) });
        return out;
      } catch (e) {
        post('dialog_fallback', { dialog: dlgId(this), why: 'showmodal_threw' });
        throw e;
      }
    };
  }
  document.addEventListener('close', function (ev) {
    var t = ev.target;
    if (t && t.tagName === 'DIALOG') post('dialog_closed', { dialog: dlgId(t), reason: String(t.returnValue || 'closed') });
  }, true);
  document.addEventListener('cancel', function (ev) {
    var t = ev.target;
    if (t && t.tagName === 'DIALOG') post('dialog_closed', { dialog: dlgId(t), reason: 'escape' });
  }, true);

  function viewport() {
    var vv = window.visualViewport;
    post('viewport', { width: window.innerWidth | 0, height: window.innerHeight | 0,
      dpr_pct: Math.round((window.devicePixelRatio || 1) * 100), zoom_pct: Math.round(((vv && vv.scale) || 1) * 100) });
  }
  if (document.readyState === 'complete') viewport(); else window.addEventListener('load', viewport);
})();
