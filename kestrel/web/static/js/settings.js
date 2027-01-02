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
  var UNSAVED = 'Could not save that. Try again.';
  /* What the queue below waits for is given up after this long, so one request without an answer
     never holds up the rest. Longer than the server's own wait for its database (5 s), so a busy
     save is answered, not cut off. */
  var LIMIT = 15000;
  function limited(opts) {
    var ac = new root.AbortController();
    root.setTimeout(function () { ac.abort(); }, LIMIT);
    opts.signal = ac.signal;
    return opts;
  }
  /* WebKit drops the requests in flight as soon as the page begins to leave, before `pagehide`.
     That is not a failed save: the queue stays as it is for leaving() to send. A page still here
     after LIMIT (it was a download) is told of the failure then. */
  var unloading = false;
  root.onbeforeunload = function () {
    unloading = true;
    root.setTimeout(function () { unloading = false; }, LIMIT);
  };
  function ask(url, opts) {   // resolves to the answer's text
    return root.fetch(url, opts).then(function (r) { return r.text(); }).catch(function (e) {
      if (!unloading) throw e;
      return new Promise(function (_, no) { root.setTimeout(function () { no(e); }, LIMIT); });
    });
  }
  var going = false;   // the window is going: what is posted now has to outlive it
  function post(url, body, inQueue) {
    var opts = {
      method: 'POST', credentials: 'same-origin', keepalive: going,
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) };
    return ask(url, inQueue ? limited(opts) : opts).then(JSON.parse)
      .catch(function (e) { return { ok: false, late: e.name === 'AbortError', message: UNSAVED }; });
  }

  /* Saves and Undos go one at a time, in the order pressed (D-TEST-37907). `saved` is what the
     server last confirmed (the section's #st-prefs-data); S, which the page draws, is that plus
     the presses still waiting. So each save is built on the state the one before it confirmed, an
     older answer never replaces a newer choice, and a failed save leaves what the server has. */
  var KEYS = {
    'ui.scene': 'scene', 'ui.scene_daily': 'daily', 'ui.scene_rotation': 'rotation',
    'ui.scene_animate': 'animate', 'ui.touches_enabled': 'touches', 'ui.touches_off': 'touchesOff',
    'ui.text_size': 'textSize', 'ui.reduce_motion': 'reduceMotion', 'ui.classic_nav': 'classicNav',
    'notify.sound': 'sound', 'notify.sound_name': 'soundName', 'notify.quiet_hours': 'quiet',
    'notify.sound_volume': 'volume', 'ui.avatar': 'avatar', 'ui.scheme': 'scheme',
    'tracks.enabled': 'tracks', desktop: 'desktop', matches: 'matches', followups: 'followups',
    stories: 'stories', runs: 'runs', attention: 'attention',
    'region.date_format': 'dateFormat', 'region.time_format': 'timeFormat' };
  var saved = null, S = {};
  var stale = false;         // the last read failed: `saved` may be older than what the server has
  var jobs = [], turns = 0;  // turns: counted as each job starts and ends, to tell a late read
  function queued(job) {     // {run, apply(state), after, and for leaving: key, sent, send(was), undo}
    jobs.push(job);
    root.onpagehide = leaving;   // while something waits, on whatever page of Kestrel that is
    restate();
    if (jobs.length === 1) nextJob();
  }
  function nextJob() {
    var job = jobs[0];
    if (!job) { root.onpagehide = null; return; }
    turns++;
    var end = function () {
      turns++;
      jobs.shift();
      restate();
      followScheme();
      if (job.after) job.after();
      nextJob();
    };
    Promise.resolve().then(job.run).then(end, end);
  }
  /* The window closes or loads another document with changes waiting: each setting's last value is
     sent now, without waiting for the save in flight. If that one is for the same setting, this one
     may replace what it saved as well as what was there before. The one in flight is sent again,
     since it may go with the window; the server takes the same value twice. A waiting Undo is sent when
     nothing else of its setting is on the way; with a newer change to the same setting neither can
     be worked out without the answer, and both are dropped. */
  function leaving() {
    var some = false;
    going = true;
    jobs.forEach(function (job) {
      if (!job.key) return;
      some = true;
      if (job.undo && 'sent' in job) return;
      var same = jobs.filter(function (j) { return j.key === job.key; });
      if (same[same.length - 1] !== job) return;
      if (same.length > 1 && same.some(function (j) { return j.undo; })) return;
      job.send('sent' in same[0] ? [same[0].sent] : []);
    });
    going = false;
    // The next document may be drawn before these arrive: it reads the values again (initPrefs).
    if (some) { try { root.sessionStorage.setItem('stLeft', '1'); } catch (e) { /* private window */ } }
  }
  // After the presses still waiting, so none is lost.
  function reloadLast() { queued({ run: function () { root.location.reload(); } }); }
  function restate() {
    if (!saved) return;
    S = Object.assign({}, saved);
    jobs.forEach(function (j) { if (j.apply) j.apply(S); });
    paintPrefs();
  }
  /* The saved values, from a fresh render of the section, whichever section is on screen. Only
     they are taken from it: the controls are drawn in place, from S. A save made since the read
     was asked for makes it too old: it is asked for again, in its turn. */
  function readPrefs() {
    var asked = turns;
    return ask('/settings/section/preferences', limited({ credentials: 'same-origin' }))
      .then(function (html) {
        if (asked !== turns) { queued({ run: readPrefs }); return; }
        var fresh = new root.DOMParser().parseFromString(html, 'text/html');
        saved = JSON.parse(fresh.querySelector('#st-prefs-data').textContent);
        stale = false;
        var now = $('#st-fmt-preview'), then = fresh.querySelector('#st-fmt-preview');
        if (now && then) now.textContent = then.textContent;
        restate();
      })
      .catch(function () { stale = true; });
  }
  /* What a save of one of KEYS posts. `was` lists the values it may replace: the server refuses it
     when the setting holds another, so a save that arrives late, or from a second open tab, never
     replaces a choice it did not know of (D-UI-39621). */
  function savePref(key, value, was, quiet) {
    if (key === 'ui.scheme') return post('/settings/prefs/scheme', { scheme: value, was: was }, true);
    if (key === 'tracks.enabled') {
      return post('/settings/prefs/tracks', { employment: value.indexOf('employment') >= 0,
        consulting: value.indexOf('consulting') >= 0, was: was }, true);
    }
    if (key.indexOf('.') < 0) return post('/settings/prefs/notify', { group: key, on: value, was: was }, true);
    var out = function (v) {
      return key === 'ui.touches_off' ? v.map(function (id) { return JS_TOUCH[id]; }) : v;
    };
    return post('/settings/ui', { key: key, quiet: !!quiet, value: out(value), was: was.map(out) }, true);
  }
  /* Save one of KEYS. `change` gives the new value from a state, so it is worked out again on the
     confirmed one when its turn comes. */
  function saveUi(key, change, quiet) {
    var name = KEYS[key];
    var job = {
      key: key,
      apply: function (st) { st[name] = change(st); },
      send: function (was) { savePref(key, S[name], [saved[name]].concat(was), quiet); },
      run: function run() {
        // Never worked out from a value known to be old.
        if (stale) return readPrefs().then(function () { if (stale) toast(UNSAVED); else return run(); });
        var value = job.sent = change(saved);
        return savePref(key, value, [saved[name]], quiet).then(function (res) {
          if (!res.ok) { toast(res.message); return readPrefs(); }
          saved[name] = value;
          if (res.reload) {
            try { root.sessionStorage.setItem('stToast', res.message); } catch (err) { /* private window */ }
            reloadLast();
            return;
          }
          if (res.preview) { var p = $('#st-fmt-preview'); if (p) p.textContent = res.preview; }
          if (key === 'ui.avatar') refreshTopAvatar();
          say(res.message, res.undoUrl, null, 'preferences', key);
        });
      },
      // The dates the section shows follow the format.
      after: key.indexOf('region.') === 0 ? function () { readPrefs(); } : null
    };
    queued(job);
  }

  /* The pane that holds the control, so an Undo can load that section again in place. */
  var current = 'computer';
  var shown = false;

  /* Load a section again; with `card`, only the card of that id, so what is typed in the others
     stays (D-UI-39624).
     One reload per pane or card at a time (D-UI-860). The pane itself is the request's source: without
     one, htmx files every reload under the page body, where a later Settings load replaces a
     queued one and the promise settles before the request is even sent. A save answered while
     a reload is on its way asks for another: the reload in flight was rendered before that save,
     so a fresh one follows once it lands (htmx would queue it on the pane it is about to replace
     and then drop it, leaving the older render on screen). */
  var reloading = {};
  function refreshPane(pane, card) {
    var id = card || 'st-pane-' + pane, busy = reloading[id];
    if (busy) { busy.again = true; return; }
    var el = doc.getElementById(id);
    if (!el || !root.htmx) return;
    var url = '/settings/section/' + pane;
    var track = $('[data-testid^="st-track-"].is-on', el);
    if (track) url += '?track=' + track.getAttribute('data-testid').replace('st-track-', '');
    busy = reloading[id] = { again: false };
    var landed = function () {
      reloading[id] = null;
      if (busy.again) refreshPane(pane, card);
    };
    root.htmx.ajax('GET', url, { source: el, target: el, swap: 'outerHTML', select: '#' + id })
      .then(landed, landed);
  }

  /* A message from a save, with an Undo that asks the server to put back exactly that change and
     says so when it cannot ("This can no longer be undone."). `refresh` names what to load again
     afterwards: a fragment and where it goes, else `pane`, the section the control sits in (not
     the one on screen when Undo is pressed), or only its `card`. `key` is the one of KEYS it
     changed. */
  function say(message, undoUrl, refresh, pane, key, card) {
    if (!message) return;
    var opts = {};
    pane = pane || current;
    if (undoUrl) {
      var prefs = pane === 'preferences' && !refresh;
      var undo = function () {
        var opts = { method: 'POST', credentials: 'same-origin', keepalive: true };
        return ask(undoUrl, prefs ? limited(opts) : opts)
          .then(JSON.parse)
          .catch(function (e) {
            return { ok: false, message: e.name === 'AbortError' ? UNSAVED : 'This can no longer be undone.' };
          })
          .then(function (res) {
            toast(res.ok ? (res.message || 'Put back.') : res.message, res.ok ? {} : { code: res.code });
            if (res.ok && res.reload) { reloadLast(); return; }
            if (prefs) return readPrefs();
            if (!res.ok) return;
            if (refresh && refresh.refresh && root.htmx) {
              root.KUI.send('GET', refresh.refresh, { target: refresh.target, swap: 'outerHTML' });
            } else {
              refreshPane(pane, card);
            }
          });
      };
      opts.undo = function () {
        if (!prefs) { undo(); return; }
        if (key === 'ui.scheme') schemePicked = true;
        var job = { key: key, undo: true, run: function () { job.sent = true; return undo(); },
          send: function () { root.fetch(undoUrl, { method: 'POST', credentials: 'same-origin', keepalive: true }); } };
        queued(job);
        mgFocus();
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
  function reducedMotion() { return root.KUI.reduced(); }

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
      host.innerHTML = '<p class="st-dsm" role="status">Loading…</p>';
      load(host).then(land, function () {
        host.innerHTML = '<p class="st-dsm" role="alert">Kestrel could not load this page. Try again in a moment.</p>';
      });
      return;
    }
    land();
  }
  // A section that did not come (KUI.send gives up after its limit, and a refusal draws nothing)
  // is asked for when opened again.
  function load(host, headers) {
    host.setAttribute('data-st-loaded', '1');
    return root.KUI.send('GET', host.getAttribute('data-st-lazy'),
      { target: '#' + host.id, swap: 'innerHTML', headers: headers })
      .then(function () { if (!host.querySelector('.st-panebody')) throw new Error('not loaded'); })
      .catch(function (e) { host.removeAttribute('data-st-loaded'); throw e; });
  }
  /* The two heavy sections load quietly once the page is up, so opening them shows the section
     (and its entry motion) at once instead of a Loading line. */
  function prefetch() {
    if (!root.htmx) return;
    $$('[data-st-lazy]').forEach(function (h) {
      if (h.getAttribute('data-st-loaded')) return;
      load(h, {'X-Kestrel-Background': '1'}).catch(function () {
        if (h.isConnected && !h.hidden) onHash();  // opened meanwhile: ask again, and say Loading
      });
    });
  }
  function onHash() { var r = route(); show(r.sec, r.find); }

  /* ------------------------------------------------------------------- saving the controls */
  function bodyFor(el) {
    var url = el.getAttribute('data-st-url') || '/settings/ui';
    var key = el.getAttribute('data-st-key');
    if (url === '/settings/ui') return { url: url, body: { key: key, value: el.checked, was: [!el.checked] } };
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
    if (el.matches('[data-st-quiet], [data-st-quiet-toggle]')) {
      var part = {};
      part[el.getAttribute('data-st-quiet') || 'enabled'] = el.type === 'checkbox' ? el.checked : el.value;
      saveUi('notify.quiet_hours', function (st) { return Object.assign({}, st.quiet, part); });
      return;
    }
    if (el.matches('input[type="checkbox"][data-st-key]')) {
      if (el.hasAttribute('data-st-access')) return;
      var on = el.checked, track = el.getAttribute('data-st-track');
      if (track) {
        var pick = function (st) {
          return ['employment', 'consulting'].filter(function (t) { return t === track ? on : st.tracks.indexOf(t) >= 0; });
        };
        if (pick(S).length) { saveUi('tracks.enabled', pick); return; }
        el.checked = true;
        var note = $('#st-trk-note');
        if (note) { note.textContent = 'Keep at least one on.'; cx.after(3000, function () { note.textContent = ''; }); }
        return;
      }
      var req = bodyFor(el), key = el.getAttribute('data-st-key');
      if (KEYS[key]) { saveUi(key, function () { return on; }); return; }
      var pane = el.closest('[data-st-sec]').getAttribute('data-st-sec'), card = el.closest('.st-card').id;
      // The section may have been loaded again since the press.
      var draw = function (v) { ($('[data-st-key="' + key + '"]') || el).checked = v; };
      var job = {
        key: key,
        apply: function () { draw(on); },
        send: function () { post(req.url, req.body, true); },
        run: function () {
          job.sent = on;
          return post(req.url, req.body, true).then(function (res) {
            if (res.ok) { say(res.message, res.undoUrl, null, pane, key, card); return; }
            draw(!on);
            toast(res.message);
            if (res.late) refreshPane(pane, card);   // the server may still have it
          });
        }
      };
      queued(job);
      return;
    }
    if (el.matches('select[data-st-ui-sel]')) {
      var picked = el.value;
      saveUi(el.getAttribute('data-st-ui-sel'), function () { return picked; });
      return;
    }
    if (el.id === 'st-vol') {
      var volume = +el.value / 100;
      saveUi('notify.sound_volume', function () { return volume; }, true);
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
      saveUi(seg.getAttribute('data-st-ui-seg'), function () { return b.value; });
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
      schemePicked = true;
      if (root.KUI) root.KUI.setScheme(id);
      saveUi('ui.scheme', function () { return id; });
      return;
    }
    var av = t.closest('[data-st-avatar]');
    if (av) {
      var v = av.getAttribute('data-st-avatar');
      saveUi('ui.avatar', function () { return v; });
      return;
    }
    if (t.closest('#st-photo-remove')) {
      post('/settings/prefs/avatar/photo/remove', {}).then(function (res) {
        toast(res.message);
        if (res.ok) { queued({ run: readPrefs }); refreshTopAvatar(); }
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
        // An answer draws the card again. With none, or a refusal, it is on until the server says
        // otherwise.
        var redraw = function () {
          if (!sw.isConnected) return;
          sw.checked = true;
          root.KUI.send('GET', '/settings/privacy/access', { target: '#st-access', swap: 'outerHTML',
            headers: {'X-Kestrel-Background': '1'} }).catch(function () {});
        };
        root.KUI.send('POST', '/settings/privacy/access', {
          target: '#st-access', swap: 'outerHTML', values: { on: '0' } }).then(redraw, redraw);
      }
    }
  }

  function copy(text) {
    var refused = function () { toast('Could not copy. Select the address and copy it.'); };
    try {
      var p = root.navigator.clipboard.writeText(text);
      if (p && p.then) p.then(function () { toast('Address copied.'); }, refused);
      else toast('Address copied.');
    } catch (e) { refused(); }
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

  /* ----------------------------------------------------------------------------------- sound */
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
    var art = src ? src.innerHTML : S.photo && kind === 'photo' ? '<img src="' + esc(S.photo) + '" alt="">' : '';
    if (big) {
      big.className = 'st-av st-big st-a-' + kind;
      if (art && big.innerHTML !== art) big.innerHTML = art;
    }
    var remove = $('#st-photo-remove');
    if (remove) remove.hidden = !S.photo;
    $$('[data-st-avatar]').forEach(function (b) {
      var on = b.getAttribute('data-st-avatar') === kind;
      b.classList.toggle('is-on', on); b.setAttribute('aria-checked', on ? 'true' : 'false');
    });
  }
  // The top bar shows the same picture: ask for it again and swap it in place (it fades in).
  function refreshTopAvatar() {
    if (root.htmx && $('#k-topavatar')) {
      root.KUI.send('GET', '/ui/avatar', { target: '#k-topavatar', swap: 'outerHTML', headers: {'X-Kestrel-Background': '1'} });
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
        say(res.message, res.undoUrl, null, 'preferences');
        queued({ run: readPrefs });   // before the next save, which is worked out from it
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
    if (jobs.length) restate();   // what came in was drawn without the waiting presses
    var t = e.detail && e.detail.target;
    if (!t) return;
    if (t.id === 'st-plan-body') {
      var viewing = $('[data-testid="claude-login"]', t) ? 'claude' : 'chatgpt';
      $$('[data-st-plan-view]').forEach(function (button) {
        button.setAttribute('aria-pressed', String(button.dataset.stPlanView === viewing));
      });
    }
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
  /* The one-time messages that survive a reload (a track switch reloads so the sidebar follows). */
  function replayToast() {
    try {
      var m = root.sessionStorage.getItem('stToast');
      if (m) { root.sessionStorage.removeItem('stToast'); toast(m); }
    } catch (e) { /* private window */ }
  }

  /* ------------------------------------------------------------ scenes and seasonal touches */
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
    return order.filter(function (id) { return S.rotation.indexOf(id) >= 0; });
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
  /* This browser's own scheme can differ from the saved one and wins (kestrel-ui.js), and every
     tab shares it. So it is written only by a press here, and once more with what the server
     holds after that press or its Undo; never by a redraw. */
  var schemePicked = false;
  function followScheme() {
    if (!schemePicked || stale || jobs.some(function (j) { return j.key === 'ui.scheme'; })) return;
    schemePicked = false;
    if (root.KUI) root.KUI.setScheme(saved.scheme);
  }
  function paintScheme(id) {
    $$('[data-st-scheme]').forEach(function (x) {
      var on = x.getAttribute('data-st-scheme') === id;
      x.classList.toggle('is-on', on); x.setAttribute('aria-checked', on ? 'true' : 'false');
    });
  }
  function paintTheme() {
    $$('[data-st-theme] button').forEach(function (b) {
      var cur = 'auto';
      try { cur = root.localStorage.getItem('kestrel-theme') || 'auto'; } catch (e) { /* no storage */ }
      var on = b.value === cur;
      b.classList.toggle('is-on', on); b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }
  /* Read once, when the page mounts: what it loaded with is old after the first save (D-UI-913). */
  function initPrefs() {
    var tag = $('#st-prefs-data');
    if (!tag) return;
    paintTheme();
    saved = JSON.parse(tag.textContent);
    restate();
    // Presses from an earlier visit still waiting: this page was rendered without them.
    if (jobs.length) queued({ run: readPrefs });
    // Or sent as the last document went. They can still be on their way for as long as the server
    // waits for its database (5 s).
    var left = null;
    try { left = root.sessionStorage.getItem('stLeft'); root.sessionStorage.removeItem('stLeft'); } catch (e) { /* private window */ }
    if (left) [0, 1000, 6000].forEach(function (ms) { cx.after(ms, function () { queued({ run: readPrefs }); }); });
  }
  /* Draw S: the controls of KEYS in place, what each changes on this page, and an open manager. */
  function paintPrefs() {
    Object.keys(KEYS).forEach(function (key) {
      var v = S[KEYS[key]];
      var box = $('[data-st-key="' + key + '"]'), sel = $('[data-st-ui-sel="' + key + '"]');
      if (box) box.checked = key === 'notify.quiet_hours' ? v.enabled : v;
      if (sel) sel.value = v;
      $$('[data-st-ui-seg="' + key + '"] button').forEach(function (b) {
        b.classList.toggle('is-on', b.value === v);
        b.setAttribute('aria-pressed', b.value === v ? 'true' : 'false');
      });
    });
    $$('[data-st-quiet]').forEach(function (el) {
      el.value = S.quiet[el.getAttribute('data-st-quiet')];
      el.disabled = !S.quiet.enabled;
    });
    $$('[data-st-track]').forEach(function (el) {
      el.checked = S.tracks.indexOf(el.getAttribute('data-st-track')) >= 0;
    });
    var vol = $('#st-vol'), pct = String(Math.round(S.volume * 100));
    if (vol && vol.getAttribute('data-drawn') !== pct) {   // not while it is dragged for another reason
      vol.setAttribute('data-drawn', pct);
      vol.value = pct;
      $('#st-vol-t').textContent = pct + '%';
    }
    paintScheme(S.scheme);
    paintAvatar(S.avatar);
    var html = doc.documentElement;
    applyTextSize(S.textSize);
    html.classList.toggle('st-rm', S.reduceMotion);
    html.setAttribute('data-reduce-motion', S.reduceMotion ? '1' : '0');
    html.setAttribute('data-k-nav', S.classicNav ? '0' : '1');
    var f = $('#st-snd-fold');
    if (f) {
      f.classList.toggle('is-on', S.sound);
      f.toggleAttribute('inert', !S.sound);
      if (S.sound) f.removeAttribute('aria-hidden'); else f.setAttribute('aria-hidden', 'true');
    }
    syncSummary();
    if (mg.kind) mgDraw();
  }
  function sceneName(id) { var s = sceneById(id); return s ? s.name : id; }
  function nextTouch() {
    if (!S.touches) return 'Off. Your choices are saved.';
    var now = new Date(); now.setHours(0, 0, 0, 0);
    var best = null;
    seasons().forEach(function (s) {
      var d = S.touchDays[s.id];
      if (!d || S.touchesOff.indexOf(s.id) >= 0) return;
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
    if (cnt) { var tot = seasons().length; cnt.textContent = (tot - S.touchesOff.length) + ' of ' + tot + ' on'; }
    paintBand();
  }
  function paintBand() {
    var band = $('.st-page .k-scene');
    if (!band || !root.KSceneBand) return;
    var want = effective();
    root.KSceneBand.setAnimate(band, S.animate);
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
    var master = sc ? S.daily : S.touches;
    var radio = sc && !S.daily;
    var cur = items.filter(function (x) { return x.id === mg.sel; })[0] || items[0] || { name: '', sub: '' };
    var onN = sc ? items.filter(function (x) { return rot.indexOf(x.id) >= 0; }).length
      : items.filter(function (x) { return S.touchesOff.indexOf(x.id) < 0; }).length;
    var title = sc ? 'Scenes' : 'Seasonal touches';
    var desc = sc ? (S.daily ? 'Changes daily. Today: ' + sceneName(effective()) + '.' : 'Shows one scene all the time.')
      : 'Small extras over your scene on a few dates a year.';
    var tabs = sc ? '' : '<div class="st-mgtabs" role="group">' + GROUPS.map(function (g) {
      var n = seasons().filter(function (s) { return s.group === g[0]; }).length;
      return '<button type="button" data-mgtab="' + g[1] + '" class="' + (g[1] === mg.tab ? 'is-on' : '') +
        '" aria-pressed="' + (g[1] === mg.tab) + '">' + esc(g[0]) + '<i>' + n + '</i></button>';
    }).join('') + '</div>';
    var rows = items.map(function (x) {
      var checked = sc ? rot.indexOf(x.id) >= 0 : S.touchesOff.indexOf(x.id) < 0;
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
    var html = '<div class="st-mgh"><div class="k-grow"><h3>' + title + '</h3><p>' + esc(desc) + '</p></div>' +
      '<label class="st-mgon"><span>' + (master ? 'On' : 'Off') + '</span><input type="checkbox" class="st-check" data-mgmaster' + (master ? ' checked' : '') + ' aria-label="' + (sc ? 'Change scene daily' : 'Seasonal touches') + '"></label></div>' +
      tabs + '<div class="st-mggrid"><div class="st-mgcard' + (!sc && !S.touches ? ' is-dim' : '') + '"><p class="st-mghint">' + hint + (!sc && !S.touches ? ' Off. Your choices are saved.' : '') + '</p>' +
      '<div class="st-mgct"><span>' + esc(count) + '</span>' + acts + '</div><div class="st-mglist">' + rows + '</div></div>' +
      '<div class="st-mgcard st-mgpv"><h4>' + esc(cur.name) + '</h4><p class="st-mgsub">' + esc(cur.sub + touchArt) + '</p>' +
      '<div class="st-mgart"><div class="st-mgttl" aria-hidden="true">Today<small>' + esc(S.todayLabel || '') + '</small></div>' +
      '<div class="k-scene" id="st-mg-band-' + mg.kind + '" data-scene="' + (sc ? esc(cur.id) : esc(effective())) + '" data-touch="' + (sc ? '' : esc(cur.id)) + '" data-animate="' + (S.animate ? 1 : 0) + '"></div></div>' +
      '<div class="st-mgfoot"><span class="k-pill k-pill--info">Preview only</span><small>Previewing does not change your choices.</small></div><div class="st-mgfoot">' + useBtn + '</div></div></div>';
    // The same list: only what changed is written, so focus and the scroll position stay.
    var shape = mg.kind + mg.tab + radio;
    var had = body.contains(doc.activeElement) ? doc.activeElement : null;
    if (body.getAttribute('data-shape') === shape) mgPatch(body, html);
    else { body.innerHTML = html; body.setAttribute('data-shape', shape); }
    /* The band is looked up inside the body just written: the two managers each have their own
       band (issue 254), so a render for the visible one can never land in the hidden one. */
    var band = body.querySelector('.k-scene');
    if (band && root.KSceneBand) root.KSceneBand.render(band);
    if (had && (!had.isConnected || had.disabled)) mgFocus(had);
  }
  var MG_TEXT = '.st-mgh p, .st-mgon span, .st-mghint, .st-mgct > span:first-child, .st-mgpv h4, ' +
    '.st-mgsub, .st-mgfoot button';
  function mgPatch(body, html) {
    var fresh = doc.createElement('div');
    fresh.innerHTML = html;
    var each = function (sel, fn) {
      var live = $$(sel, body);
      $$(sel, fresh).forEach(function (n, i) { fn(live[i], n); });
    };
    each(MG_TEXT, function (a, b) { if (a.textContent !== b.textContent) a.textContent = b.textContent; });
    each('.st-mgrow, .st-mgcard', function (a, b) { a.className = b.className; });
    each('input', function (a, b) { a.checked = b.checked; });
    each('.st-mgfoot button', function (a, b) { a.disabled = b.disabled; });
    each('.k-scene', function (a, b) {
      ['data-scene', 'data-touch', 'data-animate'].forEach(function (n) { a.setAttribute(n, b.getAttribute(n)); });
    });
  }
  /* Keep the keyboard in the open manager when the control it was on goes: its twin in the new
     list, else the last one used, else the choice in force. */
  function mgFocus(had) {
    var body = mg.kind && $('#st-mg-' + mg.kind + '-body');
    if (!body) return;
    var at = had && Array.prototype.filter.call(had.attributes, function (a) { return /^data-mg/.test(a.name); })[0];
    var to = at && $('[' + at.name + '="' + at.value + '"]:not(:disabled)', body);
    if (!to) to = mg.last && mg.last.isConnected && !mg.last.disabled ? mg.last : null;
    (to || $('.st-mglist input:checked', body) || $('input', body)).focus({ preventScroll: true });
  }
  function mgMsg(text) {
    mg.msg = text; cx.clear(mg.msgT);
    mg.msgT = cx.after(2600, function () { mg.msg = ''; if (mg.kind) mgDraw(); });
    mgDraw();
  }
  function withId(list, id, on) {
    var rest = list.filter(function (x) { return x !== id; });
    return on ? rest.concat([id]) : rest;
  }

  function onMgClick(e) {
    var t = e.target;
    if (!mg.kind || !t || !t.closest || !t.closest('.st-mgbody')) return;
    mg.last = t.closest('button, input') || mg.last;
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
        var keep = rotation().indexOf(mg.sel) >= 0 ? mg.sel : rotation()[0];
        saveUi('ui.scene_rotation', function (st) { return all ? st.order : [keep]; });
        if (clr) mgMsg('Kept ' + sceneName(keep) + '. Tick more to add.');
      } else {
        var ids = mgItems().map(function (x) { return x.id; });
        saveUi('ui.touches_off', function (st) {
          return ids.reduce(function (list, id) { return withId(list, id, !all); }, st.touchesOff);
        }, true);
      }
      return;
    }
  }
  function onMgChange(e) {
    var t = e.target;
    if (!mg.kind || !t || !t.closest || !t.closest('.st-mgbody')) return;
    mg.last = t.closest('button, input') || mg.last;
    if (t.hasAttribute('data-mgmaster')) {
      var on = t.checked;
      saveUi(mg.kind === 'scenes' ? 'ui.scene_daily' : 'ui.touches_enabled', function () { return on; });
      return;
    }
    if (t.hasAttribute('data-mgrad')) { useScene(t.getAttribute('data-mgrad')); return; }
    if (t.hasAttribute('data-mgcb')) {
      var id = t.getAttribute('data-mgcb'), tick = t.checked;
      if (mg.kind === 'scenes') {
        if (!withId(S.rotation, id, tick).length) { t.checked = true; mgMsg('Keep at least one scene.'); return; }
        saveUi('ui.scene_rotation', function (st) {
          var picked = withId(st.rotation, id, tick);
          return st.order.filter(function (x) { return picked.indexOf(x) >= 0; });
        });
      } else {
        saveUi('ui.touches_off', function (st) { return withId(st.touchesOff, id, !tick); }, true);
      }
    }
  }
  function useScene(id) { saveUi('ui.scene', function () { return id; }); }
  function onClosed(e) {
    if (e.target && e.target.id && /^st-mg-/.test(e.target.id)) mg.kind = null;
  }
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
      ctx.on(doc, 'click', onMgClick);
      ctx.on(doc, 'change', onMgChange);
      ctx.on(doc, 'k-closed', onClosed);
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
