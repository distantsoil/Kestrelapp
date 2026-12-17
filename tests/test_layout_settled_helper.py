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
  html.k-test-vt-endless::view-transition-group(root) { animation: k-test-fade 1s infinite; }
  html.k-test-vt-endless::view-transition-new(root) {
    animation: k-test-fade 30s; animation-iteration-count: 1; }
  html.k-test-before::before { content: "z"; display: block; animation: k-test-fade 30s; }
  html.k-test-js::before { content: "z"; display: block; }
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


# Issue 352: three root-level kinds that document.getAnimations() saw, and the endless exemption.
FADE = "[{opacity: 0.5}, {opacity: 1}]"


@pytest.mark.parametrize("start", [
    "(() => { const d = document.createElement('div'); d.textContent = 'w';"
    f" document.documentElement.appendChild(d); d.animate({FADE}, 30000); }})()",
    "document.documentElement.classList.add('k-test-before')",
    "(() => { document.documentElement.classList.add('k-test-js');"
    f" document.documentElement.animate({FADE},"
    " {duration: 30000, pseudoElement: '::before'}); })()",
], ids=["element-under-html", "html-before-css", "html-before-js"])
def test_a_root_level_animation_keeps_it_waiting(page, start):
    page.evaluate(FINISH)
    assert page.evaluate(SETTLED) is True
    page.evaluate(start)
    assert page.evaluate(SETTLED) is False
    page.evaluate(FINISH)
    assert page.evaluate(SETTLED) is True


def test_an_endless_view_transition_does_not_hold_it(page, request):
    page.evaluate(FINISH)
    page.evaluate("document.documentElement.classList.add('k-test-vt-endless')")
    page.evaluate("window.__vt = document.startViewTransition(() => {})")
    page.evaluate("window.__vt.ready")
    assert page.evaluate(SETTLED) is False  # the finite cross-fade is still running
    page.evaluate(FINISH)
    # WebKit is not asked for a transition's animations (D-TEST-35201): it still waits there.
    assert page.evaluate(SETTLED) is (request.node.callspec.params["page"] == "chromium")
    page.evaluate("window.__vt.skipTransition()")


def test_a_finished_transition_not_yet_torn_down_keeps_it_waiting(page):
    page.evaluate(FINISH)
    page.evaluate("window.__vt = document.startViewTransition(() => {})")
    page.evaluate("window.__vt.ready")
    # One script, so no rendering step can end the transition between the finish and the check.
    active, settled = page.evaluate(
        f"() => {{ ({FINISH})(); return [!!document.activeViewTransition, {SETTLED}]; }}")
    assert active is True
    assert settled is False
