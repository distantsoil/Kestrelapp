/* The resume import is never a dead end (#305). One delegated set of listeners for both import
   forms (Profile, Documents and the setup wizard): says which source Kestrel will read and tells
   the server (the hidden `source` field, which the server obeys and never guesses), drops the
   chosen file when text is pasted after it, removes a chosen file with everything read from it,
   and puts the text that was read into the box so it can be edited: below what is already
   there, after a marker line, so nothing is replaced. Keeps nothing anywhere else. Bound once
   per page. */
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
    render();
  });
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
    render();
    ta.focus();
  });
  render();
  doc.addEventListener('DOMContentLoaded', render);
  window.addEventListener('pageshow', render);
})();
