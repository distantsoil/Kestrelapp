"""A page on another site, in a real browser (D-SEC-39636).

Its link to a Kestrel page opens Kestrel's own start page, not the page it names, and its image
tag gets nothing. The other site's page is answered inside the test; nothing reaches a network.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest
from playwright.sync_api import expect

from tests.browser import _wrap_browser, launch_sync
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)



@pytest.fixture
def live(request):
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    with running_server(worker=False) as base, sync_playwright() as p:
        if request.param == "webkit":
            try:
                browser = _wrap_browser(p.webkit.launch())
            except Error as exc:  # not installed: say so, never pass silently
                pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
        else:
            browser = launch_sync(p)
        yield base, browser
        browser.close()


@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_another_sites_link_lands_on_kestrels_start_and_its_image_gets_nothing(live):
    base, browser = live
    ctx = browser.new_context()
    page = ctx.new_page()
    asked: dict[str, int] = {}
    page.on("response", lambda r: asked.__setitem__(r.url, r.status))
    # An engine that hides a refused image's answer from the page reports it as failed.
    page.on("requestfailed", lambda r: asked.setdefault(r.url, 0))
    body = (f'<a id="go" href="{base}/settings/data/backup">invented link</a>'
            f'<img src="{base}/settings/data/backup">')
    # Another site on this computer: the same port under another name is another site, and the
    # browser makes no difference between it and a page on the web (both are "cross-site").
    elsewhere = base.replace("127.0.0.1", "localhost") + "/invented-elsewhere"
    assert elsewhere != base + "/invented-elsewhere"
    page.route(elsewhere, lambda route: route.fulfill(content_type="text/html", body=body))
    try:
        page.goto(elsewhere)
        page.wait_for_load_state("networkidle")
        assert asked.get(f"{base}/settings/data/backup") in (403, 0)  # the image tag: no file
        page.click("#go")
        expect(page.locator("html[data-k-epoch]")).to_be_visible()
        assert page.url.startswith(base + "/")
        assert "/settings/data/backup" not in page.url
        # The same link on Kestrel's own page still works (a download, so no new page).
        own = page.evaluate("fetch('/settings/data/backup').then(r => r.status)")
        assert own == 200
    finally:
        ctx.close()
