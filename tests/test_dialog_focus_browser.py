"""Every dialog keeps the keyboard and is never clipped (#311). Tab and Shift+Tab stay inside the
shell's modal (WebKit's own Tab skips buttons), and a native dialog whose showModal is missing or
throws shows fixed in the window over a scrim.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from kestrel.web import desktop_bridge
from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_dialog_fallback_browser import STUBS, _migrate
from tests.test_dialog_scroll_cue_browser import _seed

pytestmark = [
    pytest.mark.usefixtures("example_operator_profile"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]


@pytest.fixture(params=["chromium", "webkit"])
def live(request):
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    _migrate()
    desktop_bridge.set_quit_handler(lambda: None)  # renders the Quit confirmation
    try:
        with running_server(worker=False) as base, sync_playwright() as p:
            if request.param == "chromium":
                browser = launch_sync(p)
            else:
                try:
                    browser = _wrap_browser(p.webkit.launch())
                except Error as exc:  # not installed: say so, never pass silently
                    pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
            yield base, browser
            browser.close()
    finally:
        desktop_bridge.set_quit_handler(None)


def _inside(page, sel) -> bool:
    return page.evaluate(
        "s => document.querySelector(s).contains(document.activeElement)", sel)


def _walk(page, sel, key, n=8) -> set[str]:
    seen = set()
    for _ in range(n):
        page.keyboard.press(key)
        assert _inside(page, sel), f"{key} left {sel}"
        seen.add(page.evaluate("document.activeElement.textContent.trim()"))
    return seen


@pytest.mark.parametrize("key", ["Tab", "Shift+Tab"])
def test_tab_stays_in_the_clear_everything_modal_and_reaches_cancel(live, key):
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = ctx.new_page()
        page.goto(f"{base}/settings#data")
        page.get_by_test_id("st-clear").click()
        page.wait_for_selector('#st-clear-dialog[aria-hidden="false"]')
        wait_for_layout(page)
        assert "Cancel" in _walk(page, "#st-clear-dialog", key)
    finally:
        ctx.close()


def test_the_modal_moves_focus_itself_rather_than_trusting_the_engines_tab(live):
    """WebKit on a Mac leaves buttons out of its own Tab order, so a trap that only wraps at the
    ends lets focus walk out. A scripted Tab has no native movement, which stands in for that on
    every platform: Kestrel must move the focus."""
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = ctx.new_page()
        page.goto(f"{base}/settings#data")
        page.get_by_test_id("st-clear").click()
        page.wait_for_selector('#st-clear-dialog[aria-hidden="false"]')
        wait_for_layout(page)
        seen = page.evaluate("""() => {
          const d = document.querySelector('#st-clear-dialog');
          d.querySelector('#st-clear-reset').focus();
          return [1, 2].map(() => {
            document.activeElement.dispatchEvent(new KeyboardEvent('keydown',
              {key: 'Tab', bubbles: true, cancelable: true}));
            return document.activeElement.textContent.trim() || document.activeElement.tagName;
          });
        }""")
        assert seen == ["Cancel", "INPUT"], seen
    finally:
        ctx.close()


def _quit(page):
    page.evaluate("window.kestrelQuit.open()")
    return "#quit-confirm"


def _assess(page):
    # Loaded into a clipping ancestor, as a swap would be; a missing document still renders.
    page.evaluate("""() => {
      const box = document.createElement('div');
      box.id = 'clip';
      box.style.cssText = 'height:20px;overflow:hidden;transform:translateZ(0)';
      document.querySelector('.k-main').prepend(box);
      htmx.ajax('GET', '/documents/999999/assess/choose', {target: '#clip'});
    }""")
    return "#assess-model"


def _marked(page):  # k-head.js data-k-show-modal (What's new, the update dialog)
    page.evaluate("""() => {
      const box = document.createElement('div');
      box.style.cssText = 'height:20px;overflow:hidden';
      box.innerHTML = '<dialog class="sf-dialog" id="marked" data-k-show-modal>' +
        '<button type="button">One</button><button type="button">Two</button></dialog>';
      document.querySelector('.k-main').prepend(box);
    }""")
    return "#marked"


def _first_break(page):  # shown by the server on Today once armed
    return "#td-break"


@pytest.mark.parametrize("mode", sorted(STUBS))
@pytest.mark.parametrize("opener", [_quit, _assess, _marked, _first_break],
                         ids=["quit", "assess", "show-modal-mark", "first-run-break"])
def test_a_dialog_without_show_modal_is_whole_and_keeps_the_keyboard(live, opener, mode):
    if opener is _first_break:
        with ThreadPoolExecutor(1) as pool:  # Playwright owns this thread's loop
            pool.submit(_seed, "first-run-break").result()
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = ctx.new_page()
        page.add_init_script(STUBS[mode])
        page.goto(f"{base}/" if opener is _first_break else f"{base}/help")
        wait_for_layout(page)
        sel = opener(page)
        page.wait_for_selector(f"{sel}[data-kfallback]")
        wait_for_layout(page)
        m = page.evaluate("""s => {
          const d = document.querySelector(s), r = d.getBoundingClientRect();
          return {body: d.parentElement === document.body, top: r.top, bottom: r.bottom,
                  vh: innerHeight, scrims: document.querySelectorAll('.k-dlg-scrim').length};
        }""", sel)
        assert m["body"] and m["scrims"] == 1, m
        assert m["top"] >= 0 and m["bottom"] <= m["vh"], m
        page.evaluate("s => document.querySelector(s + ' button').focus()", sel)
        _walk(page, sel, "Tab", 4)
        _walk(page, sel, "Shift+Tab", 4)
        page.keyboard.press("Escape")
        page.wait_for_selector(".k-dlg-scrim", state="detached")
    finally:
        ctx.close()


@pytest.mark.parametrize("mode", sorted(STUBS))
def test_whats_new_without_show_modal_still_leaves_on_got_it(live, mode):
    """The fallback moves the card out of the slot "Got it" swaps, so the press must close it."""
    base, browser = live
    with ThreadPoolExecutor(1) as pool:
        pool.submit(_seed, "whats-new").result()
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = ctx.new_page()
        page.add_init_script(STUBS[mode])
        page.goto(f"{base}/")
        page.wait_for_selector("[data-testid=whats-new-card][data-kfallback]")
        wait_for_layout(page)
        page.get_by_test_id("whats-new-dismiss").click()
        page.wait_for_selector(".k-dlg-scrim", state="detached")
        assert not page.locator("[data-testid=whats-new-card]").is_visible()
    finally:
        ctx.close()
