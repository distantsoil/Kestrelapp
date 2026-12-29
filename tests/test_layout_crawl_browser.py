"""Soak-tier layout crawl (D-TEST-8). Visits every main page with invented seeded data at three
window sizes in light and dark and fails on: horizontal page overflow, clipped text, overlapping
text boxes, and console errors. Each failure names the page, width, theme, the element's selector
and the rule broken. Runs only with KESTREL_LAYOUT_CRAWL=1 (not part of the gate):

    KESTREL_LAYOUT_CRAWL=1 uv run --extra dev pytest -q -p no:cacheprovider \\
        tests/test_layout_crawl_browser.py

The seeds wipe the database, so the pages are grouped by the seed that gives them data; each
group seeds, starts a server, and visits its pages.

The dialog crawl (issue 309, D-TEST-30901) opens dialogs and checks, in Chromium and WebKit, at
heights 600, 700 and 900 and at 200% zoom, that every control is reachable by mouse and keyboard.
tests/_dialog_cases.py lists the dialogs, the ones fetched on demand included (D-TEST-37902)."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

from tests._dialog_cases import CASES, open_case, prepare
from tests.browser import (
    _wrap_browser,
    default_timeout_ms,
    launch_sync,
    wait_for_app_ready,
    wait_for_layout,
)
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("_isolate_data_home"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LAYOUT_CRAWL") != "1",
        reason="soak tier: set KESTREL_LAYOUT_CRAWL=1 to run the layout crawl",
    ),
]

SIZES = ((1440, 900), (1024, 768), (390, 844))
THEMES = ("light", "dark")
SETTINGS = ("computer", "roles", "scoring", "privacy", "data", "preferences")
ROLE_TABS = ("", "/posting", "/organization", "/documents", "/history")

# Every check runs in the page. Returns [{rule, selector, detail}].
_CHECK_JS = """() => {
  const out = [];
  const vw = window.innerWidth;
  const sel = el => {
    if (!el || el.nodeType !== 1) return '(none)';
    const parts = [];
    for (let e = el, i = 0; e && e.nodeType === 1 && i < 4; e = e.parentElement, i++) {
      let p = e.tagName.toLowerCase();
      const tid = e.getAttribute('data-testid');
      if (e.id) { parts.unshift(p + '#' + e.id); break; }
      if (tid) { parts.unshift(p + '[data-testid=' + tid + ']'); break; }
      const cls = (e.getAttribute('class') || '').split(/\\s+/).filter(Boolean).slice(0, 2);
      if (cls.length) p += '.' + cls.join('.');
      parts.unshift(p);
    }
    return parts.join(' > ');
  };
  const style = el => getComputedStyle(el);
  const shown = el => {
    let child = null;
    for (let e = el; e && e.nodeType === 1; child = e, e = e.parentElement) {
      // A closed <details> shows only its summary; the rest of its content is not on screen.
      if (e.tagName === 'DETAILS' && !e.open && child && child.tagName !== 'SUMMARY') return false;
      const s = style(e);
      if (s.display === 'none' || s.visibility === 'hidden' || +s.opacity === 0) return false;
      if (e.hasAttribute('hidden') || e.getAttribute('aria-hidden') === 'true') return false;
      if (e.getAttribute('role') === 'tooltip') return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const scrollable = el => {
    for (let e = el.parentElement; e && e !== document.body; e = e.parentElement) {
      const o = style(e).overflowX;
      if (o === 'auto' || o === 'scroll') return true;
    }
    return false;
  };
  const offscreenParked = el => {
    const r = el.getBoundingClientRect();
    return r.right < 0 || r.left > vw + 4000;
  };

  // 1. Horizontal page overflow.
  const de = document.documentElement;
  if (de.scrollWidth > vw + 1) {
    const culprits = [];
    for (const el of document.body.querySelectorAll('*')) {
      if (!shown(el) || scrollable(el) || offscreenParked(el)) continue;
      const r = el.getBoundingClientRect();
      if (r.right > vw + 1 && style(el).position !== 'fixed') culprits.push([r.right, el]);
    }
    culprits.sort((a, b) => b[0] - a[0]);
    const top = culprits.length ? culprits[0] : null;
    out.push({rule: 'horizontal-page-overflow', selector: top ? sel(top[1]) : 'html',
      detail: 'scrollWidth ' + de.scrollWidth + ' > window ' + vw});
  }

  // 2. Clipped text: an element with its own text whose content is wider than its box and that
  // hides the rest (overflow hidden/clip or an ellipsis), wherever it sits. Inside a scrolling
  // container too (#211 hatch 1): the element hides its own text, so scrolling its container
  // never shows the rest. Text that simply runs on inside a scroller does not hide itself and is
  // not reported (tests/test_layout_crawl_cases_browser.py).
  const texty = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (n.textContent.trim() && n.parentElement) texty.push(n);
  }
  // Each rule has its own budget, and reaching it is a finding of its own, never silent (#211).
  const CAP = 40;
  const capped = rule => out.push({rule: 'cap-reached', selector: rule,
    detail: 'rule ' + rule + ' stopped after ' + CAP + ' findings on this view'});
  let clipped = 0;
  const seen = new Set();
  for (const n of texty) {
    const el = n.parentElement;
    if (seen.has(el)) continue;
    seen.add(el);
    if (['SCRIPT', 'STYLE', 'OPTION', 'TEXTAREA'].includes(el.tagName)) continue;
    if (!shown(el)) continue;
    const s = style(el);
    if (s.display === 'inline') continue;
    if (el.clientWidth <= 2) continue;  // visually hidden helpers
    const hides = ['hidden', 'clip'].includes(s.overflowX) || s.textOverflow === 'ellipsis';
    if (hides && el.scrollWidth > el.clientWidth + 1) {
      if (++clipped > CAP) { capped('clipped-text'); break; }
      out.push({rule: 'clipped-text', selector: sel(el),
        detail: 'scrollWidth ' + el.scrollWidth + ' > clientWidth ' + el.clientWidth + ': "' +
          n.textContent.trim().slice(0, 40) + '"'});
    }
  }

  // 3. Overlapping text boxes: painted line boxes of two different elements that intersect by
  // more than 2px each way, where the top element at the middle of the overlap is one of them
  // (text covered by a dialog or panel is not an overlap). A modal dialog sits in the top layer
  // over its backdrop, so a pair split between inside and outside a modal dialog is covered
  // text, never an overlap; pairs inside the dialog, and a dialog shown inline in page flow
  // (the showModal fallback), are still checked (#199).
  const modal = e => e.closest('dialog:modal');
  // A fixed or sticky layer (the phone bottom bar, a sticky header) over page text covers it; the
  // text scrolls out from under it, so a pair split between such a layer and the page is covered
  // text, like the modal split. Pairs inside one layer are still checked (#195).
  const layer = e => {
    for (let x = e; x && x.nodeType === 1; x = x.parentElement) {
      if (['fixed', 'sticky'].includes(style(x).position)) return x;
    }
    return null;
  };
  // Each line is measured on its glyphs (#195): the line box trimmed to the text's own ascent
  // and descent, from the font's metrics. A large number at line-height 1 over its label touches
  // line boxes by a few pixels while the letters are apart; letters that meet are still caught.
  const pen = document.createElement('canvas').getContext('2d');
  // The painted text: CSS text-transform changes the letters, so it changes their height
  // (lowercase "xxxx" painted as "XXXX" has cap-height ascent, Codex review of #195).
  const painted = (s, text) => {
    const t = s.textTransform;
    if (t === 'uppercase') return text.toUpperCase();
    if (t === 'lowercase') return text.toLowerCase();
    if (t === 'capitalize') {
      return text.split(' ').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
    }
    return text;
  };
  const glyphs = (el, text) => {
    const s = style(el);
    text = painted(s, text);
    pen.font = s.font || (s.fontWeight + ' ' + s.fontSize + ' ' + s.fontFamily);
    const m = pen.measureText(text);
    const fa = m.fontBoundingBoxAscent, fd = m.fontBoundingBoxDescent;
    const ga = m.actualBoundingBoxAscent, gd = m.actualBoundingBoxDescent;
    if (![fa, fd, ga, gd].every(Number.isFinite)) return null;
    return {fa, fd, ga, gd};
  };
  // A line hidden by its own element's clip box or a clipping ancestor (the lines past a
  // line-clamp, text scrolled out of a box) is not painted, so it overlaps nothing (#195).
  // The part of a line box left after its element's clip box and its clipping ancestors cut it
  // (null when nothing is left). A partly painted line keeps its painted part (Codex review).
  const visiblePart = (el, box) => {
    let {l, r, t, b} = box;
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      const s = style(a);
      if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
      const c = a.getBoundingClientRect();
      l = Math.max(l, c.left); r = Math.min(r, c.right);
      t = Math.max(t, c.top); b = Math.min(b, c.bottom);
      if (r - l < 1 || b - t < 1) return null;
    }
    return {l, r, t, b};
  };
  const boxes = [];
  for (const n of texty) {
    const el = n.parentElement;
    if (!shown(el) || ['SCRIPT', 'STYLE', 'OPTION', 'TEXTAREA'].includes(el.tagName)) continue;
    const range = document.createRange();
    range.selectNodeContents(n);
    const g = glyphs(el, n.textContent.trim());
    for (const r of range.getClientRects()) {
      if (r.width < 3 || r.height < 3) continue;
      // Only lines in this view: the crawl checks the page at scroll stops (#211 hatch 8).
      if (r.bottom < 0 || r.top > window.innerHeight) continue;
      let t = r.top, b = r.bottom;
      if (g) {
        // The rect is the font's content area; its baseline sits fa below the top, scaled to
        // the rect's height in case the browser's content area differs from the canvas font.
        const k = r.height / (g.fa + g.fd);
        const base = r.top + g.fa * k;
        t = Math.max(r.top, base - g.ga * k);
        b = Math.min(r.bottom, base + g.gd * k);
      }
      if (b - t < 1) continue;
      const v = visiblePart(el, {l: r.left, r: r.right, t, b});
      if (!v) continue;
      boxes.push({el, l: v.l, r: v.r, t: v.t + window.scrollY,
                  b: v.b + window.scrollY, txt: n.textContent.trim().slice(0, 30)});
    }
  }
  boxes.sort((a, b) => a.l - b.l);
  const reported = new Set();
  let overlaps = 0;
  overlap: for (let i = 0; i < boxes.length; i++) {
    const a = boxes[i];
    for (let j = i + 1; j < boxes.length; j++) {
      const b = boxes[j];
      if (b.l >= a.r - 2) break;
      if (a.el === b.el || a.el.contains(b.el) || b.el.contains(a.el)) continue;
      if (modal(a.el) !== modal(b.el)) continue;
      // Only page text under a layer is covered; two layers colliding with each other (two fixed
      // controls) are still an overlap (Codex review of #195).
      const split = (layer(a.el) === null) !== (layer(b.el) === null);
      const w = Math.min(a.r, b.r) - Math.max(a.l, b.l);
      const h = Math.min(a.b, b.b) - Math.max(a.t, b.t);
      if (w <= 2 || h <= 2) continue;
      const cx = (Math.max(a.l, b.l) + Math.min(a.r, b.r)) / 2;
      const cy = (Math.max(a.t, b.t) + Math.min(a.b, b.b)) / 2 - window.scrollY;
      if (cy < 0 || cy > window.innerHeight || cx < 0 || cx > vw) continue;  // off screen
      const top = document.elementFromPoint(cx, cy);
      if (!top || !(a.el.contains(top) || b.el.contains(top))) continue;
      // A layer drawn over a modal dialog's own words is mis-stacking, not covered page text:
      // the layer exemption stands only where the dialog is not involved or is on top (#300).
      if (split) {
        const da = a.el.closest('[aria-modal=true]'), db = b.el.closest('[aria-modal=true]');
        const box = da || db;
        if (!box || (da && db) || box.contains(top)) continue;
      }
      const key = sel(a.el) + '|' + sel(b.el);
      if (reported.has(key)) continue;
      reported.add(key);
      if (++overlaps > CAP) { capped('overlapping-text'); break overlap; }
      out.push({rule: 'overlapping-text', selector: sel(a.el) + '  <>  ' + sel(b.el),
        detail: '"' + a.txt + '" and "' + b.txt + '" overlap ' + Math.round(w) + 'x' +
          Math.round(h) + 'px'});
    }
  }
  return out;
}"""



MAX_STEPS = 40  # scroll stops per page view; reaching it is a finding (#211 hatch 7)
CAP = 40  # findings per rule per page view; reaching it is a finding (#211)

# The whole page view: the single-view check at every scroll stop down the page (R1), then the
# rules that need the stops or the page as a whole (rules 4, 6, 7 and 8). Each rule has its own
# budget; a cap reached is reported, never silent. Called with {maxSteps}. The page is left
# scrolled to the top with nothing focused. Returns [{rule, selector, detail}].
_CRAWL_JS = """async ({maxSteps}) => {
  const check = __CHECK__;
  const CAP = __CAP__;
  const frame = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
  const style = el => getComputedStyle(el);
  const sel = el => {
    if (!el || el.nodeType !== 1) return '(none)';
    const parts = [];
    for (let e = el, i = 0; e && e.nodeType === 1 && i < 4; e = e.parentElement, i++) {
      let p = e.tagName.toLowerCase();
      const tid = e.getAttribute('data-testid');
      if (e.id) { parts.unshift(p + '#' + e.id); break; }
      if (tid) { parts.unshift(p + '[data-testid=' + tid + ']'); break; }
      const cls = (e.getAttribute('class') || '').split(/\\s+/).filter(Boolean).slice(0, 2);
      if (cls.length) p += '.' + cls.join('.');
      parts.unshift(p);
    }
    return parts.join(' > ');
  };
  const shown = el => {
    let child = null;
    for (let e = el; e && e.nodeType === 1; child = e, e = e.parentElement) {
      if (e.tagName === 'DETAILS' && !e.open && child && child.tagName !== 'SUMMARY') return false;
      const s = style(e);
      if (s.display === 'none' || s.visibility === 'hidden' || +s.opacity === 0) return false;
      if (e.hasAttribute('hidden') || e.getAttribute('aria-hidden') === 'true') return false;
      if (e.getAttribute('role') === 'tooltip') return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 2 && r.height > 2;
  };
  const out = [];
  const keys = new Set();
  const per = {};
  const push = f => {
    const k = f.rule + '|' + f.selector;
    if (keys.has(k)) return;
    per[f.rule] = (per[f.rule] || 0) + 1;
    if (per[f.rule] > CAP) {
      if (per[f.rule] === CAP + 1) out.push({rule: 'cap-reached', selector: f.rule,
        detail: 'rule ' + f.rule + ' stopped after ' + CAP + ' findings on this page view'});
      return;
    }
    keys.add(k);
    out.push(f);
  };
  const modalOpen = () => document.querySelector('dialog:modal');
  const inModalScope = el => { const m = modalOpen(); return !m || m.contains(el); };
  const userAxis = v => v === 'auto' || v === 'scroll';
  // A layer that does not take the pointer (pointer-events: none) still covers what is under it
  // (#211 hatch 3): while checking, such positioned layers are made hit-testable.
  const lifted = [];
  for (const el of document.body.querySelectorAll('*')) {
    const s = style(el);
    if (s.pointerEvents === 'none' && ['fixed', 'absolute', 'sticky'].includes(s.position)
        && s.visibility !== 'hidden' && +s.opacity > 0) {
      lifted.push([el, el.style.getPropertyValue('pointer-events'),
                   el.style.getPropertyPriority('pointer-events')]);
      el.style.setProperty('pointer-events', 'auto', 'important');
    }
  }
  // A point is on screen for an element when it is in the window and inside every ancestor
  // that clips or scrolls (text scrolled out of a box is not seen there).
  const inView = (el, x, y) => {
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) return false;
    // From the element itself: the lines past a line-clamp sit outside its own clip box.
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      const s = style(a);
      if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
      const r = a.getBoundingClientRect();
      if (x < r.left || x > r.right || y < r.top || y > r.bottom) return false;
    }
    return true;
  };
  // Rule 4: text is readable at some stop. Each line's start is probed at every stop it is in
  // view; a line that was in view but always under something else (a fixed bar over the last
  // content, an overlay, a settled cue) is covered text (#211 hatches 3, 4, 5).
  // Keyed by the text node itself and the line's index in it: two equal lines under the same
  // selector are two lines, never one (Codex review).
  const lines = new Map();
  const sample = () => {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      const el = n.parentElement;
      if (!el || !n.textContent.trim()) continue;
      if (['SCRIPT', 'STYLE', 'OPTION', 'TEXTAREA', 'NOSCRIPT'].includes(el.tagName)) continue;
      if (!inModalScope(el) || !shown(el)) continue;
      const range = document.createRange();
      range.selectNodeContents(n);
      let i = 0;
      for (const r of range.getClientRects()) {
        if (r.width < 3 || r.height < 3) continue;
        if (!lines.has(n)) lines.set(n, []);
        const per = lines.get(n);
        if (!per[i]) per[i] = {el, seen: false, clear: false, by: null,
                               txt: n.textContent.trim().slice(0, 40)};
        const st = per[i];
        i++;
        const x = r.left + Math.min(r.width / 2, 12), y = r.top + r.height / 2;
        if (!inView(el, x, y)) continue;
        st.seen = true;
        const top = document.elementFromPoint(x, y);
        if (!top || el.contains(top) || top.contains(el)) st.clear = true;
        else st.by = top;
      }
    }
  };
  const se = document.scrollingElement || document.documentElement;
  se.scrollTop = 0;
  await frame();
  let stops = 0;
  for (;;) {
    for (const f of check()) push(f);
    sample();
    const before = se.scrollTop;
    if (before + innerHeight >= se.scrollHeight - 1) break;
    if (++stops >= maxSteps) {
      push({rule: 'scroll-cap-reached', selector: 'html',
            detail: 'stopped after ' + maxSteps + ' stops at ' + Math.round(before) + ' of ' +
                    se.scrollHeight + 'px; the rest of the page was not checked'});
      break;
    }
    se.scrollTop = before + Math.max(1, Math.floor(innerHeight * 0.8));
    await frame();
    if (se.scrollTop <= before) break;
  }
  // Two covered lines under one selector are both counted: the key names the line.
  let nth = 0;
  for (const per of lines.values()) {
    for (const st of per) {
      if (!st || !st.seen || st.clear) continue;
      push({rule: 'covered-text', selector: sel(st.el) + ' (line ' + (++nth) + ')',
            detail: '"' + st.txt + '" is under ' + sel(st.by) + ' at every scroll stop'});
    }
  }
  // Rule 6: a live message (a toast, a status line) shown while a modal dialog is open must be
  // above the dialog's backdrop, or nobody can read it (#211 hatch 2).
  const m = modalOpen();
  if (m) {
    for (const el of document.querySelectorAll('[role=status], [role=alert], [aria-live]')) {
      if (m.contains(el) || !el.textContent.trim() || !shown(el)) continue;
      const r = el.getBoundingClientRect();
      const x = r.left + r.width / 2, y = r.top + r.height / 2;
      if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) continue;
      const top = document.elementFromPoint(x, y);
      if (top && !el.contains(top)) push({rule: 'live-message-under-modal', selector: sel(el),
        detail: '"' + el.textContent.trim().slice(0, 40) + '" is under the open dialog'});
    }
  }
  // Rule 7: a field, once focused, is wholly in the window and not under anything (#211 hatch
  // 6). Every corner is checked, not only the first look.
  const fields = [...document.querySelectorAll(
    'input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=range])' +
    ':not([type=file]):not([type=color]), textarea, select')]
    .filter(f => !f.disabled && inModalScope(f) && shown(f));
  const FIELDS = 30;
  if (fields.length > FIELDS) out.push({rule: 'cap-reached', selector: 'focused-field-hidden',
    detail: 'rule focused-field-hidden checked ' + FIELDS + ' of ' + fields.length +
            ' fields on this page view'});
  for (const f of fields.slice(0, FIELDS)) {
    // focus() also scrolls an axis a person cannot (overflow hidden), so that one is put back.
    const held = [];
    for (let a = f.parentElement; a && a !== document.body; a = a.parentElement) {
      const s = style(a);
      held.push([a, a.scrollLeft, a.scrollTop, userAxis(s.overflowX), userAxis(s.overflowY)]);
    }
    f.focus();
    await frame();
    for (const [a, l, t, ux, uy] of held) {
      if (!ux) a.scrollLeft = l;
      if (!uy) a.scrollTop = t;
    }
    if (document.activeElement !== f) continue;
    const r = f.getBoundingClientRect();
    const corners = [[r.left + 2, r.top + 2], [r.right - 2, r.top + 2],
                     [r.left + 2, r.bottom - 2], [r.right - 2, r.bottom - 2]];
    // A corner past a box no person can scroll on that axis is cut away, although the point
    // then lands on an ancestor of the field (#300).
    const cut = (x, y) => held.some(([a, , , ux, uy]) => {
      const s = style(a), b = a.getBoundingClientRect();
      return (!ux && s.overflowX !== 'visible' && (x < b.left || x > b.right)) ||
        (!uy && s.overflowY !== 'visible' && (y < b.top || y > b.bottom));
    });
    const bad = corners.filter(([x, y]) => {
      if (x < 0 || y < 0 || x > innerWidth || y > innerHeight || cut(x, y)) return true;
      const top = document.elementFromPoint(x, y);
      return !top || !(f.contains(top) || top.contains(f));
    });
    if (bad.length) push({rule: 'focused-field-hidden', selector: sel(f),
      detail: bad.length + ' of 4 corners off the window or covered when focused'});
    f.blur();
  }
  // Rule 8: a control is not cut away by a box that clips it (#211 hatch 9). What shows is its
  // content box (its padding may run past an edge while its words are inside) cut by every
  // ancestor whose overflow is not visible; a collapsed fold (under 2 px) hides on purpose and a
  // transformed ancestor (a sliding drawer) is parked, not cut. A control under half shown that
  // a scrolling ancestor can bring into view is reachable: that is measured, not modelled. Every
  // ancestor's scroll position (and the window's) is saved, the control is scrolled into view
  // the nearest way, it is measured again, and every position is put back (owner, item 75).
  const shownPart = c => {
    const cs = style(c);
    const b0 = c.getBoundingClientRect();
    const px = k => parseFloat(cs[k]) || 0;
    const r = {left: b0.left + px('borderLeftWidth') + px('paddingLeft'),
               right: b0.right - px('borderRightWidth') - px('paddingRight'),
               top: b0.top + px('borderTopWidth') + px('paddingTop'),
               bottom: b0.bottom - px('borderBottomWidth') - px('paddingBottom')};
    const area = (r.right - r.left) * (r.bottom - r.top);
    if (!(area >= 1)) return null;
    let {left, right, top, bottom} = r;
    let by = null, least = Infinity;
    for (let a = c.parentElement; a && a !== document.body; a = a.parentElement) {
      const s = style(a);
      if (s.transform && s.transform !== 'none') return null;
      if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
      const b = a.getBoundingClientRect();
      if (b.width < 2 || b.height < 2) return null;
      if (s.overflowX !== 'visible') {
        left = Math.max(left, b.left); right = Math.min(right, b.right);
      }
      if (s.overflowY !== 'visible') {
        top = Math.max(top, b.top); bottom = Math.min(bottom, b.bottom);
      }
      const now = Math.max(0, right - left) * Math.max(0, bottom - top);
      if (now < least) { least = now; by = a; }
    }
    return {frac: Math.max(0, right - left) * Math.max(0, bottom - top) / area, by};
  };
  // Every ancestor's scroll position, and whether a person can scroll it (overflow auto or
  // scroll, with something to scroll). scrollIntoView also moves boxes a person cannot scroll
  // (overflow hidden), so those are put back before measuring: only a person's scroll counts.
  const scrollers = c => {
    const out = [];
    for (let a = c.parentElement; a && a !== document.body; a = a.parentElement) {
      const s = style(a);
      const ux = userAxis(s.overflowX) && a.scrollWidth > a.clientWidth + 1;
      const uy = userAxis(s.overflowY) && a.scrollHeight > a.clientHeight + 1;
      out.push([a, a.scrollLeft, a.scrollTop, ux, uy]);
    }
    return out;
  };
  const controls = [...document.querySelectorAll(
    'a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button]')]
    .filter(c => inModalScope(c) && shown(c));
  for (const c of controls) {
    const first = shownPart(c);
    if (!first || first.frac >= 0.5) continue;
    let best = first;
    const saved = scrollers(c);
    const canScroll = saved.some(x => x[3] || x[4]);
    if (canScroll) {
      const wx = window.scrollX, wy = window.scrollY;
      // A scroller with scroll snapping moves a "nearest" scroll to its nearest snap point,
      // which can leave the control out again while a person's swipe stops on the snap point
      // that shows it (the Applications board at 390, #195). So the control is also tried by
      // bringing its snap-aligned ancestor (a board column) to the start, and the best counts.
      const tries = [[c, 'nearest']];
      for (let a = c.parentElement; a && a !== document.body; a = a.parentElement) {
        const al = style(a).scrollSnapAlign;
        if (al && al !== 'none') { tries.push([a, 'start']); break; }
      }
      for (const [el, inline] of tries) {
        el.scrollIntoView({block: 'nearest', inline: inline, behavior: 'instant'});
        for (const [a, l, t, ux, uy] of saved) {
          if (!ux) a.scrollLeft = l;
          if (!uy) a.scrollTop = t;
        }
        const again = shownPart(c);
        if (again && again.frac > best.frac) best = again;
        for (const [a, l, t] of saved) { a.scrollLeft = l; a.scrollTop = t; }
        window.scrollTo(wx, wy);
      }
    }
    if (best.frac < 0.5) {
      push({rule: 'clipped-control', selector: sel(c),
        detail: Math.round(100 * best.frac) + '% of it shows inside ' + sel(best.by) +
                (canScroll ? ', even scrolled into view' : '')});
    }
  }
  for (const [el, v, pr] of lifted) {
    if (v) el.style.setProperty('pointer-events', v, pr);
    else el.style.removeProperty('pointer-events');
  }
  if (document.activeElement && document.activeElement !== document.body) {
    document.activeElement.blur();
  }
  se.scrollTop = 0;
  await frame();
  return out;
}""".replace("__CHECK__", _CHECK_JS).replace("__CAP__", str(CAP))

def _open_update_dialog(page) -> None:
    """#199: the release-notes dialog, open, with the direct download and Show details expanded."""
    page.get_by_test_id("update-details-toggle").click()
    page.get_by_test_id("update-whats-new").click()
    page.wait_for_selector('[data-testid="update-dialog"][open]', timeout=default_timeout_ms())
    page.wait_for_function("""() => { const d = document.querySelector(
      '[data-testid="update-dialog"]'); return d.getAnimations().every(
      a => a.playState === 'finished'); }""")
    page.locator('[data-testid="update-file-details"] > summary').click()
    page.wait_for_selector('[data-testid="update-file-info"]', state="visible")


def _today_seed():
    """Today's seed plus a newer version in the update state, so the banner and dialog show."""
    from tests import today_seed
    from tests.test_surfaces_browser import update_feed

    ids = asyncio.run(today_seed.seed())

    async def newer() -> None:
        from kestrel.db.engine import forget_engine, get_sessionmaker, reset_engine
        from kestrel.services import updater

        await reset_engine()
        async with get_sessionmaker()() as s:
            await updater.save_state(s, updater.UpdateState(
                disclosure_shown=True, latest_version="99.0.0",
                download_page=updater.DOWNLOAD_PAGE, cached_feed=update_feed()))
        forget_engine()

    asyncio.run(newer())
    return ids


def _groups():
    """(group name, seed callable, [(page label, path, wait selector or None[, opener])]). An
    opener runs after the page is ready and opens a surface the crawl must also check."""
    from tests import (
        apps_seed,
        offers_seed,
        prep_seed,
        profile_seed,
        retry_seed,
        role_seed,
        runs_seed,
    )

    def role_pages(ids):
        return [(f"Role{t or '/overview'}", f"/opportunities/{ids['strong']}{t}", None)
                for t in ROLE_TABS]

    def prep_pages(ids):
        opp = ids["Larkspur Logistics"]["opp"]
        pages = [(f"Prep {tab}", f"/prep/{opp}?tab={tab}", "#pp-layout")
                 for tab in ("pack", "practice", "bank")]
        return [("Interview prep stories", "/stories", None)] + pages

    return [
        ("today", _today_seed, lambda ids: [
            ("Today", "/", None), ("Calibrate", "/calibrate", None),
            ("Update dialog", "/help", '[data-testid="update-banner"]', _open_update_dialog),
            ("Analytics", "/analytics", None), ("Sources", "/sources", None),
            ("Models", "/models", None), ("Help", "/help", None), ("About", "/about", None),
            *[(f"Settings {sec}", f"/settings#{sec}", f"#st-sec-{sec}:not([hidden])")
              for sec in SETTINGS]]),
        ("pipeline", _pipeline_seed, lambda ids: [
            ("Pipeline", "/opportunities", '[data-testid="pl-row"]')]),
        ("role", lambda: asyncio.run(role_seed.seed_async()), role_pages),
        ("applications", lambda: apps_seed.seed("employment"), lambda ids: [
            ("Applications board", "/pursuits?view=board", None),
            ("Applications table", "/pursuits?view=table", None)]),
        ("profile", lambda: profile_seed.seed(), lambda ids: [("Profile", "/profile", None)]),
        ("prep", lambda: prep_seed.seed(with_pack=True), prep_pages),
        ("offers", lambda: offers_seed.seed(), lambda ids: [("Offers", "/offers", None)]),
        ("runs", lambda: runs_seed.seed(), lambda ids: [("Runs", "/runs", None)]),
        ("needs-try", lambda: retry_seed.seed(), lambda ids: [
            ("Needs another try", "/quarantine", '[data-testid="rt-row"]')]),
    ]


def _pipeline_seed():
    from tests import test_pipeline_view as T
    from tests.test_pipeline_browser import _extras

    ids = asyncio.run(T._seed())
    asyncio.run(T._with_session(_extras))
    return ids


def _group_params():
    return [g[0] for g in _groups()]


@pytest.mark.parametrize("group", _group_params())
def test_layout_crawl(group, monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server
    from tests import today_seed

    _name, seed, pages_for = next(g for g in _groups() if g[0] == group)
    today_seed.pin_today(monkeypatch)  # the seed's day stays today across midnight (D-TEST-880)
    ids = seed()
    pages = pages_for(ids)
    failures: list[str] = []
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        for width, height in SIZES:
            for theme in THEMES:
                ctx = browser.new_context(viewport={"width": width, "height": height},
                                          color_scheme=theme)
                ctx.add_init_script(
                    f"try{{localStorage.setItem('kestrel-theme','{theme}')}}catch(e){{}}")
                page = ctx.new_page()
                console: list[str] = []
                page.on("console", lambda m, c=console: c.append(m.text)
                        if m.type == "error" else None)
                page.on("pageerror", lambda e, c=console: c.append(f"pageerror: {e}"))
                for label, path, wait, *opener in pages:
                    console.clear()
                    where = f"page={label} ({path}) width={width} theme={theme}"
                    try:
                        page.goto(f"{base}{path}")
                        wait_for_app_ready(page)
                        if wait:
                            page.wait_for_selector(wait, timeout=default_timeout_ms())
                        wait_for_layout(page)
                        if opener:
                            opener[0](page)
                            wait_for_layout(page)
                        found = page.evaluate(_CRAWL_JS, {"maxSteps": MAX_STEPS})
                    except Exception as exc:  # noqa: BLE001 (report, keep crawling)
                        failures.append(f"{where} rule=page-did-not-load: "
                                        f"{str(exc).splitlines()[0][:160]}")
                        continue
                    for f in found:
                        failures.append(f"{where} element={f['selector']} rule={f['rule']}: "
                                        f"{f['detail']}")
                    for msg in console:
                        failures.append(f"{where} element=(console) rule=console-error: "
                                        f"{msg[:160]}")
                ctx.close()
        browser.close()
    assert not failures, f"{len(failures)} layout failure(s) in group {group}:\n" + "\n".join(
        sorted(set(failures)))


# 200% zoom is half the CSS viewport: 1440x900 and 1024x768 become the last two.
DIALOG_SIZES = tuple((w, h) for w in (1440, 1024, 390) for h in (600, 700, 900)) + (
    (720, 450), (512, 384))
ENGINES = ("chromium", "webkit")

# The dialog's controls, each tagged with its index. Returns [{i, name, group}].
_CONTROLS_JS = """sel => {
  const d = document.querySelector(sel);
  return [...d.querySelectorAll('button, a[href], input:not([type=hidden]), select, textarea,' +
      ' summary, [tabindex]:not([tabindex="-1"])')]
    .filter(c => !c.disabled && c.tabIndex >= 0 && c.getClientRects().length
      && getComputedStyle(c).visibility !== 'hidden' && !c.closest('[hidden], [inert]'))
    .map((c, i) => {
      c.setAttribute('data-crawl-i', i);
      return {i, group: c.type === 'radio' ? c.name : null,
              name: c.tagName.toLowerCase() + ' "' + (c.getAttribute('aria-label') || c.name ||
                c.textContent || c.id || '').trim().slice(0, 30) + '"'};
    });
}"""

# Is control i wholly on screen and on top? With `scroll`, first scroll it into view as a person
# could: only boxes with overflow auto or scroll move (the dialog itself counts).
_SEEN_JS = """([sel, i, scroll]) => {
  const d = document.querySelector(sel);
  let c = d.querySelector('[data-crawl-i="' + i + '"]');
  if (!c) return true;  // the dialog redrew itself: _dialog_reach says so
  // A tick box or radio is its whole label row (and a visually hidden one is nothing else).
  if (c.labels && c.labels[0] && ['radio', 'checkbox'].includes(c.type)) c = c.labels[0];
  const up = [];
  for (let a = c.parentElement; a; a = a.parentElement) up.push([a, a.scrollLeft, a.scrollTop]);
  if (scroll) {
    c.scrollIntoView({block: 'nearest', inline: 'nearest', behavior: 'instant'});
    for (const [a, l, t] of up) {
      const s = getComputedStyle(a);
      if (a !== document.documentElement &&
          !['auto', 'scroll'].includes(s.overflowY) && !['auto', 'scroll'].includes(s.overflowX)) {
        a.scrollLeft = l; a.scrollTop = t;
      }
    }
  }
  const r = c.getBoundingClientRect();
  let left = Math.max(r.left, 0), right = Math.min(r.right, innerWidth);
  let top = Math.max(r.top, 0), bottom = Math.min(r.bottom, innerHeight);
  for (let a = c.parentElement; a && a !== document.body; a = a.parentElement) {
    const s = getComputedStyle(a);
    if (s.overflowX !== 'visible' || s.overflowY !== 'visible') {
      const b = a.getBoundingClientRect();
      left = Math.max(left, b.left); right = Math.min(right, b.right);
      top = Math.max(top, b.top); bottom = Math.min(bottom, b.bottom);
    }
    // A modal dialog (top layer) or a fixed panel is not clipped by the boxes around it.
    if (a.matches('dialog:modal') || s.position === 'fixed') break;
  }
  // A row taller than a touch target (a long consent label) need not show all at once.
  const whole = right - left >= 0.9 * Math.min(r.width, 44)
    && bottom - top >= 0.9 * Math.min(r.height, 44);
  const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
  return whole && !!hit && (c.contains(hit) || hit.contains(c));
}"""


def next_frame(page) -> None:
    """What a person sees after a key press: WebKit scrolls to a field given focus() on the frame
    after the call, so a check in between reads a position that is never shown (D-TEST-37906)."""
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


def _dialog_reach(page, sel: str, tab: str = "Tab") -> list[str]:
    """Findings for one open dialog at the current size: a control the mouse cannot get to, one
    Tab never reaches, or one that stays out of sight when Tab does reach it."""
    controls = page.evaluate(_CONTROLS_JS, sel)
    if not controls:
        return ["rule=dialog-without-controls"]
    out = [f"rule=dialog-mouse-unreachable: {c['name']}" for c in controls
           if not page.evaluate(_SEEN_JS, [sel, c["i"], True])]
    reached: set[int] = set()
    hidden: set[int] = set()
    for _ in range(2 * len(controls) + 3):
        page.keyboard.press(tab)
        next_frame(page)
        i = page.evaluate("() => document.activeElement.getAttribute('data-crawl-i')")
        if i is None:
            continue
        reached.add(int(i))
        if not page.evaluate(_SEEN_JS, [sel, int(i), False]):
            hidden.add(int(i))
    if not page.locator(f"{sel} [data-crawl-i]").count():
        return ["rule=dialog-redrawn: it redrew itself while open, so keyboard focus was lost"]
    groups = {c["group"] for c in controls if c["group"] and c["i"] in reached}
    for c in controls:
        if c["i"] not in reached and c["group"] not in groups:
            out.append(f"rule=dialog-keyboard-unreachable: {c['name']}")
        elif c["i"] in hidden:
            out.append(f"rule=dialog-focus-out-of-sight: {c['name']}")
    return out


def _engine(p, engine: str):
    # No skip when WebKit is missing: the launch error fails the run, so it is never "covered".
    return launch_sync(p) if engine == "chromium" else _wrap_browser(p.webkit.launch())


def _crawl_dialog(page, sel: str, engine: str, where: str) -> list[str]:
    """The open dialog at every size. Resizing an open dialog lays it out again."""
    # WebKit on a Mac tabs to buttons and links only with Alt held.
    tab = "Alt+Tab" if engine == "webkit" and sys.platform == "darwin" else "Tab"
    found = []
    for width, height in DIALOG_SIZES:
        page.set_viewport_size({"width": width, "height": height})
        wait_for_layout(page)
        found += [f"{where} size={width}x{height} {f}" for f in _dialog_reach(page, sel, tab)]
    return found


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("group", _group_params())
def test_dialog_crawl(group, engine, monkeypatch):
    """Every in-page dialog (.k-modal and dialog with an id) on the crawled pages, opened through
    the app's own dialog managers. Dialogs fetched on demand are not in the page and not seen."""
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server
    from tests import today_seed

    _name, seed, pages_for = next(g for g in _groups() if g[0] == group)
    today_seed.pin_today(monkeypatch)
    ids = seed()
    failures: list[str] = []
    seen: set[str] = set()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = _engine(p, engine)
        page = browser.new_page(viewport={"width": 1440, "height": 900})

        def load(path, wait):
            page.set_viewport_size({"width": 1440, "height": 900})
            page.goto(f"{base}{path}")
            wait_for_app_ready(page)
            if wait:
                page.wait_for_selector(wait, timeout=default_timeout_ms())
            wait_for_layout(page)

        for label, path, wait, *_opener in pages_for(ids):
            load(path, wait)
            found = page.evaluate(
                "() => [...document.querySelectorAll('.k-modal[id], dialog[id]')].map(d => d.id)")
            for dialog_id in [d for d in found if d not in seen]:
                seen.add(dialog_id)
                where = f"page={label} dialog={dialog_id} engine={engine}"
                try:
                    load(path, wait)
                    # Some sections arrive after the page is ready.
                    page.wait_for_selector(f'[id="{dialog_id}"]', state="attached")
                    trigger = page.locator(f'[data-k-modal="#{dialog_id}"]:visible')
                    # The page's own button fills a dialog that loads its body on open.
                    if trigger.count():
                        trigger.first.click()
                    else:
                        page.evaluate("""id => {
                      const d = document.getElementById(id);
                      if (d.tagName === 'DIALOG') window.KDialog.showModal(d);
                      else window.KUI.openModal(d);
                    }""", dialog_id)
                    wait_for_layout(page)
                    failures += _crawl_dialog(page, f'[id="{dialog_id}"]', engine, where)
                except Exception as exc:  # noqa: BLE001 (report, keep crawling)
                    failures.append(f"{where} rule=dialog-did-not-open: "
                                    f"{str(exc).splitlines()[0][:160]}")
        browser.close()
    print(f"dialogs opened in {group}/{engine}: {sorted(seen)}")
    # The sentinel: discovery that finds nothing must not pass as "no findings".
    assert group != "today" or "st-clear-dialog" in seen, seen
    assert not failures, f"{len(failures)} dialog failure(s):\n" + "\n".join(failures)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("which", list(CASES))
def test_fetched_dialog_crawl(which, engine, monkeypatch, example_operator_profile):
    """Every dialog in tests/_dialog_cases.py, the ones fetched on demand included, opened and
    filled the way the app does it (issue 309, D-TEST-37902)."""
    from playwright.sync_api import sync_playwright

    from kestrel.web import desktop_bridge
    from kestrel.web.serve import running_server

    ids, sent = prepare(CASES[which], monkeypatch)
    desktop_bridge.set_quit_handler(lambda: None)  # renders the Quit confirmation
    try:
        with running_server(worker=False) as base, sync_playwright() as p:
            browser = _engine(p, engine)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            sel = open_case(page, base, CASES[which], ids)
            failures = _crawl_dialog(page, sel, engine, f"dialog={which} engine={engine}")
            browser.close()
    finally:
        desktop_bridge.set_quit_handler(None)
    assert sent == []
    assert not failures, f"{len(failures)} dialog failure(s):\n" + "\n".join(failures)
