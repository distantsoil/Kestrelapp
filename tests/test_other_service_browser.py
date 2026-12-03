"""Other service in Settings and Models, using mocked metadata only, in all desktop themes."""

from __future__ import annotations

import os

import pytest

from tests.browser import default_timeout_ms, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_other_service import KEY, MODELS, URL
from tests.test_settings_browser import _KIDS, _LINES, _overlaps

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)


@pytest.fixture
def live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.llm import providers as prov
    from kestrel.web.serve import running_server

    async def verify(backend, *, purpose):
        assert purpose == "key_check"  # the Test and Connect key check (#230 step 5b)
        assert backend.base_url == URL and backend.provider == "generic"
        assert (backend.api_key or prov.secret_value(backend.api_key_env)) == KEY
        return prov.KeyStatus(True, "generic", "key accepted")

    async def models(backend, *, purpose):
        assert purpose == "key_check"
        return [prov.ModelInfo(id=m["id"]) for m in MODELS["data"]]

    monkeypatch.setattr(prov, "verify_key", verify)
    monkeypatch.setattr(prov, "list_models", models)
    migrate.run_migrations()
    from playwright.sync_api import expect

    # D-TEST-821: expect() waits 5 s by default; the save and the key test answer through the
    # app's own server, which a loaded machine can take longer than that to answer. The wait
    # still ends the moment the text appears. Restored after the test (it is process-wide).
    expect.set_options(timeout=default_timeout_ms())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()
    expect.set_options(timeout=5_000)


def _layout(page, theme, width):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (theme, width)
    for el in page.locator(
        "#st-mode h3, #st-mode .st-mc__t b, #st-mode .k-btn, #st-mode .st-svc-label"
    ).all():
        if el.is_visible():
            assert el.evaluate(_LINES) <= 1, (theme, width, el.inner_text())
    for el in page.locator("#st-mode .st-modes, #st-mode .st-tiles, #st-mode .st-keyrow").all():
        kids = el.evaluate(_KIDS)
        for i, a in enumerate(kids):
            for b in kids[i + 1 :]:
                assert not _overlaps(a, b), (theme, width, a, b)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
def test_other_test_save_reload_and_approve(live, theme, width):
    from playwright.sync_api import expect

    from kestrel import paths

    base, browser = live
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=theme)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        page.goto(base + "/settings#computer")
        page.get_by_test_id("st-mode-online").click()
        expect(page.locator("#st-online")).to_be_visible()
        wait_for_layout(page)  # D-TEST-821: the mode section is swapped in by htmx
        page.get_by_test_id("st-svc-other").click()
        expect(page.get_by_test_id("st-base-url")).to_be_visible()
        page.get_by_test_id("st-base-url").fill(URL)
        page.get_by_test_id("st-key").fill(KEY)
        page.get_by_test_id("st-key-show").click()
        expect(page.get_by_test_id("st-key")).to_have_attribute("type", "text")
        page.get_by_test_id("st-key-show").click()
        expect(page.get_by_test_id("st-key")).to_have_attribute("type", "password")
        _layout(page, theme, width)
        page.get_by_test_id("st-key-test").click()
        expect(page.get_by_test_id("st-keyres")).to_contain_text("connection works")
        expect(page.get_by_test_id("st-base-url")).to_have_value(URL)
        expect(page.get_by_test_id("st-key")).to_have_value("")
        assert not paths.dotenv_path().exists()
        wait_for_layout(page)  # D-TEST-821: the form was replaced by the answer
        page.get_by_test_id("st-key").fill(KEY)
        page.get_by_test_id("st-key-save").click()
        expect(page.get_by_test_id("st-keyres")).to_contain_text("Service address and key saved")
        expect(page.locator("#st-mode")).to_have_count(1)
        expect(page.get_by_test_id("st-key")).to_have_value("")
        page.reload()
        page.get_by_test_id("st-svc-other").click()
        expect(page.get_by_test_id("st-base-url")).to_have_value(URL)
        _layout(page, theme, width)
        page.goto(base + "/models")
        page.get_by_test_id("mo-online-manage").click()
        expect(page.get_by_test_id("mo-other-connect")).to_be_visible()
        wait_for_layout(page)  # D-TEST-821: the drawer body is swapped in by htmx
        expect(page.locator('#mo-online-body input[name="ack"]')).not_to_be_checked()
        page.get_by_test_id("mo-other-approve").click()
        expect(page.get_by_test_id("mo-online-message")).to_contain_text("nothing was saved")
        page.locator('#mo-online-body input[name="ack"]').check()
        page.get_by_test_id("mo-other-approve").click()
        expect(page.get_by_test_id("mo-online-message")).to_contain_text(
            "Connected to Other service"
        )
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for el in page.locator("#mo-online-body button").all():
            if el.is_visible():
                assert el.evaluate(_LINES) <= 1
        assert not errors, errors
    finally:
        ctx.close()
