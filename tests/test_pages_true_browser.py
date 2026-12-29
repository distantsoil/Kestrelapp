"""What a press opens is whole and current, in Chromium and WebKit: Tailor resume on Today opens
the Tailor page inside the app (D-UI-39785), a closed application behind Show more opens
(D-UI-39786), and Download after a wording edit saves the new wording (D-DOC-39781).

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. Set KESTREL_SHOT_DIR to keep
the screenshots."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests import tailor_seed, today_seed
from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.test_perf3_board import _fresh, _seed_many

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)


@pytest.fixture(params=["chromium", "webkit"])
def serve(request):
    """serve() once the data is seeded: (base address, browser, engine)."""
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    open_now = []

    def start():
        server = running_server(worker=False)
        base = server.__enter__()
        open_now.append(server)
        play = sync_playwright()
        p = play.__enter__()
        open_now.append(play)
        if request.param == "chromium":
            return base, launch_sync(p), request.param
        try:
            return base, _wrap_browser(p.webkit.launch()), request.param
        except Error as exc:  # not installed: say so, never pass silently
            pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")

    yield start
    for cm in reversed(open_now):
        cm.__exit__(None, None, None)


def _shot(page, name: str) -> None:
    out = os.environ.get("KESTREL_SHOT_DIR")
    # Chromium only: taking a picture in WebKit adds an inline style to the page, which the page's
    # own policy refuses and the policy check then reports as the app's.
    if out and page.context.browser.browser_type.name == "chromium":
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / f"{name}.png"))


LOOKS = [("light", 1280), ("dark", 1280), ("light", 390)]


@pytest.mark.parametrize(("theme", "width"), LOOKS)
@pytest.mark.parametrize("where", ["decisions", "summary"])
def test_tailor_resume_on_today_opens_the_tailor_page(serve, where, theme, width, monkeypatch,
                                                      fake_pdf_maker):
    today_seed.pin_today(monkeypatch)
    asyncio.run(today_seed.seed())
    base, browser, engine = serve()
    # The animated page change crashes the test WebKit on Windows (D-TEST-37102).
    still = "reduce" if engine == "webkit" and sys.platform == "win32" else "no-preference"
    page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme=theme,
                            reduced_motion=still)
    page.goto(base)
    page.wait_for_selector('[data-testid="td-card"]')
    wait_for_layout(page)
    if where == "summary":
        page.locator("#td-track .td-card [data-td-review]").first.click()
        page.wait_for_selector("#td-drawer.is-open")
        link = page.locator('[data-testid="td-drawer-tailor"]')
    else:
        link = page.locator('[data-testid="dw-tailor"]').first
    link.scroll_into_view_if_needed()
    wait_for_layout(page)
    _shot(page, f"today-{where}-{engine}-{theme}-{width}")
    link.click()
    expect(page.locator('[data-testid="tl-download"]').first).to_be_attached()
    wait_for_layout(page)
    assert "/renders/" in page.url
    assert page.locator("a[href='/pursuits']").count() >= 1  # the app's menu is around it
    _shot(page, f"tailor-from-{where}-{engine}-{theme}-{width}")


@pytest.mark.parametrize(("theme", "width"), LOOKS)
def test_an_old_closed_application_opens(serve, theme, width):
    _fresh()
    _seed_many(open_n=2, closed_n=130)
    base, browser, engine = serve()
    page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme=theme)
    page.goto(f"{base}/pursuits?track=employment&open=closed&view=kanban")
    page.wait_for_selector('[data-testid="closed-more"]')
    wait_for_layout(page)
    drawn = page.locator('[data-testid="pcard"]').count()
    page.click('[data-testid="closed-more"]')
    page.wait_for_function(
        "n => document.querySelectorAll('[data-testid=\"pcard\"]').length > n", arg=drawn)
    wait_for_layout(page)
    card = page.locator('[data-testid="pcard"][data-folded="1"]').last
    pid = card.get_attribute("data-id")
    card.scroll_into_view_if_needed()
    wait_for_layout(page)
    card.click()
    panel = page.locator(f'#ap-panel [data-panel-id="{pid}"]')
    expect(panel).to_be_visible()
    wait_for_layout(page)
    title = page.locator(f'[data-testid="pcard"][data-id="{pid}"]').inner_text()
    assert panel.locator("#ap-panel-t").inner_text() in title and "Open full role" in (
        panel.inner_text())
    _shot(page, f"old-closed-{engine}-{theme}-{width}")


def test_download_after_a_wording_edit_saves_the_new_wording(serve, fake_pdf_maker):
    ids = tailor_seed.seed()
    base, browser, _engine = serve()
    page = browser.new_page(viewport={"width": 1280, "height": 900}, accept_downloads=True)

    def saved() -> bytes:
        page.goto(f"{base}/renders/{ids['render']}")
        page.wait_for_selector('[data-testid="tl-download"]')
        wait_for_layout(page)
        with page.expect_download() as info:
            page.click('[data-testid="tl-download"]')
        return Path(info.value.path()).read_bytes()

    assert b"raising throughput 22%" in saved()
    line = page.request.post(f"{base}/documents/variant/1", headers={"Origin": base}, form={
        "text": "Led process improvement across two distribution centers, "
                "raising throughput 12%."})
    assert line.ok
    after = saved()
    assert b"raising throughput 12%" in after and b"raising throughput 22%" not in after
