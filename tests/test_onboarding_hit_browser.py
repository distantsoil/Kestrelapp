"""The setup wizard's controls are really clickable at every window width (issue 294).

At a narrow window the Thinking step's help aside (sticky) lay over the model cards, so a real
mouse click on "On this computer" landed on a neighbour while the keyboard still worked. For every
step and every width below, the element at the center of each visible control (button, link,
field, a card that acts as a button) must be that control or one of its descendants, and a real
click on a model card must select it. The widths are ten fixed ones plus the breakpoints and both
adjacent pixels for the wizard's unnamed container queries. The named API-key provider tile
query is measured against the tile itself.

One page per theme and step is resized through the widths (a page per width cost minutes).

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. The server runs on the test's
own throwaway data directory with invented data."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from kestrel import paths
from tests import test_onboarding_browser as _wizard
from tests.browser_plugin import browser_artifacts  # noqa: F401

STEPS = _wizard.STEPS
_open = _wizard._open
live = _wizard.live  # the wizard's own fixture: a throwaway server, a seeded install, a browser

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

BASE_WIDTHS = (320, 360, 390, 430, 600, 768, 900, 1024, 1280, 1680)


def _breakpoints() -> list[int]:
    css = (Path(paths.web_static_dir()) / "css/pages/onboarding.css").read_text(encoding="utf-8")
    found = {int(n) for n in re.findall(r"@container\s*\((?:max|min)-width:\s*(\d+)px\)", css)}
    assert found, "onboarding.css declares no container query; the sweep would test nothing"
    return sorted(found)


def _widths() -> list[int]:
    around = {b + d for b in _breakpoints() for d in (-1, 0, 1)}
    return sorted(set(BASE_WIDTHS) | around)


# Every visible control in the wizard, each scrolled to the middle of the window, then the element
# under its center point. A control whose center is not in the window at all is reported too.
# A field a person clicks through its label is checked twice: the label's center must be the label
# or inside it, and (when the field itself is big enough to see) the field's own center must be the
# field, its label or inside its label, so a sheet laid over the field alone is caught. A file
# input is invisible (1 px, behind a label styled as a button), so only its label is checked, and
# for it the center AND the four corners (a sheet over one corner still blocks part of the
# button). Left out on purpose: anything inside a closed fold (it is not on screen).
_COVERED = """async () => {
  const finite = a => Number.isFinite(a.effect.getComputedTiming().endTime);
  const settled = document.getAnimations().filter(finite).map(a => a.finished.catch(() => null));
  await Promise.all(settled);
  const sel = 'button, a[href], input, select, textarea, summary, [role="button"], [role="radio"]';
  const out = [];
  const name = e => (e.dataset && e.dataset.testid) || e.id || e.name || '';
  const describe = hit => !hit ? 'nothing'
    : ((hit.dataset && hit.dataset.testid) || hit.className || hit.tagName);
  const under = el => {
    const r = el.getBoundingClientRect();
    return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  };
  // An ancestor under the center means the control is clipped inside a closed fold (nothing lies
  // over it); any other foreign element is a cover.
  const covered = (hit, el, ok) => hit !== el && !el.contains(hit) && !(hit && hit.contains(el))
    && !ok.some(o => o === hit || o.contains(hit));
  for (const c of document.querySelectorAll('#ob-step ' + sel.split(', ').join(', #ob-step '))) {
    if (c.closest('.ob-leaving, [hidden], [inert]')) continue;
    const fold = c.closest('details');
    if (fold && !fold.open && !c.closest('summary')) continue;
    const cs = getComputedStyle(c);
    if (cs.visibility === 'hidden' || cs.display === 'none') continue;
    if (cs.pointerEvents === 'none') continue;
    if (c.tagName === 'INPUT' && (Number(cs.opacity) === 0 || c.type === 'hidden')) continue;
    const labels = c.tagName === 'INPUT' && c.labels ? [...c.labels] : [];
    const t = labels.length ? labels[0] : c;
    let r = t.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    t.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
    const tHit = under(t);
    if (covered(tHit, t, [])) {
      out.push(c.tagName + ' ' + name(c) + ' covered by ' + describe(tHit));
      continue;
    }
    if (c.type === 'file') {
      r = t.getBoundingClientRect();
      const [w, h] = [r.width - 3, r.height - 3];
      for (const [x, y] of [[3, 3], [w, 3], [3, h], [w, h]]) {
        const hit = document.elementFromPoint(r.left + x, r.top + y);
        if (covered(hit, t, [])) {
          out.push('INPUT ' + name(c) + ' (label corner) covered by ' + describe(hit));
          break;
        }
      }
    }
    if (labels.length) {
      r = c.getBoundingClientRect();
      if (r.width >= 4 && r.height >= 4) {
        const cHit = under(c);
        if (covered(cHit, c, labels)) {
          out.push('INPUT ' + name(c) + ' (own center) covered by ' + describe(cHit));
        }
      }
    }
  }
  return out;
}"""

_SETTLE = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"


def _resize(page, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.evaluate(_SETTLE)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("step", STEPS)
def test_every_control_is_the_element_under_its_own_center(live, theme, step):
    ctx, page, errors = _open(live, theme, 1280, step)
    try:
        found = {}
        for width in _widths():
            _resize(page, width)
            covered = page.evaluate(_COVERED)
            if covered:
                found[width] = covered
        assert found == {}, (step, theme, found)
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_a_real_click_on_a_model_card_selects_it_at_every_width(live, theme):
    ctx, page, errors = _open(live, theme, 1280, "models")
    try:
        for width in _widths():
            _resize(page, width)
            for value in ("local", "both"):
                card = page.locator(f'[data-testid="ob-mode-{value}"]')
                card.scroll_into_view_if_needed()
                card.click(timeout=4000)
                page.wait_for_selector(
                    f'[data-testid="ob-mode-{value}"][aria-checked="true"]', timeout=8000)
                page.evaluate(_SETTLE)
        assert not errors, errors
    finally:
        ctx.close()


_CARD_CUT = """() => [...document.querySelectorAll('.ob-c')].flatMap(card => {
  const box = card.getBoundingClientRect();
  return [...card.querySelectorAll('h4, li, .k-pill')].filter(e => {
    const r = e.getBoundingClientRect();
    return r.right > box.right + 1 || e.scrollWidth > e.clientWidth + 1;
  }).map(e => card.dataset.testid + ': ' + e.textContent.trim().slice(0, 24));
})"""


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_no_text_of_a_mode_card_is_cut_off_at_any_width(live, theme):
    """Whatever the window, no card's own text runs past its edge: measured from 320 to 1700 px in
    20 px steps plus the breakpoints (the card text wraps; three cards fit from about 940 px, so
    the 1100 px stacking breakpoint has a margin of about 160 px)."""
    ctx, page, errors = _open(live, theme, 1280, "models")
    try:
        cut = {}
        for width in sorted(set(range(320, 1701, 20)) | set(_widths())):
            _resize(page, width)
            found = page.evaluate(_CARD_CUT)
            if found:
                cut[width] = found
        assert cut == {}, (theme, cut)
    finally:
        ctx.close()


def test_key_provider_breakpoint_uses_the_tile_width(live):
    ctx, page, errors = _open(live, "light", 1280, "models")
    try:
        page.get_by_test_id("ob-mode-hosted").click()
        tile = page.get_by_test_id("ob-online-card").locator('.ob-sv:has([value="openrouter"])')
        for width, padding in ((191, "7px"), (192, "7px"), (193, "12px")):
            name, measured, inset = tile.evaluate("""(el, width) => {
                el.style.width = width + 'px';
                const box = el.querySelector('.ob-svbox');
                return [
                    getComputedStyle(el).containerName,
                    el.clientWidth,
                    getComputedStyle(box).paddingInlineStart,
                ];
            }""", width)
            assert name == "ob-provider-tile"
            assert measured == width
            assert inset == padding, (width, inset)
        assert not errors, errors
    finally:
        ctx.close()


_LAYOUT = """() => { const cols = e => getComputedStyle(e).gridTemplateColumns.split(' ').length;
  const pane = document.querySelector('.ob-pane');
  return {help: getComputedStyle(document.querySelector('.ob-help')).position,
          paneCols: cols(pane), panePad: getComputedStyle(pane).paddingLeft,
          cardCols: cols(document.querySelector('.ob-ch'))}; }"""


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_each_narrow_rule_is_live_by_computed_style(live, theme):
    """A rule that a later base rule shadows reads fine and does nothing (issue 293, and the help
    aside here): the computed style at each side of each breakpoint is what proves it."""
    ctx, page, errors = _open(live, theme, 1280, "models")
    try:
        table = {}
        for width in (320, 390, 600, 759, 760, 761, 900, 1099, 1100, 1101, 1280, 1680):
            _resize(page, width)
            table[width] = page.evaluate(_LAYOUT)
        one_column = (320, 390, 600, 759, 760)
        for width in one_column:
            assert table[width]["help"] == "static", (width, table[width])
            assert table[width]["paneCols"] == 1, (width, table[width])
            assert table[width]["panePad"] == "16px", (width, table[width])
        for width in (761, 900, 1099, 1100, 1101, 1280, 1680):
            assert table[width]["help"] == "sticky", (width, table[width])
            assert table[width]["paneCols"] == 2, (width, table[width])
            assert table[width]["panePad"] == "28px", (width, table[width])
        for width in (320, 390, 600, 759, 760, 761, 900, 1099, 1100):
            assert table[width]["cardCols"] == 1, (width, table[width])
        for width in (1101, 1280, 1680):
            assert table[width]["cardCols"] == 3, (width, table[width])
    finally:
        ctx.close()


def test_a_sheet_over_a_labeled_field_is_a_cover(live):
    """The check itself: a 46 px sheet laid over a field whose label is elsewhere is reported."""
    ctx, page, errors = _open(live, "light", 390, "about")
    try:
        assert page.evaluate(_COVERED) == []
        page.evaluate("""() => { const f = document.querySelector('#ob-first');
          const host = f.parentElement; host.style.position = 'relative';
          const s = document.createElement('div'); s.id = 'scratch-sheet';
          s.style.cssText = 'position:absolute;left:0;width:100%;height:46px;z-index:9999;'
            + 'top:' + (f.offsetTop - 6) + 'px;background:rgba(0,0,0,.4)';
          host.appendChild(s); }""")
        covered = page.evaluate(_COVERED)
        assert any("ob-first" in line and "scratch" not in line for line in covered), covered
    finally:
        ctx.close()


# Every visible piece of text in the wizard: cut off by an ancestor that clips sideways or by the
# window, shortened with an ellipsis, or colliding with other text (the stepper's labels ran into
# each other). Text scrolled out of the body vertically is left out of the collision check only.
_TEXT_CUT = """() => {
  const root = document.querySelector('#ob-step');
  const win = document.documentElement.clientWidth;
  const out = [];
  const label = e => e.tagName.toLowerCase() + (typeof e.className === 'string' && e.className
    ? '.' + e.className.trim().split(/\\s+/)[0] : '');
  const sideClip = el => {
    let R = win, who = 'window';
    for (let a = el.parentElement; a; a = a.parentElement) {
      if (getComputedStyle(a).overflowX === 'visible') continue;
      const r = a.getBoundingClientRect();
      if (r.right < R) { R = r.right; who = label(a); }
    }
    return [R, who];
  };
  const vClip = el => {
    let T = 0, B = window.innerHeight;
    for (let a = el.parentElement; a; a = a.parentElement) {
      if (getComputedStyle(a).overflowY === 'visible') continue;
      const r = a.getBoundingClientRect();
      T = Math.max(T, r.top); B = Math.min(B, r.bottom);
    }
    return [T, B];
  };
  const boxes = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const n = walker.currentNode;
    const text = n.textContent.replace(/\\s+/g, ' ').trim();
    if (!text) continue;
    const el = n.parentElement;
    if (el.closest('.ob-leaving, [hidden], [inert], script, style, .k-sr-only')) continue;
    const fold = el.closest('details');
    if (fold && !fold.open && !el.closest('summary')) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none') continue;
    const range = document.createRange();
    range.selectNodeContents(n);
    const rects = [...range.getClientRects()].filter(r => r.width > 0 && r.height > 0);
    if (!rects.length) continue;
    const right = Math.max(...rects.map(r => r.right));
    const left = Math.min(...rects.map(r => r.left));
    const [R, who] = sideClip(el);
    const past = Math.round(Math.max(right - R, 0 - left));
    const cut = cs.textOverflow === 'ellipsis' && el.scrollWidth > el.clientWidth + 1;
    if (past > 1 || cut) {
      out.push((cut ? 'ellipsis ' : 'cut ') + label(el) + ' "' + text.slice(0, 28) + '" by '
        + (cut ? 'itself' : who) + ' ' + (cut ? el.scrollWidth - el.clientWidth : past) + 'px');
    }
    const [T, B] = vClip(el);
    const top = Math.max(T, Math.min(...rects.map(r => r.top)));
    const bottom = Math.min(B, Math.max(...rects.map(r => r.bottom)));
    if (bottom - top > 2) boxes.push({el, text, top, bottom, left, right});
  }
  for (let i = 0; i < boxes.length; i++) {
    for (let j = i + 1; j < boxes.length; j++) {
      const a = boxes[i], b = boxes[j];
      if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
      const w = Math.min(a.right, b.right) - Math.max(a.left, b.left);
      const h = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
      if (w > 2 && h > 2) {
        out.push('overlap ' + label(a.el) + ' "' + a.text.slice(0, 14) + '" x ' + label(b.el)
          + ' "' + b.text.slice(0, 14) + '" ' + Math.round(w) + 'px');
      }
    }
  }
  return out;
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("step", STEPS)
def test_no_text_in_the_wizard_is_cut_off_or_runs_into_other_text(live, theme, step):
    """The owner's rule (item 99): the onboarding screens are clean from 320 px up. Checked at the
    ten widths and each wizard breakpoint plus and minus one pixel (320 to 1680 at least)."""
    ctx, page, errors = _open(live, theme, 1280, step)
    try:
        found = {}
        for width in _widths():
            _resize(page, width)
            cut = page.evaluate(_TEXT_CUT)
            if cut:
                found[width] = cut
        assert found == {}, (step, theme, found)
    finally:
        ctx.close()


# The narrow-window rules at the end of onboarding.css, by computed style on both sides of each
# breakpoint (a rule a later base rule shadows reads fine and does nothing): the value at 640 px
# or less, and the unchanged value above it.
_NARROW = """() => { const q = s => document.querySelector(s);
  const v = (s, p) => { const e = q(s); return e ? getComputedStyle(e)[p] : null; };
  const cols = s => { const e = q(s); return e
    ? getComputedStyle(e).gridTemplateColumns.split(' ').length : null; };
  return {road: cols('.ob-road'), flow: cols('.ob-flow'), foot: v('.ob-foot', 'flexWrap'),
    hint: v('.ob-hint', 'whiteSpace'),
    brand: v('.ob-brand', 'flexWrap'), title: v('.ob-title h1', 'whiteSpace'),
    topPad: v('.ob-top', 'paddingLeft'),
    acts: v('.ob-acts', 'flexWrap'), label: v('.ob-pl', 'fontSize')}; }"""

_NARROW_ON = {"foot": "wrap", "hint": "normal", "brand": "wrap", "title": "normal",
              "topPad": "16px", "acts": "wrap"}
_NARROW_OFF = {"foot": "nowrap", "hint": "nowrap", "brand": "nowrap", "title": "nowrap",
               "topPad": "28px", "acts": "nowrap"}


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("step", ["welcome", "models"])
def test_each_nothing_is_cut_rule_is_live_by_computed_style(live, theme, step):
    ctx, page, errors = _open(live, theme, 1280, step)
    try:
        table = {}
        for width in (320, 399, 400, 401, 639, 640, 641, 761, 1280, 1680):
            _resize(page, width)
            table[width] = page.evaluate(_NARROW)
        grid, wide_cols = {"welcome": ("road", 5), "models": ("flow", 3)}[step]
        # `.ob-acts` (the status pill and button) is on the Thinking step only.
        on = {k: v for k, v in _NARROW_ON.items() if k != "acts" or step == "models"}
        off = {k: v for k, v in _NARROW_OFF.items() if k != "acts" or step == "models"}
        for width in (320, 399, 400, 401, 639, 640):
            assert {k: table[width][k] for k in on} == on, (step, width, table[width])
            assert table[width][grid] == 1, (step, width, table[width])
        for width in (641, 761, 1280, 1680):
            assert {k: table[width][k] for k in off} == off, (step, width, table[width])
            assert table[width][grid] == wide_cols, (step, width, table[width])
        assert table[400]["label"] == "10.5px" and table[320]["label"] == "10.5px", table
        assert table[401]["label"] == "12.5px" and table[1280]["label"] == "12.5px", table
    finally:
        ctx.close()


_SHEET = """([sel, w, h, dx, dy]) => { const t = document.querySelector(sel);
  const host = t.parentElement; host.style.position = 'relative';
  const s = document.createElement('div'); s.className = 'scratch-sheet';
  s.style.cssText = 'position:absolute;z-index:9999;background:rgba(0,0,0,.4);width:' + w
    + 'px;height:' + h + 'px;left:' + (t.offsetLeft + dx) + 'px;top:' + (t.offsetTop + dy) + 'px';
  host.appendChild(s); }"""


def test_a_sheet_over_the_choose_a_file_button_is_a_cover(live):
    """A file input is invisible, so the button (its label) is what must be reachable: a sheet over
    the whole button, or over only one corner of it, is reported."""
    ctx, page, errors = _open(live, "light", 390, "resume")
    try:
        assert page.evaluate(_COVERED) == []
        page.evaluate(_SHEET, ["label[for=ob-imp-file]", 118, 39, 0, 0])
        whole = page.evaluate(_COVERED)
        assert any("ob-imp-file" in line for line in whole), whole
        page.evaluate("document.querySelector('.scratch-sheet').remove()")
        page.evaluate(_SHEET, ["label[for=ob-imp-file]", 10, 10, 0, 0])
        corner = page.evaluate(_COVERED)
        assert any("ob-imp-file" in line for line in corner), corner
    finally:
        ctx.close()


def test_the_longest_real_hint_is_not_cut_off_at_a_narrow_width(live):
    """The footer hint is replaced live (onboarding.js sets its text); the longest one the server
    gives is the resume step's, and it must wrap at 320 px rather than be shortened with dots."""
    longest = "Skip for now: no tailored resumes until you add one."
    ctx, page, errors = _open(live, "light", 1280, "resume")
    try:
        for width in (320, 360, 390, 430, 640):
            _resize(page, width)
            page.evaluate("t => { document.querySelector('[data-ob-hint]').textContent = t; }",
                          longest)
            cut = page.evaluate(_TEXT_CUT)
            assert cut == [], (width, cut)
    finally:
        ctx.close()
