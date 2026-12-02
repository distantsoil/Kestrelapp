"""Spec-blind browser tests for #204 part 2: "About this install" in a real browser.

Written from the owner-approved texts and choices only (H1 to H17, Q1 to Q3), before the page
exists. The page is reached by the "About this install" link on About. With a history seeded
through the real backup and restore services (a restore from another install, a backup), each
test checks light and dark at 390 and 1280 wide: the title and rows are visible, nothing is
outside the window or cut off, and the page does not scroll sideways. The New install ID button
sits behind Show details; it opens the confirm (H16), Cancel keeps the ID, and Make a new ID
makes one and shows the toast (H17). Screenshots go to KESTREL_SHOTS_DIR when it is set.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. All values are invented."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from tests.browser import launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_install_history_specblind import (
    H15_BUTTON,
    H15_HELP,
    H16_BODY,
    H16_CANCEL,
    H16_OK,
    H16_TITLE,
    H17,
    HERE_ID,
    LINK_TEXT,
    SOURCE_ID,
    TITLE,
    _backup,
    _restored_from,
    _short,
    _stored,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

# Every visible element lies inside the viewport and none of its text is cut off. Decorative
# art (aria-hidden) is judged by the part its clipping ancestors leave visible: an ancestor
# counts only if it really clips the element, so a position:fixed element, or an absolute one
# whose containing block is above the ancestor, escapes it. The band art is absolute in a
# static band, so .k-main (outside main) is what clips it. SVG class names are read with
# getAttribute, since className on SVG is an object (D-TEST-1005).
_FITS = """root => {
  const vw = document.documentElement.clientWidth;
  const inView = b => b.right <= vw + 1 && b.left >= -1;
  const cs = n => getComputedStyle(n);
  const holds = n => cs(n).transform !== 'none' || cs(n).filter !== 'none';
  const clippedArt = e => {
    if (!e.closest('[aria-hidden="true"]')) return false;
    const b = e.getBoundingClientRect();
    let left = b.left, right = b.right, clipped = false;
    // need: 'abs' waits for a positioned ancestor, 'fixed' for a transformed one.
    let need = null;
    for (let n = e, a = e.parentElement; a && a !== document.documentElement;
         n = a, a = a.parentElement) {
      const pos = cs(n).position;
      if (pos === 'fixed') need = 'fixed';
      else if (pos === 'absolute' && need === null) need = 'abs';
      if (need !== null && cs(a).overflowX === 'visible') {
        if (holds(a) || (need === 'abs' && cs(a).position !== 'static')) need = null;
        continue;
      }
      if (cs(a).overflowX === 'visible') continue;
      if (need === 'fixed' && !holds(a)) continue;
      if (need === 'abs' && !holds(a) && cs(a).position === 'static') continue;
      need = null;
      const r = a.getBoundingClientRect();
      left = Math.max(left, r.left); right = Math.min(right, r.right); clipped = true;
    }
    return clipped && (right <= left || (right <= vw + 1 && left >= -1));
  };
  const bad = [];
  for (const e of root.querySelectorAll('*')) {
    if (e.offsetParent === null || e.classList.contains('k-sr-only')) continue;
    const name = e.tagName + '.' + (e.getAttribute('class') || '');
    const b = e.getBoundingClientRect();
    if (!inView(b) && !clippedArt(e)) bad.push('outside: ' + name);
    if (e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflowX !== 'visible')
      bad.push('clipped: ' + name);
  }
  return bad;
}"""


@pytest.fixture
def live(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    _restored_from(tmp_path, monkeypatch)
    _backup(tmp_path / "Invented Saved Backups")
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()


def _open(live, *, theme="light", width=1280, height=900):
    base, browser = live
    ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base}/about")
    page.get_by_role("link", name=LINK_TEXT).click()
    page.get_by_role("heading", name=TITLE, exact=True).wait_for(state="visible")
    wait_for_layout(page)
    return ctx, page, errors


def _fold(page):
    """The Show details fold holding New install ID. The button inside a closed <details> is
    hidden for ARIA, so the filter includes hidden elements to find the fold while it is closed
    (D-TEST-1003 amendment, 2026-11-30)."""
    return page.locator(
        "details", has=page.get_by_role("button", name=H15_BUTTON, include_hidden=True))


def _shot(page, name: str) -> None:
    out = os.environ.get("KESTREL_SHOTS_DIR")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1280])
def test_the_page_and_its_history_fit_in_light_and_dark(live, theme, width):
    ctx, page, errors = _open(live, theme=theme, width=width)
    try:
        for words in ("History", f"from {_short(SOURCE_ID)}, a backup made on",
                      "Restored: your data,", "Backup made on"):
            assert page.get_by_text(words).first.is_visible(), words
        assert page.get_by_text(_short(HERE_ID)).first.is_visible()
        _fold(page).locator("summary").click()
        page.get_by_role("button", name=H15_BUTTON).wait_for(state="visible")
        assert page.get_by_text(H15_HELP).is_visible()
        wait_for_layout(page)
        assert page.evaluate("document.documentElement.scrollWidth <= "
                             "document.documentElement.clientWidth")
        bad = page.locator("main").first.evaluate(_FITS)
        assert bad == [], bad
        _shot(page, f"about-this-install-{theme}-{width}")
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize(("theme", "width"), [("light", 1280), ("dark", 390)])
def test_new_install_id_asks_first_and_cancel_keeps_the_id(live, theme, width):
    ctx, page, errors = _open(live, theme=theme, width=width)
    try:
        before = _stored()["id"]
        _fold(page).locator("summary").click()
        page.get_by_role("button", name=H15_BUTTON).click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible")
        assert dialog.get_by_text(H16_TITLE).is_visible()
        assert dialog.get_by_text(H16_BODY).is_visible()
        assert dialog.get_by_role("button", name=H16_OK, exact=True).is_visible()
        _shot(page, f"about-this-install-confirm-{theme}-{width}")
        dialog.get_by_role("button", name=H16_CANCEL, exact=True).click()
        dialog.wait_for(state="hidden")
        assert _stored()["id"] == before
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize(("theme", "width"), [("dark", 1280), ("light", 390)])
def test_make_a_new_id_shows_the_toast_and_the_new_history_row(live, theme, width):
    ctx, page, errors = _open(live, theme=theme, width=width)
    try:
        before = _stored()["id"]
        _fold(page).locator("summary").click()
        page.get_by_role("button", name=H15_BUTTON).click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(state="visible")
        dialog.get_by_role("button", name=H16_OK, exact=True).click()
        page.get_by_text(H17, exact=True).wait_for(state="visible")
        _shot(page, f"about-this-install-toast-{theme}-{width}")
        after = _stored()["id"]
        assert after != before
        row = re.compile(rf"New install ID made on .+\. The previous one was "
                         rf"{re.escape(_short(before))}\.")
        page.get_by_text(row).first.wait_for(state="visible")
        page.get_by_text(_short(after)).first.wait_for(state="visible")
        assert errors == []
    finally:
        ctx.close()


# Decorative art pokes past a 390 window but is clipped by its band (D-TEST-1005). The band
# scene rotates by day, and the 2026-12-01 scene ("canyon") drew past the right edge inside the
# band's overflow:hidden. These pin the check on any day: clipped aria-hidden art is ignored,
# real content past the edge still fails, and SVG class names read as text.
_POKE_ART = """() => {
  const band = document.querySelector('.k-scene');
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('class', 'invented-art');
  svg.setAttribute('aria-hidden', 'true');
  Object.assign(svg.style, {position: 'absolute', top: '0', right: '-40px', width: '80px',
                            height: '20px'});
  const r = document.createElementNS(ns, 'rect');
  r.setAttribute('class', 'invented-rect');
  r.setAttribute('width', '80'); r.setAttribute('height', '20');
  svg.appendChild(r);
  band.appendChild(svg);
  return getComputedStyle(band).overflowX;
}"""


def test_the_fit_check_ignores_clipped_decorative_art_on_any_day(live):
    ctx, page, _errors = _open(live, width=390)
    try:
        assert page.evaluate(_POKE_ART) != "visible"
        wait_for_layout(page)
        assert page.locator("main").first.evaluate(_FITS) == []
    finally:
        ctx.close()


def test_the_fit_check_still_fails_on_real_content_past_the_edge(live):
    ctx, page, _errors = _open(live, width=390)
    try:
        page.locator("main h2").first.evaluate("e => { e.style.marginLeft = '120vw'; }")
        wait_for_layout(page)
        bad = page.locator("main").first.evaluate(_FITS)
        assert any(b.startswith("outside: H2") for b in bad), bad
    finally:
        ctx.close()


def test_the_fit_check_still_fails_on_art_that_is_not_hidden_and_names_svg_classes(live):
    # The exception is for aria-hidden art only: the same art read by assistive tech fails.
    ctx, page, _errors = _open(live, width=390)
    try:
        page.evaluate(_POKE_ART)
        page.locator(".invented-art").evaluate("e => e.removeAttribute('aria-hidden')")
        wait_for_layout(page)
        bad = page.locator("main").first.evaluate(_FITS)
        assert "outside: rect.invented-rect" in bad, bad
    finally:
        ctx.close()


def test_the_fit_check_still_fails_on_fixed_art_that_escapes_its_clipping_wrapper(live):
    # A static overflow:hidden wrapper does not clip a position:fixed child, so art that is
    # fixed past the edge is on screen there and must still fail (review of D-TEST-1005).
    ctx, page, _errors = _open(live, width=390)
    try:
        page.locator("main").first.evaluate("""root => {
          const wrap = document.createElement('div');
          Object.assign(wrap.style, {width: '200px', height: '20px', overflow: 'hidden'});
          const ns = 'http://www.w3.org/2000/svg';
          const svg = document.createElementNS(ns, 'svg');
          svg.setAttribute('aria-hidden', 'true');
          Object.assign(svg.style, {position: 'fixed', top: '0', left: '370px', width: '80px',
                                    height: '20px'});
          const r = document.createElementNS(ns, 'rect');
          r.setAttribute('class', 'invented-fixed');
          r.setAttribute('width', '80'); r.setAttribute('height', '20');
          svg.appendChild(r); wrap.appendChild(svg); root.appendChild(wrap);
        }""")
        wait_for_layout(page)
        bad = page.locator("main").first.evaluate(_FITS)
        assert "outside: rect.invented-fixed" in bad, bad
    finally:
        ctx.close()
