"""D-TEST-3321: tests/browser.py wait_for_layout no longer calls document.getAnimations(), which
crashed WebKit's page process after an in-page move away from Profile. Its predicate gathers the
same animations from parts; these checks hold it to the old condition on a small page of its
own (no server): a finite animation on a pseudo-element, on the root element or in a running
view transition keeps it waiting, an endless one does not. Skips when no browser starts."""

from __future__ import annotations

import pytest

from tests.browser import _LAYOUT_SETTLED, launch_sync

PAGE = """<!doctype html><meta charset=utf-8>
<style>
  @keyframes k-test-fade { from { opacity: 0.5 } to { opacity: 1 } }
  #pseudo::before { content: "x"; display: inline-block; animation: k-test-fade 30s; }
  #endless::after { content: "y"; display: inline-block; animation: k-test-fade 1s infinite; }
  html.k-test-root { animation: k-test-fade 30s; }
  ::view-transition-group(root) { animation-duration: 30s; }
</style>
<p id="pseudo"></p><p id="endless"></p>"""

SETTLED = f"({_LAYOUT_SETTLED})()"
# Finish every finite animation on an element or its pseudo-elements, the root's own included,
# without document.getAnimations() (the call this change routes around).
FINISH = """() => [document.documentElement, ...document.querySelectorAll('*')].forEach(e =>
  e.getAnimations({subtree: true}).forEach(a => {
    if (a.effect.getComputedTiming().iterations !== Infinity) a.finish(); }))"""


def _engines():
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as p:
        yield "chromium", launch_sync(p)
        try:
            browser = p.webkit.launch()
        except Error:
            return
        yield "webkit", browser


@pytest.fixture(params=["chromium", "webkit"])
def page(request):
    for name, browser in _engines():
        if name != request.param:
            browser.close()
            continue
        pg = browser.new_page()
        pg.set_content(PAGE)
        pg.evaluate("document.fonts.ready")
        yield pg
        browser.close()
        return
    pytest.skip(f"{request.param} did not start")


def test_a_running_pseudo_element_animation_keeps_it_waiting(page):
    assert page.evaluate(SETTLED) is False
    page.evaluate(FINISH)
    assert page.evaluate(SETTLED) is True  # the endless ::after does not hold it


def test_a_running_animation_on_the_root_element_keeps_it_waiting(page):
    page.evaluate(FINISH)
    page.evaluate("document.documentElement.classList.add('k-test-root')")
    assert page.evaluate(SETTLED) is False
    page.evaluate(FINISH)
    assert page.evaluate(SETTLED) is True


def test_a_running_view_transition_keeps_it_waiting(page):
    page.evaluate(FINISH)
    assert page.evaluate(SETTLED) is True
    page.evaluate("window.__vt = document.startViewTransition(() => {})")
    page.wait_for_function("!!document.activeViewTransition")
    assert page.evaluate(SETTLED) is False
    page.evaluate("window.__vt.skipTransition()")
    page.wait_for_function("!document.activeViewTransition")
    assert page.evaluate(SETTLED) is True
