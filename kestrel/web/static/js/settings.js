/* Settings (D-UI-106): the behavior HTMX does not give the page. Section routing (with the old
   #system, #hosted, ... links), saving each control as it changes with a message and Undo, the
   online key entry, backup download and restore, the dialogs the actions load, the scene and
   seasonal-touch managers, the alert sound, and the search entries. Everything is delegated on
   the document, so it keeps working after a section or a card is swapped. The page runs on the
   lifecycle (KUI.page, D-UI-210): this file only defines it, and mount starts every listener and
   timer through its context, so leaving stops all of them and coming back starts one set. The
   words the person reads come from the server's replies; the few strings here are the
   interface's own labels. */
(function (root) {
  'use strict';
  var doc = root.document;
  if (!doc || !root.KUI || !root.KUI.page) return;

  // cx is the mounted page's context (KUI.page); mount sets it, and the per-visit state below, afresh.
  var cx = null;

  function $(sel, scope) { return (scope || doc).querySelector(sel); }
  function $$(sel, scope) { return Array.prototype.slice.call((scope || doc).querySelectorAll(sel)); }
  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }
  function toast(message, opts) {
    if (!message) return null;
    return root.KUI ? root.KUI.toast(message, opts || {}) : null;
  }

  /* --------------------------------------------------------------------- talking to the server */
  function post(url, body) {
    return root.fetch(url, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {})
    }).then(function (r) { return r.json(); })
      .catch(function () { return { ok: false, message: 'Could not save that. Try again.' }; });
  }

  /* The pane that holds the control, so an Undo can load that section again in place. */
  var current = 'computer';
  var shown = false;

  /* One reload per pane at a time (D-UI-860). The pane itself is the request's source: without
     one, htmx files every reload under the page body, where a later Settings load replaces a
     queued one and the promise settles before the request is even sent. A save answered while
     a reload is on its way asks for another: the reload in flight was rendered before that save,
     so a fresh one follows once it lands (htmx would queue it on the pane it is about to replace
     and then drop it, leaving the older render on screen). */
  var reloading = {};
  function refreshPane(pane, then) {
    var busy = reloading[pane];
    if (busy) { busy.again = true; if (then) busy.thens.push(then); return; }
    var el = $('#st-pane-' + pane);
    if (!el || !root.htmx) return;
    var url = '/settings/section/' + pane;
    var track = $('[data-testid^="st-track-"].is-on', el);
    if (track) url += '?track=' + track.getAttribute('data-testid').replace('st-track-', '');
    busy = reloading[pane] = { again: false, thens: then ? [then] : [] };
    var landed = function () {
      reloading[pane] = null;
      if (busy.again) {
        refreshPane(pane, function () { busy.thens.forEach(function (fn) { fn(); }); });
      } else {
        busy.thens.forEach(function (fn) { fn(); });
      }
    };
    root.htmx.ajax('GET', url, { source: el, target: el, swap: 'outerHTML' })
      .then(landed, landed);
  }

  /* A message from a save, with an Undo that asks the server to put back exactly that change and
     says so when it cannot ("This can no longer be undone."). `refresh` names what to load again
     afterwards: a fragment and where it goes, else the section the control sits in. */
  function say(message, undoUrl, refresh) {
    if (!message) return;
    var opts = {};
    if (undoUrl) {
      opts.undo = function () {
        root.fetch(undoUrl, { method: 'POST', credentials: 'same-origin' })
          .then(function (r) { return r.json(); })
          .catch(function () { return { ok: false, message: 'This can no longer be undone.' }; })
          .then(function (res) {
            toast(res.ok ? (res.message || 'Put back.') : res.message, res.ok ? {} : { code: res.code });
            if (!res.ok) return;
            if (res.reload) { root.location.reload(); return; }
            if (refresh && refresh.refresh && root.htmx) {
              root.htmx.ajax('GET', refresh.refresh, { target: refresh.target, swap: 'outerHTML' });
            } else {
              refreshPane(current,
                          function () {
                            initPrefs();
                            if (res.key === 'ui.scheme') {
                              var selected = $('[data-st-scheme][aria-checked="true"]');
                              if (selected) paintScheme(selected.getAttribute('data-st-scheme'));
                            }
                          });
            }
          });
      };
    }
    toast(message, opts);
  }

  /* HX-Trigger messages from the cards that swap themselves arrive as a k-toast event. Take the
     ones that carry an Undo and show them through say(), so a refused Undo is explained. */
  function onToastUndo(e) {
    var d = e.detail || {};
    if (!d.undoUrl || !d.message) return;
    e.stopImmediatePropagation();
    say(d.message, d.undoUrl, d.refresh ? { refresh: d.refresh, target: d.target } : null);
  }

  /* ---------------------------------------------------------------------------- the section */
  var SECTIONS = ['computer', 'roles', 'scoring', 'privacy', 'extension', 'data', 'preferences'];
  // Old links keep working: #system, #hosted, #applied ... open the section that holds it now.
  var LEGACY = {
    system: ['computer'], hosted: ['computer', 'st-mode'], models: ['computer', 'st-chk'],
    updates: ['computer', 'updates'], 'desktop-window': ['computer', 'desktop-window'],
    applied: ['data', 'st-imp'], 'your-data': ['data', 'your-data'], backup: ['data', 'st-backups'],
    appearance: ['preferences', 'st-appearance'], core: ['roles', 'st-rules'],
    filters: ['roles', 'st-rules'], weights: ['scoring', 'st-w'], learning: ['scoring', 'st-learn'],
    lan: ['privacy', 'st-access']
  };

  function route() {
    var raw = (root.location.hash || '').replace(/^#/, '');
    var parts = raw.split('/');
    var head = decodeURIComponent(parts[0] || '');
    var find = parts[1] ? decodeURIComponent(parts[1]) : '';
    if (SECTIONS.indexOf(head) >= 0) return { sec: head, find: find };
    if (LEGACY[head]) return { sec: LEGACY[head][0], find: LEGACY[head][1] || '' };
    var el = head ? doc.getElementById(head) : null;       // any element id on the page
    var host = el && el.closest ? el.closest('[data-st-sec]') : null;
    if (host) return { sec: host.getAttribute('data-st-sec'), find: head };
    return { sec: 'computer', find: '' };
  }

  function glow(el) {
    if (!el) return;
    var target = el.closest('.st-row, .st-card, .k-dz') || el;
    target.scrollIntoView({ block: 'center', behavior: reducedMotion() ? 'auto' : 'smooth' });
    target.classList.remove('st-glow');
    void target.offsetWidth;
    target.classList.add('st-glow');
    cx.after(1900, function () { target.classList.remove('st-glow'); });
  }
  function reducedMotion() {
    return !!(root.matchMedia && root.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  /* Entry motion (the mockup's applyState): the controls of a section that was just shown or
     swapped are drawn in their default state, the browser commits that, and one frame later they
     take their saved state, so switches slide, run-mode cards and tiles fade to selected, bars
     grow and folds open. Nothing about the saved values changes; only when they are drawn.
     Reduced motion skips all of it. */
  var SETTLE_CLASS = '.st-mc.is-on, .st-tile.is-on, .st-fold.is-on, .st-hr.is-shown, .st-cs.is-done';
  var SETTLE_BAR = '.st-prog > i, .st-progbar > i, .st-fill';
  function settle(scope) {
    if (!scope || reducedMotion() || !scope.querySelectorAll) return;
    var back = [];
    $$('.k-switch input[type="checkbox"]:checked, input.st-check:checked', scope).forEach(function (el) {
      el.checked = false;
      back.push(function () { el.checked = true; });
    });
    $$(SETTLE_CLASS, scope).forEach(function (el) {
      var on = el.classList.contains('is-shown') ? 'is-shown'
        : el.classList.contains('is-done') ? 'is-done' : 'is-on';
      el.classList.remove(on);
      back.push(function () { el.classList.add(on); });
    });
    $$(SETTLE_BAR, scope).forEach(function (el) {
      var w = el.style.width;
      if (!w) return;
      el.style.width = '0';
      back.push(function () { el.style.width = w; });
    });
    if (!back.length) return;
    unsettled.push(back);
    void scope.offsetWidth;                       // commit the default state
    root.requestAnimationFrame(function () {
      root.requestAnimationFrame(function () { finishSettle(back); });
    });
  }
  /* The default state is only drawn, never sent: a press, key or submit inside the two frames
     restores every saved value first, so a fast Add or Save sends what the page shows. Capture
     on the document runs before htmx and the form read the boxes. */
  var unsettled = [];
  function finishSettle(back) {
    var i = unsettled.indexOf(back);
    if (i < 0) return;
    unsettled.splice(i, 1);
    back.forEach(function (f) { f(); });
  }
  function flushSettle() { unsettled.slice().forEach(finishSettle); }
  var FLUSH_ON = ['pointerdown', 'mousedown', 'click', 'keydown', 'submit'];
  function onSettleLoad(e) {
    var t = e.target;
    if (!t || t === doc.body || t === doc || !t.closest || !t.closest('[data-st-sec]')) return;
    settle(t);
  }

  // An element that polls (data-st-poll, the extension's status pill) asks Kestrel only while
  // its section is shown: a poll that fires while the section is hidden sends nothing (Codex
  // review of #265). htmx keeps its timer, so the next tick after the section is shown asks again.
  function onPollRequest(e) {
    var elt = e.detail && e.detail.elt;
    if (!elt || !elt.hasAttribute || !elt.hasAttribute('data-st-poll')) return;
    var sec = elt.closest('[data-st-sec]');
    if (sec && sec.hidden) e.preventDefault();
  }

  function show(sec, find) {
    var changed = current !== sec || !shown;
    shown = true;
    current = sec;
    $$('[data-st-sec]').forEach(function (s) { s.hidden = s.getAttribute('data-st-sec') !== sec; });
    $$('[data-st-help]').forEach(function (h) { h.hidden = h.getAttribute('data-st-help') !== sec; });
    $$('[data-st-nav]').forEach(function (a) {
      var on = a.getAttribute('data-st-nav') === sec;
      a.classList.toggle('is-on', on);
      if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
    var host = $('#st-sec-' + sec);
    if (changed && host && (!host.getAttribute('data-st-lazy') || host.getAttribute('data-st-loaded'))) settle(host);
    var land = function () {
      if (find) glow(doc.getElementById(find));
      else {
        var lay = $('#st-lay');   // a section opened from further down starts at the top of the list
        if (lay && lay.getBoundingClientRect().top < 0) lay.scrollIntoView({ block: 'start' });
      }
    };
    var lazy = host && host.getAttribute('data-st-lazy');
    if (lazy && !host.getAttribute('data-st-loaded') && !root.htmx) {
      // htmx is not in yet: try again once everything is.
      cx.on(root, 'load', function () { show(sec, find); }, { once: true });
      return;
    }
    if (lazy && !host.getAttribute('data-st-loaded') && root.htmx) {
      host.setAttribute('data-st-loaded', '1');
      host.innerHTML = '<p class="st-dsm" role="status">Loading…</p>';
      root.htmx.ajax('GET', lazy, { target: '#st-sec-' + sec, swap: 'innerHTML' }).then(land);
      return;
    }
    land();
  }
  /* The two heavy sections load quietly once the page is up, so opening them shows the section
     (and its entry motion) at once instead of a Loading line. */
  function prefetch() {
    if (!root.htmx) return;
    $$('[data-st-lazy]').forEach(function (h) {
      if (h.getAttribute('data-st-loaded')) return;
      h.setAttribute('data-st-loaded', '1');
      root.htmx.ajax('GET', h.getAttribute('data-st-lazy'), { target: '#' + h.id, swap: 'innerHTML', headers: {'X-Kestrel-Background': '1'} });
    });
  }
  function onHash() { var r = route(); show(r.sec, r.find); }

  /* ------------------------------------------------------------------- saving the controls */
  function bodyFor(el) {
    var url = el.getAttribute('data-st-url') || '/settings/ui';
    var key = el.getAttribute('data-st-key');
    if (url === '/settings/ui') return { url: url, body: { key: key, value: el.checked } };
    if (url === '/settings/prefs/tracks') {
      return { url: url, body: {
        employment: $('[data-st-track="employment"]').checked,
        consulting: $('[data-st-track="consulting"]').checked } };
    }
    if (url === '/settings/prefs/notify') return { url: url, body: { group: key, on: el.checked } };
    return { url: url, body: { key: key, on: el.checked } };
  }

  function onChange(e) {
    var fsw = e.target && e.target.closest && e.target.closest('#st-free-sw');
    if (fsw) {
      var fold = $('#st-free-fold');
      if (fold) {
        fold.classList.toggle('is-on', fsw.checked);
        fold.setAttribute('aria-hidden', fsw.checked ? 'false' : 'true');
        if (fsw.checked) fold.removeAttribute('inert'); else fold.setAttribute('inert', '');
      }
      return;
    }
    var el = e.target;
    if (!el || !el.matches) return;
    if (el.matches('input[type="checkbox"][data-st-key]')) {
      if (el.hasAttribute('data-st-access')) return;
      var req = bodyFor(el);
      var tracks = el.hasAttribute('data-st-track');
      if (tracks && !req.body.employment && !req.body.consulting) {
        el.checked = true;
        var note = $('#st-trk-note');
        if (note) { note.textContent = 'Keep at least one on.'; cx.after(3000, function () { note.textContent = ''; }); }
        return;
      }
      post(req.url, req.body).then(function (res) {
        if (!res.ok) { el.checked = !el.checked; toast(res.message); return; }
        if (res.reload) {
          try { root.sessionStorage.setItem('stToast', res.message); } catch (err) { /* private window */ }
          root.location.reload();
          return;
        }
        applyKey(el.getAttribute('data-st-key'), el.checked);
        say(res.message, res.undoUrl);
      });
      return;
    }
    if (el.matches('select[data-st-ui-sel]')) {
      var key = el.getAttribute('data-st-ui-sel');
      post('/settings/ui', { key: key, value: el.value }).then(function (res) {
        if (!res.ok) { toast(res.message); return; }
        if (res.preview) { var p = $('#st-fmt-preview'); if (p) p.textContent = res.preview; }
        say(res.message, res.undoUrl);
        if (key.indexOf('region.') === 0) refreshPane('preferences');
      });
      return;
    }
    if (el.matches('[data-st-quiet], [data-st-quiet-toggle]')) { saveQuiet(); return; }
    if (el.id === 'st-vol') {
      post('/settings/ui', { key: 'notify.sound_volume', value: +el.value / 100, quiet: true });
      return;
    }
    if (el.id === 'st-photo' && el.files && el.files[0]) { uploadPhoto(el); return; }
    if (el.hasAttribute('data-st-autosubmit') && el.files && el.files[0]) {
      var form = el.closest('form');
      if (form && form.requestSubmit) form.requestSubmit();
      return;
    }
    if (el.id === 'st-restore-file' && el.files && el.files[0]) {
      var nm = $('#st-restore-name');
      if (nm) nm.textContent = el.files[0].name;
      if (root.KUI) root.KUI.openModal('#st-restore-dialog');
      return;
    }
    if (el.hasAttribute('data-st-match')) {
      var pill = $('#st-ctm-' + el.getAttribute('data-st-match'));
      if (pill) {
        var no = el.value === 'none';
        pill.textContent = no ? 'Not a match' : 'Possible match';
        pill.className = 'k-pill' + (no ? '' : ' k-pill--warn');
      }
    }
  }

  /* What a saved control changes on this page right away. */
  function applyKey(key, on) {
    if (key === 'ui.reduce_motion') {
      doc.documentElement.classList.toggle('st-rm', !!on);
      doc.documentElement.setAttribute('data-reduce-motion', on ? '1' : '0');
    }
    if (key === 'ui.classic_nav') doc.documentElement.setAttribute('data-k-nav', on ? '0' : '1');
    if (key === 'ui.scene_animate') { S.anim = !!on; paintBand(); }
    if (key === 'ui.touches_enabled') { S.season = !!on; syncSummary(); }
    if (key === 'notify.sound') {
      S.sound = !!on;
      var f = $('#st-snd-fold');
      if (f) {
        f.classList.toggle('is-on', !!on);
        if (on) { f.removeAttribute('inert'); f.removeAttribute('aria-hidden'); }
        else { f.setAttribute('inert', ''); f.setAttribute('aria-hidden', 'true'); }
      }
    }
  }

  /* The install ID's Copy buttons (D-INST-1): the person's own copy is the only way the ID
     leaves this computer (D-INST-2). "Copied" and a short pulse (install_id.css), then the label
     comes back; reduced motion turns the pulse off. */
  function copyTarget(button) {
    var src = doc.getElementById(button.getAttribute('data-copy-target'));
    if (!src) return;
    if (!button.getAttribute('data-label')) button.setAttribute('data-label', button.textContent);
    var label = button.getAttribute('data-label');
    var c = cx;
    var done = function () {
      if (!c) return;
      button.textContent = 'Copied';
      button.classList.remove('is-copied');
      void button.offsetWidth;
      button.classList.add('is-copied');
      // Said to a screen reader too: the button's new text alone is not announced.
      var box = button.closest('.k-iid');
      var said = box && box.querySelector('[data-iid-said]');
      if (said) { said.textContent = ''; said.textContent = 'Copied'; }
      c.after(1400, function () {
        button.textContent = label;
        button.classList.remove('is-copied');
        if (said) said.textContent = '';  // no stale "Copied" for a screen reader to find later
      });
    };
    var refused = function () { toast('Could not copy. Select the ID and copy it.'); };
    try {
      var p = root.navigator.clipboard.writeText(src.textContent.trim());
      if (p && p.then) p.then(done, refused);
      else done();
    } catch (e) { refused(); }
  }

  /* Segmented controls and tiles that save as they are pressed. */
  function onClick(e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var cp = t.closest('.k-iid [data-copy-target]');
    if (cp) { copyTarget(cp); return; }
    var seg = t.closest('[data-st-ui-seg]');
    if (seg) {
      var b = t.closest('button');
      if (!b) return;
      var key = seg.getAttribute('data-st-ui-seg');
      post('/settings/ui', { key: key, value: b.value }).then(function (res) {
        if (!res.ok) { toast(res.message); return; }
        if (key === 'ui.text_size') applyTextSize(b.value);
        if (res.preview) { var p = $('#st-fmt-preview'); if (p) p.textContent = res.preview; }
        say(res.message, res.undoUrl);
        if (key.indexOf('region.') === 0) refreshPane('preferences');
      });
      return;
    }
    var th = t.closest('[data-st-theme] button');
    if (th) {
      if (root.KUI) root.KUI.setTheme(th.value);
      toast({ light: 'Light theme on.', dark: 'Dark theme on.', auto: 'Kestrel will match your computer.' }[th.value]);
      return;
    }
    var sc = t.closest('[data-st-scheme]');
    if (sc) {
      var id = sc.getAttribute('data-st-scheme');
      post('/settings/prefs/scheme', { scheme: id }).then(function (res) {
        if (!res.ok) { toast(res.message); return; }
        paintScheme(id);
        say(res.message, res.undoUrl);
      });
      return;
    }
    var av = t.closest('[data-st-avatar]');
    if (av) {
      var v = av.getAttribute('data-st-avatar');
      post('/settings/ui', { key: 'ui.avatar', value: v }).then(function (res) {
        if (!res.ok) { toast(res.message); return; }
        paintAvatar(v);
        refreshTopAvatar();
        say(res.message, res.undoUrl);
      });
      return;
    }
    if (t.closest('#st-photo-remove')) {
      post('/settings/prefs/avatar/photo/remove', {}).then(function (res) {
        toast(res.message);
        if (res.ok) { refreshPane('preferences', initPrefs); refreshTopAvatar(); }
      });
      return;
    }
    var tile = t.closest('[data-st-svc]');
    if (tile) {
      var svc = tile.getAttribute('data-st-svc');
      $$('[data-st-svc]').forEach(function (x) {
        var on = x === tile; x.classList.toggle('is-on', on); x.setAttribute('aria-checked', on ? 'true' : 'false');
      });
      var hint = $('#st-svc-hint');
      if (hint) hint.hidden = svc !== 'other';
      var freeBox = $('#st-free');
      if (freeBox) freeBox.hidden = svc !== 'openrouter';
      var inp = $('#st-provider');
      if (inp) inp.value = svc;
      var fields = $('#st-other-fields');
      if (fields) fields.hidden = svc !== 'other';
      var own = $('#st-own');
      if (own) own.hidden = svc !== 'other' || !own.querySelector('.st-own__row');
      var test = $('[data-testid="st-key-test"]');
      if (test) test.textContent = svc === 'other' ? 'Test connection' : 'Test key';
      var save = $('[data-testid="st-key-save"]');
      if (save) save.textContent = svc === 'other' ? 'Save' : 'Save key';
      var key = $('#st-key');
      if (key) key.value = '';
      return;
    }
    if (t.closest('#st-key-show')) {
      var k = $('#st-key');
      var shown = k.type === 'text';
      k.type = shown ? 'password' : 'text';
      t.closest('#st-key-show').textContent = shown ? 'Show' : 'Hide';
      return;
    }
    var xk = t.closest('[data-st-xkey-copy]');
    if (xk) { copyKey(xk); return; }
    var cp = t.closest('[data-st-copy]');
    if (cp) { copy(cp.getAttribute('data-st-copy')); return; }
    if (t.closest('[data-st-backup]')) { backup(t.closest('[data-st-backup]')); return; }
    if (t.closest('#st-restore-pick')) { var f = $('#st-restore-file'); if (f) f.click(); return; }
    if (t.closest('[data-st-restore-cancel]')) {
      var rf = $('#st-restore-file'); if (rf) rf.value = '';
      var rp = $('#st-restore-preview'); if (rp) rp.textContent = '';
      return;
    }
    if (t.closest('[data-st-pick-contacts]')) {
      var pick = $('#st-ct-pick input[type="file"]');
      if (pick) pick.click();
      return;
    }
    if (t.closest('#st-play')) { playSound(); return; }
    if (t.closest('#st-forget-open')) { fillForget(); return; }
    if (t.closest('[data-st-rotate]')) {
      // Make a new key: it signs out every device that used the old one, so it confirms first
      // and only turns the key after the person says they understand (D-UI-267).
      var rack = $('#st-rotate-ack'); if (rack) rack.checked = false;
      var rgo = $('#st-rotate-go'); if (rgo) rgo.disabled = true;
      if (root.KUI) root.KUI.openModal('#st-rotate-dialog');
      return;
    }
    var open = t.closest('[data-st-open]');
    if (open) { mgOpen(open.getAttribute('data-st-open')); return; }
  }

  function onInput(e) {
    var el = e.target;
    if (!el || !el.id) return;
    if (el.id === 'st-vol') { var o = $('#st-vol-t'); if (o) o.textContent = el.value + '%'; }
    if (el.id === 'st-clear-reset') { var g = $('#st-clear-go'); if (g) g.disabled = el.value !== 'RESET'; }
    if (el.id === 'st-forget-reset') { var f = $('#st-forget-go'); if (f) f.disabled = el.value !== 'RESET'; }
    if (el.id === 'st-access-ack') { var a = $('#st-access-go'); if (a) a.disabled = !el.checked; }
    if (el.id === 'st-rotate-ack') { var r = $('#st-rotate-go'); if (r) r.disabled = !el.checked; }
  }
  function onAccessChange(e) {
    if (e.target && e.target.id === 'st-access-ack') { var a = $('#st-access-go'); if (a) a.disabled = !e.target.checked; }
    if (e.target && e.target.id === 'st-rotate-ack') { var r = $('#st-rotate-go'); if (r) r.disabled = !e.target.checked; }
    if (e.target && e.target.matches && e.target.matches('[data-st-access]')) {
      var sw = e.target;
      if (sw.checked) {
        sw.checked = false;           // it turns on only after the confirm
        var ack = $('#st-access-ack'); if (ack) ack.checked = false;
        var go = $('#st-access-go'); if (go) go.disabled = true;
        if (root.KUI) root.KUI.openModal('#st-access-dialog');
      } else if (root.htmx) {
        root.htmx.ajax('POST', '/settings/privacy/access', {
          target: '#st-access', swap: 'outerHTML', values: { on: '0' } });
      }
    }
  }

  function copy(text) {
    try {
      var p = root.navigator.clipboard.writeText(text);
      if (p && p.then) p.then(function () { toast('Address copied.'); });
      else toast('Address copied.');
    } catch (e) { toast('Could not copy. Select the address and copy it.'); }
  }

  /* Copy key (Browser extension): the key is never in the page. Kestrel hands it over on the
     press (this computer only), making one only if there is none, and the note beside the button
     says Copied for a moment. */
  var copySeq = 0;
  function copyKey(btn) {
    var note = $('[data-testid="xt-copied"]');
    function tell(text, bad) {
      if (!note) return;
      var mine = ++copySeq;
      note.textContent = text;
      note.classList.toggle('is-bad', !!bad);
      note.classList.remove('is-on');
      void note.offsetWidth;
      note.classList.add('is-on');
      cx.after(bad ? 4000 : 1800, function () { if (mine === copySeq) note.classList.remove('is-on'); });
    }
    btn.disabled = true;
    post('/settings/extension/key', {}).then(function (res) {
      btn.disabled = false;
      if (!res || !res.ok || !res.key) { tell((res && res.message) || 'Could not copy.', true); return; }
      var field = $('[data-testid="xt-keyfield"]');
      if (field && !field.value) field.value = new Array(21).join('\u2022');
      var done = function () { tell('Copied'); };
      var fail = function () { tell('Could not copy.', true); };
      try {
        var p = root.navigator.clipboard.writeText(res.key);
        if (p && p.then) p.then(done, fail); else done();
      } catch (e) { fail(); }
    });
  }

  function applyTextSize(v) {
    /* The shell scales every page from this attribute (components.css). */
    doc.documentElement.setAttribute('data-text-size', (v === 'small' || v === 'large') ? v : 'default');
  }

  /* ---------------------------------------------------------------------- quiet hours, sound */
  function saveQuiet() {
    var on = $('[data-st-quiet-toggle]');
    var from = $('[data-st-quiet="start"]');
    var to = $('[data-st-quiet="end"]');
    if (!on || !from || !to) return;
    from.disabled = to.disabled = !on.checked;
    post('/settings/ui', { key: 'notify.quiet_hours',
      value: { enabled: on.checked, start: from.value, end: to.value } })
      .then(function (res) { if (!res.ok) toast(res.message); else say(res.message, res.undoUrl); });
  }

  /* Play auditions the choice on the page (the sound, and the slider's volume as it stands, saved
     or not). Kestrel's own sound is played by the app, not by this window (D-REL-7): the same
     path a delivered alert takes, so the two are the same sound. The window only asks. */
  function playSound() {
    var name = ($('[data-testid="st-sound-name"]') || {}).value || 'chime';
    var vol = +(($('#st-vol') || { value: 60 }).value) / 100;
    var btn = $('#st-play');
    root.fetch('/settings/sound/preview', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name, volume: vol })
    }).then(function (r) { return r.json(); })
      .catch(function () { return { ok: false, message: 'Could not play the sound. Try again.' }; })
      .then(function (res) { if (res && !res.ok) toast(res.message); });
    if (btn) { btn.disabled = true; cx.after(1100, function () { btn.disabled = false; }); }
  }

  /* ---------------------------------------------------------------------- the picture */
  function paintAvatar(kind) {
    var big = $('#st-avbig');
    var src = $('[data-st-avatar="' + kind + '"]');
    if (big) {
      big.className = 'st-av st-big st-a-' + kind;
      if (src) big.innerHTML = src.innerHTML;
    }
    $$('[data-st-avatar]').forEach(function (b) {
      var on = b.getAttribute('data-st-avatar') === kind;
      b.classList.toggle('is-on', on); b.setAttribute('aria-checked', on ? 'true' : 'false');
    });
  }
  // The top bar shows the same picture: ask for it again and swap it in place (it fades in).
  function refreshTopAvatar() {
    if (root.htmx && $('#k-topavatar')) {
      root.htmx.ajax('GET', '/ui/avatar', { target: '#k-topavatar', swap: 'outerHTML', headers: {'X-Kestrel-Background': '1'} });
    }
  }
  function uploadPhoto(input) {
    var fd = new root.FormData();
    fd.append('photo', input.files[0]);
    root.fetch('/settings/prefs/avatar/photo', { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .catch(function () { return { ok: false, message: 'Could not save the photo. Try again.' }; })
      .then(function (res) {
        input.value = '';
        if (!res.ok) { toast(res.message, { code: res.code }); return; }
        say(res.message, res.undoUrl);
        refreshPane('preferences', initPrefs);
        refreshTopAvatar();
      });
  }

  /* ----------------------------------------------------------------------- backup and restore */
  function backup(btn) {
    var label = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = 'Preparing…';
    var failCode = '';
    root.fetch('/settings/data/backup', { credentials: 'same-origin' }).then(function (r) {
      // A refusal's code (#174) rides in its header; the toast keeps its own sentence.
      if (!r.ok) { failCode = root.KUI && root.KUI.answerCode ? root.KUI.answerCode(r) : ''; throw new Error('backup ' + r.status); }
      var cd = r.headers.get('Content-Disposition') || '';
      var m = /filename="?([^";]+)"?/.exec(cd);
      return r.blob().then(function (b) { return { blob: b, name: m ? m[1] : 'kestrel-backup.zip' }; });
    }).then(function (f) {
      var a = doc.createElement('a');
      a.href = root.URL.createObjectURL(f.blob);
      a.download = f.name;
      doc.body.appendChild(a);
      a.click();
      // The download's own cleanup: it runs even if the page was left meanwhile, so it is not the
      // page's timer.
      root.setTimeout(function () { root.URL.revokeObjectURL(a.href); a.remove(); }, 4000);
      var last = $('#st-lastbk'); if (last) last.textContent = 'Last backup: just now';
      toast('Backup saved: ' + f.name);
    }).catch(function () {
      toast('Could not make the backup. Try again.', { code: failCode });
    }).then(function () { btn.disabled = false; btn.innerHTML = label; });
  }

  /* -------------------------------------------------------------------------- forget dialog */
  function fillForget() {
    var names = { ratings: 'Your ratings', model: 'Your own sorting model', weights: 'Suggested weight changes' };
    var list = $('#st-forget-list');
    var chosen = [];
    $$('[data-st-forget]').forEach(function (c) {
      var k = c.getAttribute('data-st-forget');
      var hid = $('[data-st-fg="' + k + '"]');
      if (hid) hid.value = c.checked ? 'on' : 'off';
      if (c.checked) chosen.push(names[k]);
    });
    if (list) list.innerHTML = chosen.map(function (n) { return '<li>' + esc(n) + '</li>'; }).join('');
    var res = $('#st-forget-res'); if (res) res.innerHTML = '';
    var inp = $('#st-forget-reset'); if (inp) inp.value = '';
    var go = $('#st-forget-go'); if (go) go.disabled = true;
  }
  function onForgetChange(e) {
    if (e.target && e.target.hasAttribute && e.target.hasAttribute('data-st-forget')) {
      var open = $('#st-forget-open');
      var any = $$('[data-st-forget]').some(function (c) { return c.checked; });
      if (open) open.disabled = !any;
    }
  }

  /* ------------------------------------------------------------------- htmx lifecycle hooks */
  var lastFocus = '';
  function onBeforeRequest(e) {
    var a = doc.activeElement;
    lastFocus = a && a.id ? a.id : (a && a.getAttribute ? (a.getAttribute('data-testid') || '') : '');
    var btn = e.detail && e.detail.elt;
    if (btn && btn.getAttribute && btn.getAttribute('data-busy-text') && btn.tagName === 'BUTTON') {
      btn.setAttribute('data-label', btn.innerHTML);
      btn.textContent = btn.getAttribute('data-busy-text');
      btn.disabled = true;
    }
    if (btn && btn.id === 'st-keyform') root.__stKeyOp = e.detail.requestConfig && e.detail.requestConfig.triggeringEvent
      && e.detail.requestConfig.triggeringEvent.submitter && e.detail.requestConfig.triggeringEvent.submitter.value;
  }
  function onAfterSwap(e) {
    var t = e.detail && e.detail.target;
    if (!t) return;
    if (t.id === 'st-dialog') {
      var dlg = $('.k-modal', t);
      if (dlg && root.KUI) root.KUI.openModal('#' + dlg.id);
    }
    if (lastFocus) {
      var again = doc.getElementById(lastFocus) || $('[data-testid="' + lastFocus + '"]');
      if (again && again.focus && !t.contains(doc.activeElement)) { try { again.focus({ preventScroll: true }); } catch (err) { /* gone */ } }
    }
  }
  function onAfterRequest(e) {
    var el = e.detail && e.detail.elt;
    if (el && el.getAttribute && el.getAttribute('data-label') && el.tagName === 'BUTTON') {
      el.innerHTML = el.getAttribute('data-label'); el.disabled = false; el.removeAttribute('data-label');
    }
    if (el && el.id === 'st-keyform' && e.detail.successful && root.__stKeyOp === 'save') {
      var k = $('#st-key'); if (k && /saved/i.test(($('#st-keyres') || {}).textContent || '')) k.value = '';
    }
    // The restore confirm closes the moment its request lands, success or refusal: the answer
    // renders into the Backups row, and a dialog left open would sit over it. Cancel still
    // closes without sending (kestrel-ui.js). The chosen file goes with it, so choosing the
    // same backup again re-opens the confirm.
    var restoreForm = el && el.closest && el.id !== 'st-restore-preview'
      ? el.closest('#st-restore-form') : null;
    if (restoreForm && root.KUI) {
      var dlg = restoreForm.closest('.k-modal');
      if (dlg) root.KUI.closeOverlay(dlg);
      var rf = $('#st-restore-file');
      if (rf) rf.value = '';
      var rp = $('#st-restore-preview');
      if (rp) rp.textContent = '';
    }
  }
  function onPrefsLoad() { initPrefs(); initFlyouts(); }

  /* The one-time messages that survive a reload (a track switch reloads so the sidebar follows). */
  function replayToast() {
    try {
      var m = root.sessionStorage.getItem('stToast');
      if (m) { root.sessionStorage.removeItem('stToast'); toast(m); }
    } catch (e) { /* private window */ }
  }

  /* ------------------------------------------------------------ scenes and seasonal touches */
  var S = { scene: 'mountains', daily: true, rot: [], anim: true, season: true, off: [], order: [],
            sound: true };
  var D = null;
  var SXDATE = {};
  var GROUPS = [['Seasons and nature', 'nature'], ['Civic', 'civic'], ['Lights and lanterns', 'lights']];
  // Server touch ids and the ids the art registers under, both ways.
  var TOUCH_JS = { spring: 'spring', earth_day: 'earthday', longest_day: 'longday', shooting_stars: 'meteors',
    autumn: 'autumn', harvest: 'harvest', longest_night: 'longnight', new_year: 'newyear', fourth_of_july: 'july4',
    halloween: 'halloween', lunar_new_year: 'lunarny', labor_day: 'laborday', colors_of_spring: 'colors',
    crescent_evenings: 'crescent', lantern_night: 'lanterns', winter_lights: 'winterlights' };
  var JS_TOUCH = {};
  Object.keys(TOUCH_JS).forEach(function (k) { JS_TOUCH[TOUCH_JS[k]] = k; });

  function scenes() { return root.SCENES || []; }
  function seasons() { return root.SEASONS || []; }
  function sceneById(id) { return scenes().filter(function (s) { return s.id === id; })[0] || null; }
  function seasonById(id) { return seasons().filter(function (s) { return s.id === id; })[0] || null; }
  function rotation() {
    var order = S.order.length ? S.order : scenes().map(function (s) { return s.id; });
    return order.filter(function (id) { return S.rot.indexOf(id) >= 0; });
  }
  function ordinal() {
    var d = new Date();
    return Math.floor(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 864e5) + 719163;
  }
  function effective() {
    if (!S.daily) return S.scene;
    var r = rotation();
    return r.length ? r[ordinal() % r.length] : S.scene;
  }
  function paintScheme(id) {
    if (root.KUI) root.KUI.setScheme(id);
    $$('[data-st-scheme]').forEach(function (x) {
      var on = x.getAttribute('data-st-scheme') === id;
      x.classList.toggle('is-on', on); x.setAttribute('aria-checked', on ? 'true' : 'false');
    });
  }
  var prefsTag = null;  // the #st-prefs-data node whose load last owned the html attribute
  function initPrefs() {
    var tag = $('#st-prefs-data');
    if (!tag) return;
    var fresh = tag !== prefsTag;
    prefsTag = tag;
    try { D = JSON.parse(tag.textContent); } catch (e) { return; }
    S.scene = D.scene; S.daily = D.daily; S.rot = D.rotation.slice(); S.anim = D.animate;
    S.season = D.touches; S.order = D.order.slice(); S.sound = D.sound;
    S.off = D.touchesOff.slice();
    S.todayLabel = D.todayLabel; S.touchLabels = D.touchLabels || {}; SXDATE = D.touchDays || {};
    $$('[data-st-theme] button').forEach(function (b) {
      var cur = 'auto';
      try { cur = root.localStorage.getItem('kestrel-theme') || 'auto'; } catch (e) { /* no storage */ }
      var on = b.value === cur;
      b.classList.toggle('is-on', on); b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    applyTextSize(D.textSize);
    /* The pane's own load owns the html attribute (it brings a fresh snapshot): a status poll
       swaps in without it and must not rewrite the attribute from the stale one it did not
       bring - the Reduce motion switch reset itself on every /status/rail poll (D-UI-913). */
    if (fresh) {
      doc.documentElement.classList.toggle('st-rm', !!D.reduceMotion);
      doc.documentElement.setAttribute('data-reduce-motion', D.reduceMotion ? '1' : '0');
    }
    syncSummary();
  }
  function sceneName(id) { var s = sceneById(id); return s ? s.name : id; }
  function nextTouch() {
    if (!S.season) return 'Off. Your choices are saved.';
    var now = new Date(); now.setHours(0, 0, 0, 0);
    var best = null;
    seasons().forEach(function (s) {
      var d = SXDATE[s.id];
      if (!d || S.off.indexOf(s.id) >= 0) return;
      var dt = new Date(now.getFullYear(), d[0] - 1, d[1]);
      if (dt < now) dt = new Date(now.getFullYear() + 1, d[0] - 1, d[1]);
      if (!best || dt < best.dt) best = { dt: dt, s: s, d: d };
    });
    return best ? 'Next: ' + best.s.name + ' · around ' + (S.touchLabels[best.s.id] || '') : 'All touches are off.';
  }
  function syncSummary() {
    var line = $('#st-scene-line');
    if (line && scenes().length) {
      line.textContent = S.daily
        ? sceneName(effective()) + ' today. Changes daily, ' + rotation().length + ' of ' + scenes().length + ' in rotation.'
        : (S.scene === 'none' ? 'None' : sceneName(S.scene));
    }
    var nx = $('#st-next-touch'); if (nx) nx.textContent = nextTouch();
    var cnt = $('#st-touch-count');
    if (cnt) { var tot = seasons().length; cnt.textContent = (tot - S.off.length) + ' of ' + tot + ' on'; }
    paintBand();
  }
  function paintBand() {
    var band = $('.st-page .k-scene');
    if (!band || !root.KSceneBand) return;
    var want = effective();
    root.KSceneBand.setAnimate(band, S.anim);
    if (band.getAttribute('data-scene') !== want) {
      band.setAttribute('data-scene', want);
      root.KSceneBand.render(band);
    }
  }

  var mg = { kind: null, tab: 'nature', sel: null, msg: '', msgT: 0 };  // reset by mount
  function mgOpen(kind) {
    mg.kind = kind;
    mg.tab = 'nature';
    mg.msg = '';
    var items = kind === 'scenes' ? [{ id: S.daily ? effective() : S.scene }] : seasons();
    mg.sel = kind === 'scenes' ? items[0].id : (items[0] || {}).id;
    mgDraw();
  }
  function mgItems() {
    if (mg.kind === 'scenes') {
      var list = scenes().map(function (s) { return { id: s.id, name: s.name, sub: s.moves || '' }; });
      if (!S.daily) list.push({ id: 'none', name: 'None', sub: 'Plain sky, no artwork' });
      return list;
    }
    var g = GROUPS.filter(function (x) { return x[1] === mg.tab; })[0][0];
    return seasons().filter(function (s) { return s.group === g; })
      .map(function (s) { return { id: s.id, name: s.name, sub: s.when || '' }; });
  }
  function mgDraw() {
    var body = $('#st-mg-' + mg.kind + '-body');
    if (!body) return;
    var sc = mg.kind === 'scenes';
    var items = mgItems();
    if (!items.some(function (x) { return x.id === mg.sel; })) mg.sel = items[0] && items[0].id;
    var rot = rotation();
    var master = sc ? S.daily : S.season;
    var radio = sc && !S.daily;
    var cur = items.filter(function (x) { return x.id === mg.sel; })[0] || items[0] || { name: '', sub: '' };
    var onN = sc ? items.filter(function (x) { return rot.indexOf(x.id) >= 0; }).length
      : items.filter(function (x) { return S.off.indexOf(x.id) < 0; }).length;
    var title = sc ? 'Scenes' : 'Seasonal touches';
    var desc = sc ? (S.daily ? 'Changes daily. Today: ' + sceneName(effective()) + '.' : 'Shows one scene all the time.')
      : 'Small extras over your scene on a few dates a year.';
    var tabs = sc ? '' : '<div class="st-mgtabs" role="group">' + GROUPS.map(function (g) {
      var n = seasons().filter(function (s) { return s.group === g[0]; }).length;
      return '<button type="button" data-mgtab="' + g[1] + '" class="' + (g[1] === mg.tab ? 'is-on' : '') +
        '" aria-pressed="' + (g[1] === mg.tab) + '">' + esc(g[0]) + '<i>' + n + '</i></button>';
    }).join('') + '</div>';
    var rows = items.map(function (x) {
      var checked = sc ? rot.indexOf(x.id) >= 0 : S.off.indexOf(x.id) < 0;
      var ctl = radio
        ? '<input type="radio" name="st-mg-r" data-mgrad="' + esc(x.id) + '"' + (S.scene === x.id ? ' checked' : '') + ' aria-label="Use ' + esc(x.name) + '">'
        : '<input type="checkbox" data-mgcb="' + esc(x.id) + '"' + (checked ? ' checked' : '') + ' aria-label="' + (sc ? 'Include ' + esc(x.name) + ' in rotation' : 'Show ' + esc(x.name)) + '">';
      return '<div class="st-mgrow' + (x.id === mg.sel ? ' is-on' : '') + '">' + ctl +
        '<button type="button" class="st-mgname" data-mgrow="' + esc(x.id) + '" title="' + esc(x.name) + '"><b>' + esc(x.name) + '</b><span>' + esc(x.sub) + '</span></button></div>';
    }).join('');
    var count = mg.msg || (radio ? 'Showing ' + (S.scene === 'none' ? 'None' : sceneName(S.scene)) : onN + ' of ' + items.length + (sc ? ' in rotation' : ' on'));
    var acts = radio ? '' : '<span class="st-lnks"><button type="button" class="k-link" data-mgall>Select all</button><span aria-hidden="true">/</span><button type="button" class="k-link" data-mgclr>Clear</button></span>';
    var hint = sc ? (S.daily ? 'Checkboxes include. Names preview.' : 'Choose one scene. Names preview.') : 'Checkboxes turn on. Names preview.';
    var useBtn = radio
      ? '<button type="button" class="k-btn k-btn--sm k-btn--primary" data-mguse' + (S.scene === mg.sel ? ' disabled' : '') + '>' + (S.scene === mg.sel ? 'In use' : 'Use this scene') + '</button>'
      : '<button type="button" class="k-btn k-btn--sm" data-mgreplay>Replay preview</button>';
    var touchArt = !sc && !seasonById(cur.id) ? ' (art coming)' : '';
    body.innerHTML = '<div class="st-mgh"><div class="k-grow"><h3>' + title + '</h3><p>' + esc(desc) + '</p></div>' +
      '<label class="st-mgon"><span>' + (master ? 'On' : 'Off') + '</span><input type="checkbox" class="st-check" data-mgmaster' + (master ? ' checked' : '') + ' aria-label="' + (sc ? 'Change scene daily' : 'Seasonal touches') + '"></label></div>' +
      tabs + '<div class="st-mggrid"><div class="st-mgcard' + (!sc && !S.season ? ' is-dim' : '') + '"><p class="st-mghint">' + hint + (!sc && !S.season ? ' Off. Your choices are saved.' : '') + '</p>' +
      '<div class="st-mgct"><span>' + esc(count) + '</span>' + acts + '</div><div class="st-mglist">' + rows + '</div></div>' +
      '<div class="st-mgcard st-mgpv"><h4>' + esc(cur.name) + '</h4><p class="st-mgsub">' + esc(cur.sub + touchArt) + '</p>' +
      '<div class="st-mgart"><div class="st-mgttl" aria-hidden="true">Today<small>' + esc(S.todayLabel || '') + '</small></div>' +
      '<div class="k-scene" id="st-mg-band-' + mg.kind + '" data-scene="' + (sc ? esc(cur.id) : esc(effective())) + '" data-touch="' + (sc ? '' : esc(cur.id)) + '" data-animate="' + (S.anim ? 1 : 0) + '"></div></div>' +
      '<div class="st-mgfoot"><span class="k-pill k-pill--info">Preview only</span><small>Previewing does not change your choices.</small></div><div class="st-mgfoot">' + useBtn + '</div></div></div>';
    /* The band is looked up inside the body just written: the two managers each have their own
       band (issue 254), so a render for the visible one can never land in the hidden one. */
    var band = body.querySelector('.k-scene');
    if (band && root.KSceneBand) root.KSceneBand.render(band);
  }
  function mgMsg(text) {
    mg.msg = text; cx.clear(mg.msgT);
    mg.msgT = cx.after(2600, function () { mg.msg = ''; if (mg.kind) mgDraw(); });
    mgDraw();
  }
  function saveUi(key, value, quiet) {
    return post('/settings/ui', { key: key, value: value, quiet: !!quiet }).then(function (res) {
      if (!res.ok) { toast(res.message); return res; }
      say(res.message, res.undoUrl);
      return res;
    });
  }
  function offServer() { return S.off.map(function (id) { return JS_TOUCH[id]; }).filter(Boolean); }

  function onMgClick(e) {
    var t = e.target;
    if (!mg.kind || !t || !t.closest || !t.closest('.st-mgbody')) return;
    var tab = t.closest('[data-mgtab]');
    if (tab) { mg.tab = tab.getAttribute('data-mgtab'); mg.sel = null; mgDraw(); return; }
    var row = t.closest('[data-mgrow]');
    if (row) { mg.sel = row.getAttribute('data-mgrow'); mgDraw(); return; }
    if (t.closest('[data-mgreplay]')) {
      var body = t.closest('.st-mgbody'), b = body && body.querySelector('.k-scene');
      if (b) { b.removeAttribute('data-rendered'); root.KSceneBand.render(b); }
      return;
    }
    if (t.closest('[data-mguse]')) { useScene(mg.sel); return; }
    var all = t.closest('[data-mgall]'), clr = t.closest('[data-mgclr]');
    if (all || clr) {
      if (mg.kind === 'scenes') {
        if (all) { S.rot = (S.order.length ? S.order : scenes().map(function (s) { return s.id; })).slice(); }
        else { var keep = rotation().indexOf(mg.sel) >= 0 ? mg.sel : rotation()[0]; S.rot = [keep]; mgMsg('Kept ' + sceneName(keep) + '. Tick more to add.'); }
        saveUi('ui.scene_rotation', rotation()).then(function () { syncSummary(); mgDraw(); });
      } else {
        var ids = mgItems().map(function (x) { return x.id; });
        S.off = all ? S.off.filter(function (x) { return ids.indexOf(x) < 0; })
                    : S.off.filter(function (x) { return ids.indexOf(x) < 0; }).concat(ids);
        saveUi('ui.touches_off', offServer(), true).then(function () { syncSummary(); mgDraw(); });
      }
      return;
    }
  }
  function onMgChange(e) {
    var t = e.target;
    if (!mg.kind || !t || !t.closest || !t.closest('.st-mgbody')) return;
    if (t.hasAttribute('data-mgmaster')) {
      if (mg.kind === 'scenes') { S.daily = t.checked; saveUi('ui.scene_daily', S.daily).then(function () { syncSummary(); mgDraw(); }); }
      else { S.season = t.checked; saveUi('ui.touches_enabled', S.season).then(function () { syncSummary(); mgDraw(); }); }
      var pt = $('[data-st-key="ui.touches_enabled"]'); if (pt && mg.kind !== 'scenes') pt.checked = S.season;
      return;
    }
    if (t.hasAttribute('data-mgrad')) { useScene(t.getAttribute('data-mgrad')); return; }
    if (t.hasAttribute('data-mgcb')) {
      var id = t.getAttribute('data-mgcb');
      if (mg.kind === 'scenes') {
        var has = S.rot.indexOf(id) >= 0;
        var next = has ? S.rot.filter(function (x) { return x !== id; }) : S.rot.concat([id]);
        if (!next.length) { t.checked = true; mgMsg('Keep at least one scene.'); return; }
        S.rot = next;
        saveUi('ui.scene_rotation', rotation()).then(function () { syncSummary(); mgDraw(); });
      } else {
        S.off = t.checked ? S.off.filter(function (x) { return x !== id; }) : S.off.concat([id]);
        saveUi('ui.touches_off', offServer(), true).then(function () { syncSummary(); mgDraw(); });
      }
    }
  }
  function useScene(id) {
    S.scene = id;
    saveUi('ui.scene', id).then(function () { syncSummary(); mgDraw(); });
  }
  function onClosed(e) {
    if (e.target && e.target.id && /^st-mg-/.test(e.target.id)) mg.kind = null;
  }
  // Re-drawn after an Undo reloads the section: the managers read the fresh data.
  function onAfterSettle() { if (mg.kind) { initPrefs(); mgDraw(); } }

  /* ------------------------------------------------------------------------ search entries */
  // The palette (Ctrl K) lists these under "Settings: ...", each with plain synonyms, so a person
  // can type "sleep" or "phone" and land on the control. The target is #section/element.
  var INDEX = [
    ['How should Kestrel run (online model, local, both)', 'computer', 'st-mode'],
    ['Setup checklist (Ollama, download models)', 'computer', 'st-chk'],
    ['Keep this computer awake (sleep)', 'computer', 'st-everyday'],
    ['Start with my computer (login, tray)', 'computer', 'st-everyday'],
    ['Check for updates (version)', 'computer', 'updates'],
    ['Rules that hide roles (filters)', 'roles', 'st-rules'],
    ['Pay below your minimum (salary)', 'roles', 'st-rules'],
    ['Score cutoffs (strong match, worth a look)', 'roles', 'st-cut'],
    ['Hidden companies (unhide)', 'roles', 'st-hidden'],
    ['What matters most (weights)', 'scoring', 'st-w'],
    ['What Kestrel has learned (ratings)', 'scoring', 'st-learn'],
    ['Export my ratings', 'scoring', 'st-ratings'],
    ['Forget my ratings (reset learning)', 'scoring', 'st-forget-dz'],
    ['Confidential mode (hide employer)', 'privacy', 'st-conf'],
    ['Access from other devices (phone, wifi, QR code)', 'privacy', 'st-access'],
    ['Connect an AI assistant (MCP, Claude Desktop)', 'privacy', 'st-mcp'],
    ['Browser extension (Chrome, Firefox, connection key)', 'extension', 'st-xt-key'],
    ['Extension switches (scores on job boards, toolbar count)', 'extension', 'st-xt-does'],
    ['Backups (download, restore)', 'data', 'st-backups'],
    ['Import past applications (csv, spreadsheet)', 'data', 'st-imp'],
    ['Your contacts (LinkedIn connections)', 'data', 'st-ct'],
    ['Diagnostics (logs, troubleshooting)', 'data', 'st-diag'],
    ['Restart setup or Clear everything (reset)', 'data', 'st-danger'],
    ["What you're looking for (employment, consulting)", 'preferences', 'st-tracks'],
    ['Theme and color scheme (dark, light, accent)', 'preferences', 'st-appearance'],
    ['Your picture (avatar, photo)', 'preferences', 'st-picture'],
    ['Scene and seasonal touches (holiday, artwork)', 'preferences', 'st-appearance'],
    ['Text size and reduce motion (font, animation)', 'preferences', 'st-appearance'],
    ['Classic page loads (page changes, reload)', 'preferences', 'st-appearance'],
    ['Region (date format, time, currency)', 'preferences', 'st-region'],
    ['Notifications (alerts, sound, quiet hours)', 'preferences', 'st-notify']
  ];
  function registerSearch() {
    var A = root.Alpine;
    var host = doc.documentElement;
    var data = null;
    try { data = A && A.$data ? A.$data(host) : null; } catch (e) { data = null; }
    if (!data || !data.pages) return false;
    if (data.__stIndexed) return true;   // an earlier visit added them: the root outlives the page
    INDEX.forEach(function (r) { data.pages.push({ label: 'Settings: ' + r[0], href: '/settings#' + r[1] + '/' + r[2] }); });
    data.__stIndexed = true;
    return true;
  }

  function initFlyouts() { /* the shared script wires the flyouts; nothing to do here */ }

  /* --------------------------------------------------------------------------------- mount */
  function start() {
    initPrefs();
    onHash();
    replayToast();
    if (!registerSearch()) {
      cx.on(doc, 'alpine:initialized', registerSearch, { once: true });
      cx.after(600, registerSearch);
    }
  }

  root.KUI.page.define('settings', {
    mount: function (main, ctx) {
      cx = ctx;
      current = 'computer'; shown = false; lastFocus = '';
      S = { scene: 'mountains', daily: true, rot: [], anim: true, season: true, off: [], order: [],
            sound: true };
      D = null; SXDATE = {};
      mg = { kind: null, tab: 'nature', sel: null, msg: '', msgT: 0 };
      ctx.on(doc, 'k-toast', onToastUndo, true);
      ctx.on(doc, 'htmx:load', onSettleLoad);
      ctx.on(doc, 'htmx:beforeRequest', onPollRequest);
      unsettled = [];
      FLUSH_ON.forEach(function (type) { ctx.on(doc, type, flushSettle, true); });
      ctx.on(doc, 'change', onChange);
      ctx.on(doc, 'click', onClick);
      ctx.on(doc, 'input', onInput);
      ctx.on(doc, 'change', onAccessChange);
      ctx.on(doc, 'change', onForgetChange);
      ctx.on(doc, 'htmx:beforeRequest', onBeforeRequest);
      ctx.on(doc, 'htmx:afterSwap', onAfterSwap);
      ctx.on(doc, 'htmx:afterRequest', onAfterRequest);
      ctx.on(doc, 'htmx:load', onPrefsLoad);
      ctx.on(doc, 'click', onMgClick);
      ctx.on(doc, 'change', onMgChange);
      ctx.on(doc, 'k-closed', onClosed);
      ctx.on(doc, 'htmx:afterSettle', onAfterSettle);
      ctx.on(root, 'hashchange', onHash);
      // The two heavy sections load quietly once the page is up (the window's load, which a page
      // arrived at in place has long had): 600 ms after it.
      if (doc.readyState === 'complete') ctx.after(600, prefetch);
      else ctx.on(root, 'load', function () { ctx.after(600, prefetch); }, { once: true });
      start();
      ctx.onUnmount(function () {
        // The key form's marker belongs to this visit.
        delete root.__stKeyOp;
      });
    }
  });
})(typeof window !== 'undefined' ? window : globalThis);
