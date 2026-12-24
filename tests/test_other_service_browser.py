"""Other service in Settings and Models, using mocked metadata only, in all desktop themes."""

from __future__ import annotations

import os

import pytest

from tests.browser import launch_sync, wait_for_layout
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
    # D-TEST-821, D-TEST-3322: expect() waits default_timeout_ms(), set for every browser test
    # by launch_sync's contexts (tests/browser.py set_expect_timeout), not 5 s.
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()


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


# ------------------------------------------------- several services of your own (issue 321)
A_NAME, A_URL, A_KEY = "Alpha lab", "https://alpha-models.example/v1", "alpha-test-key-1234567890"
B_NAME, B_URL = "Beta <b>bold</b>", "https://beta-models.example/v1"
B_KEY = "beta-test-key-0987654321"
B_URL2 = "https://beta-moved.example/v1"


@pytest.fixture
def live_own(monkeypatch):
    """The app with the provider calls faked: a key check passes only when the key is the one
    entered for that address, so a key sent anywhere else fails the test."""
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.llm import providers as prov
    from kestrel.web.serve import running_server

    pairs = {A_URL: A_KEY, B_URL: B_KEY, B_URL2: B_KEY, URL: KEY}
    seen: list[str] = []

    async def verify(backend, *, purpose):
        assert purpose == "key_check"
        key = backend.api_key or prov.secret_value(backend.api_key_env)
        assert pairs[backend.base_url] == key, "a key went to an address it was not entered for"
        seen.append(backend.base_url)
        return prov.KeyStatus(True, "generic", "key accepted")

    async def models(backend, *, purpose):
        return [prov.ModelInfo(id=m["id"]) for m in MODELS["data"]]

    monkeypatch.setattr(prov, "verify_key", verify)
    monkeypatch.setattr(prov, "list_models", models)
    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, seen
        browser.close()


def _own_layout(page, where):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), where
    for el in page.locator("#st-mode .k-btn, #st-mode .st-svc-label, #st-own b").all():
        if el.is_visible() and not el.evaluate("e => !!e.closest('.st-own__what')"):
            assert el.evaluate(_LINES) <= 1, (where, el.inner_text())
    for el in page.locator(
        "#st-mode .st-tiles, #st-mode .st-keyrow, #st-own .st-own__row, #st-own .st-own__list"
    ).all():
        kids = el.evaluate(_KIDS)
        for i, a in enumerate(kids):
            for b in kids[i + 1:]:
                assert not _overlaps(a, b), (where, a, b)


def _shot(page, name):
    out = os.environ.get("KESTREL_SHOTS")
    if out:
        page.screenshot(path=os.path.join(out, f"own-services-{name}.png"), full_page=True)


def _fill(page, name, url, key):
    page.get_by_test_id("st-own-name").fill(name)
    page.get_by_test_id("st-base-url").fill(url)
    page.get_by_test_id("st-key").fill(key)


@pytest.mark.parametrize(("theme", "width"), [("light", 1280), ("dark", 1280), ("light", 390),
                                              ("dark", 390)])
def test_add_name_test_edit_connect_choose_for_a_step_and_remove(live_own, theme, width):
    """Two services of your own: add, name, test, edit, connect (the tick names the service
    and its address), choose one for a step, and remove (issue 321)."""
    from playwright.sync_api import expect

    from kestrel import paths
    from kestrel.services import other_service as own
    from tests.test_other_service import _rows

    def step(tier):  # the stored row: which service a step names
        return _rows().get(f"llm.hosted_tiers.{tier}.backend")

    base, browser, seen = live_own
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=theme)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("dialog", lambda d: d.accept())  # Remove asks first
    tag = f"{theme}-{width}"
    res = page.get_by_test_id("st-keyres")
    try:
        page.goto(base + "/settings#computer")
        page.get_by_test_id("st-mode-online").click()
        expect(page.locator("#st-online")).to_be_visible()
        wait_for_layout(page)
        page.get_by_test_id("st-svc-other").click()
        expect(page.get_by_test_id("st-own")).to_be_hidden()  # nothing saved yet: no list
        # Add and name the first; test it, then save it.
        _fill(page, A_NAME, A_URL, A_KEY)
        page.get_by_test_id("st-key-test").click()
        expect(res).to_contain_text("connection works")
        assert not paths.dotenv_path().exists()
        wait_for_layout(page)
        expect(page.get_by_test_id("st-own-name")).to_have_value(A_NAME)
        page.get_by_test_id("st-key").fill(A_KEY)
        page.get_by_test_id("st-key-save").click()
        expect(res).to_contain_text("Service address and key saved")
        expect(page.get_by_test_id("st-own-row")).to_have_count(1)
        wait_for_layout(page)
        # Add another, with markup in its name: shown as text.
        page.get_by_test_id("st-own-add").click()
        expect(page.get_by_test_id("st-own-service")).to_have_value("new")
        wait_for_layout(page)
        expect(page.get_by_test_id("st-base-url")).to_have_value("")
        _fill(page, B_NAME, B_URL, B_KEY)
        page.get_by_test_id("st-key-save").click()
        expect(res).to_contain_text("Service address and key saved")
        rows = page.get_by_test_id("st-own-row")
        expect(rows).to_have_count(2)
        expect(rows.nth(0)).to_contain_text(A_NAME)
        expect(rows.nth(0)).to_contain_text(A_URL)
        expect(rows.nth(1)).to_contain_text(B_NAME)
        assert page.locator("#st-own b b").count() == 0  # the markup did not become an element
        wait_for_layout(page)
        _own_layout(page, tag)
        _shot(page, f"settings-{tag}")
        # Edit the second: a new address without the key is refused, and no key is sent.
        rows.nth(1).get_by_test_id("st-own-edit").click()
        expect(page.get_by_test_id("st-base-url")).to_have_value(B_URL)
        wait_for_layout(page)
        page.get_by_test_id("st-base-url").fill(B_URL2)
        asked = len(seen)
        page.get_by_test_id("st-key-test").click()
        expect(res).to_contain_text("Enter the key again for this address")
        assert len(seen) == asked
        wait_for_layout(page)
        _shot(page, f"settings-refused-{tag}")
        page.get_by_test_id("st-key").fill(B_KEY)
        page.get_by_test_id("st-key-save").click()
        expect(res).to_contain_text("Service address and key saved")
        expect(page.get_by_test_id("st-own-row").nth(1)).to_contain_text(B_URL2)
        _own_layout(page, tag)
        a_id, b_id = (s.id for s in own.services())
        # Connect each on Models: the form names the service and shows its address.
        page.goto(base + "/models")
        page.get_by_test_id("mo-online-manage").click()
        forms = page.get_by_test_id("mo-other-connect")
        expect(forms).to_have_count(2)
        wait_for_layout(page)
        for name, url in ((B_NAME, B_URL2), (A_NAME, A_URL)):
            form = page.get_by_test_id("mo-other-connect").filter(has_text=url)
            if not form.evaluate("e => e.open"):
                form.locator("summary").click()
            expect(form.locator("summary")).to_have_text(f"Use {name}")
            expect(form.get_by_test_id("mo-other-address")).to_contain_text(url)
            if name == A_NAME:
                _shot(page, f"models-{tag}")
            form.locator('input[name="ack"]').check()
            form.locator('input[name="switch"]').check()
            form.get_by_test_id("mo-other-approve").click()
            expect(page.get_by_test_id("mo-online-message")).to_contain_text(
                f"Connected to {name}")
            wait_for_layout(page)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        shown = [el for el in page.locator("#mo-online-body button").all() if el.is_visible()]
        assert shown
        assert not [el.inner_text() for el in shown if el.evaluate(_LINES) > 1]
        assert step("tier1") == a_id
        # A key typed on Models is for the address this page shows: the form posts it.
        assert page.locator(f'input[name="address.{a_id}"]').get_attribute("value") == A_URL
        # Scan now asks by the service's name and its address, never by its id.
        page.goto(base + "/")
        page.get_by_test_id("scan-now").click()
        dialog = page.locator('[data-testid="run-now-dialog"][open]')
        expect(dialog).to_be_visible()
        wait_for_layout(page)
        dialog.get_by_test_id("run-now-other").check()
        page.locator('[data-testid="run-now-pick-input"]').click()
        page.locator('[role="option"]', has_text="custom-chat").first.click()
        dialog.get_by_test_id("run-now-go").click()
        confirm = dialog.get_by_test_id("run-now-confirm")
        expect(confirm).to_be_visible()
        expect(confirm).to_contain_text(f"Send this to {A_NAME} ({A_URL})?")
        wait_for_layout(page)
        assert a_id not in dialog.inner_text() and b_id not in dialog.inner_text()
        shown = page.locator("body").inner_text().lower()
        assert a_id[6:] not in shown and b_id[6:] not in shown  # nor the readout by the menu
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert confirm.evaluate("e => e.scrollWidth <= e.clientWidth")
        _shot(page, f"scan-now-{tag}")
        # Choose the second for one step on Settings > Online models.
        page.goto(base + "/settings/hosted/review")
        pick = page.locator('select[name="backend.tier1"]')
        expect(pick).to_be_visible()
        pick.select_option(b_id)
        page.locator('input[name="model.tier1"]').fill("custom-chat")
        page.locator('form[hx-post="/settings/hosted/tiers"] button[type="submit"]').click()
        expect(page.locator("#hosted-panel")).to_contain_text(f"Saved: tier1: {B_NAME}/custom-chat")
        assert step("tier1") == b_id and step("tier2") == a_id
        # Remove the second: its row, key and address go; the step is not moved elsewhere.
        page.goto(base + "/settings#computer")
        page.get_by_test_id("st-svc-other").click()
        rows = page.get_by_test_id("st-own-row")
        expect(rows).to_have_count(2)
        wait_for_layout(page)
        rows.nth(1).get_by_test_id("st-own-remove").click()
        expect(page.get_by_test_id("st-keyres")).to_contain_text(f"Removed {B_NAME}")
        expect(page.get_by_test_id("st-own-row")).to_have_count(1)
        wait_for_layout(page)
        _own_layout(page, tag)
        _shot(page, f"settings-removed-{tag}")
        env = paths.dotenv_path().read_text(encoding="utf-8")
        assert B_KEY not in env and B_URL2 not in env and A_KEY in env
        assert step("tier1") == b_id and [s.id for s in own.services()] == [a_id]
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize(("theme", "width"), [("light", 1280), ("dark", 1280), ("light", 390),
                                              ("dark", 390)])
def test_work_held_for_a_service_says_so_and_links_to_connect(live_own, theme, width):
    """An old install after the upgrade (review round 2): Today, Models, Pipeline and Runs say
    that work waits, that nothing was sent, and where to connect the service."""
    from playwright.sync_api import expect

    from kestrel.llm import consent
    from tests.test_own_services_held import (
        NOT_SENT,
        _held_role,
        _old_install,
        _steps_on_the_first_service,
    )

    base, browser, _seen = live_own
    _old_install()
    # The seeding helpers use asyncio.run, and Playwright's sync API owns this thread's loop.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:
        pool.submit(_steps_on_the_first_service).result()
        pool.submit(_held_role, consent.SERVICE_NOT_ACCEPTED).result()
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=theme)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    tag = f"{theme}-{width}"
    words = f"Work for Other service is waiting. {NOT_SENT}"

    def fits(where):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), where

    try:
        page.goto(base + "/")
        notice = page.get_by_test_id("announcement")
        expect(notice).to_contain_text(words)
        expect(notice.get_by_test_id("announcement-link")).to_have_attribute("href", "/models")
        expect(notice.get_by_text("Got it")).to_have_count(0)
        wait_for_layout(page)
        fits(("today", tag))
        _shot(page, f"held-today-{tag}")

        page.goto(base + "/opportunities")
        chip = page.locator('[data-testid="row-chip"][data-scoring="service"]')
        expect(chip).to_have_count(1)
        row = page.get_by_test_id("row-why").first
        expect(row).to_contain_text(NOT_SENT)
        expect(row.locator('a[href="/models"]')).to_have_text("Connect on Models")
        wait_for_layout(page)
        fits(("pipeline", tag))
        _shot(page, f"held-pipeline-{tag}")

        page.goto(base + "/runs")
        group = page.locator('[data-testid="rn-why"][data-reason="service"]')
        expect(group).to_contain_text(NOT_SENT)
        expect(group.get_by_test_id("rn-why-action")).to_have_attribute("href", "/models")
        group.scroll_into_view_if_needed()
        wait_for_layout(page)
        fits(("runs", tag))
        _shot(page, f"held-runs-{tag}")

        page.goto(base + "/models")
        banner = page.get_by_test_id("mo-service-held")
        expect(banner).to_contain_text(words)
        wait_for_layout(page)
        fits(("models", tag))
        assert banner.get_by_test_id("mo-service-connect").evaluate(_LINES) <= 1
        _shot(page, f"held-models-{tag}")
        banner.get_by_test_id("mo-service-connect").click()
        form = page.get_by_test_id("mo-other-connect")
        expect(form).to_be_visible()
        expect(form.get_by_test_id("mo-other-address")).to_contain_text("old-models.example")
        wait_for_layout(page)
        _shot(page, f"held-connect-{tag}")

        # The Settings list of services, whole, with the readout by the menu.
        page.goto(base + "/settings#computer")
        page.get_by_test_id("st-mode-online").click()
        page.get_by_test_id("st-svc-other").click()
        expect(page.get_by_test_id("st-own-row")).to_have_count(1)
        wait_for_layout(page)
        assert "other_" not in page.locator("body").inner_text()
        _own_layout(page, tag)
        _shot(page, f"settings-list-{tag}")
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_a_long_service_address_is_whole_in_the_deeper_read_dialog(live_own, theme):
    """The address a send goes to is never cut off in a narrow window (D-UI-32112)."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Setting
    from kestrel.llm import consent
    from kestrel.llm import providers as prov
    from kestrel.services import other_service as own
    from tests import role_seed

    address = ("https://my-company-resource.services.example.com:8443"
               "/openai/deployments/large-chat-model/v1")

    async def seed():
        ids = await role_seed.seed_async()
        rows = consent.assign_step_rows("frontier", own.BACKEND, "custom-chat", online=True)
        async with get_sessionmaker()() as s:
            for key, value in rows.items():
                await s.merge(Setting(key=key, value=value))
            await s.commit()
        return ids["strong"]

    base, browser, _seen = live_own
    prov.write_secret(own.URL_ENV, address)
    prov.write_secret(own.KEY_ENV, "invented-key-for-a-long-address")
    with ThreadPoolExecutor(1) as pool:  # Playwright's sync API owns this thread's loop
        role = pool.submit(lambda: asyncio.run(seed())).result()
    ctx = browser.new_context(viewport={"width": 390, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    try:
        page.goto(f"{base}/opportunities/{role}")
        page.get_by_test_id("more").click()
        page.get_by_test_id("escalate").click()
        where = page.get_by_test_id("deeper-where")
        where.wait_for(state="visible")
        wait_for_layout(page)
        _shot(page, f"deeper-long-address-390-{theme}")
        assert address in where.inner_text().replace("\n", "")
        body = page.locator("#rl-deeper .k-modal__body")
        assert body.evaluate("el => el.scrollWidth - el.clientWidth") <= 0
    finally:
        ctx.close()
