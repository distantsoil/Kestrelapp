/* Applications / Leads page script (D-UI-100). Plain script, delegated on the document, so a swap
   of the board, the rail or the panel never needs re-binding. The server does every write (HTMX
   posts) and answers with the board plus, out of band, the rail, the count line and the open
   panel. This file only filters what is on screen, places menus, opens the panel, drags cards and
   animates the move. Nothing here sends anything anywhere.
   The page runs on the lifecycle (KUI.page, D-UI-210): this file only defines it. mount starts
   every listener, timer and frame callback through its context and unmount ends them, so leaving
   stops all of it and coming back starts one set. */
(function (root) {
  'use strict';
  var doc = root.document;
  if (!doc || !root.KUI || !root.KUI.page) return;

  // Per visit: mount starts each of these afresh. cx is the mounted page's context (KUI.page).
  var st = freshState(), cx = null, pending = false, panelScroll = 0;
  function freshState() {
    return {
      q: '', chip: 'all', fit: '', pri: '', work: '', company: '', added: '', due: '',
      range: '0', cap: '0', open: false, expanded: {}, panel: null, menuFor: null, before: null
    };
  }

  function $(sel, ctx) { return (ctx || doc).querySelector(sel); }
  function $$(sel, ctx) { return Array.prototype.slice.call((ctx || doc).querySelectorAll(sel)); }
  function page() { return $('#apps-page'); }
  /* Follow the card's own server-rendered link for a menu destination. */
  function follow(card, which) {
    var a = card.querySelector('a[data-go="' + which + '"]');
    if (a) a.click();
  }
  function board() { return $('#apps-board'); }
  function reduced() { return root.KUI.reduced(); }
  function fold(t) {
    return String(t || '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
  }
  function track() { var p = page(); return p ? p.getAttribute('data-track') : 'employment'; }
  function toast(msg, opts) { if (root.KUI) root.KUI.toast(msg, opts); }

  /* ------------------------------------------------------------------ filters and the fold */
  function readState() {
    var p = page();
    if (!p) return;
    var q = new root.URLSearchParams(root.location.search);
    st.q = q.get('q') || '';
    st.chip = q.get('stage') || 'all';
    st.range = p.getAttribute('data-range') || '0';
    st.cap = p.getAttribute('data-cap') || '0';
    st.open = q.get('open') === 'closed' || p.getAttribute('data-open-closed') === '1';
    var box = $('#ap-q');
    if (box) box.value = st.q;
    ['fit', 'pri', 'work', 'company', 'added', 'due'].forEach(function (k) {
      st[k] = q.get(k) || '';
    });
    $$('[data-f]').forEach(function (el) {
      var k = el.getAttribute('data-f');
      if (k === 'range' || k === 'cap') { st[k] = el.value; return; }
      el.value = st[k];
    });
    var mf = $('#ap-mf'), any = st.fit || st.pri || st.work || st.company || st.added || st.due;
    if (mf && any) { mf.classList.add('is-open'); $('#ap-mf-btn').setAttribute('aria-expanded', 'true'); }
  }

  function dayDiff(iso) {
    var d = Date.parse((iso || '') + 'T00:00:00Z');
    var t = Date.parse(((page() || {}).getAttribute ? page().getAttribute('data-today') : '') + 'T00:00:00Z');
    return isNaN(d) || isNaN(t) ? null : Math.round((t - d) / 86400000);
  }

  function matches(el, words) {
    var ds = el.dataset;
    if (!words.every(function (w) { return (ds.search || '').indexOf(w) >= 0; })) return false;
    // An unscored card is kept, never dropped (hard rule 4).
    if (st.fit && ds.fit !== '' && !(parseFloat(ds.fit) >= parseFloat(st.fit))) return false;
    if (st.pri && ds.pri !== '1') return false;
    if (st.work && ds.work !== st.work) return false;
    if (st.company && (ds.company || '').indexOf(fold(st.company)) < 0 &&
        (ds.company || '').indexOf(st.company.toLowerCase()) < 0) return false;
    if (st.added) {
      var a = dayDiff(ds.added);
      if (a !== null && a > Number(st.added)) return false;
    }
    if (st.due && ds.quiet !== '1') return false;
    var limit = Number(st.range) || 0;
    if (limit) {  // a card with no date is never hidden by the range
      var u = dayDiff(ds.updated);
      if (u !== null && u > limit) return false;
    }
    return true;
  }

  function active() {
    return !!(st.q.trim() || st.chip !== 'all' || st.fit || st.pri || st.work || st.company ||
              st.added || st.due || st.range !== '0');
  }

  /* Search and the More filters run on the server over every application (D-PERF-3): the board
     is drawn from the matches, so a closed card not loaded yet and a row on another table page
     are found. The page still filters what it holds at once, for no wait; the server's answer
     replaces it. `fkey` is the board's own record of what it was drawn for. */
  var FILTER_KEYS = ['q', 'fit', 'pri', 'work', 'company', 'added', 'due', 'range'];
  function filterKey() {
    // Every typed value is stripped like the server's board_filter does, so a trailing space in
    // Company cannot make the page's key differ from the one the board was drawn for.
    return JSON.stringify([st.q.trim(), st.fit, st.pri, st.work, st.company.trim(), st.added,
                           st.due, st.range]);
  }
  function filterParams() {
    var out = {};
    FILTER_KEYS.forEach(function (k) {
      var v = (k === 'q' || k === 'company') ? st[k].trim() : st[k];
      if (v) out[k] = v;
    });
    out.range = st.range;
    return out;
  }
  /* The board and the panel share one queue (KUI.send): a change answers with both, so none of
     their answers may pass another (D-UI-39811). */
  function ask(method, url, target, swap, more) {
    return root.KUI.send(method, url,
      Object.assign({ target: target, swap: swap, queue: 'applications' }, more));
  }
  // A change. With no answer in time the board is asked for, and `then` waits for that too.
  function change(url, opts, then) {
    var seen;
    opts.again = function () { seen = redraw(true); redrawPanel(); };
    root.KUI.send('POST', url, opts).then(then, function () {
      if (seen) seen.then(then, then); else then();
    });
  }
  var fetchTimer = 0;
  var asking = false;  // one search at a time: the words typed since are asked for after it
  function queueServer() {
    var b = board();
    if (!b || !root.htmx || filterKey() === b.getAttribute('data-fkey')) return;
    root.clearTimeout(fetchTimer);
    fetchTimer = root.setTimeout(function () {
      var b2 = board();
      if (asking || !b2 || filterKey() === b2.getAttribute('data-fkey')) return;
      asking = true;
      var key = filterKey();
      var q = new root.URLSearchParams({
        track: b2.getAttribute('data-track') || 'employment',
        view: b2.getAttribute('data-view') === 'table' ? 'table' : 'kanban'
      });
      // A new search or filter opens on the first page of its matches, not the page that was open.
      if (b2.getAttribute('data-paged') === '1') q.set('page', '1');
      var asked = function () { asking = false; if (key !== filterKey()) queueServer(); };
      ask('GET', '/pursuits?' + q.toString(), '#apps-board', 'outerHTML').then(asked, asked);
    }, 280);
  }

  function apply() {
    var b = board(), p = page();
    if (!b || !p) return;
    var words = fold(st.q).split(' ').filter(Boolean);
    var items = $$('[data-search]', b);
    var perChip = { all: 0 }, shown = 0, ok = 0;
    var lastCol = p.getAttribute('data-last-col');
    var foldedOpen = st.open || !!st.q.trim() || st.chip === lastCol;
    var colOk = {}, colFolded = {};
    items.forEach(function (el) {
      var pass = matches(el, words);
      var col = el.dataset.col;
      if (pass) {
        perChip.all++; perChip[col] = (perChip[col] || 0) + 1;
      }
      var chipOk = pass && (st.chip === 'all' || st.chip === col);
      el.hidden = !chipOk;
      if (chipOk) {
        ok++;
        colOk[col] = (colOk[col] || 0) + 1;
        if (el.dataset.folded === '1') colFolded[col] = (colFolded[col] || 0) + 1;
      }
    });
    // Closed cards the page has not loaded yet (Show more) count while nothing narrows the list;
    // a search or filter can only speak for the cards that are here.
    var served = b.getAttribute('data-fkey') === filterKey();
    var narrowed = !served && !!(st.q.trim() || st.fit || st.pri || st.work || st.company ||
                                 st.added || st.due || st.range !== '0');
    var extraAll = 0;
    if (!narrowed) {
      $$('[data-closed-more]', b).forEach(function (btn) {
        var n = Number(btn.getAttribute('data-extra')) || 0;
        var col = btn.getAttribute('data-col');
        if (!n || !col) return;
        perChip.all += n;
        perChip[col] = (perChip[col] || 0) + n;
        if (st.chip === 'all' || st.chip === col) {
          ok += n;
          extraAll += n;
          colOk[col] = (colOk[col] || 0) + n;
          colFolded[col] = (colFolded[col] || 0) + n;
        }
      });
    }
    // Per-column cap on the open cards; the folded group is not capped.
    var cap = Number(st.cap) || 0;
    var capped = {};
    $$('.ap-col', b).forEach(function (col) {
      var key = col.getAttribute('data-col');
      col.hidden = st.chip !== 'all' && st.chip !== key;
      var seen = 0, held = 0;
      $$('.ap-card', col).forEach(function (el) {
        if (el.hidden || el.dataset.folded === '1') return;
        seen++;
        if (cap && seen > cap && !st.expanded[key]) { el.hidden = true; held++; }
      });
      capped[key] = held;
      var n = $('.ap-cn', col);
      if (n) n.textContent = colOk[key] || 0;
      var empty = $('.ap-cempty', col);
      if (empty) empty.hidden = (seen - held) > 0;
      var more = $('[data-colmore]', col);
      if (more) {
        var open = st.expanded[key] && cap && seen > cap;
        more.hidden = !(held || open);
        more.textContent = held ? 'Show all ' + seen : 'Show fewer';
      }
      var fg = $('.ap-closedg', col);
      if (fg) {
        fg.classList.toggle('is-open', foldedOpen);
        var btn = $('.ap-cgh', fg);
        if (btn) {
          btn.setAttribute('aria-expanded', foldedOpen ? 'true' : 'false');
          var label = $('span', btn);
          if (label) label.textContent = 'Closed \u00b7 ' + (colFolded[key] || 0);
        }
      }
    });
    var grid = $('.ap-board', b);
    if (grid) grid.style.setProperty('--n', st.chip === 'all' ? '4' : '1');
    // What is on screen: matches, less the capped ones and a folded group nobody opened.
    shown = ok;
    Object.keys(capped).forEach(function (k) { shown -= capped[k]; });
    if (!foldedOpen && b.getAttribute('data-view') !== 'table') Object.keys(colFolded).forEach(function (k) { shown -= colFolded[k]; });
    // Drawn for this very filter: the totals are the server's, over every match, not the rows held.
    var useServer = served || (b.getAttribute('data-paged') === '1' && !narrowed);
    var totals = {};
    try { totals = JSON.parse(b.getAttribute('data-chip-totals') || '{}'); } catch (err) { totals = {}; }
    var total = useServer ? (Number(b.getAttribute('data-total')) || 0) : items.length + extraAll;
    var count = $('[data-testid="filter-count"]');
    if (count) count.textContent = 'Showing ' + Math.max(shown, 0) + ' of ' + total;
    var nomatch = $('#apps-nomatch');
    if (nomatch) nomatch.hidden = !((total > 0 || active()) && ok === 0);
    $$('#ap-chips [data-chip]').forEach(function (chip) {
      var k = chip.getAttribute('data-chip');
      var n = $('.k-chip__n', chip);
      if (n) n.textContent = useServer && totals[k] !== undefined ? totals[k] : (perChip[k] || 0);
      var on = k === st.chip;
      chip.classList.toggle('is-on', on);
      chip.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    $$('[data-clear-filters]').forEach(function (btn) {
      if (btn.id === 'apps-clear' || btn.getAttribute('data-testid') === 'clear-filters-inline') {
        btn.hidden = !active();
      }
    });
    $$('[data-view-btn]').forEach(function (btn) {
      var on = btn.getAttribute('data-view-btn') === b.getAttribute('data-view');
      btn.classList.toggle('is-on', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    syncUrl();
  }

  function syncUrl() {
    var q = new root.URLSearchParams(root.location.search);
    function set(k, v) { if (v) q.set(k, v); else q.delete(k); }
    set('q', st.q.trim());
    set('stage', st.chip === 'all' ? '' : st.chip);
    ['fit', 'pri', 'work', 'company', 'added', 'due'].forEach(function (k) { set(k, st[k]); });
    set('range', st.range === '0' ? '' : st.range);
    set('cap', st.cap === '0' ? '' : st.cap);
    set('open', st.open ? 'closed' : '');
    var b = board();
    set('view', b && b.getAttribute('data-view') === 'table' ? 'table' : '');
    var s = q.toString();
    // The page's own state lives in the `apps` field of the entry's state; anything else on the
    // entry (the navigation controller's, D-UI-210) is carried over, never wiped.
    var cur = root.history.state;
    var next = {};
    if (cur && typeof cur === 'object') Object.keys(cur).forEach(function (k) { next[k] = cur[k]; });
    next.apps = {
      q: st.q.trim(), stage: st.chip, fit: st.fit, pri: st.pri, work: st.work, company: st.company,
      added: st.added, due: st.due, range: st.range, cap: st.cap, open: st.open
    };
    try { root.history.replaceState(next, '', root.location.pathname + (s ? '?' + s : '')); }
    catch (e) { /* a sandboxed frame */ }
  }

  function clearFilters() {
    st.q = ''; st.chip = 'all'; st.fit = st.pri = st.work = st.company = st.added = st.due = '';
    st.range = '0';
    var box = $('#ap-q');
    if (box) box.value = '';
    $$('[data-f]').forEach(function (el) {
      var k = el.getAttribute('data-f');
      el.value = k === 'range' ? '0' : k === 'cap' ? st.cap : '';
    });
    savePref('range', '0');
    apply();
    queueServer();
  }

  // A saved choice outlives the page on purpose: it is not tied to the page's signal, so leaving
  // right after changing a filter never drops the write.
  function savePref(k, v) {
    var body = new root.URLSearchParams();
    body.set(k, v);
    if (root.fetch) root.fetch('/pursuits/prefs', { method: 'POST', body: body }).catch(function () {});
  }

  /* ------------------------------------------------------------------------------ menus */
  function closeMenus() {
    $$('.ap-menu').forEach(function (m) { m.hidden = true; });
    st.menuFor = null;
  }
  function placeMenu(menu, anchor) {
    closeMenus();
    menu.hidden = false;
    var r = anchor.getBoundingClientRect();
    var w = menu.offsetWidth, h = menu.offsetHeight;
    var left = Math.max(8, Math.min(r.left, root.innerWidth - w - 8));
    var top = r.bottom + 6;
    if (top + h > root.innerHeight - 8) top = Math.max(8, r.top - h - 6);
    menu.style.left = left + 'px';
    menu.style.top = top + 'px';
    var first = $('button', menu);
    if (first) first.focus({ preventScroll: true });
  }
  function ownerId(el) {
    var card = el.closest('[data-id]');
    if (card) return card.getAttribute('data-id');
    var pb = el.closest('[data-panel-id]');
    return pb ? pb.getAttribute('data-panel-id') : null;
  }
  var marking = {};  // the marks pressed whose saved state is not on the board yet
  function post(url, values, replaces) {
    change(url, { target: '#apps-board', swap: 'outerHTML', queue: 'applications', values: values,
      replaces: replaces }, function () { marking[url] = false; });
  }
  // The mark is a flip, and its menu shows the old one until the board is drawn: pressed again
  // before that it is the same press, and sending it would take the mark off (D-UI-39820).
  function mark(id) {
    var url = '/pursuits/' + id + '/priority';
    if (marking[url]) return;
    marking[url] = true;
    post(url, {});
  }
  function openStageMenu(anchor) {
    var id = ownerId(anchor), menu = $('#ap-menu-stage');
    if (!id || !menu) return;
    var label = (anchor.textContent || '').trim();
    $$('button', menu).forEach(function (b) {
      b.classList.toggle('is-on', b.textContent.trim() === label);
    });
    placeMenu(menu, anchor);
    st.menuFor = { id: id, kind: 'stage' };
  }
  function openStepMenu(anchor) {
    var id = ownerId(anchor), menu = $('#ap-menu-' + anchor.getAttribute('data-step-key'));
    if (!id || !menu) return;
    placeMenu(menu, anchor);
    st.menuFor = { id: id, kind: 'step' };
  }
  function openMoreMenu(anchor) {
    var card = anchor.closest('[data-id]');
    var menu = $('#ap-menu-more');
    if (!card || !menu) return;
    var pri = $('[data-more-pick="priority"]', menu);
    if (pri) pri.textContent = card.getAttribute('data-pri') === '1' ? 'Remove high priority' : 'Mark high priority';
    placeMenu(menu, anchor);
    st.menuFor = { id: card.getAttribute('data-id'), kind: 'more', card: card };
  }

  function removeCard(id, needsConfirm) {
    if (needsConfirm && !root.confirm(
      'An offer was entered for this one. Removing it deletes that offer, and Undo cannot bring it back. Remove anyway?')) return;
    post('/pursuits/' + id + '/remove', {});
  }

  function onMenuClick(e) {
    var t = e.target;
    var btn = t.closest('button');
    if (!btn) return;
    var ctx = st.menuFor;
    closeMenus();
    if (!ctx) return;
    var id = ctx.id;
    if (btn.hasAttribute('data-stage-pick')) {
      post('/pursuits/' + id + '/status', { to_status: btn.getAttribute('data-stage-pick') }, true);
    } else if (btn.hasAttribute('data-pick')) {
      var key = btn.getAttribute('data-pick');
      if (key.indexOf('form:') === 0) openPanel(id, key.slice(5));
      else post('/pursuits/' + id + '/act/' + key, {});
    } else if (btn.hasAttribute('data-more-pick')) {
      var card = ctx.card, what = btn.getAttribute('data-more-pick');
      if (what === 'tailor') follow(card, 'tailor');
      else if (what === 'full') follow(card, 'full');
      else if (what === 'priority') mark(id);
      else if (what === 'link') copyLink(card.getAttribute('data-full'));
      else if (what === 'remove') removeCard(id, !!card.getAttribute('data-confirm'));
    }
  }
  function copyLink(path) {
    var url = root.location.origin + path;
    var done = function () { toast('Link copied'); };
    if (root.navigator && root.navigator.clipboard && root.navigator.clipboard.writeText) {
      root.navigator.clipboard.writeText(url).then(done, function () { toast('Could not copy the link.'); });
    } else toast('Could not copy the link.');
  }

  /* ----------------------------------------------------------------------------- the panel */
  function markSelected() {
    $$('.ap-card.is-sel, .ap-row.is-sel').forEach(function (el) { el.classList.remove('is-sel'); });
    if (st.panel === null) return;
    $$('.ap-card[data-id="' + st.panel + '"], .ap-row[data-id="' + st.panel + '"]').forEach(function (el) {
      el.classList.add('is-sel');
    });
  }
  function openPanel(id, form) {
    var url = '/pursuits/' + id + '/panel' + (form ? '?form=' + encodeURIComponent(form) : '');
    var panel = $('#ap-panel');
    if (!panel || !root.htmx) return;
    if (String(st.panel) !== String(id)) panelScroll = 0;
    var sig = cx.signal, asked = performance.now();
    ask('GET', url, '#ap-panel-in', 'innerHTML').then(function () {
      // The page was left, or the panel closed, while this was on its way (D-UI-20312).
      if (sig.aborted || root.KDialog.late(panel, asked)) return;
      st.panel = id;
      markSelected();
      // The menus count as the opener, so picking from one is not an outside click.
      if (!panel.classList.contains('is-open') && root.KUI) {
        root.KUI.openFlyout(panel, { trigger: $('#ap-menus') });
      }
    });
  }
  function closePanel() {
    var panel = $('#ap-panel');
    if (panel && panel.classList.contains('is-open') && root.KUI) root.KUI.closeFlyout();
  }

  /* --------------------------------------------------------------------- in-place movement */
  function snapRects() {
    var map = {};
    $$('#apps-board .ap-card[data-id]').forEach(function (el) {
      map[el.getAttribute('data-id')] = el.getBoundingClientRect();
    });
    st.before = map;
  }
  function flip() {
    var before = st.before;
    st.before = null;
    if (!before || reduced()) return;
    $$('#apps-board .ap-card[data-id]').forEach(function (el) {
      var b = before[el.getAttribute('data-id')];
      if (!b || !el.animate) return;
      var n = el.getBoundingClientRect();
      var dx = b.left - n.left, dy = b.top - n.top;
      if (Math.abs(dx) > 2 || Math.abs(dy) > 2) {
        el.animate([{ transform: 'translate(' + dx + 'px,' + dy + 'px)' }, { transform: 'none' }],
          { duration: 420, easing: 'cubic-bezier(.22,.8,.3,1)' });
      }
    });
  }

  /* A Board / Table switch fades the new view in with a short rise; other swaps stay still. */
  function onViewSwap(e) {
    var elt = e.detail && e.detail.requestConfig && e.detail.requestConfig.elt;
    if (!elt || !elt.closest || !elt.closest('[data-testid="view-board"], [data-testid="view-table"]')) return;
    var b = board();
    if (!b) return;
    b.classList.add('is-viewin');
    cx.after(400, function () { b.classList.remove('is-viewin'); });
  }

  function afterSwap() {
    if (pending) return;
    pending = true;
    var sig = cx.signal;  // a frame still due when the page is left does nothing to what follows
    root.requestAnimationFrame(function () {
      if (sig.aborted) return;
      pending = false;
      $$('.ap-closedg').forEach(function (g) { g.classList.add('is-still'); });
      apply();
      root.requestAnimationFrame(function () {
        if (sig.aborted) return;
        $$('.ap-closedg').forEach(function (g) { g.classList.remove('is-still'); });
      });
      markSelected();
      flip();
      var body = $('#ap-panel .k-flyout__body');
      if (body && panelScroll) { body.scrollTop = panelScroll; }
      panelScroll = 0;
      var fresh = $('#apps-board .ap-card[data-new="1"]');
      if (fresh && root.KUI) root.KUI.arrive(fresh);
      // A rail that was open stays as the swap left it; the "later" rows stay folded.
    });
  }

  /* ---------------------------------------------------------------------- the click router */
  function onClick(e) {
    if (!page()) return;
    var t = e.target;
    if (t.closest('.ap-menu')) { onMenuClick(e); return; }
    var trigger = t.closest('[data-stage-menu], [data-more], [data-step-kind]');
    if (!trigger) closeMenus();

    var stageBtn = t.closest('[data-stage-menu]');
    if (stageBtn) { e.preventDefault(); openStageMenu(stageBtn); return; }
    var more = t.closest('[data-more]');
    if (more) { e.preventDefault(); openMoreMenu(more); return; }
    var step = t.closest('[data-step-kind]');
    if (step) {
      e.preventDefault();
      var id = ownerId(step), kind = step.getAttribute('data-step-kind'), key = step.getAttribute('data-step-key');
      if (kind === 'menu') openStepMenu(step);
      else if (kind === 'form') openPanel(id, key);
      else post('/pursuits/' + id + '/act/' + key, {});
      return;
    }
    var cg = t.closest('.ap-cgh');
    if (cg) { st.open = !st.open; apply(); return; }
    var colmore = t.closest('[data-colmore]');
    if (colmore) {
      var c = colmore.getAttribute('data-col');
      st.expanded[c] = !st.expanded[c];
      apply();
      return;
    }
    if (t.closest('[data-clear-filters]')) { clearFilters(); return; }
    var mfBtn = t.closest('#ap-mf-btn');
    if (mfBtn) {
      var mf = $('#ap-mf'), openNow = !mf.classList.contains('is-open');
      mf.classList.toggle('is-open', openNow);
      mfBtn.setAttribute('aria-expanded', openNow ? 'true' : 'false');
      return;
    }
    var chip = t.closest('#ap-chips [data-chip]');
    if (chip) { st.chip = chip.getAttribute('data-chip'); apply(); return; }
    var fuMore = t.closest('[data-fu-more]');
    if (fuMore) {
      var showing = fuMore.getAttribute('aria-expanded') === 'true';
      $$('#apps-rail [data-fu="later"]').forEach(function (r) { r.hidden = showing; });
      fuMore.setAttribute('aria-expanded', showing ? 'false' : 'true');
      fuMore.textContent = showing ? fuMore.getAttribute('data-n') + ' more later this week' : 'Show only what is due now';
      var scope = $('[data-fu-scope]');
      if (scope) scope.textContent = showing ? 'due now' : 'this week';
      return;
    }
    var rem = t.closest('[data-remind-open]');
    if (rem) {
      $('[data-remf]').classList.add('is-open');
      rem.hidden = true;
      return;
    }
    if (t.closest('[data-remind-close]')) {
      $('[data-remf]').classList.remove('is-open');
      var again = $('[data-remind-open]');
      if (again) again.hidden = false;
      return;
    }
    var cp = t.closest('[data-copy-path]');
    if (cp) { copyLink(cp.getAttribute('data-copy-path')); return; }
    var open = t.closest('[data-open]');
    if (open) { openPanel(open.getAttribute('data-open')); return; }
    if (t.closest('[data-quiet-link]')) {
      var late = $('#apps-board .ap-card[data-quiet="1"]:not([hidden])') || $('#apps-board [data-quiet="1"]');
      if (late) openPanel(late.getAttribute('data-id'));
      return;
    }
    var rm = t.closest('[data-panel-remove]');
    if (rm) { removeCard(rm.getAttribute('data-id'), !!rm.getAttribute('data-confirm')); return; }
    if (t.closest('button, a, select, summary, input, label, textarea')) return;
    var card = t.closest('.ap-card, .ap-row');
    if (card) openPanel(card.getAttribute('data-id'));
  }

  function onKey(e) {
    if (!page()) return;
    var t = e.target;
    var tag = t && t.tagName;
    var typing = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (t && t.isContentEditable);
    if (e.key === 'Escape' && $$('.ap-menu').some(function (m) { return !m.hidden; })) {
      e.stopPropagation(); closeMenus(); return;
    }
    if (e.key === 'Escape' && t && t.id === 'ap-q') {
      e.preventDefault(); t.value = ''; st.q = ''; apply(); queueServer(); return;
    }
    if (e.key === '/' && !typing && !e.ctrlKey && !e.metaKey && !e.altKey) {
      var box = $('#ap-q');
      if (box) { e.preventDefault(); box.focus(); box.select(); }
      return;
    }
    if ((e.key === 'Enter' || e.key === ' ') && t && t.matches && t.matches('.ap-card, .ap-row')) {
      e.preventDefault();
      openPanel(t.getAttribute('data-id'));
      return;
    }
    var menu = t && t.closest && t.closest('.ap-menu');
    if (menu && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
      var items = $$('button', menu), i = items.indexOf(doc.activeElement);
      e.preventDefault();
      items[(i + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length].focus();
    }
  }

  function onInput(e) {
    var t = e.target;
    if (!page()) return;
    if (t.id === 'ap-q') { st.q = t.value; apply(); queueServer(); return; }
    var f = t.getAttribute && t.getAttribute('data-f');
    if (!f) return;
    st[f] = t.value;
    if (f === 'range' || f === 'cap') savePref(f, t.value);
    apply();
    queueServer();
  }

  /* ----------------------------------------------------------------------- drag and drop */
  var drag = { id: null, col: null, el: null };  // per visit, reset in mount
  function colOf(e) { return e.target && e.target.closest ? e.target.closest('.ap-col') : null; }
  function clearOver() { $$('.ap-col.is-over').forEach(function (c) { c.classList.remove('is-over'); }); }
  function onDragStart(e) {
    var t = e.target;
    if (!t || !t.classList || !t.classList.contains('ap-card')) { drag.id = null; return; }
    drag.id = t.getAttribute('data-id'); drag.col = t.getAttribute('data-col'); drag.el = t;
    t.classList.add('is-dragging');
    closeMenus();
    if (e.dataTransfer) { e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', drag.id); }
  }
  function onDragEnd() {
    if (drag.el) drag.el.classList.remove('is-dragging');
    drag.id = drag.col = drag.el = null;
    clearOver();
  }
  function onDragOver(e) {
    var col = colOf(e);
    if (!col || drag.id === null) return;
    e.preventDefault(); clearOver(); col.classList.add('is-over');
  }
  function onDragLeave(e) {
    var col = colOf(e);
    if (col && !col.contains(e.relatedTarget)) col.classList.remove('is-over');
  }
  function onDrop(e) {
    var col = colOf(e);
    if (!col || drag.id === null) return;
    e.preventDefault(); clearOver();
    var id = drag.id, from = drag.col;
    drag.id = drag.col = null;
    if (from === col.getAttribute('data-col')) return;
    post('/pursuits/' + id + '/status', { to_status: col.getAttribute('data-status') }, true);
  }

  /* ----------------------------------------------------------------------- add a role sheet */
  var adding = [];  // the roles sent and not answered yet, in order, as the form held them
  function formWords(form) { return JSON.stringify(Array.from(new FormData(form))); }
  // A press takes the words as they are now: htmx would keep the press and read the form again
  // when its turn came, with the next role half typed or the form cleared (D-UI-39815). The same
  // words pressed again while they are on their way are the first press.
  function onAddPress(e) {
    var form = e.target;
    if (form.id !== 'ap-add-form') return;
    e.preventDefault();
    var words = formWords(form);
    if (adding.indexOf(words) >= 0) return;
    adding.push(words);
    form.classList.add('htmx-request');
    var answered = function () {
      adding = adding.filter(function (w) { return w !== words; });
      if (!adding.length) form.classList.remove('htmx-request');
    };
    // In a line of its own: a link can take a minute to read, and the board stays free meanwhile.
    change('/pursuits/add', { target: '#apps-board', swap: 'none', limit: 180, queue: 'add',
      values: Object.fromEntries(new FormData(form)) }, answered);
  }
  function onAddDone(e) {
    var d = e.detail || {}, form = $('#ap-add-form');
    if (!form || !d.requestConfig || d.requestConfig.path !== '/pursuits/add') return;
    var newer = formWords(form) !== adding[0];
    if (!d.successful) return;  // told by the shell; what was typed stays
    var err = $('#ap-add-err');
    var hadToast = /k-toast/.test(d.xhr.getResponseHeader('HX-Trigger') || '');
    // The board in the answer may be older than the one on screen, so only its words are read.
    var note = new root.DOMParser().parseFromString(d.xhr.responseText || '', 'text/html')
      .querySelector('[data-testid="board-notice"]');
    var refused = !hadToast && note && note.classList.contains('ap-notice');
    if (err) {
      err.textContent = refused ? note.textContent : '';
      err.toggleAttribute('data-k-refused', !!refused);  // out of sight, the shell says it
    }
    if (refused) return;
    redraw();
    if (!hadToast && note) toast(note.textContent);
    // The next role may be in the form already: only the words that were sent are cleared.
    if (newer) return;
    form.reset();
    // Now, while the answer is handled, so a sheet opened since stays (D-UI-37505).
    if (root.KUI) root.KUI.closeModal();
  }

  /* ------------------------------------------------------------- the rest of the listeners */
  function openDraft(id) {
    root.KUI.send('GET', '/pursuits/' + id + '/follow-up', { target: '#ap-follow-up-body', swap: 'innerHTML' });
    root.KUI.openModal('#ap-follow-up');
  }
  function onFollowUpClick(event) {
    var button = event.target.closest('[data-follow-up]');
    if (button) openDraft(button.getAttribute('data-follow-up'));
    if (event.target.closest('[data-follow-up-copy]')) {
      var text = $('#ap-draft-subject').value + '\n\n' + $('#ap-draft-text').value;
      var status = $('#ap-copy-status');
      if (!root.navigator.clipboard) {
        status.textContent = 'Select the draft and copy it with your keyboard.';
        return;
      }
      root.navigator.clipboard.writeText(text).then(function () {
        status.textContent = 'Copied. Review it before you use it.';
      }).catch(function () {
        status.textContent = 'Select the draft and copy it with your keyboard.';
      });
    }
  }
  function onDraftInput(event) {
    if (!event.target.closest('#ap-draft-text, #ap-draft-subject')) return;
    var marks = $('[data-follow-up-marks]');
    if (marks && root.KUI) root.KUI.fadeOut(marks); else if (marks) marks.hidden = true;  // marks belong to Kestrel's draft, not to the person's words
  }
  function onBeforeSwap(e) {
    var tgt = e.detail && e.detail.target;
    if (tgt && tgt.id === 'apps-board') {
      snapRects();
      var body = $('#ap-panel .k-flyout__body');
      if (body && st.panel !== null) panelScroll = body.scrollTop;
    }
  }
  function onConfigRequest(e) {
    if (!e.detail || !page()) return;
    var path = String(e.detail.path || '');
    if (path.indexOf('/pursuits') !== 0 || /\/panel(\?|$)/.test(path)) return;
    if (/^\/pursuits\/(prefs|add)/.test(path)) return;
    var fp = filterParams();
    Object.keys(fp).forEach(function (k) { e.detail.parameters[k] = fp[k]; });
    // A card changed on table page 3 redraws page 3, not page 1 (a pager link names its own page).
    var b = board();
    if (b && !/[?&]view=/.test(path)) {
      e.detail.parameters.view = b.getAttribute('data-view') === 'table' ? 'table' : 'kanban';
    }
    if (b && b.getAttribute('data-paged') === '1' && !/[?&]page=/.test(path)) {
      e.detail.parameters.page = b.getAttribute('data-page') || '1';
    }
    // The table's sort rides along, so a page, a card action or a filter keeps the order. An
    // empty sort says "none", so a saved cookie does not bring one back after a third press.
    // A press on a header names its own order, and keeps it while it waits.
    if (!/[?&]sort=/.test(path)) {
      e.detail.parameters.sort = sortState.col;
      e.detail.parameters.dir = String(sortState.dir);
    }
    if (st.panel !== null) e.detail.parameters.panel = st.panel;
  }
  function onPanelClosed(e) {
    if (e.target && e.target.id === 'ap-panel') { st.panel = null; markSelected(); }
  }
  function redraw(quiet) {
    var b = board();
    var view = b && b.getAttribute('data-view') === 'table' ? 'table' : 'kanban';
    return ask('GET', '/pursuits?view=' + view + '&track=' + track(), '#apps-board', 'outerHTML',
      { quiet: quiet });
  }
  // The open panel too, but never over what is being typed in it.
  function redrawPanel() {
    function typing() {
      return $$('#ap-panel-in input, #ap-panel-in textarea').some(function (f) {
        return f === doc.activeElement || f.value !== f.defaultValue || f.checked !== f.defaultChecked;
      });
    }
    if (st.panel === null || typing()) return;
    ask('GET', '/pursuits/' + st.panel + '/panel', '#ap-panel-in', 'innerHTML',
      { quiet: true, shows: function () { return st.panel + ' ' + typing(); } });
  }
  // A card that is gone (removed elsewhere): say so and show the board as it is.
  function onResponseError(e) {
    var path = String((e.detail && e.detail.pathInfo && e.detail.pathInfo.requestPath) || '');
    if (path.indexOf('/pursuits') !== 0) return;
    e.detail.kHandled = true;
    if (e.target.__kQuiet) return;  // the board could not be read either: it stays as it is
    toast('That card is no longer on the board.');
    closePanel();
    redraw();
  }
  // Undo from a toast: ask for the board again, and the panel when one is open. The listener goes
  // with the page, so an Undo pressed after leaving asks for nothing of this page.
  function onUndone() {
    root.KUI.send('GET', '/status/counts', { headers: {'X-Kestrel-Background': '1'} });
    redraw();
    if (st.panel !== null) ask('GET', '/pursuits/' + st.panel + '/panel', '#ap-panel-in', 'innerHTML');
  }

  /* ------------------------------------------------------------------ view memory and sorting (#121) */
  /* The Board / Table choice is remembered in localStorage and in a cookie. The server reads the
     cookie when the URL names no view, so the saved view is rendered first time and nothing
     switches after paint (no click on mount, no flash). Every storage access is guarded. */
  var VIEW_KEY = 'kestrel_pursuits_view';
  var VIEW_COOKIE = 'kestrel_pursuits_view';
  var SORT_KEY = 'kestrel_pursuits_sort';
  function readStore(key) {
    try { return root.localStorage.getItem(key); } catch (e) { return null; }
  }
  function writeStore(key, value) {
    try { root.localStorage.setItem(key, value); } catch (e) { /* storage blocked: ignore */ }
  }
  function writeViewCookie(view) {
    try {
      doc.cookie = VIEW_COOKIE + '=' + encodeURIComponent(view) + '; path=/; max-age=31536000; SameSite=Lax';
    } catch (e) { /* cookies blocked: ignore */ }
  }
  function hasViewCookie() {
    try { return doc.cookie.split(';').some(function (c) { return c.trim().indexOf(VIEW_COOKIE + '=') === 0; }); }
    catch (e) { return true; }
  }
  /* An install that only has the older localStorage choice gets the cookie from it, so the next
     visit renders that view on the server. This visit is left exactly as it was drawn. */
  function migrateView() {
    if (hasViewCookie()) return;
    var saved = readStore(VIEW_KEY);
    if (saved === 'table' || saved === 'board') writeViewCookie(saved);
  }
  function saveView(view) {
    writeStore(VIEW_KEY, view);
    writeViewCookie(view);
  }

  /* Sorting (#137): the header cell holds a real button (Enter and Space work), aria-sort says
     which column is sorted and which way. The server sorts every application, then cuts the page,
     so page 2 continues page 1's order; a press asks for the table again and the rows glide from
     their old places to the new ones. The choice is kept in a cookie the server reads (and a
     local copy), so the first paint is already in order, and the board says what it drew. */
  var SORT_COOKIE = 'kestrel_pursuits_sort';
  var SORT_KEY = 'kestrel_pursuits_sort';
  var sortState = { col: '', dir: 1 };  // dir: 1 ascending, -1 descending
  var SORT_FIRST = { role: 1, stage: 1, due: -1, applied: -1, fit: -1 };  // first press: most useful end
  var flipFrom = null;   // row tops by id, taken before the table is asked for again
  var refocus = '';      // the header whose button had focus, to focus again after the swap
  var sorts = 0;         // header presses not answered yet
  var flipBoard = null;  // the board drawn when the press was made (its replacement is the answer)

  /* The sort the server drew is the truth: read it back from the board after every swap. */
  function loadSort() {
    var b = board();
    var col = b ? b.getAttribute('data-sortcol') : '';
    var dir = b ? Number(b.getAttribute('data-sortdir')) : 1;
    sortState = SORT_FIRST[col] !== undefined && (dir === 1 || dir === -1) ? { col: col, dir: dir } : { col: '', dir: 1 };
  }
  function writeSortCookie() {
    try {
      var v = sortState.col ? sortState.col + '_' + (sortState.dir === 1 ? 'asc' : 'desc') : '';
      doc.cookie = SORT_COOKIE + '=' + v + '; path=/; max-age=' + (v ? 31536000 : 0) + '; SameSite=Lax';
    } catch (e) { /* cookies blocked: ignore */ }
  }
  function saveSort() {
    writeStore(SORT_KEY, JSON.stringify(sortState));
    writeSortCookie();
  }
  /* An install that has the sort only in local storage (the first cut of this feature) gets the
     cookie from it for the next visit. This visit stays as it was drawn. */
  function migrateSort() {
    try {
      if (doc.cookie.split(';').some(function (c) { return c.trim().indexOf(SORT_COOKIE + '=') === 0; })) return;
    } catch (e) { return; }
    var raw = readStore(SORT_KEY);
    if (!raw) return;
    try {
      var o = JSON.parse(raw);
      if (o && SORT_FIRST[o.col] !== undefined && (o.dir === 1 || o.dir === -1)) {
        sortState = { col: o.col, dir: o.dir };
        writeSortCookie();
        loadSort();
      }
    } catch (e) { /* unreadable: no sort */ }
  }

  function markSort() {
    $$('th[data-sort]').forEach(function (th) {
      var on = th.getAttribute('data-sort') === sortState.col;
      th.setAttribute('aria-sort', on ? (sortState.dir === 1 ? 'ascending' : 'descending') : 'none');
    });
  }

  function rowSnap() {
    var map = {};
    $$('.ap-table tbody tr').forEach(function (r) { map[r.getAttribute('data-id')] = r.getBoundingClientRect().top; });
    return map;
  }
  /* After the swap: a row that was on screen glides from where it was; rows new to the page
     (another page of the sort) just appear. Reduced motion: nothing moves. */
  function rowFlip() {
    var before = flipFrom;
    flipFrom = null;
    if (refocus) {
      var btn = $('th[data-sort="' + refocus + '"] button');
      refocus = '';
      if (btn) btn.focus({ preventScroll: true });
    }
    if (!before || reduced()) return;
    $$('.ap-table tbody tr').forEach(function (r) {
      var from = before[r.getAttribute('data-id')];
      if (from === undefined || !r.animate) return;
      var dy = from - r.getBoundingClientRect().top;
      if (Math.abs(dy) > 2) {
        r.animate([{ transform: 'translateY(' + dy + 'px)' }, { transform: 'none' }],
          { duration: 320, easing: 'cubic-bezier(.22,.8,.3,1)' });
      }
    });
  }

  /* Runs after every swap: read the sort back, mark the headers, glide the rows. */
  function afterSortSwap() {
    if (sorts > 1) { flipBoard = board(); markSort(); return; }  // the glide is for the last order
    // An out of band piece of the reply (the rail) is swapped before the board is: wait for the
    // new board, or the glide and the focus would be spent on the old one.
    var waiting = flipBoard !== null && board() === flipBoard;
    loadSort();
    markSort();
    if (waiting) return;
    flipBoard = null;
    rowFlip();
  }

  function onSortClick(e) {
    var th = e.target.closest('th[data-sort]');
    if (!th || !th.closest('.ap-table')) return;
    var col = th.getAttribute('data-sort');
    // First press: the most useful end. Second: reverse. Third: back to the default order.
    if (sortState.col === col) {
      if (sortState.dir === (SORT_FIRST[col] || 1)) sortState.dir = -sortState.dir;
      else sortState = { col: '', dir: 1 };
    } else sortState = { col: col, dir: SORT_FIRST[col] || 1 };
    saveSort();
    markSort();  // the header answers at once; the rows follow when the server replies
    flipFrom = rowSnap();
    flipBoard = board();
    refocus = col;
    // A new order starts at page 1; the filters and the sort ride along (onConfigRequest).
    sorts++;
    var sorted = function () { sorts = Math.max(0, sorts - 1); };
    ask('GET', '/pursuits?view=table&track=' + track() + '&page=1&sort=' + sortState.col +
      '&dir=' + sortState.dir, '#apps-board', 'outerHTML').then(sorted, sorted);
  }

  root.KUI.page.define('applications', {
    mount: function (main, ctx) {
      if (!page()) return;
      cx = ctx;
      st = freshState();
      pending = false;
      asking = false;
      sorts = 0;
      adding = [];
      marking = {};
      panelScroll = 0;
      drag = { id: null, col: null, el: null };
      readState();
      apply();
      migrateView();  // the saved Board / Table choice is rendered by the server (#121)
      loadSort();
      migrateSort();
      markSort();
      ctx.on(doc, 'htmx:afterSwap', onViewSwap);
      // The server draws the table in order; read it back and glide the rows (no flash).
      ctx.on(doc, 'htmx:afterSwap', afterSortSwap);
      ctx.on(doc, 'htmx:oobAfterSwap', afterSortSwap);
      ctx.on(doc, 'click', onFollowUpClick);
      ctx.on(doc, 'input', onDraftInput);
      var autoDraft = $('[data-auto-draft]');
      if (autoDraft) openDraft(autoDraft.getAttribute('data-auto-draft'));
      ctx.on(doc, 'click', onClick);
      ctx.on(doc, 'click', onSortClick);  // sortable table columns (#121)
      ctx.on(doc, 'click', function (e) {  // save view choice on toggle
        var btn = e.target.closest('[data-view-btn]');
        if (btn) saveView(btn.getAttribute('data-view-btn'));
      });
      ctx.on(doc, 'keydown', onKey, true);  // before the overlay's own Escape
      ctx.on(doc, 'input', onInput);
      ctx.on(doc, 'change', onInput);
      ctx.on(doc, 'dragstart', onDragStart);
      ctx.on(doc, 'dragend', onDragEnd);
      ctx.on(doc, 'dragover', onDragOver);
      ctx.on(doc, 'dragleave', onDragLeave);
      ctx.on(doc, 'drop', onDrop);
      ctx.on(doc, 'htmx:beforeSwap', onBeforeSwap);
      ctx.on(doc, 'htmx:load', afterSwap);
      ctx.on(doc, 'htmx:configRequest', onConfigRequest);
      ctx.on(doc, 'htmx:confirm', onAddPress);
      ctx.on(doc, 'htmx:afterRequest', onAddDone);
      ctx.on(doc, 'k-closed', onPanelClosed);
      ctx.on(doc, 'apps-close-panel', closePanel);
      ctx.on(doc, 'htmx:responseError', onResponseError);
      ctx.on(doc, 'kestrel:undone', onUndone);
      ctx.on(root, 'scroll', closeMenus, true);
      ctx.on(root, 'resize', closeMenus);
    },
    // Runs before the listeners are dropped: the panel and menus close, so the flyout's own
    // state does not outlive the page and a mount in the same document starts from a clean board.
    unmount: function () {
      closeMenus();
      closePanel();
    }
  });
})(typeof window !== 'undefined' ? window : globalThis);
