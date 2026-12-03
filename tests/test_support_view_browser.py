"""Details for support in a real browser (#214 slice 1, D-PRIV-953): the fold on a role's
Evaluation tab and the Settings switch, light and dark, wide and narrow. No sideways scroll, no
line cut off at the edge, no two parts on top of each other, and Copy puts on the clipboard the
very lines the fold shows. Screenshots go to the folder KESTREL_SHOTS names, when it names one.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. Invented text only."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from tests.browser import LINES_JS, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_support_view import _seed, _switch

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

WIDTHS = [390, 1280, 1680]
_BOXES = """els => els.filter(e => e.offsetParent !== null).map(e => {
  const b = e.getBoundingClientRect();
  return {t: (e.textContent || '').trim().slice(0, 30), l: b.left, r: b.right, tp: b.top,
          bt: b.bottom}; })"""


def _shot(page, name: str) -> None:
    folder = os.environ.get("KESTREL_SHOTS", "")
    if folder and folder != "1":
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"{name}.png"), full_page=False)


def _overlaps(a, b) -> bool:
    return a["l"] < b["r"] - 1 and b["l"] < a["r"] - 1 and a["tp"] < b["bt"] - 1 \
        and b["tp"] < a["bt"] - 1


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = asyncio.run(_seed())
    _switch(True)
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


def _context(browser, theme: str, width: int):
    return browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme,
                               permissions=["clipboard-read", "clipboard-write"])


def _no_overlap(page, selector: str, label: str) -> None:
    boxes = page.eval_on_selector_all(selector, _BOXES)
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            assert not _overlaps(a, b), (label, a, b)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", WIDTHS)
def test_the_fold_fits_and_copy_takes_its_lines(live, theme, width):
    base, browser, ids = live
    ctx = _context(browser, theme, width)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/opportunities/{ids['role']}")
        page.wait_for_selector("#rl-body")
        page.wait_for_selector('[data-testid="support-text"]', state="attached")
        fold = page.locator('[data-testid="support-details"]')
        assert fold.get_attribute("open") is None  # closed until the person opens it
        fold.locator("summary").click()
        page.wait_for_selector('[data-testid="support-text"]', state="visible")
        wait_for_layout(page)
        page.wait_for_timeout(400)  # the fold's open animation (.28s)
        fold.scroll_into_view_if_needed()
        label = f"{theme}-{width}"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), label
        pre = page.locator('[data-testid="support-text"]')
        # Every line wraps inside the box: nothing is cut off at its right edge.
        assert pre.evaluate("e => e.scrollWidth <= e.clientWidth + 1"), label
        # ...and nothing is hidden below it behind a scroll inside the box.
        assert pre.evaluate("e => e.scrollHeight <= e.clientHeight + 1"), label
        card = pre.evaluate("e => e.closest('section').getBoundingClientRect().right")
        assert pre.evaluate("e => e.getBoundingClientRect().right") <= card + 0.5, label
        button = page.locator('[data-testid="support-copy"]')
        assert page.evaluate(LINES_JS, button.element_handle()) == 1, label
        _no_overlap(page, '[data-testid="support-details"] > summary, '
                    '[data-testid="support-help"], [data-testid="support-text"], '
                    '[data-testid="support-copy"]', label)
        _shot(page, f"support-fold-{label}")
        button.click()
        page.wait_for_selector(".k-toast, [role=status]:has-text('Copied.')", timeout=5000)
        # Windows Chromium and Edge normalize clipboard newlines to CRLF; the contract is
        # "exactly the lines shown".
        copied = page.evaluate("navigator.clipboard.readText()").replace("\r\n", "\n")
        assert copied == pre.text_content().replace("\r\n", "\n"), label
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", WIDTHS)
def test_the_settings_switch_row_fits(live, theme, width):
    base, browser, _ids = live
    ctx = _context(browser, theme, width)
    page = ctx.new_page()
    try:
        page.goto(f"{base}/settings#st-diag")
        row = page.locator('[data-testid="st-support"]')
        row.wait_for(state="attached")
        row.scroll_into_view_if_needed()
        wait_for_layout(page)
        label = f"{theme}-{width}"
        assert row.is_visible(), label
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), label
        _no_overlap(page, '[data-testid="st-support"] > *', label)
        _no_overlap(page, '[data-testid="st-support"] .st-row__t > *', label)
        box = row.bounding_box()
        card = page.locator("#st-diag").bounding_box()
        assert box["x"] + box["width"] <= card["x"] + card["width"] + 0.5, label
        _shot(page, f"support-settings-{label}")
    finally:
        ctx.close()
