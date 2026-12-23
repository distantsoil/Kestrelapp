/* The resume import is never a dead end (#305). One delegated set of listeners for both import
   forms (Profile, Documents and the setup wizard): says which source Kestrel will read and tells
   the server (the hidden `source` field, which the server obeys and never guesses), drops the
   chosen file when text is pasted after it, removes a chosen file with everything read from it,
   and puts the text that was read into the box so it can be edited: below what is already
   there, after a marker line, so nothing is replaced. Bound once per page.
   The box's text is kept as a draft in this page's own localStorage, under one key, so a reload
   does not lose it (#310, D-UI-997). It is put back only into an empty box, never over text
   already there; emptying the box removes it, and so does an accepted import (the accept
   response's `kestrel-import-accepted` event). A failed accept keeps it. The draft is never
   sent anywhere and is kept nowhere else.
   The draft belongs to the data the page was rendered from (D-UI-998 amendment 2): it is saved
   with the page's data epoch (<html data-k-epoch>) and put back only on a page of the same
   epoch. A reset or a restore writes a new epoch; once a page of the new data has loaded
   (k-head.js keeps only the new epoch under the key), a tab still showing the old data stops
   saving, told by the storage event or by its own check before each save.
   A box belongs to the epoch its form was rendered with (data-k-draft-epoch, amendment 7), not to
   the tab's: a restore's answer can move the tab on while an old box is still on screen. */
(function () {
  if (window.kImportSource) return;
  window.kImportSource = true;
  var doc = document;
  var MARK = /^--- text read from .* ---$/m;
  var BOTH = 'Your pasted text and the text read from the file are both in the box below, ' +
    'separated by a line. Delete what you do not want, then read again.';
  function form() { return doc.getElementById('import-form'); }
  function picker() { var f = form(); return f && f.querySelector('input[type=file]'); }
  function box() { var f = form(); return f && f.querySelector('textarea[name=text]'); }
  function chosen() { var p = picker(); return p && p.files && p.files.length ? p.files[0] : null; }

  // The local draft. Storage may be off (a private window): then nothing is kept, nothing breaks.
  var DRAFT = 'kestrel-import-draft';
  // The epoch this tab learned is replaced (a reset or a restore). Kept per epoch: a box of the
  // new data, on a later in-place page, is not stale (D-UI-998 amendment 3).
  var staleAt = null;
  function stale() { return staleAt !== null && staleAt === boxEpoch(); }
  function store() { try { return window.localStorage || null; } catch (e) { return null; } }
  function epoch() {
    var h = doc.documentElement;
    return (h && h.getAttribute('data-k-epoch')) || '';
  }
  // Every import form is stamped by the server (a test holds that); no stamp means the tab's.
  function boxEpoch() {
    var f = form();
    var own = f && f.getAttribute ? f.getAttribute('data-k-draft-epoch') : null;
    return own === null ? epoch() : own;
  }
  // What is under the key: { epoch, text } (text absent once k-head kept only the epoch).
  function held(raw) {
    if (raw === null || raw === undefined) return null;
    try {
      var o = JSON.parse(raw);
      if (o && typeof o === 'object') return o;
    } catch (e) { /* not ours: treated as another epoch's */ }
    return { epoch: null };
  }
  function keepDraft() {
    var s = store(), t = box(), own = boxEpoch();
    if (!s || !t || stale() || !own) return;  // no epoch: keep nothing (amendment 3)
    if (own !== epoch()) { staleAt = own; return; }
    try {
      var o = held(s.getItem(DRAFT));
      if (o && o.epoch !== own) { staleAt = own; return; }
      if (t.value.trim()) s.setItem(DRAFT, JSON.stringify({ epoch: own, text: t.value }));
      else s.removeItem(DRAFT);
    } catch (e) { /* storage full or off: the box still works */ }
  }
  function dropDraft() {
    var s = store();
    if (s) try { s.removeItem(DRAFT); } catch (e) { /* storage off */ }
  }
  // Only into an empty box, and only a draft of this page's data: an old draft never replaces
  // what the person has typed, and a draft of replaced data never comes back.
  function restoreDraft() {
    var s = store(), t = box(), o = null, own = boxEpoch();
    if (!s || !t || stale() || !own || own !== epoch() || t.value.trim()) return;
    try { o = held(s.getItem(DRAFT)); } catch (e) { return; }
    if (!o || o.epoch !== own || typeof o.text !== 'string' || !o.text.trim()) return;
    var fold = doc.querySelector('[data-ob-fold="ob-paste"][aria-expanded="false"]');
    if (fold) fold.click();  // the setup wizard keeps the box in a closed fold
    t.value = o.text;
  }
  // Another tab wrote the key: if it holds another epoch, that tab shows newer data.
  window.addEventListener('storage', function (e) {
    if (!e || e.key !== DRAFT || e.newValue === null || e.newValue === undefined) return;
    var o = held(e.newValue);
    if (o && o.epoch !== boxEpoch()) staleAt = boxEpoch();
  });

  function clearFile() {
    var p = picker();
    if (!p || !p.value) return;
    p.value = '';
    p.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function button(label, testid, attr) {
    var b = doc.createElement('button');
    b.type = 'button';
    b.className = 'k-link';
    b.tabIndex = 0;  // Safari's default Tab skips buttons; this puts them in the Tab order
    b.textContent = label;
    b.setAttribute('data-testid', testid);
    b.setAttribute(attr, '');
    return b;
  }
  function render() {
    var f = form();
    var out = f && f.querySelector('[data-imp-source]');
    if (!out) return;
    var file = chosen(), t = box(), text = t && t.value.trim();
    var field = f.querySelector('[data-imp-source-field]');
    if (field) field.value = file ? 'file' : (text ? 'paste' : '');
    out.textContent = '';
    if (file) {
      out.appendChild(doc.createTextNode('Kestrel will read the file ' + file.name + '. '));
      if (text) out.appendChild(doc.createTextNode('Your pasted text is kept here but not used. '));
      out.appendChild(button('Remove file', 'import-remove-file', 'data-imp-remove'));
      if (text) out.appendChild(button('Use my pasted text instead', 'import-use-pasted', 'data-imp-remove'));
    } else if (text) {
      out.appendChild(doc.createTextNode('Kestrel will read your pasted text. '));
    }
    // Said from what the box holds now, so it is true after a reload too.
    if (t && MARK.test(t.value)) out.appendChild(doc.createTextNode(BOTH));
  }
  // Everything read from the file goes: the file, the extracted text, any proposal, a request
  // still running, and the form is free again.
  function reset() {
    var f = form();
    var holder = doc.getElementById('import-proposal');
    if (window.htmx) {
      if (holder) holder.querySelectorAll('.import-processing').forEach(function (el) {
        window.htmx.trigger(el, 'htmx:abort');
      });
      if (f) window.htmx.trigger(f, 'htmx:abort');
    }
    if (holder) holder.innerHTML = '';
    clearFile();
    if (f) {
      f.classList.remove('htmx-request');
      f.querySelectorAll('button[type=submit]').forEach(function (b) { b.disabled = false; });
    }
  }
  function focusEntry() {
    var t = box(), p = picker();
    if (t && t.offsetParent !== null) t.focus();
    else if (p) p.focus();
  }

  doc.addEventListener('change', function (e) {
    if (e.target.matches && e.target.matches('#import-form input[type=file]')) render();
  });
  doc.addEventListener('input', function (e) {
    if (!(e.target.matches && e.target.matches('#import-form textarea[name=text]'))) return;
    if (e.target.value.trim()) clearFile();  // text pasted after the file wins
    keepDraft();
    render();
  });
  doc.addEventListener('kestrel-import-accepted', dropDraft);
  doc.addEventListener('click', function (e) {
    var t = e.target.closest && e.target.closest('[data-imp-remove], [data-imp-restart], [data-imp-edit]');
    if (!t) return;
    var ta = box();
    if (t.hasAttribute('data-imp-remove') || t.hasAttribute('data-imp-restart')) {
      reset(); render(); focusEntry();
      return;
    }
    var panel = t.closest('[data-testid="import-extracted"]');
    var pre = panel && panel.querySelector('pre');
    if (!pre || !ta) return;
    var fold = doc.querySelector('[data-ob-fold="ob-paste"][aria-expanded="false"]');
    if (fold) fold.click();
    var name = (t.getAttribute('data-name') || 'your file').replace(/[\r\n]+/g, ' ');
    var read = pre.textContent, had = ta.value;
    reset();
    // Nothing in the box is ever replaced: the read text goes below it, after one marker line.
    ta.value = !had.trim() ? read : had.trim().endsWith(read.trim()) ? had
      : had.replace(/\s+$/, '') + '\n--- text read from ' + name + ' ---\n' + read;
    keepDraft();
    render();
    ta.focus();
  });
  function show() { restoreDraft(); render(); }
  show();
  doc.addEventListener('DOMContentLoaded', show);
  window.addEventListener('pageshow', show);
  doc.addEventListener('htmx:load', show);  // a wizard step swapped in brings a new box
})();
