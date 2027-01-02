"""Settings in a real browser (UI overhaul parity check against the locked mockup,
the locked design mockup (kept privately)). Light and dark at 1280 and 1680, every
section: no overlap, no wrapped titles or buttons, no sideways scroll; then the interactions the
mockup demos (section routing and old links, a control saving with Undo, the rule list, the scene
manager and the confirm before access opens).

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. The browser is the Edge
already on the machine, else a Playwright Chromium (tests/browser.py)."""

from __future__ import annotations

import contextlib
import os
import pathlib
import tempfile

import pytest

from tests.browser import TIMER_PROBE_JS, assert_page_remounts_clean, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
    pytest.mark.usefixtures("_isolate_data_home"),
]

SECTIONS = ("computer", "roles", "scoring", "privacy", "extension", "data", "preferences")

_LINES = """el => {
  const tops = new Set();
  const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    if (!n.textContent.trim()) continue;
    const r = document.createRange(); r.selectNodeContents(n);
    for (const x of r.getClientRects()) if (x.width > 0) tops.add(Math.round(x.bottom / 8));
  }
  return tops.size;
}"""

_KIDS = """el => Array.from(el.children).filter(e => e.offsetParent !== null)
  .map(e => { const b = e.getBoundingClientRect();
    return {t: (e.textContent || '').trim().slice(0, 30), l: b.left, r: b.right, tp: b.top,
            bt: b.bottom}; })"""


def _overlaps(a, b) -> bool:
    return a["l"] < b["r"] - 1 and b["l"] < a["r"] - 1 and a["tp"] < b["bt"] - 1 \
        and b["tp"] < a["bt"] - 1


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.web.serve import running_server

    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()


def _page(live, theme: str, width: int, hash_: str = ""):
    base, browser = live
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base}/settings{hash_}")
    page.wait_for_selector('[data-testid="st-nav-computer"]')
    wait_for_layout(page)
    return ctx, page, errors


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
def test_no_overlap_no_wrapping_no_sideways_scroll_in_every_section(live, theme, width):
    ctx, page, errors = _page(live, theme, width)
    try:
        for sec in SECTIONS:
            page.evaluate(f"location.hash = '#{sec}'")
            page.wait_for_selector(f'#st-sec-{sec}:not([hidden]) .st-panebody')
            wait_for_layout(page)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True, sec
            assert page.evaluate("document.querySelector('.k-main, main').scrollWidth <= "
                                 "document.querySelector('.k-main, main').clientWidth + 1"), sec
            for sel in ("h1", ".st-head h3", ".st-card .k-btn", ".st-si", ".st-mc__t b",
                        ".st-card .k-pill", ".st-card .k-seg button"):
                for el in page.query_selector_all(f"#st-sec-{sec} {sel}" if sel != "h1"
                                                  and sel != ".st-si" else sel):
                    if el.is_visible():
                        assert page.evaluate(_LINES, el) <= 1, (sec, sel, theme, width,
                                                                el.inner_text()[:40])
            for container in (f"#st-sec-{sec} .st-row", f"#st-sec-{sec} .st-modes",
                              f"#st-sec-{sec} .st-hact", f"#st-sec-{sec} .st-cs",
                              ".st-lay"):
                for group in page.query_selector_all(container):
                    if not group.is_visible():
                        continue
                    kids = page.evaluate(_KIDS, group)
                    for i, a in enumerate(kids):
                        for b in kids[i + 1:]:
                            assert not _overlaps(a, b), (sec, container, a, b, theme, width)
        assert not page.query_selector("#announcement-slot")
        assert not errors, errors
    finally:
        ctx.close()


def test_old_links_open_the_section_that_holds_them_now(live):
    for old, want in (("#system", "computer"), ("#applied", "data"), ("#your-data", "data"),
                      ("#appearance", "preferences"), ("#learning", "scoring"),
                      ("#lan", "privacy")):
        ctx, page, errors = _page(live, "light", 1680, old)
        try:
            page.wait_for_selector(f'#st-sec-{want}:not([hidden])')
            assert page.get_attribute(f'[data-testid="st-nav-{want}"]', "aria-current") == "page"
            assert not errors, errors
        finally:
            ctx.close()


def test_classic_page_loads_turns_the_in_place_page_change_off_at_once(live):
    """D-UI-220: the switch saves, says so, and the very next page change is a new document."""
    ctx, page, errors = _page(live, "light", 1680, "#preferences")
    try:
        page.wait_for_selector('#st-sec-preferences:not([hidden])')
        assert page.get_attribute("html", "data-k-nav") == "1"
        page.click('[data-st-key="ui.classic_nav"] + .k-switch__track')
        page.wait_for_selector('.k-toast:has-text("Pages now load the classic way.")')
        assert page.get_attribute("html", "data-k-nav") == "0"
        page.evaluate("window.__doc = 'settings'")
        page.click('#sidebar .mainnav > a[href="/about"]')
        page.wait_for_function("() => !window.__doc && location.pathname === '/about'")
        assert page.get_attribute("html", "data-k-nav") == "0"
        assert not errors, errors
    finally:
        ctx.close()


def test_a_switch_saves_with_undo_and_the_rule_list_opens(live):
    ctx, page, errors = _page(live, "light", 1680, "#preferences")
    try:
        page.wait_for_selector('#st-sec-preferences:not([hidden])')
        page.click('[data-st-key="ui.reduce_motion"] + .k-switch__track')
        page.wait_for_selector('.k-toast:has-text("Motion reduced.")')
        page.click('.k-toast__undo')
        page.wait_for_selector('.k-toast:has-text("Put back.")')
        page.evaluate("location.hash = '#roles'")
        page.wait_for_selector('[data-testid="st-rule-switch-visa"]')
        page.click('[data-testid="st-rule-switch-visa"] + .k-switch__track')
        page.wait_for_selector('.k-toast:has-text("is off. Those roles will show again.")')
        assert "Off" in page.inner_text('[data-testid="st-rule-chip-visa"]')
        assert not errors, errors
    finally:
        ctx.close()


def test_two_held_rule_switches_show_one_toast_each_when_the_first_answer_swaps_the_card(live):
    """#239 round 2 (D-UI-871): two rule switches pressed with both requests held; the first
    answer swaps #st-rules, which detaches the second switch before its answer arrives. Each
    answer's toast names `target`, so htmx delivers it on that live card itself and kestrel-ui.js
    must not dispatch it again: exactly one toast per switch, never a doubled one."""
    ctx, page, errors = _page(live, "light", 1680, "#roles")
    try:
        page.wait_for_selector('#st-sec-roles:not([hidden]) [data-testid^="st-rule-switch-"]')
        keys = page.eval_on_selector_all(
            '#st-rules [data-testid^="st-rule-switch-"]', "els => els.map(e => e.dataset.testid)")
        assert len(keys) >= 2, keys
        held: list = []
        page.route("**/settings/roles/rule", lambda route: held.append(route))

        def press(testid: str, want: int) -> None:
            with page.expect_request(lambda r: "/settings/roles/rule" in r.url):
                page.click(f'[data-testid="{testid}"] + .k-switch__track')
            for _ in range(2000):  # the route callback runs on a later Playwright call
                if len(held) >= want:
                    break
                page.wait_for_timeout(5)
            assert len(held) == want

        press(keys[0], 1)
        page.eval_on_selector(f'[data-testid="{keys[1]}"]', "el => { window.__k239s2 = el; }")
        press(keys[1], 2)
        held[0].continue_()
        page.wait_for_function("() => !window.__k239s2.isConnected")
        held[1].continue_()
        # htmx's own delivery and any second one run in the same load handler, so once the
        # second answer's toast is on screen, one more frame shows whether it was doubled.
        page.wait_for_function("() => document.querySelectorAll('.k-toast').length >= 2")
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => r()))")
        texts = page.evaluate(
            "[...document.querySelectorAll('.k-toast')].map(t => t.textContent.trim())")
        assert len(texts) == 2 and texts[0] != texts[1], texts
        assert all("is off" in t for t in texts), texts
        assert not errors, errors
    finally:
        ctx.close()

def test_the_scene_manager_previews_and_access_asks_first(live):
    ctx, page, errors = _page(live, "dark", 1680, "#preferences")
    try:
        page.wait_for_selector('[data-testid="st-manage-scenes"]')
        page.click('[data-testid="st-manage-scenes"]')
        page.wait_for_selector('#st-mg-scenes.is-open .st-mgrow')
        assert len(page.query_selector_all('#st-mg-scenes .st-mgrow')) == 14
        page.click('#st-mg-scenes .st-mgrow:nth-child(3) .st-mgname')
        assert page.query_selector('#st-mg-scenes .k-scene svg')
        box = page.evaluate("""() => { const b = document.querySelector('#st-mg-scenes')
            .getBoundingClientRect(); return {t: b.top, bt: b.bottom, h: innerHeight}; }""")
        assert abs((box["t"] + box["bt"]) / 2 - box["h"] / 2) < 6  # vertically centered
        page.keyboard.press("Escape")
        page.evaluate("location.hash = '#privacy'")
        page.wait_for_selector('[data-testid="st-access-switch"]')
        page.click('[data-testid="st-access-switch"] + .k-switch__track')
        page.wait_for_selector('#st-access-dialog.is-open')
        assert page.is_disabled('#st-access-go')
        page.check('#st-access-ack')
        assert not page.is_disabled('#st-access-go')
        assert not errors, errors
    finally:
        ctx.close()


def test_the_touches_manager_previews_after_the_scenes_manager_was_open(live):
    """Issue 254: the touches preview renders in its own slide-over even after the scenes
    manager drew its preview: the two managers never share one band id, so a render meant for
    the visible manager can never land in the hidden one."""
    ctx, page, errors = _page(live, "dark", 1280, "#preferences")
    try:
        page.wait_for_selector('[data-testid="st-manage-scenes"]')
        page.click('[data-testid="st-manage-scenes"]')
        page.wait_for_selector('#st-mg-scenes.is-open .st-mgrow')
        page.keyboard.press("Escape")
        page.wait_for_selector('[data-testid="st-manage-touches"]:visible')
        page.click('[data-testid="st-manage-touches"]')
        page.wait_for_selector('#st-mg-touches.is-open .st-mgrow')
        # mgDraw renders the band in the same tick it opens: it is there or it never will be.
        band = '#st-mg-touches-body .k-scene'
        assert page.get_attribute(band, 'data-rendered'), (
            "the visible touches preview never rendered after the scenes manager was open")
        assert len(page.query_selector_all(band + ' .k-scene__art')) == 2  # scene + touch
        assert page.query_selector('[id="st-mg-band"]') is None  # no shared band id
        # Replay re-renders the visible band, not the hidden one.
        page.click('#st-mg-touches-body [data-mgreplay]')
        assert page.get_attribute(band, 'data-rendered')
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [1280, 1680])
def test_the_three_run_cards_sit_in_one_row_like_the_mockup(live, width):
    ctx, page, errors = _page(live, "light", width, "#computer")
    try:
        page.wait_for_selector('#st-sec-computer:not([hidden]) .st-modes')
        tops = page.evaluate("Array.from(document.querySelectorAll('#st-sec-computer .st-mc'))"
                             ".map(e => Math.round(e.getBoundingClientRect().top))")
        assert len(tops) == 3 and len(set(tops)) == 1, tops
        assert not errors, errors
    finally:
        ctx.close()


def test_the_page_mounts_unmounts_and_mounts_again_with_one_set_of_everything(live):
    """The page lifecycle (D-UI-210): Settings unmounted and mounted again in place starts exactly
    what it started on the document load (its listeners, and the quiet prefetch of the two heavy
    sections now started from mount) and leaves nothing running in between. After it, one press of
    a switch saves once, not twice; and a message with an Undo that another page raises is no
    longer taken over by Settings."""
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 1000}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(TIMER_PROBE_JS)
    try:
        page.goto(f"{base}/settings#preferences")
        page.wait_for_selector('#st-sec-preferences:not([hidden]) .st-panebody')
        wait_for_layout(page)
        # The prefetch asked for both heavy sections once the page was up.
        page.wait_for_function(
            "document.querySelector('#st-sec-roles').getAttribute('data-st-loaded') === '1' && "
            "document.querySelector('#st-sec-scoring').getAttribute('data-st-loaded') === '1'")
        first = assert_page_remounts_clean(page, "settings", "settings.js", settle_ms=1600)
        assert first["timers"] == 0 and first["observers"] == 0, first
        # The palette's Settings entries are added once for the root, however often it mounts.
        assert page.evaluate("Alpine.$data(document.documentElement).pages.filter("
                             "p => (p.label || '').startsWith('Settings: ')).length") == 31
        # Mounted again, the first section shown is the one the address names, and one press of a
        # switch posts once.
        page.wait_for_selector('#st-sec-preferences:not([hidden])')
        posts: list[str] = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        page.click('[data-st-key="ui.reduce_motion"] + .k-switch__track')
        page.wait_for_selector('.k-toast:has-text("Motion reduced.")')
        page.wait_for_timeout(300)
        assert [u for u in posts if u.endswith("/settings/ui")] == [f"{base}/settings/ui"]
        # Left, the page lets go of other pages' messages: an Undo toast keeps its own Undo.
        page.evaluate("KUI.page.unmount()")
        page.evaluate("""() => { window.__undone = 0;
          document.addEventListener('kestrel:undone', () => { window.__undone += 1; });
          document.dispatchEvent(new CustomEvent('k-toast',
            { detail: { message: 'Moved.', undoUrl: '/x-undo' } })); }""")
        page.route("**/x-undo", lambda route: route.fulfill(status=204))
        page.click('.k-toast:has-text("Moved.") .k-toast__undo')
        page.wait_for_function("window.__undone === 1")
        assert not errors, errors
    finally:
        ctx.close()


def test_the_setup_checklist_is_only_visible_for_modes_that_use_local_models(live):
    """D-UI-241: the checklist follows the run mode without leaving Settings."""
    ctx, page, errors = _page(live, "light", 1280, "#computer")
    try:
        page.wait_for_selector('#st-sec-computer:not([hidden]) .st-modes')
        page.wait_for_selector('#st-chk [data-testid="st-chk-tally"]')
        page.get_by_test_id("st-mode-online").click()
        page.wait_for_selector("#st-chk[hidden]", state="attached")
        assert not page.get_by_test_id("st-chk-tally").count()
        page.get_by_test_id("st-mode-both").click()
        page.get_by_test_id("st-chk-tally").wait_for()
        page.get_by_test_id("st-mode-local").click()
        page.get_by_test_id("st-chk-tally").wait_for()
        assert not errors
    finally:
        ctx.close()


def test_one_button_accepts_the_online_disclosure(live):
    from playwright.sync_api import expect

    base, browser = live
    ctx = browser.new_context()
    try:
        page = ctx.new_page()
        page.goto(f"{base}/settings/hosted/review")
        expect(page.get_by_test_id("hosted-disclosure-fold")).to_have_attribute("open", "")
        form = page.get_by_test_id("hosted-turn-on")
        expect(form.locator('input[name="ack"]')).to_have_count(0)
        form.get_by_role("button", name="Accept and turn on online models").click()
        expect(page.get_by_test_id("hosted-turn-off")).to_be_visible()
    finally:
        ctx.close()


@pytest.mark.parametrize(("width", "theme"), [(390, "light"), (1280, "dark")])
def test_settings_switches_between_signed_in_subscriptions(live, monkeypatch, width, theme):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from playwright.sync_api import expect

    from kestrel.config import HostedMode
    from kestrel.llm import chatgpt_auth, chatgpt_plan, claude_plan, consent, providers
    from kestrel.services import claude_login
    from kestrel.web.pages import models_ui
    from tests.test_hosted_mode import _db_settings
    from tests.test_models_chatgpt import ACK, CATALOG, _seed
    from tests.test_onboarding_browser import _in_thread

    chatgpt = chatgpt_auth.Account("3" * 24, "Fictional account")
    claude = "4" * 24
    start_chatgpt, sign_out = AsyncMock(), AsyncMock()
    start_claude, disconnect = Mock(), Mock()
    monkeypatch.setattr(chatgpt_auth, "current", lambda: chatgpt)
    monkeypatch.setattr(chatgpt_auth, "generation", lambda: chatgpt.id)
    monkeypatch.setattr(chatgpt_auth, "start", start_chatgpt)
    monkeypatch.setattr(chatgpt_auth, "sign_out", sign_out)
    monkeypatch.setattr(claude_plan, "binding", lambda: claude)
    monkeypatch.setattr(claude_plan, "disconnect", disconnect)
    monkeypatch.setattr(claude_login, "_spawn", start_claude)
    monkeypatch.setattr(chatgpt_plan, "list_models", AsyncMock(return_value=CATALOG))
    monkeypatch.setattr(models_ui, "_chatgpt_lock", asyncio.Lock())
    monkeypatch.setattr(models_ui, "_chatgpt_catalog_lock", asyncio.Lock())
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None)
    terms = HostedMode().disclosure_terms()
    _in_thread(_seed, {
        consent.CHOICE_KEY: "hosted",
        consent.ENABLED_KEY: True,
        consent.ACKED_AT_KEY: ACK,
        consent.ACKED_TERMS_KEY: terms,
    })

    def confirm_assignment(backend, model):
        settings = _db_settings()
        assert providers.online_assignments(settings) == [
            (backend, model),
        ] * len(providers.HOSTED_TIERS)
        assert settings.llm.hosted_mode.current_receipt() == (ACK, terms)

    ctx, page, errors = _page(live, theme, width, "#computer")
    try:
        plans = page.get_by_test_id("st-subscriptions")
        byok = page.get_by_test_id("st-byok")
        selector = page.get_by_label("Online subscription")
        expect(byok).to_have_attribute("open", "")
        expect(byok.locator("summary").first).to_have_text("Online model (BYOK)")

        def open_plan(name):
            tile = page.get_by_test_id(f"st-plan-{name}-open")
            expect(tile).to_contain_text("Signed in")
            tile.click()
            return tile

        def save_model():
            with page.expect_response(lambda response: response.url.endswith(
                "/settings/computer/mode",
            ) and response.request.method == "GET"):
                plans.get_by_role("button", name="Save model choice").click()
            expect(selector).to_have_value("claude")
            expect(byok).not_to_have_attribute("open", "")

        claude_tile = open_plan("claude")
        expect(claude_tile).to_have_attribute("aria-pressed", "true")
        plans.get_by_label("Model for all online steps").select_option("opus")
        save_model()
        _in_thread(confirm_assignment, claude_plan.backend_name(claude), "opus")
        chatgpt_tile = open_plan("chatgpt")
        expect(chatgpt_tile).to_have_attribute("aria-pressed", "true")
        open_plan("claude")
        expect(claude_tile).to_have_attribute("aria-pressed", "true")
        expect(chatgpt_tile).to_have_attribute("aria-pressed", "false")
        expect(selector).to_have_value("claude")
        expect(plans.get_by_label("Model for all online steps")).to_have_value("opus")

        def apply_subscription(name):
            selector.select_option(name)
            with page.expect_response(lambda response: response.url.endswith(
                "/settings/computer/subscription",
            ) and response.request.method == "POST"):
                plans.get_by_role("button", name="Apply", exact=True).click()
            expect(page.get_by_test_id("st-mode-message")).to_have_text(
                "Model saved for all online steps.",
            )
            expect(selector).to_have_value(name)

        apply_subscription("chatgpt")
        _in_thread(confirm_assignment, chatgpt_plan.backend_name(chatgpt.id), next(iter(CATALOG)))
        apply_subscription("claude")
        _in_thread(confirm_assignment, claude_plan.backend_name(claude), "opus")
        expect(chatgpt_tile).to_contain_text("Signed in")
        byok.locator("summary").first.click()
        expect(page.get_by_test_id("st-key")).to_be_visible()
        expect(plans).to_be_visible()
        assert plans.evaluate("el => el.scrollWidth <= el.clientWidth + 1")

        page.goto(f"{live[0]}/models")
        chatgpt_panel = page.locator("#models-chatgpt-inline")
        claude_panel = page.get_by_test_id("models-claude")
        chatgpt_panel.get_by_role("button", name="Load models").click()
        chatgpt_model = chatgpt_panel.get_by_role("combobox", name="Model", exact=True)
        claude_model = claude_panel.get_by_role("combobox", name="Model", exact=True)
        for panel, model in ((claude_panel, claude_model), (chatgpt_panel, chatgpt_model)):
            expect(panel.get_by_text("Signed in", exact=True)).to_be_visible()
            expect(panel.get_by_text("Uses your plan allowance and may use credits.",
                                     exact=True)).to_be_visible()
            expect(model).to_be_visible()
            expect(panel.locator("[data-mo-plan-details]")).not_to_have_attribute("open", "")
        aligned = abs(claude_model.bounding_box()["y"] - chatgpt_model.bounding_box()["y"]) < 2
        assert aligned == (width >= 1280)
        assert chatgpt_model.evaluate("""el => Math.abs(
            el.parentElement.getBoundingClientRect().width - el.getBoundingClientRect().width
        ) < 1""")
        page.get_by_test_id("mo-use-both").click()
        expect(claude_panel.locator("[data-mo-plan-scope]")).to_have_attribute("open", "")
        step = chatgpt_panel.get_by_role("combobox", name="Step", exact=True)
        expect(step).to_have_value("")
        step.select_option("tier1")
        chatgpt_model.select_option("synthetic-a")
        chatgpt_panel.get_by_role("button", name="Save model choice").click()
        expect(page.get_by_test_id("mo-use-both")).to_have_attribute("aria-current", "true")

        def confirm_mixed_assignment():
            settings = _db_settings()
            assert providers.online_assignments(settings) == [
                (chatgpt_plan.backend_name(chatgpt.id), "synthetic-a"),
                *[(claude_plan.backend_name(claude), "opus")] * (len(providers.HOSTED_TIERS) - 1),
            ]
            assert settings.llm.hosted_mode.current_receipt() == (ACK, terms)

        _in_thread(confirm_mixed_assignment)
        page.get_by_test_id("mo-use-chatgpt").click()
        expect(page.get_by_test_id("mo-use-chatgpt")).to_have_attribute("aria-current", "true")
        _in_thread(confirm_assignment, chatgpt_plan.backend_name(chatgpt.id), "synthetic-a")
        page.get_by_test_id("mo-use-claude").click()
        expect(page.get_by_test_id("mo-use-claude")).to_have_attribute("aria-current", "true")
        _in_thread(confirm_assignment, claude_plan.backend_name(claude), "opus")
        for action in (start_chatgpt, sign_out, start_claude, disconnect):
            action.assert_not_called()
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------------ the MCP card: addresses, key note, narrow title
_TEXT_BOXES = """root => {
  const out = [];
  const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  // A closed k-modal is visibility:hidden, which offsetParent does not report;
  // invisible text must not be judged as overlapping the live card behind it.
  const invisible = el => { let a = el; while (a && a !== document.documentElement) {
    if (['hidden', 'collapse'].includes(getComputedStyle(a).visibility)) return true;
    a = a.parentElement; } return false; };
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    if (!n.textContent.trim()) continue;
    const el = n.parentElement;
    const det = el && el.closest('details');
    const hiddenDet = det && !det.open && !el.closest('summary');
    if (!el || el.offsetParent === null || invisible(el) || hiddenDet) continue;
    const r = document.createRange(); r.selectNodeContents(n);
    // Clipped text (an ellipsis) is judged by its own box, not by the full text behind the clip.
    const clipped = getComputedStyle(el).textOverflow === 'ellipsis';
    const rects = clipped ? [el.getBoundingClientRect()] : r.getClientRects();
    for (const b of rects) if (b.width > 0 && b.height > 0)
      out.push({t: n.textContent.trim().slice(0, 24), l: b.left, r: b.right, tp: b.top,
                bt: b.bottom});
  }
  return out;
}"""


_SHOTS = pathlib.Path(os.environ.get("KESTREL_SHOTS_DIR") or tempfile.mkdtemp())


@contextlib.contextmanager
def _mcp_card_page(monkeypatch, lan_on, theme, width):
    """The MCP card with the switch on, LAN access on or off, in a real browser."""
    import httpx
    from playwright.sync_api import sync_playwright

    from kestrel import config as config_mod
    from kestrel.db import migrate
    from kestrel.web import auth
    from kestrel.web.serve import running_server

    if lan_on:
        real = config_mod.get_settings()
        lan = real.model_copy(update={"server": real.server.model_copy(update={"bind_all": True})})
        monkeypatch.setattr(config_mod, "get_settings", lambda: lan)
        monkeypatch.setattr(auth, "lan_host_ip", lambda: "192.168.1.20")
    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        httpx.post(f"{base}/settings/mcp", data={"enabled": "1"})
        browser = launch_sync(p)
        ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
        page = ctx.new_page()
        try:
            page.goto(f"{base}/settings#privacy")
            page.wait_for_selector('[data-testid="st-mcp"] [data-testid="mcp-address"]')
            wait_for_layout(page)
            card = page.query_selector('[data-testid="st-mcp"]')
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
            yield page, card
        finally:
            ctx.close()
            browser.close()


def _assert_no_text_overlap(page, card, label):
    boxes = page.evaluate(_TEXT_BOXES, card)
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            assert not _overlaps(a, b), (label, a["t"], b["t"])


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1366, 390])
def test_the_mcp_card_with_lan_access_on_shows_both_addresses_and_a_one_line_key_name(
        monkeypatch, theme, width):
    with _mcp_card_page(monkeypatch, True, theme, width) as (page, card):
        _assert_no_text_overlap(page, card, ("lan_on", theme, width))
        token = page.query_selector('[data-testid="mcp-secret-note"] .st-code')
        assert token.inner_text() == "X-Kestrel-Key"
        assert page.evaluate(_LINES, token) <= 1
        assert token.bounding_box()["width"] > 80  # not the 26px monogram badge
        assert page.query_selector('[data-testid="mcp-address-lan"]').is_visible()
        assert page.query_selector('[data-testid="mcp-copy-lan"]').is_visible()
        card.screenshot(path=str(_SHOTS / f"mcp-lan_on-{theme}-{width}.png"))


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1366, 390])
def test_the_mcp_card_with_lan_access_off_points_to_lan_access_without_overlap(
        monkeypatch, theme, width):
    with _mcp_card_page(monkeypatch, False, theme, width) as (page, card):
        _assert_no_text_overlap(page, card, ("lan_off", theme, width))
        assert page.query_selector('[data-testid="mcp-lan-link"]').is_visible()
        assert page.query_selector('[data-testid="mcp-address-lan"]') is None
        card.screenshot(path=str(_SHOTS / f"mcp-lan_off-{theme}-{width}.png"))


# ---------------------------------------------------------- the pairing QR code scales whole (#133)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1366, 390])
def test_the_pairing_qr_scales_to_its_box_with_all_three_finders_and_a_white_margin(
        monkeypatch, theme, width):
    import io

    import httpx
    from PIL import Image
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.web import auth
    from kestrel.web.serve import running_server

    monkeypatch.setattr(auth, "lan_host_ip", lambda: "192.168.1.20")
    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        httpx.post(f"{base}/settings/privacy/access", data={"on": "1", "ack": "on"})
        browser = launch_sync(p)
        ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
        page = ctx.new_page()
        try:
            page.goto(f"{base}/settings#privacy")
            page.wait_for_selector('[data-testid="lan-qr"] svg')
            wait_for_layout(page)
            box = page.query_selector('[data-testid="lan-qr"]')
            svg = page.query_selector('[data-testid="lan-qr"] svg')
            b, sb = box.bounding_box(), svg.bounding_box()
            assert abs(sb["width"] - (b["width"] - 2)) <= 1.5  # fills the box inside its border
            assert abs(sb["width"] - sb["height"]) <= 1
            vb = page.evaluate("document.querySelector('[data-testid=\"lan-qr\"] svg')"
                               ".getAttribute('viewBox')")
            n = int(float(vb.split()[2]))
            border = 4
            img = Image.open(io.BytesIO(svg.screenshot())).convert("L")
            size = img.size[0]
            mod = size / n

            def dark(mx, my):
                return img.getpixel((int((mx + 0.5) * mod), int((my + 0.5) * mod))) < 80

            c = border + 3  # the centre module of each 7x7 finder pattern
            assert dark(c, c) and dark(n - border - 4, c) and dark(c, n - border - 4)
            # A white quiet zone on all four sides (a pixel or two of the box border is skipped).
            for x in range(2, size - 2):
                for y in list(range(2, int(mod * 3))) + list(range(size - int(mod * 3), size - 2)):
                    assert img.getpixel((x, y)) > 200 and img.getpixel((y, x)) > 200
            page.query_selector('[data-testid="st-access"]').screenshot(
                path=str(_SHOTS / f"qr-{theme}-{width}.png"))
        finally:
            ctx.close()
            browser.close()


# ------------------------------------------- the Access card after turning it on (#133)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1366, 390])
def test_the_access_card_status_line_and_title_never_overlap_or_leave_the_card(
        monkeypatch, theme, width):
    """The state the reporter saw: access just turned on, restart sentence in the status line.
    Text boxes must not overlap each other, the title must end before its switch starts, and no
    text may run past the card's right edge."""
    import httpx
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.web import auth
    from kestrel.web.serve import running_server

    monkeypatch.setattr(auth, "lan_host_ip", lambda: "192.168.1.20")
    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        httpx.post(f"{base}/settings/privacy/access", data={"on": "1", "ack": "on"})
        browser = launch_sync(p)
        ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
        page = ctx.new_page()
        try:
            page.goto(f"{base}/settings#privacy")
            page.wait_for_selector('[data-testid="lan-bind-state"]')
            wait_for_layout(page)
            card = page.query_selector('[data-testid="st-access"]')
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
            _assert_no_text_overlap(page, card, ("access", theme, width))
            cb = card.bounding_box()
            for t in page.evaluate(_TEXT_BOXES, card):
                assert t["r"] <= cb["x"] + cb["width"] + 0.5, ("past the card", t["t"], width)
            title = page.query_selector('[data-testid="st-access"] h3').bounding_box()
            switch = page.query_selector('[data-testid="st-access-switch"] + .k-switch__track')
            sw = switch.bounding_box()
            assert title["x"] + title["width"] <= sw["x"] + 1, ("title under switch", width)
            # The title text itself must fit its box (a nowrap title overflows without moving
            # its box, so the box check above alone passes while the last letter hides).
            assert page.evaluate(
                "(() => { const h = document.querySelector('[data-testid=\"st-access\"] h3');"
                " return h.scrollWidth <= h.clientWidth + 1; })()") is True, (
                "title clipped", width)
            status = page.inner_text('[data-testid="lan-bind-state"]')
            assert status.count("Takes effect after Kestrel restarts.") == 1
            card.screenshot(path=str(_SHOTS / f"access-{theme}-{width}.png"))
        finally:
            ctx.close()
            browser.close()


# ---------------------------------- the MCP card after a failed start turned it off (#130)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1366, 390])
def test_the_mcp_card_turned_off_sentence_sits_clear_of_everything(monkeypatch, theme, width):
    import asyncio

    from playwright.sync_api import sync_playwright
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Setting
    from kestrel.services.setting_overrides import MCP_TURNED_OFF_KEY
    from kestrel.web.app import mcp_turned_off_sentence
    from kestrel.web.serve import running_server

    migrate.run_migrations()
    sentence = mcp_turned_off_sentence(
        "a part the assistant connection needs is missing from this install; "
        "the details are in the log")

    async def seed():
        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            s.add(Setting(key="mcp.enabled", value=False))
            s.add(Setting(key=MCP_TURNED_OFF_KEY, value=sentence))
            await s.commit()
        await engine.dispose()

    asyncio.run(seed())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
        page = ctx.new_page()
        try:
            page.goto(f"{base}/settings#privacy")
            page.wait_for_selector('[data-testid="mcp-turned-off"]')
            wait_for_layout(page)
            card = page.query_selector('[data-testid="st-mcp"]')
            assert page.inner_text('[data-testid="mcp-turned-off"]') == sentence
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
            _assert_no_text_overlap(page, card, ("mcp_off", theme, width))
            cb = card.bounding_box()
            for t in page.evaluate(_TEXT_BOXES, card):
                assert t["r"] <= cb["x"] + cb["width"] + 0.5, ("past the card", t["t"], width)
            card.screenshot(path=str(_SHOTS / f"mcp-turned-off-{theme}-{width}.png"))
        finally:
            ctx.close()
            browser.close()


# ------------------------------------ "Make a new key" sits where it is found (D-UI-267)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1680, 390])
def test_make_a_new_key_is_visible_without_show_details_and_asks_first(monkeypatch, theme, width):
    """D-UI-267: the button is visible whenever access is on, next to the key it replaces,
    without opening Show details; making a new one still asks first and still signs out every
    device that used the old key; access off hides it again."""
    import httpx
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.web import auth
    from kestrel.web.serve import running_server

    monkeypatch.setattr(auth, "lan_host_ip", lambda: "192.168.1.20")
    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        httpx.post(f"{base}/settings/privacy/access", data={"on": "1", "ack": "on"})
        browser = launch_sync(p)
        ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
        page = ctx.new_page()
        try:
            page.goto(f"{base}/settings#privacy")
            page.wait_for_selector('[data-testid="st-access"]')
            wait_for_layout(page)
            btn = page.query_selector('[data-testid="rotate-open"]')
            assert btn is not None and btn.is_visible(), (theme, width)
            det = page.query_selector('[data-testid="st-access"] details')
            assert det.get_attribute("open") is None
            assert det.query_selector("button") is None
            old_join = page.get_attribute('[data-testid="copy-join-url"]', "data-st-copy")
            assert "key=" in old_join
            btn.click()
            page.wait_for_selector('#st-rotate-dialog.is-open')
            assert page.get_attribute('[data-testid="copy-join-url"]', "data-st-copy") == old_join
            assert page.is_disabled('#st-rotate-go')
            page.check('[data-testid="rotate-ack"]')
            assert not page.is_disabled('#st-rotate-go')
            page.screenshot(path=str(_SHOTS / f"rotate-confirm-{theme}-{width}.png"))
            page.click('[data-testid="rotate-secret"]')
            page.wait_for_selector('[data-testid="lan-bind-note"]')
            assert "New key made" in page.inner_text('[data-testid="lan-bind-note"]')
            new_join = page.get_attribute('[data-testid="copy-join-url"]', "data-st-copy")
            assert new_join and new_join != old_join and "key=" in new_join
            card = page.query_selector('[data-testid="st-access"]')
            card.screenshot(path=str(_SHOTS / f"rotate-{theme}-{width}.png"))
            page.click('[data-testid="lan-bind-off"]')
            page.wait_for_function(
                "() => document.querySelector('[data-testid=\"lan-bind-state\"]')"
                ".textContent.startsWith('Off.')")
            assert page.inner_text('[data-testid="lan-bind-state"]').startswith("Off.")
            assert page.query_selector('[data-testid="rotate-open"]') is None
        finally:
            ctx.close()
            browser.close()


def test_make_a_new_key_press_gives_a_brief_state_and_reduced_motion_kills_it(monkeypatch):
    """AGENTS.md motion rule: a button press gives a brief state change (a scale on :active
    with a transition), and the OS reduced-motion setting turns the transition off."""
    import httpx
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.web import auth
    from kestrel.web.serve import running_server

    monkeypatch.setattr(auth, "lan_host_ip", lambda: "192.168.1.20")
    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        httpx.post(f"{base}/settings/privacy/access", data={"on": "1", "ack": "on"})
        browser = launch_sync(p)
        try:
            for reduced in (False, True):
                ctx = browser.new_context(
                    viewport={"width": 1680, "height": 900}, color_scheme="light",
                    reduced_motion="reduce" if reduced else "no-preference")
                page = ctx.new_page()
                try:
                    page.goto(f"{base}/settings#privacy")
                    page.wait_for_selector('[data-testid="rotate-open"]')
                    wait_for_layout(page)
                    btn = page.query_selector('[data-testid="rotate-open"]')
                    dur = page.evaluate("b => getComputedStyle(b).transitionDuration", btn)
                    # The press state exists in both modes; reduced motion only kills the
                    # transition (the scale is applied instantly instead of over 0.1s).
                    assert (dur == "0s") == reduced, (reduced, dur)
                    box = btn.bounding_box()
                    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    page.mouse.down()
                    tr = page.evaluate("b => getComputedStyle(b).transform", btn)
                    page.mouse.up()
                    assert tr not in (None, ""), (reduced, tr)
                finally:
                    ctx.close()
        finally:
            browser.close()


# ------------------------------------------------- restore from a backup (issue #172)
# The Restore confirm used to close and restore nothing: the button was type="submit" and
# carried data-k-close, and kestrel-ui.js's close handler won the click and cancelled the
# submit, so the form never went out. These tests click the real button with a real backup:
# the request goes out, the reply renders in the Backups row, and the dialog closes only
# after it has landed (animated, or instant under reduced motion). Cancel never sends.

def _seed_org(name: str) -> None:
    """Insert an org row with plain sqlite. The test thread cannot use asyncio.run while the
    browser is open: Playwright's sync API keeps its event loop running in a greenlet on this
    same thread, so the thread-local running-loop flag is set for the whole test."""
    import sqlite3
    from datetime import UTC, datetime

    from kestrel import paths

    now = datetime.now(UTC).isoformat()
    con = sqlite3.connect(paths.db_path())
    try:
        con.execute(
            "insert into org (name, normalized_name, first_seen_at, last_seen_at)"
            " values (?, ?, ?, ?)",
            (name, name.lower(), now, now),
        )
        con.commit()
    finally:
        con.close()


def _org_names() -> set[str]:
    import sqlite3

    from kestrel import paths

    con = sqlite3.connect(paths.db_path())
    try:
        return {row[0] for row in con.execute("select normalized_name from org")}
    finally:
        con.close()


def _restore_page(live, tmp_path, *, reduced: bool = False):
    """A valid backup of one seeded org; the database then gains a second org, so only a
    real restore puts the original data back. The confirm is opened on the backup file.
    Returns (ctx, page, errors, posts)."""
    from kestrel.services.backup import create_backup

    _seed_org("Acme Robotics")
    archive = create_backup(tmp_path)
    _seed_org("Someone Else")  # after the backup, so a no-op restore is caught

    base, browser = live
    ctx = browser.new_context(
        viewport={"width": 1280, "height": 1000}, color_scheme="light",
        reduced_motion="reduce" if reduced else "no-preference")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    page.goto(f"{base}/settings#data")
    page.wait_for_selector('[data-testid="st-nav-data"]')
    wait_for_layout(page)  # section routed and settled
    page.set_input_files('#st-restore-file', str(archive))
    page.wait_for_selector('#st-restore-dialog[aria-hidden="false"]')
    wait_for_layout(page)  # the open animation is done, so the close is the only motion left
    return ctx, page, errors, posts


def _restore_posts(posts: list[str]) -> list[str]:
    return [u for u in posts if u.endswith("/settings/restore")]


def test_restore_click_sends_the_request_and_renders_the_reply(live, tmp_path):
    """Clicking Restore sends the upload, the reply renders in the Backups row, the dialog
    closes, and the database holds the backup's data (the later org is gone)."""
    ctx, page, errors, posts = _restore_page(live, tmp_path)
    try:
        assert not _restore_posts(posts)
        with page.expect_response(
                lambda r: r.request.method == "POST"
                and r.url.endswith("/settings/restore")) as info:
            page.click('[data-testid="st-restore-go"]')
        response = info.value
        assert response.status == 200
        assert "Restored from" in response.text()
        page.wait_for_selector('#st-restore-res [data-testid="st-restored"]')
        assert "Restored from" in page.inner_text('#st-restore-res [data-testid="st-restored"]')
        page.wait_for_selector('#st-restore-dialog[aria-hidden="true"]')
        assert len(_restore_posts(posts)) == 1, posts  # the one click, one send
        assert _org_names() == {"acme robotics"}, _org_names()
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize(("theme", "width"), [("light", 1280), ("dark", 1280), ("light", 390)])
def test_a_restore_of_a_damaged_backup_says_how_many_settings_were_left_out(
        live, tmp_path, theme, width):
    """The line under the restore names the count and stays inside the row (D-DATA-37403)."""
    from kestrel.services.backup import create_backup
    from tests.shot_dir import save_shot
    from tests.test_notice_owed_368 import _put

    _put("thresholds.apply", "a word")
    _put("thresholds.consider", [1])
    archive = create_backup(tmp_path)
    for key, value in (("thresholds.apply", 4.0), ("thresholds.consider", 3.0)):
        _put(key, value)  # this computer's own are sound
    base, browser = live
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    try:
        page.goto(f"{base}/settings#data")
        wait_for_layout(page)
        page.set_input_files("#st-restore-file", str(archive))
        page.wait_for_selector('#st-restore-dialog[aria-hidden="false"]')
        wait_for_layout(page)
        save_shot(page, f"restore-damaged-dialog-{theme}-{width}")
        page.click('[data-testid="st-restore-go"]')
        note = page.locator('#st-restore-res [data-testid="st-restored"]')
        note.wait_for()
        page.wait_for_selector('#st-restore-dialog[aria-hidden="true"]', state="attached")
        wait_for_layout(page)
        note.scroll_into_view_if_needed()
        assert ("2 settings had a value Kestrel cannot use and were left out."
                in " ".join(note.inner_text().split()))
        assert note.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        save_shot(page, f"restore-damaged-result-{theme}-{width}")
    finally:
        ctx.close()


def test_restore_cancel_closes_the_dialog_without_sending(live, tmp_path):
    ctx, page, errors, posts = _restore_page(live, tmp_path)
    try:
        page.click('[data-st-restore-cancel]')
        page.wait_for_selector('#st-restore-dialog[aria-hidden="true"]')
        wait_for_layout(page)
        assert not _restore_posts(posts), posts
        assert _org_names() == {"acme robotics", "someone else"}  # nothing was replaced
        assert not errors, errors
    finally:
        ctx.close()


# Samples the dialog's opacity on every animation frame, so a close that fades is caught
# frame by frame and a reduced-motion close (no in-between frames) fails on the same read.
_TRACE_CLOSE = """() => {
  const el = document.querySelector('#st-restore-dialog');
  window.__trace = [];
  const t0 = performance.now();
  const tick = () => {
    window.__trace.push({ o: parseFloat(getComputedStyle(el).opacity) });
    if (performance.now() - t0 < 4000) requestAnimationFrame(tick);
    else window.__traceDone = true;
  };
  window.__traceDone = false;
  requestAnimationFrame(tick);
}"""


def _click_restore_and_read_trace(page, posts):
    page.evaluate(_TRACE_CLOSE)
    page.click('[data-testid="st-restore-go"]')
    page.wait_for_function("() => window.__traceDone === true")
    trace = page.evaluate("() => window.__trace")
    assert page.get_attribute('#st-restore-dialog', 'aria-hidden') == "true"
    assert len(_restore_posts(posts)) == 1, posts
    return trace


def test_restore_dialog_closes_animated_after_the_reply(live, tmp_path):
    ctx, page, errors, posts = _restore_page(live, tmp_path)
    try:
        trace = _click_restore_and_read_trace(page, posts)
        between = [s for s in trace if 0 < s["o"] < 1]
        assert between, (
            f"the close after the restore did not animate (no in-between opacity): "
            f"{trace[:8]} ... {trace[-4:]}")
        assert not errors, errors
    finally:
        ctx.close()


def test_restore_dialog_close_is_instant_under_reduced_motion(live, tmp_path):
    ctx, page, errors, posts = _restore_page(live, tmp_path, reduced=True)
    try:
        trace = _click_restore_and_read_trace(page, posts)
        between = [s for s in trace if 0 < s["o"] < 1]
        assert not between, (
            f"reduced motion still animated the close: {trace[:8]} ... {trace[-4:]}")
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------------------------------ the key holder's view (#155)
_DISABLED_BOXES = """() => Array.from(
  document.querySelectorAll('button:disabled, .k-localonly__note'))
  .filter(e => e.offsetParent !== null).map(e => { const r = e.getBoundingClientRect();
    const g = e.closest('section, .panel, .k-card');
    return {t: (e.textContent || '').trim().slice(0, 24), l: r.left, r: r.right,
            tp: r.top, bt: r.bottom, g: g ? (g.id || g.className) : ''}; })"""


@pytest.fixture
def key_holder(monkeypatch):
    """A server with a published tunnel name, and a browser that reaches it under that name with
    the shared key in its cookie jar: to the app that is a key holder, not this computer."""
    from playwright.sync_api import sync_playwright

    from kestrel.db import migrate
    from kestrel.web import auth
    from kestrel.web.serve import running_server
    from tests.browser import _launch_kwargs

    monkeypatch.setenv("KESTREL_SERVER__PUBLIC_HOSTNAMES", '["keyholder.example.com"]')
    migrate.run_migrations()
    auth.set_cached_key("browser-test-key")
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = None
        for kwargs in _launch_kwargs():
            try:
                browser = p.chromium.launch(
                    headless=True, args=["--host-resolver-rules=MAP keyholder.example.com "
                                         "127.0.0.1"], **kwargs)
                break
            except Exception:  # noqa: BLE001 -- Playwright Error: this candidate is not installed
                continue
        assert browser is not None, "no browser could start"
        port = base.rsplit(":", 1)[1]
        yield f"http://keyholder.example.com:{port}", browser
        browser.close()
    auth.reset_cache()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 390])
def test_a_key_holder_sees_disabled_controls_and_the_sentence_without_overlap(
        key_holder, theme, width):
    base, browser = key_holder
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=theme)
    ctx.add_cookies([{"name": "kestrel_key", "value": "browser-test-key", "url": base + "/"}])
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        for path, selector in (("/settings/hosted", '[data-testid="local-only-fence"]'),
                               ("/backup", '[data-testid="local-only-download"]'),
                               ("/settings#data", '[data-testid="st-backup"][disabled]'),
                               ("/settings#scoring", '[data-testid="local-only-download"]')):
            page.goto(base + path)
            page.wait_for_selector(selector, state="attached")
            wait_for_layout(page)
            # /settings/hosted is the legacy panel: its inline 24rem key box already overflows a
            # 390 px window by 2 px for this computer too, so only the other pages are held to it.
            fits = path == "/settings/hosted" or page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth")
            assert fits is True, path
            notes = page.evaluate("Array.from(document.querySelectorAll("
                                  "'[data-testid=local-only-note]')).map(e => e.innerText.trim())")
            assert set(notes) <= {"Only this computer can change this.",
                                  "Only this computer can download this."}, (path, notes)
            lines = [page.evaluate(_LINES, el)
                     for el in page.query_selector_all(".k-btn:disabled, .btn:disabled")
                     if el.is_visible()]
            assert max(lines, default=0) <= 2, (path, lines)
            boxes = [b for b in page.evaluate(_DISABLED_BOXES) if b["r"] > b["l"]]
            clashes = [(a["t"], b["t"]) for i, a in enumerate(boxes) for b in boxes[i + 1:]
                       if a["g"] == b["g"] and _overlaps(a, b)]  # controls of one card
            assert clashes == [], (path, clashes, theme, width)
        assert not errors, errors
    finally:
        ctx.close()



# ---- #174 batch D: a refused backup's toast carries its code (DAT-002)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 1280])
def test_a_refused_backup_toast_shows_its_code_under_the_sentence(live, theme, width,
                                                                  monkeypatch):
    from playwright.sync_api import expect

    from kestrel.services import backup as bs
    from tests.error_code_layout import assert_code_under, shot

    def refuse(*_a, **_k):
        raise bs.DatabaseRefused("link")

    monkeypatch.setattr(bs, "create_backup_to_temp", refuse)
    ctx, page, errors = _page(live, theme, width, "#data")
    try:
        page.click('[data-testid="st-backup"]')
        toast = page.locator(".k-toast", has_text="Could not make the backup.")
        expect(toast.locator('[data-testid="toast-code"]')).to_have_text("Code DAT-002")
        wait_for_layout(page)
        assert_code_under(page, ".k-toast > span", "DAT-002")
        shot(page, f"settings-backup-dat002-{theme}-{width}")
        assert not errors
    finally:
        ctx.close()


def test_a_failure_toast_shows_a_code_only_in_a_codes_shape(live):
    ctx, page, errors = _page(live, "light", 1280)
    try:
        shown = page.evaluate("""() => ['DAT-002', 'DAT-002<b>', 'x', ''].map(c => {
          const t = window.KUI.toast('Something went wrong.', {code: c});
          const el = t.el.querySelector('[data-testid="toast-code"]');
          t.dismiss();
          return el ? el.textContent : null; })""")
        assert shown == ["Code DAT-002", None, None, None]
        assert not errors
    finally:
        ctx.close()


# ---- #174 batch D: an import refusal shows its code under the sentence (IMP-009, IMP-010)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 1280])
def test_import_refusals_show_their_codes_under_the_sentence(live, theme, width, monkeypatch,
                                                             tmp_path):
    from playwright.sync_api import expect

    from kestrel.services import xlsx_text
    from tests.error_code_layout import assert_code_under, shot

    def refuse(_data):
        raise xlsx_text.SpreadsheetError("Kestrel could not read this spreadsheet.")

    monkeypatch.setattr(xlsx_text, "looks_like_xlsx", lambda _data: True)
    monkeypatch.setattr(xlsx_text, "to_csv", refuse)
    sheet = tmp_path / "apps.xlsx"
    sheet.write_bytes(b"PK")
    contacts = tmp_path / "c.csv"
    contacts.write_text("just,some\nother,columns\n", encoding="utf-8")
    ctx, page, errors = _page(live, theme, width, "#applied")
    try:
        page.wait_for_selector('[data-testid="st-imp-file"]', state="attached")
        page.set_input_files('[data-testid="st-imp-file"]', str(sheet))
        problem = page.locator('[data-testid="st-imp-error"]')
        expect(problem.locator('[data-testid="error-code"]')).to_have_text("Code IMP-009")
        problem.scroll_into_view_if_needed()
        wait_for_layout(page)
        assert_code_under(page, '[data-testid="st-imp-error"]', "IMP-009")
        shot(page, f"settings-import-imp009-{theme}-{width}")
        page.wait_for_selector('[data-testid="st-ct-file"]', state="attached")
        page.set_input_files('[data-testid="st-ct-file"]', str(contacts))
        problem = page.locator('[data-testid="st-ct-error"]')
        expect(problem.locator('[data-testid="error-code"]')).to_have_text("Code IMP-010")
        problem.scroll_into_view_if_needed()
        wait_for_layout(page)
        assert_code_under(page, '[data-testid="st-ct-error"]', "IMP-010")
        shot(page, f"settings-contacts-imp010-{theme}-{width}")
        assert not errors
    finally:
        ctx.close()


# ---- #174 batch D4: a failure notice shows its code under the sentence (DAT-003)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 1280])
def test_a_failure_notice_shows_its_code_under_the_sentence(live, theme, width):
    from playwright.sync_api import expect

    from tests.error_code_layout import assert_code_under, shot

    base, browser = live
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        for path, name in (("/settings?msg=reset_busy", "settings"),
                           ("/pursuits?msg=reset_busy", "pursuits")):
            page.goto(base + path)
            note = page.locator('[data-testid="flash"]').first
            expect(note.locator('[data-testid="error-code"]')).to_have_text("Code DAT-003")
            wait_for_layout(page)
            assert_code_under(page, '[data-testid="flash"]', "DAT-003")
            shot(page, f"{name}-flash-dat003-{theme}-{width}")
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1280])
def test_the_resume_page_limit_row_fits_saves_and_refuses_without_overflow(live, theme, width):
    """D-DOC-972: the Documents card in Preferences holds the Resume page limit. It sits inside its
    card with the help text and the box clear of each other at a phone width and a desktop width,
    a good number saves with a message, a bad one shows its sentence under the box and keeps the
    value in use, and the page never scrolls sideways."""
    ctx, page, errors = _page(live, theme, width, "#preferences")
    try:
        page.wait_for_selector('#st-sec-preferences:not([hidden]) [data-testid="st-page-limit"]')
        wait_for_layout(page)
        card = '[data-testid="st-page-limit"]'
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        inside = page.evaluate("""sel => {
          const c = document.querySelector(sel).getBoundingClientRect();
          return Array.from(document.querySelectorAll(sel + ' .st-row__t, ' + sel + ' input'))
            .every(e => { const b = e.getBoundingClientRect();
              return b.left >= c.left - 1 && b.right <= c.right + 1; });
        }""", card)
        assert inside is True
        for el in page.query_selector_all(f"{card} .st-head h3, {card} .st-row__t b"):
            assert page.evaluate(_LINES, el) <= 1, el.inner_text()
        for group in page.query_selector_all(f"{card} .st-row"):
            kids = page.evaluate(_KIDS, group)
            for i, a in enumerate(kids):
                for b in kids[i + 1:]:
                    assert not _overlaps(a, b), (a, b, theme, width)
        box = '[data-testid="st-page-limit-input"]'
        assert page.input_value(box) == "2"
        page.fill(box, "4")
        page.press(box, "Tab")
        page.wait_for_selector('.k-toast:has-text("Resume page limit set to 4.")')
        assert page.input_value(box) == "4"
        page.fill(box, "6")
        page.press(box, "Tab")
        page.wait_for_selector('[data-testid="st-page-limit-error"]')
        assert "Resume page limit must be a whole number from 1 to 5." in page.inner_text(
            '[data-testid="st-page-limit-error"]')
        assert page.input_value(box) == "4"  # the value still in use
        wait_for_layout(page)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        for el in page.query_selector_all(f"{card} .st-err"):
            assert el.is_visible()
            b = page.evaluate("el => { const r = el.getBoundingClientRect(); "
                              "return [r.left, r.right]; }", el)
            assert b[0] >= 0 and b[1] <= width
        assert not errors, errors
    finally:
        ctx.close()


def test_the_settings_list_scrolls_away_with_the_page_in_a_wide_short_window(live):
    """Settings was not meant to gain a sticky list: a shared page-wrapper change must not turn
    on the `position: sticky` that the stylesheet declares for it."""
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.set_viewport_size({"width": 1680, "height": 600})
        wait_for_layout(page)
        room = page.evaluate("document.documentElement.scrollHeight - innerHeight")
        assert room > 900, room
        page.evaluate("window.scrollTo(0, 700)")
        page.wait_for_function("window.scrollY >= 700")
        top = page.evaluate("document.querySelector('.st-list').getBoundingClientRect().top")
        assert top < 0, top
        assert not errors, errors
    finally:
        ctx.close()
