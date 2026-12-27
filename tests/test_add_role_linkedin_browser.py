"""Add a role with a LinkedIn link, in a real browser (D-SRC-5, addendum 2026-12-24).

The sheet says the link is not opened and asks for the text; the server asks LinkedIn nothing.
Every outbound request of the server is answered by respx, so none reaches a network.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import httpx
import pytest
import respx

from tests import apps_seed
from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.shot_dir import save_shot

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

ASKED = "Kestrel does not open LinkedIn links. Paste the posting text and try again."


@pytest.fixture
def live(request):
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    apps_seed.seed("employment")
    with respx.mock(assert_all_called=False) as router:
        router.route(host="127.0.0.1").pass_through()  # the test server's own start check
        linkedin = router.route(host__regex=r"(?i)(.*\.)?(linkedin\.com|lnkd\.in)").mock(
            return_value=httpx.Response(200, text="<html><title>Invented</title></html>"))
        with running_server(worker=False) as base, sync_playwright() as p:
            if request.param == "webkit":
                try:
                    browser = _wrap_browser(p.webkit.launch())
                except Error as exc:  # not installed: say so, never pass silently
                    pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
            else:
                browser = launch_sync(p)
            yield base, browser, linkedin
            browser.close()


@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
@pytest.mark.parametrize(("theme", "width"), [("light", 1280), ("dark", 1280), ("light", 390)])
def test_a_linkedin_link_is_not_opened_and_the_sheet_asks_for_the_text(live, theme, width):
    base, browser, linkedin = live
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/pursuits?track=employment")
        page.wait_for_selector('[data-testid="pcard"]')
        wait_for_layout(page)
        page.click('[data-testid="add-role"]')
        page.wait_for_selector("#ap-add.is-open")
        page.fill('#ap-add-form input[name="url"]', "https://www.linkedin.com/jobs/view/123")
        page.click('#ap-add-form button[type="submit"]')
        page.wait_for_function(
            "document.querySelector('#ap-add-err').textContent.trim().length > 0")
        wait_for_layout(page)
        assert page.locator("#ap-add-err").inner_text().strip() == ASKED
        assert not linkedin.called
        # The sentence fits its sheet: nothing cut off, nothing past the sheet's edge.
        fits = page.evaluate("""() => {
          const e = document.getElementById('ap-add-err').getBoundingClientRect();
          const el = document.getElementById('ap-add-err');
          const s = document.getElementById('ap-add-form').getBoundingClientRect();
          return el.scrollWidth <= el.clientWidth + 1 && e.left >= s.left - 1
            && e.right <= s.right + 1 && e.right <= window.innerWidth + 1;
        }""")
        assert fits
        save_shot(page, f"add-role-linkedin-{theme}-{width}")
        assert not errors, errors
    finally:
        ctx.close()
