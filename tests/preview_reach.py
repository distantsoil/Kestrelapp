"""Shared by the preview tests: one check that a preview can be read to its last line.

A preview is a true-size page in a frame, scaled to the room it has. Wherever the room is shorter
than the document, the person must be able to get to the rest by scrolling the page or the box
the preview sits in. `REACH_JS` takes each visible preview frame, finds the last line of text in
it, scrolls only what a person can scroll (boxes whose overflow is auto or scroll, and the page;
never a box whose overflow is hidden, which a script can move and a person cannot), and reports
whether that line ended up inside every box around it and inside the window. It also reports how
tall the document is drawn and how tall the smallest room around it is, so a test can require the
document to be taller than its room (a document that fits proves nothing about scrolling).
`wheel_to_the_last_line` does the same journey with a real mouse wheel. None of it names a screen
or a class, so it holds for a preview added later.

`widths_for` reads the breakpoints from the stylesheets themselves, so a new breakpoint is
walked without anyone listing it. No browser, network or model is used by this module."""

from __future__ import annotations

import re
from pathlib import Path

CSS_PAGES = Path(__file__).parents[1] / "kestrel" / "web" / "static" / "css" / "pages"
FIXED_WIDTHS = (390, 1280, 1551, 1680, 2000)

# Shared by the scripts below. `previews()` is every visible preview frame (inside the open
# dialog when there is one) with the last line of text in its document. Nothing here names a
# screen or a class.
_HELPERS_JS = r"""
  const modal = document.querySelector('.k-modal.is-open');
  const label = el => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '')
    + (el.classList.length ? '.' + [...el.classList].join('.') : '');
  const oy = el => getComputedStyle(el).overflowY;
  const root = document.scrollingElement || document.documentElement;
  // The window scrolls unless the root (or the body it takes its overflow from) says no.
  const rootOverflow = () => {
    const h = oy(document.documentElement);
    return h !== 'visible' ? h : oy(document.body);
  };
  const isRoot = el => el === root || el === document.documentElement;
  const scrolls = el => (el === root ? !/hidden|clip/.test(rootOverflow())
    : /auto|scroll/.test(oy(el)));
  const clips = el => isRoot(el) || oy(el) !== 'visible';
  const box = el => {
    if (isRoot(el)) return {top: 0, bottom: innerHeight, left: 0, right: innerWidth};
    const r = el.getBoundingClientRect();
    return {top: r.top + el.clientTop, bottom: r.top + el.clientTop + el.clientHeight,
            left: r.left + el.clientLeft, right: r.left + el.clientLeft + el.clientWidth};
  };
  const previews = () => {
    const out = [];
    for (const f of (modal || document).querySelectorAll('iframe')) {
      let d = null;
      try { d = f.contentDocument; } catch (err) { d = null; }
      if (!d || !d.body || !f.getClientRects().length) continue;
      const walker = d.createTreeWalker(d.body, NodeFilter.SHOW_TEXT);
      let last = null;
      for (let n = walker.nextNode(); n; n = walker.nextNode())
        if (n.textContent.trim() && n.parentElement.getClientRects().length) last = n;
      if (!last) continue;
      const range = d.createRange();
      range.selectNodeContents(last);
      const chain = [];
      for (let p = f.parentElement; p; p = p.parentElement)
        if (p !== document.body || p === root) chain.push(p);
      out.push({f, d, win: f.contentWindow, last, range, chain});
    }
    return out;
  };
  // How much the frame is scaled on screen, and where the last line sits in the window.
  const scale = p => (p.f.offsetHeight ? p.f.getBoundingClientRect().height / p.f.offsetHeight : 1);
  const target = p => {
    const fr = p.f.getBoundingClientRect(), r = p.range.getBoundingClientRect(), k = scale(p);
    const at = y => fr.top + (p.f.clientTop + y) * k;
    return {top: at(r.top), bottom: at(r.bottom),
            inFrame: r.top >= -1 && r.bottom <= p.win.innerHeight + 1};
  };
  // The frame's own document scrolls inside the frame unless its root forbids it.
  const frameScrolls = p => {
    const h = p.win.getComputedStyle(p.d.documentElement).overflowY;
    return !/hidden|clip/.test(h !== 'visible' ? h : p.win.getComputedStyle(p.d.body).overflowY);
  };
  // What hides the last line right now: the frame, a box around it, the window, or nothing.
  const cutBy = p => {
    const t = target(p);
    if (!t.inFrame) return p.f;
    for (const el of p.chain) {
      const b = box(el);
      if (clips(el) && (t.top < b.top - 1 || t.bottom > b.bottom + 1)) return el;
    }
    return null;
  };
  // The document as drawn, and the smallest room it is shown in: the window, every box around
  // the frame that clips, and the frame itself when the document scrolls inside it.
  const sizes = p => {
    const k = scale(p), doc = p.d.documentElement.scrollHeight;
    let room = innerHeight;
    for (const el of p.chain) if (clips(el) && !isRoot(el)) room = Math.min(room, el.clientHeight);
    if (doc > p.f.clientHeight + 1) room = Math.min(room, p.f.clientHeight * k);
    return {docHeight: Math.round(doc * k), roomHeight: Math.round(room)};
  };
  const resetScroll = p => { p.win.scrollTo(0, 0); p.chain.forEach(el => { el.scrollTop = 0; }); };
  const scrollSig = p => [p.win.scrollY, ...p.chain.map(el => Math.round(el.scrollTop))].join(',');
"""

# For each visible preview frame: reset every scroll position, scroll what a person can scroll
# until the last line of the document is in view, and report whether it got there, with the
# height of the document as drawn and of the smallest room it is shown in.
REACH_JS = r"""() => {""" + _HELPERS_JS + r"""
  const out = [];
  for (const p of previews()) {
    resetScroll(p);
    const size = sizes(p);
    if (frameScrolls(p)) p.win.scrollTo(0, p.d.documentElement.scrollHeight);
    for (const el of p.chain) {
      if (!scrolls(el)) continue;
      for (let i = 0; i < 600; i++) {
        const t = target(p), b = box(el), before = el.scrollTop;
        if (t.bottom > b.bottom - 1) el.scrollTop = before + Math.ceil(t.bottom - b.bottom) + 6;
        else if (t.top < b.top) el.scrollTop = before - Math.ceil(b.top - t.top) - 6;
        else break;
        if (el.scrollTop === before) break;
      }
    }
    const cut = cutBy(p);
    const wrap = p.chain.find(el => el !== root && oy(el) !== 'visible') || root;
    out.push({
      frame: label(p.f), text: p.last.textContent.trim().slice(-60),
      box: label(wrap), overflow: oy(wrap), scrollHeight: wrap.scrollHeight,
      clientHeight: wrap.clientHeight, scrolled: wrap.scrollTop,
      docHeight: size.docHeight, roomHeight: size.roomHeight,
      reachable: !cut, cut: cut ? label(cut) + ' (overflow-y ' + oy(cut) + ', content '
        + cut.scrollHeight + 'px in ' + cut.clientHeight + 'px)' : '',
    });
  }
  return out;
}"""

# The mouse wheel, as a person uses it. WHEEL_START_JS puts every scroll position back to the
# top; WHEEL_LOOK_JS says, for the first preview, whether its last line is in view, where the
# pointer should rest (the middle of the part of the preview that shows, or the middle of the
# window while the preview is still out of sight) and a signature of every scroll position;
# WHEEL_REST_JS waits for the scrolling a wheel turn started to come to rest. A wheel turn only
# moves what really scrolls: a box whose overflow is hidden stays where it is.
WHEEL_START_JS = r"""() => {""" + _HELPERS_JS + r"""
  previews().forEach(resetScroll);
  return previews().length;
}"""

WHEEL_LOOK_JS = r"""() => {""" + _HELPERS_JS + r"""
  const p = previews()[0];
  if (!p) return null;
  const fr = p.f.getBoundingClientRect();
  let seen = {top: Math.max(fr.top, 0), bottom: Math.min(fr.bottom, innerHeight),
              left: Math.max(fr.left, 0), right: Math.min(fr.right, innerWidth)};
  for (const el of p.chain) {
    if (!clips(el)) continue;
    const b = box(el);
    seen = {top: Math.max(seen.top, b.top), bottom: Math.min(seen.bottom, b.bottom),
            left: Math.max(seen.left, b.left), right: Math.min(seen.right, b.right)};
  }
  const shows = seen.bottom - seen.top > 8 && seen.right - seen.left > 8;
  const cut = cutBy(p);
  return {visible: !cut, cut: cut ? label(cut) + ' (overflow-y ' + oy(cut) + ')' : '',
          overPreview: shows, sig: scrollSig(p),
          x: Math.round(shows ? (seen.left + seen.right) / 2 : innerWidth / 2),
          y: Math.round(shows ? (seen.top + seen.bottom) / 2 : innerHeight / 2)};
}"""

WHEEL_REST_JS = r"""before => new Promise(done => {""" + _HELPERS_JS + r"""
  const p = previews()[0];
  if (!p) { done(''); return; }
  let last = scrollSig(p), same = 0, frames = 0;
  const tick = () => {
    const now = scrollSig(p);
    frames += 1;
    same = now === last ? same + 1 : 0;
    last = now;
    // Moved and then still for six frames; or nothing moved for forty (the end of the scroll).
    if ((now !== before && same >= 6) || (now === before && frames >= 40)) done(now);
    else requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
})"""


def wheel_to_the_last_line(page, turn: int = 240, limit: int = 600) -> dict:
    """Turn a real mouse wheel over the first preview until its last line is in view or three
    turns in a row move nothing. Returns the last look, with the number of turns made."""
    page.evaluate(WHEEL_START_JS)
    look = page.evaluate(WHEEL_LOOK_JS)
    turns = still = 0
    while look and not look["visible"] and still < 3 and turns < limit:
        page.mouse.move(look["x"], look["y"])
        page.mouse.wheel(0, turn)
        page.evaluate(WHEEL_REST_JS, look["sig"])
        after = page.evaluate(WHEEL_LOOK_JS)
        still = still + 1 if after["sig"] == look["sig"] else 0
        look = after
        turns += 1
    return dict(look or {"visible": False, "cut": "no preview frame is shown"}, turns=turns)


# Resolves once the page has come to rest: no HTMX request or swap in flight, fonts loaded in the
# page and in every preview frame, no finite animation still running, and every frame the same
# size and in the same place for three frames in a row (the page scripts refit a preview after
# the window changes size). It runs in the page, so a dialog's frame that goes away while this
# waits is simply no longer counted.
SETTLED_JS = r"""async () => {
  const frames = () => [...document.querySelectorAll('iframe')];
  const docOf = f => { try { return f.contentDocument; } catch (err) { return null; } };
  await document.fonts.ready;
  for (const f of frames()) { const d = docOf(f); if (d && d.fonts) await d.fonts.ready; }
  const busy = () => !!document.querySelector('.htmx-request, .htmx-swapping, .htmx-settling')
    || document.getAnimations().some(a =>
      a.effect && a.effect.getComputedTiming().iterations !== Infinity
      && !['finished', 'idle'].includes(a.playState));
  const sig = () => JSON.stringify(frames().map(f => {
    const r = f.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];
  }));
  return await new Promise(done => {
    let last = sig(), same = 0;
    const tick = () => {
      const now = sig();
      same = now === last && !busy() ? same + 1 : 0;
      last = now;
      if (same >= 3) done(true); else requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  });
}"""


def breakpoints(*sheets: str) -> list[int]:
    """Every width a stylesheet names in a min-width or max-width condition."""
    found: set[int] = set()
    for name in sheets:
        text = (CSS_PAGES / name).read_text(encoding="utf-8")
        for prelude in re.findall(r"@(?:container|media)[^{]*\{", text):
            found.update(int(n) for n in re.findall(r"(?:min|max)-width:\s*(\d+)px", prelude))
    return sorted(found)


def widths_for(*sheets: str) -> list[int]:
    """The fixed sizes plus one pixel under, on and over each declared breakpoint."""
    out = set(FIXED_WIDTHS)
    for bp in breakpoints(*sheets):
        out.update((bp - 1, bp, bp + 1))
    return sorted(w for w in out if w >= 360)
