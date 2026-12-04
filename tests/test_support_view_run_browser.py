"""Details for support in the run drawer, in a real browser (#214 slice 2, D-PRIV-957): light and
dark, phone and desktop width. No sideways scroll, no line cut off or hidden behind a scroll in
the box, no two parts on top of each other, the fold opens with its animation, and Copy puts on
the clipboard the very lines the fold shows. Screenshots go to the folder KESTREL_SHOTS names,
when it names one.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. Invented text only."""

from __future__ import annotations

import os

import pytest

from tests.browser import LINES_JS, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_support_view import _switch
from tests.test_support_view_browser import _context, _no_overlap, _shot
from tests.test_support_view_run import _seed

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

WIDTHS = [390, 1280]


def _copied(page) -> str:
    """The clipboard text with Windows line endings read as one newline (D-TEST-1014)."""
    return page.evaluate("navigator.clipboard.readText()").replace("\r\n", "\n")


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = _seed()
    _switch(True)
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


def _open_drawer(page, base: str, run_id: int) -> None:
    page.goto(f"{base}/runs")
    page.locator(f'[data-testid="rn-run"][data-run-id="{run_id}"]').click()
    page.wait_for_selector(f'[data-testid="rn-drawer-run"][data-run-id="{run_id}"]')
    page.wait_for_selector('[data-testid="run-support-text"]', state="attached")


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", WIDTHS)
def test_the_run_fold_fits_and_copy_takes_its_lines(live, theme, width):
    base, browser, ids = live
    ctx = _context(browser, theme, width)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        _open_drawer(page, base, ids["run"])
        fold = page.locator('[data-testid="run-support-details"]')
        assert fold.get_attribute("open") is None  # closed until the person opens it
        fold.locator("summary").scroll_into_view_if_needed()
        fold.locator("summary").click()
        page.wait_for_selector('[data-testid="run-support-text"]', state="visible")
        wait_for_layout(page)
        page.wait_for_timeout(400)  # the fold's open animation (.28s)
        fold.scroll_into_view_if_needed()
        label = f"{theme}-{width}"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), label
        pre = page.locator('[data-testid="run-support-text"]')
        # Every line wraps inside the box and none is hidden behind a scroll inside it.
        assert pre.evaluate("e => e.scrollWidth <= e.clientWidth + 1"), label
        assert pre.evaluate("e => e.scrollHeight <= e.clientHeight + 1"), label
        drawer = pre.evaluate(
            "e => e.closest('[data-testid=\"rn-drawer-run\"]').getBoundingClientRect().right")
        assert pre.evaluate("e => e.getBoundingClientRect().right") <= drawer + 0.5, label
        button = page.locator('[data-testid="run-support-copy"]')
        assert page.evaluate(LINES_JS, button.element_handle()) == 1, label
        _no_overlap(page, '[data-testid="run-support-details"] > summary, '
                    '[data-testid="run-support-help"], [data-testid="run-support-text"], '
                    '[data-testid="run-support-copy"]', label)
        _shot(page, f"run-support-fold-{label}")
        button.click()
        page.wait_for_selector(".k-toast, [role=status]:has-text('Copied.')", timeout=5000)
        assert _copied(page) == pre.text_content(), label
        assert "Tasks are matched to this run by time, not by a stored link." in \
            pre.text_content(), label
        assert not errors, errors
    finally:
        ctx.close()


def test_the_run_fold_opens_with_an_animation(live):
    """The fold's content eases open (a running animation on the open), never a snap."""
    base, browser, ids = live
    ctx = _context(browser, "light", 1280)
    page = ctx.new_page()
    try:
        _open_drawer(page, base, ids["run"])
        summary = page.locator('[data-testid="run-support-details"] > summary')
        summary.scroll_into_view_if_needed()
        animated = summary.evaluate("""s => new Promise(resolve => {
          s.click();
          requestAnimationFrame(() => resolve(
            s.parentElement.getAnimations({subtree: true}).length > 0
            || [...s.parentElement.querySelectorAll('*')].some(
                 e => getComputedStyle(e).transitionDuration !== '0s')));
        })""")
        assert animated
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", WIDTHS)
def test_the_hidden_state_fits_and_copy_takes_its_lines(live, theme, width):
    """A run whose rows cannot be placed (the next run started at the same instant) says
    "Tasks: hidden" and "Quarantine: hidden"; the fold fits the same way."""
    from tests.test_support_view_run import START, _sql

    base, browser, ids = live
    _sql("UPDATE run SET started_at = ? WHERE id = ?", (START, ids["next"]))
    _sql("UPDATE run SET started_at = ? WHERE id = ?", (START, ids["run"]))
    ctx = _context(browser, theme, width)
    page = ctx.new_page()
    try:
        _open_drawer(page, base, ids["run"])
        fold = page.locator('[data-testid="run-support-details"]')
        fold.locator("summary").scroll_into_view_if_needed()
        fold.locator("summary").click()
        page.wait_for_selector('[data-testid="run-support-text"]', state="visible")
        wait_for_layout(page)
        page.wait_for_timeout(400)
        fold.scroll_into_view_if_needed()
        label = f"hidden-{theme}-{width}"
        pre = page.locator('[data-testid="run-support-text"]')
        lines = pre.text_content().splitlines()
        assert "Tasks: hidden" in lines and "Quarantine: hidden" in lines, label
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), label
        assert pre.evaluate("e => e.scrollWidth <= e.clientWidth + 1"), label
        assert pre.evaluate("e => e.scrollHeight <= e.clientHeight + 1"), label
        _no_overlap(page, '[data-testid="run-support-details"] > summary, '
                    '[data-testid="run-support-help"], [data-testid="run-support-text"], '
                    '[data-testid="run-support-copy"]', label)
        _shot(page, f"run-support-fold-{label}")
        page.locator('[data-testid="run-support-copy"]').click()
        page.wait_for_selector(".k-toast, [role=status]:has-text('Copied.')", timeout=5000)
        assert _copied(page) == pre.text_content(), label
    finally:
        ctx.close()
