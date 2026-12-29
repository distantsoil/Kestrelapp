"""The Role page in a real browser (UI overhaul parity check against the locked mockup,
the locked design mockup (kept privately)). Light and dark at 1280 and 1680: no overlap, no
wrapped titles or buttons, no sideways scroll, the decision column beside the evaluation when wide
and under it when narrow; then the interactions the mockup demos.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest

from tests import role_seed
from tests.browser import (
    LINES_JS,
    TIMER_PROBE_JS,
    assert_page_remounts_clean,
    default_timeout_ms,
    launch_sync,
    wait_for_layout,
)
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_LINES = LINES_JS
_BOXES = """sel => Array.from(document.querySelectorAll(sel)).filter(e => e.offsetParent !== null)
  .map(e => { const b = e.getBoundingClientRect();
    return {t: (e.textContent || '').trim().slice(0, 30), l: b.left, r: b.right, tp: b.top,
            bt: b.bottom}; })"""


def _overlaps(a, b) -> bool:
    return (
        a["l"] < b["r"] - 1
        and b["l"] < a["r"] - 1
        and a["tp"] < b["bt"] - 1
        and b["tp"] < a["bt"] - 1
    )


@pytest.fixture
def live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.pipeline import profile as profile_mod
    from kestrel.web.serve import running_server

    real = profile_mod.load_profile

    def fake(track):
        base = real(track)
        if track == "employment":
            return SimpleNamespace(
                employment_terms=SimpleNamespace(comp_floor_usd=100000, comp_target_usd=125000)
            )
        return base

    monkeypatch.setattr(profile_mod, "load_profile", fake)
    ids = asyncio.run(role_seed.seed_async())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


def _page(live, theme: str, width: int, path: str = ""):
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base}/opportunities/{ids['strong']}{path}")
    page.wait_for_selector("#rl-body")
    wait_for_layout(page)
    return ctx, page, errors


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
def test_no_overlap_no_wrapping_no_sideways_scroll(live, theme, width):
    ctx, page, errors = _page(live, theme, width)
    try:
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        assert (
            page.evaluate(
                "document.querySelector('.k-main, main').scrollWidth <= "
                "document.querySelector('.k-main, main').clientWidth + 1"
            )
            is True
        )
        for sel in (
            "h1",
            ".rl-tabs a",
            ".rl-side .k-btn:not(.rl-lock)",
            ".rl-postbtn",
            ".k-pill",
            ".rl-pn .k-btn",
            ".rl-wchip",
            ".rl-fbrow .k-btn",
            ".rl-btns .k-btn",
        ):
            for el in page.query_selector_all(sel):
                if el.is_visible():
                    assert page.evaluate(_LINES, el) <= 1, (sel, theme, width, el.inner_text()[:40])
        for container in (
            ".rl-row2",
            ".rl-fbrow",
            ".rl-trio",
            ".rl-tabs",
            ".rl-crumbrow",
            ".k-scene__title",
        ):
            for group in page.query_selector_all(container):
                if not group.is_visible():
                    continue
                kids = page.evaluate(
                    """el => Array.from(el.children).filter(e => e.offsetParent !== null)
                      .map(e => { const b = e.getBoundingClientRect();
                        return {t: (e.textContent || '').trim().slice(0, 30), l: b.left,
                                r: b.right, tp: b.top, bt: b.bottom}; })""",
                    group,
                )
                for i, a in enumerate(kids):
                    for b in kids[i + 1 :]:
                        if container == ".rl-tabs" and "" in (a["t"], b["t"]):  # the ink
                            continue
                        assert not _overlaps(a, b), (container, a, b, theme, width)
        # Parity: the decision column is beside the evaluation when wide, under it when the main
        # column is 1300px or less (the mockup's container rule); the band stays in the column.
        main = page.evaluate(_BOXES, ".rl-main")[0]
        side = page.evaluate(_BOXES, ".rl-side")[0]
        if width >= 1680:
            assert side["l"] >= main["r"] - 1 and abs(side["tp"] - main["tp"]) <= 4, (side, main)
        else:
            assert side["tp"] >= main["bt"] - 1, (side, main)
        # The three cards above the wheel sit in one row wide, two rows narrow; no card is cut.
        trio = page.evaluate(_BOXES, ".rl-trio > *")
        assert len({round(b["tp"]) for b in trio}) == (1 if width >= 1680 else 2), trio
        crumb, h1 = page.evaluate(_BOXES, ".rl-crumb")[0], page.evaluate(_BOXES, "h1")[0]
        assert 0 <= h1["tp"] - crumb["bt"] <= 24, (crumb, h1)
        assert not page.query_selector("#announcement-slot")
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("path", ["/posting", "/organization", "/documents", "/history"])
def test_the_other_tabs_fit_and_have_their_own_urls(live, path):
    ctx, page, errors = _page(live, "light", 1280, path)
    try:
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        assert page.locator("#rl-tabs a.is-on").get_attribute("data-tab") == path[1:]
        ink = page.evaluate("""() => { const t = document.querySelector('.rl-tabs__ink');
            const on = document.querySelector('.rl-tabs a.is-on');
            return Math.abs(t.getBoundingClientRect().left - on.getBoundingClientRect().left); }""")
        assert ink < 3
        assert not errors, errors
    finally:
        ctx.close()


def test_tabs_swap_in_place_push_the_url_and_the_underline_glides(live):
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.evaluate("window.__same = 1")
        page.get_by_test_id("tab-history").click()
        page.locator("#rl-histtab").wait_for()
        assert page.evaluate("window.__same") == 1
        assert page.url.endswith("/history")
        # The click starts the underline's glide (role.js placeInk(false)) and htmx:load, after
        # the settle delay, places it exactly (placeInk(true)). The new pane exists before that
        # event, so a read the moment it appears could catch the glide mid-way (228 px off in
        # the #319 merge run on 2026-12-09). Wait for it to land; it must still land within 3 px.
        off = """() => Math.abs(document.querySelector('.rl-tabs__ink')
            .getBoundingClientRect().left - document.querySelector('.rl-tabs a.is-on')
            .getBoundingClientRect().left)"""
        page.wait_for_function(f"({off})() < 3")
        assert page.evaluate(off) < 3
        page.get_by_test_id("tab-evaluation").click()
        page.locator("#rl-tab-evaluation").wait_for()
        assert page.url.endswith(f"/opportunities/{live[2]['strong']}")
        assert not errors, errors
    finally:
        ctx.close()


def test_shortlist_unlocks_prepare_in_place_and_the_second_click_undoes_it(live):
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.evaluate("window.__same = 1")
        assert page.locator(".rl-lock").count() == 3
        page.locator(".rl-lock").first.hover()
        assert "Available once you shortlist" in page.locator(".rl-lock .rl-tip").first.inner_text()
        page.get_by_test_id("add-to-list").click()
        page.get_by_test_id("on-my-list").wait_for()
        assert page.locator(".rl-lock").count() == 0 and page.evaluate("window.__same") == 1
        toast = page.locator(".k-toast")
        toast.wait_for()
        assert "switched on" in toast.inner_text()
        toast.get_by_role("button", name="Undo").click()
        page.get_by_test_id("add-to-list").wait_for()
        assert page.locator(".rl-lock").count() == 3
        page.get_by_test_id("add-to-list").click()
        page.get_by_test_id("on-my-list").wait_for()
        page.get_by_test_id("on-my-list").click()
        page.get_by_test_id("add-to-list").wait_for()
        assert not errors, errors
    finally:
        ctx.close()


def test_i_applied_records_the_chosen_date_in_place_and_the_panel_then_shows_it(live):
    from datetime import date, timedelta

    past = (date.today() - timedelta(days=6)).isoformat()
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.get_by_test_id("add-to-list").click()
        page.get_by_test_id("on-my-list").wait_for()
        form = page.get_by_test_id("applied-form")
        form.wait_for()
        assert page.evaluate(_LINES, form.get_by_test_id("mark-applied").element_handle()) <= 1
        page.get_by_test_id("applied-on-date").fill(past)
        form.get_by_test_id("mark-applied").click()
        shown = page.get_by_test_id("applied-on")
        shown.wait_for()
        assert page.get_by_test_id("applied-form").count() == 0
        assert page.locator(".k-main, main").first.evaluate(
            "e => e.scrollWidth <= e.clientWidth + 1")
        assert not errors, errors
    finally:
        ctx.close()


def test_not_for_me_opens_inline_and_why_opens_the_help_card(live):
    ctx, page, errors = _page(live, "light", 1280)
    try:
        page.get_by_test_id("not-for-me").click()
        page.locator("#rl-nfr.is-on").wait_for()
        assert page.locator("#rl-nfr button[data-why]").count() == 4
        page.locator("[data-rl-nfm-close]").click()
        page.locator("#rl-nfr:not(.is-on)").wait_for()
        page.get_by_test_id("why-link").click()
        modal = page.locator("#rl-why")
        modal.wait_for(state="visible")
        mb = modal.bounding_box()
        assert abs((mb["y"] + mb["height"] / 2) - 500) < 80
        assert "Why are some actions greyed out?" in modal.inner_text()
        modal.get_by_role("button", name="Got it").click()
        modal.wait_for(state="hidden")
        assert not errors, errors
    finally:
        ctx.close()


def test_your_view_adjust_opens_and_saves_a_rating_with_undo(live):
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.get_by_test_id("view-adjust").click()
        page.locator("#rl-adj.is-on").wait_for()
        assert page.get_by_test_id("view-save").is_disabled()
        page.locator("#rl-pick button[data-n='4']").click()
        page.locator("#rl-nud .rl-nr").first.locator("[data-n='-1']").click()
        assert page.locator("#rl-nud .rl-nr").first.locator("b").inner_text() == "4.3"
        page.get_by_test_id("view-save").click()
        page.get_by_test_id("view-saved").wait_for()
        assert "Your rating is saved" in page.locator(".k-toast").inner_text()
        page.locator(".k-toast").get_by_role("button", name="Undo").click()
        page.get_by_test_id("view-yes").wait_for()
        assert not errors, errors
    finally:
        ctx.close()


def test_match_map_focuses_a_group_and_a_click_elsewhere_clears_it(live):
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.locator(".rl-wchip[data-f='gap']").click()
        page.locator(".rl-main.is-focus").wait_for()
        assert page.locator(".rl-fl.is-hit").count() == 2
        assert page.locator(".rl-wseg.is-hit").count() == 2
        assert "not met" in page.locator("#rl-wfocus").inner_text()
        page.locator(".rl-dsum").first.click()
        page.locator(".rl-main:not(.is-focus)").wait_for()
        page.locator(".rl-wseg").first.dispatch_event("click")
        page.locator(".rl-main.is-focus").wait_for()
        assert not errors, errors
    finally:
        ctx.close()


def test_add_a_story_flies_up_from_the_bottom_and_saves(live):
    ctx, page, errors = _page(live, "light", 1280)
    try:
        page.locator("a[data-rl-story]").first.click()
        sheet = page.locator("#rl-story")
        sheet.wait_for(state="visible")
        wait_for_layout(page)
        box = sheet.bounding_box()
        assert box["y"] + box["height"] >= 990  # anchored to the bottom of the window
        assert "Kestrel only knows what you write down" in sheet.inner_text()
        assert page.get_by_test_id("story-for").inner_text() != ""
        for label in ("What was the situation?", "What did you do?", "What changed?"):
            assert label.lower() in sheet.inner_text().lower()
        sheet.locator("textarea").first.fill("Three sites reported differently.")
        sheet.get_by_role("button", name="Save", exact=True).click()
        page.locator(".k-toast").wait_for()
        assert "Story saved" in page.locator(".k-toast").inner_text()
        sheet.wait_for(state="hidden")
        assert not errors, errors
    finally:
        ctx.close()


def test_documents_open_as_a_scaled_page_and_previous_next_slide_the_body(live):
    ctx, page, errors = _page(live, "light", 1280)
    try:
        page.get_by_test_id("doc-open").click()
        pv = page.locator("#rl-preview")
        pv.wait_for(state="visible")
        wait_for_layout(page)
        frame = pv.locator(".rl-pvframe").bounding_box()
        paper = pv.locator("[data-rl-page]").bounding_box()
        assert (
            frame["width"] <= 816 and abs(frame["width"] - paper["width"]) < 2
        )  # scaled, not reflowed
        assert (
            pv.get_by_test_id("doc-download").is_visible()
            and pv.get_by_test_id("doc-edit").is_visible()
        )
        page.keyboard.press("Escape")
        pv.wait_for(state="hidden")
        page.evaluate("window.__same = 1")
        page.get_by_test_id("rl-next").click()
        page.wait_for_function(f"location.pathname.endsWith('/{live[2]['second']}')")
        page.wait_for_selector("h1:has-text('Process Improvement Lead')")
        assert page.evaluate("window.__same") == 1
        assert "2 of 4" in page.get_by_test_id("rl-pos").inner_text()
        assert "Process Improvement Lead" in page.title()
        page.get_by_test_id("rl-prev").click()
        page.wait_for_selector("h1:has-text('Senior Operations Analyst')")
        assert not errors, errors
    finally:
        ctx.close()


def test_more_menu_and_deeper_read_ask_first(live):
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.get_by_test_id("more").click()
        menu = page.locator(".rl-menu")
        menu.wait_for(state="visible")
        for word in ("Deeper read", "Archive", "Copy link", "Score again"):
            assert word in menu.inner_text()
        page.get_by_test_id("escalate").click()
        dlg = page.locator("#rl-deeper")
        dlg.wait_for(state="visible")
        assert "Nothing is sent until you press Send" in dlg.inner_text()
        assert "Show exactly what is sent" in dlg.inner_text()
        dlg.get_by_role("button", name="Cancel").click()
        dlg.wait_for(state="hidden")
        assert not errors, errors
    finally:
        ctx.close()


def test_the_page_mounts_unmounts_and_mounts_again_with_one_set_of_everything(live):
    """The page lifecycle (D-UI-210): the Role page unmounted and mounted again in place starts
    exactly what it started on the document load (the dialog observer included) and leaves no
    timer or observer behind. After it, one click on a match-map chip focuses its group and stays
    focused (a doubled listener toggles it on and off in the same click), and the tab and
    Previous/Next history htmx writes still work: a tab pushes its URL and Back returns."""
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": 1680, "height": 1000}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(TIMER_PROBE_JS)
    try:
        page.goto(f"{base}/opportunities/{ids['strong']}")
        page.wait_for_selector("#rl-body")
        wait_for_layout(page)
        first = assert_page_remounts_clean(page, "role", "role.js", settle_ms=600)
        assert first["observers"] == 1 and first["timers"] == 0, first
        page.locator(".rl-wchip[data-f='gap']").click()
        page.locator(".rl-main.is-focus").wait_for()
        assert page.locator(".rl-fl.is-hit").count() == 2
        page.keyboard.press("Escape")
        page.locator(".rl-main:not(.is-focus)").wait_for()
        # The history a tab writes is htmx's, and the page's own listeners leave it alone.
        before = page.evaluate("history.length")
        page.get_by_test_id("tab-history").click()
        page.locator("#rl-histtab").wait_for()
        assert page.url.endswith("/history")
        assert page.evaluate("history.length") == before + 1
        page.go_back()
        page.wait_for_function("() => !location.pathname.endsWith('/history')")
        # Back put htmx's saved body in place, a new dialog host: the page watches that one, and
        # still holds the one observer it started with.
        page.wait_for_function("KUI.page._stats().observers === 1")
        assert page.evaluate("KUI.page._stats().listeners") == first["listeners"]
        # A dialog an action loads is opened by the observer, once.
        page.get_by_test_id("more").click()
        page.get_by_test_id("escalate").click()
        page.locator("#rl-deeper").wait_for(state="visible")
        # Unmounted, the observer is gone: a dialog dropped into the host stays closed.
        page.evaluate("KUI.page.unmount()")
        page.evaluate("document.querySelector('#rl-dialog').innerHTML = "
                      "'<div class=\"k-modal\" id=\"g2-late\" hidden></div>'")
        page.wait_for_timeout(300)
        assert page.evaluate("document.querySelector('#g2-late').classList.contains('is-open')") \
            is False
        assert errors == []
    finally:
        ctx.close()


def test_a_tab_change_fades_the_new_pane_in_without_a_flash(live):
    """Owner, 2026-10-30: a "flash and flicker" on a tab change. The fade started after htmx's
    settle delay, so the new pane was drawn at full strength for a frame or two, dropped to
    nothing, then faded in. Sampled every frame: the new content starts faint and only rises."""
    ctx, page, errors = _page(live, "light", 1400)
    try:
        for tab in ("posting", "organization", "evaluation"):
            # 90 frames counted from the swap, never from the press: the request takes as long as
            # it takes.
            page.evaluate("""() => { window.__f = []; window.__done = false;
              const pane = document.getElementById('rl-pane');
              const first = pane.firstElementChild;
              const tick = () => { const c = pane.firstElementChild;
                if (c !== first) window.__f.push(+getComputedStyle(c).opacity
                                                 * +getComputedStyle(pane).opacity);
                if (window.__f.length < 90) requestAnimationFrame(tick);
                else window.__done = true; };
              requestAnimationFrame(tick); }""")
            page.click(f'#rl-tabs a[data-tab="{tab}"]')
            page.wait_for_function("window.__done === true")
            seen = page.evaluate("window.__f")
            assert seen and seen[0] < 0.5, (tab, seen[:6])
            rising = all(b >= a - 0.01 for a, b in zip(seen, seen[1:], strict=False))
            assert rising, (tab, seen[:12])
        assert not errors, errors
    finally:
        ctx.close()


_CHIP = """() => { const b = document.querySelector('[data-testid="on-my-list"]');
  const t = b.querySelector('.rl-done-t'); const cs = getComputedStyle(b);
  const br = b.getBoundingClientRect(); const row = b.parentElement.getBoundingClientRect();
  const inner = br.right - parseFloat(cs.paddingRight) - parseFloat(cs.borderRightWidth);
  const out = {title: b.title, btn: [br.left, br.right], row: [row.left, row.right], inner: inner};
  if (t) { const r = t.getBoundingClientRect();
    Object.assign(out, {span: [r.left, r.right], top: r.top, h: r.height, text: t.textContent,
      ell: getComputedStyle(t).textOverflow, cut: t.scrollWidth > t.clientWidth}); }
  return out; }"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1000, 1280, 1680])
@pytest.mark.parametrize("status", ["applied", "interviewing", "offer", "rejected"])
def test_the_on_my_list_chip_never_cuts_a_letter(live, theme, width, status):
    """Issue #57: "On my shortlist · Interviewing" was cut mid-letter with no ellipsis, because the
    button is a flex box and an ellipsis never applies to a flex box's bare text. The label now
    fits or ends in an ellipsis inside the button, on one line, with the full label as its title."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.base import utcnow_iso
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Pursuit

    _, _, ids = live

    async def put():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                from sqlalchemy import delete

                await s.execute(delete(Pursuit).where(Pursuit.opportunity_id == ids["strong"]))
                s.add(Pursuit(opportunity_id=ids["strong"], track="employment", status=status,
                              applied_at=utcnow_iso(), last_activity_at=utcnow_iso()))
                await s.commit()
        finally:
            await engine.dispose()

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:  # Playwright's sync API holds this thread's event loop
        pool.submit(asyncio.run, put()).result()
    ctx, page, errors = _page(live, theme, width)
    try:
        c = page.evaluate(_CHIP)
        assert "span" in c, ("the label has no span of its own", c)
        assert c["title"] == c["text"] and c["text"].startswith("On my shortlist · "), c
        assert c["ell"] == "ellipsis", c
        assert c["span"][1] <= c["inner"] + 1, ("label runs past the button", c, theme, width)
        assert c["btn"][1] <= c["row"][1] + 1, ("button runs past its row", c)
        assert c["h"] <= 24, ("label wrapped", c)
        if status == "interviewing" and width == 1680:  # the narrow side column: it must shorten
            assert c["cut"], ("expected the ellipsis to show", c)
        assert not errors, errors
    finally:
        ctx.close()


def test_a_lead_chip_in_the_stacked_row_ends_in_an_ellipsis_too(live):
    """The consulting row stacks (.rl-row2.is-stack) and reads "In my leads · <column>"."""
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.base import utcnow_iso
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Pursuit

    base, browser, ids = live

    async def put():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                s.add(Pursuit(opportunity_id=ids["lead"], track="consulting",
                              status="proposal_sent", applied_at=utcnow_iso(),
                              last_activity_at=utcnow_iso()))
                await s.commit()
        finally:
            await engine.dispose()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, put()).result()
    ctx = browser.new_context(viewport={"width": 1680, "height": 1000})
    page = ctx.new_page()
    try:
        page.goto(f"{base}/opportunities/{ids['lead']}")
        page.wait_for_selector("#rl-body")
        wait_for_layout(page)
        c = page.evaluate(_CHIP)
        assert "span" in c and c["text"].startswith("In my leads · "), c
        assert c["span"][1] <= c["inner"] + 1 and c["h"] <= 24, c
    finally:
        ctx.close()


def test_i_applied_on_a_role_never_shortlisted_with_quick_pick_undo_and_edit_date(live):
    """#129: Yesterday fills the date and moves the follow-up with it; applying creates the
    application; Edit date changes the dates; Undo puts the role back to not shortlisted."""
    from datetime import date, timedelta

    from kestrel.services.pursuit_board import FOLLOW_UP_DAYS

    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.get_by_test_id("applied-form").wait_for()
        assert page.get_by_test_id("add-to-list").count() == 1  # never shortlisted
        # D-TEST-582: the dates come from the server's clock, as the page rendered them, never
        # from this test's own date.today(), which can name another day around midnight.
        today = date.fromisoformat(page.get_by_test_id("applied-on-date").input_value())
        yesterday = page.get_by_test_id("pick-yesterday").get_attribute("data-oa-pick")
        assert yesterday == (today - timedelta(days=1)).isoformat()
        page.get_by_test_id("pick-yesterday").click()
        assert page.get_by_test_id("applied-on-date").input_value() == yesterday
        follow = (date.fromisoformat(yesterday) + timedelta(days=FOLLOW_UP_DAYS)).isoformat()
        assert page.get_by_test_id("applied-follow-date").input_value() == follow
        page.get_by_test_id("mark-applied").click()
        page.get_by_test_id("applied-on").wait_for()
        assert page.get_by_test_id("on-my-list").count() == 1
        page.get_by_test_id("applied-edit-open").click()
        page.get_by_test_id("applied-edit-form").wait_for(state="visible")
        three_ago = (today - timedelta(days=3)).isoformat()
        page.get_by_test_id("applied-edit-date").fill(three_ago)
        page.get_by_test_id("applied-edit-save").click()
        page.get_by_test_id("applied-follow").wait_for()
        page.get_by_test_id("applied-undo").click()
        page.get_by_test_id("add-to-list").wait_for()
        page.get_by_test_id("applied-form").wait_for()
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------------- issue 170: basis and corrections on the rows
SHOTS = (
    __import__("pathlib").Path(__file__).resolve().parents[1]
    / "the locked design mockup (kept privately)/role-match/built"
)
_PROCESS = "Process improvement across distribution centers"
_SIX = "Six Sigma Green Belt preferred"


def _shot(page, name: str) -> None:
    if os.environ.get("KESTREL_SHOTS") == "1":
        SHOTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=False)


def _no_overlap_in_match(page, label: str) -> None:
    """The overlap check for the match area: no two text parts of a row meet, no row meets the
    next, and nothing in the area scrolls sideways or is clipped by its own box."""
    boxes = page.evaluate(
        """() => Array.from(document.querySelectorAll('#rl-match .rl-mrow'))
          .filter(r => r.offsetParent).map(r => ({
            row: r.getBoundingClientRect().toJSON(),
            parts: Array.from(r.querySelectorAll(
              ':scope > .rl-mbody > :is(.rl-mt, .rl-dsm, .rl-mmeta, .rl-mquick)'))
              .filter(e => e.offsetParent).map(e => e.getBoundingClientRect().toJSON()),
            wide: r.scrollWidth > r.clientWidth + 1,
          }))"""
    )
    def conv(b):
        return {"l": b["left"], "r": b["right"], "tp": b["top"], "bt": b["bottom"]}

    for b in boxes:
        assert not b["wide"], (label, "a row scrolls sideways")
        parts = [conv(p) for p in b["parts"]]
        for i, a in enumerate(parts):
            for c in parts[i + 1 :]:
                assert not _overlaps(a, c), (label, a, c)
    rows = [conv(b["row"]) for b in boxes]
    for i, a in enumerate(rows):
        for c in rows[i + 1 :]:
            assert not _overlaps(a, c), (label, "two rows overlap")


def _row(page, text):
    return page.locator(".rl-mrow", has_text=text).first


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1440, 1024])
def test_corrections_every_state_without_overlap(live, theme, width):
    ctx, page, errors = _page(live, theme, width)
    tag = f"{'narrow-' if width == 1024 else ''}{theme}"
    try:
        page.locator("#rl-match").scroll_into_view_if_needed()
        _no_overlap_in_match(page, "before")
        _shot(page, f"{tag}-before")
        # the basis: Inferred expands in place
        row = _row(page, _PROCESS)
        row.get_by_test_id("inferred-tag").click()
        page.wait_for_timeout(450)
        assert "No line in your resume or stories says this" in row.inner_text()
        _no_overlap_in_match(page, "basis")
        _shot(page, f"{tag}-inferred-open")
        # the pencil, by mouse: Not true of me, with the effect line
        row.get_by_test_id("match-pencil").click()
        row.get_by_test_id("pick-not_me").click()
        page.wait_for_timeout(450)
        assert "Moves to Not met on this role" in row.locator("[data-rl-effect]").inner_text()
        row.locator("[data-rl-note]").fill("I never ran carriers.")
        _no_overlap_in_match(page, "correcting")
        _shot(page, f"{tag}-correcting")
        # the story step on a gap
        six = _row(page, _SIX)
        six.get_by_test_id("match-done").click()
        page.wait_for_timeout(450)
        assert "Kestrel can only credit what you've written down" in six.inner_text()
        assert six.get_by_test_id("match-save").is_disabled()
        six.locator("[data-rl-story-pick]").first.click()
        _no_overlap_in_match(page, "proof")
        _shot(page, f"{tag}-proof")
        six.get_by_test_id("match-save").click()
        page.locator(".k-toast", has_text="Saved. Now met").wait_for()
        page.wait_for_timeout(700)
        _no_overlap_in_match(page, "corrected")
        _shot(page, f"{tag}-corrected")
        # Evidence opens
        page.get_by_test_id("evidence-toggle").click()
        page.wait_for_timeout(450)
        assert page.get_by_test_id("evidence-row").first.is_visible()
        _no_overlap_in_match(page, "evidence")
        _shot(page, f"{tag}-evidence")
        assert not errors, errors
    finally:
        ctx.close()


def _scored_by_the_current_prompt(ids) -> None:
    """Every read scored by the current prompt with no corrections (D-SCORE-4, D-SCORE-5), so
    the strip opens exactly when a correction changes the role's block."""
    from sqlalchemy import update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Evaluation

    async def run():
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            for track, v in (("employment", "evaluate/v3"),
                             ("consulting", "evaluate_consulting/v3")):
                await s.execute(update(Evaluation).where(Evaluation.track == track)
                                .values(prompt_version=v, correction_ids=[]))
            await s.commit()
        await engine.dispose()

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:  # Playwright's sync API holds this thread's loop
        pool.submit(asyncio.run, run()).result()


@pytest.mark.parametrize("settle_ms", [0, 400])
def test_the_your_view_strip_opens_however_late_htmx_settles(live, settle_ms):
    """The strip arrives out of band and opens a frame after its swap. htmx's settle step puts
    the markup's own class back on an element with an id, so an open state applied before the
    settle was undone on a slow machine and the strip stayed hidden. A long settle delay makes
    that order certain: the strip must open anyway."""
    _scored_by_the_current_prompt(live[2])
    ctx, page, errors = _page(live, "light", 1280)
    try:
        page.evaluate("settle => { htmx.config.defaultSettleDelay = settle; }", settle_ms)
        page.locator("#rl-match").scroll_into_view_if_needed()
        six = _row(page, _SIX)
        six.get_by_test_id("match-done").click()
        six.locator("[data-rl-story-new]").wait_for(state="visible")
        wait_for_layout(page)
        six.locator("[data-rl-story-new]").click()
        sheet = page.locator("#rl-story")
        sheet.wait_for(state="visible")
        wait_for_layout(page)
        sheet.locator("textarea").first.fill("Led the green belt project at an invented depot.")
        sheet.get_by_role("button", name="Save", exact=True).click()
        page.locator(".k-toast", has_text="Saved. Now met").wait_for()
        page.wait_for_function("() => !document.querySelector('.htmx-settling')")
        wait_for_layout(page)  # the settle is over; what is left is the strip's final state
        page.get_by_test_id("corrections-strip").wait_for(state="visible")
        assert page.evaluate("document.getElementById('rl-cx').classList.contains('on')") is True
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("settle_ms", [0, 400])
def test_an_open_evidence_list_stays_open_after_a_correction_however_late_htmx_settles(
        live, settle_ms):
    """What was open in the matches is reopened after the swap; htmx's settle step puts the
    markup's closed class back, so reopening any earlier left the list closed."""
    _scored_by_the_current_prompt(live[2])
    ctx, page, errors = _page(live, "light", 1440)
    try:
        page.evaluate("settle => { htmx.config.defaultSettleDelay = settle; }", settle_ms)
        page.get_by_test_id("evidence-toggle").click()
        wait_for_layout(page)
        assert page.evaluate("document.getElementById('rl-evbody').classList.contains('on')")
        row = _row(page, _PROCESS)
        row.get_by_test_id("match-pencil").click()
        row.get_by_test_id("pick-not_me").click()
        row.get_by_test_id("match-save").click()
        page.locator(".k-toast", has_text="Saved. Now not met on this role.").wait_for()
        page.wait_for_function("() => !document.querySelector('.htmx-settling')")
        wait_for_layout(page)
        assert page.evaluate("document.getElementById('rl-evbody').classList.contains('on')")
        assert page.get_by_test_id("evidence-toggle").get_attribute("aria-expanded") == "true"
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 1024)])
def test_a_story_written_from_a_correction_does_not_queue_a_rescore_that_would_be_held(
    live, theme, width
):
    """The correction that follows the story changes the correction lines a queued online
    re-score was stamped with, so it would be held. The sheet opened from a correction offers
    Save only and posts rescore=0; Score again with my changes is the page's own strip."""
    # The strip opens only when a correction changes what the current prompt was given, so the
    # read must be the current prompt's (as in every other strip test). Without this the result
    # depended on which test ran first on the shared seed.
    _scored_by_the_current_prompt(live[2])
    ctx, page, errors = _page(live, theme, width)
    posted: list[dict] = []
    page.on("request", lambda r: posted.append(
        {"url": r.url, "body": r.post_data or ""}) if r.method == "POST" else None)
    try:
        page.locator("#rl-match").scroll_into_view_if_needed()
        six = _row(page, _SIX)
        six.get_by_test_id("match-done").click()
        six.locator("[data-rl-story-new]").wait_for(state="visible")  # was a fixed 450 ms (#223)
        wait_for_layout(page)
        six.locator("[data-rl-story-new]").click()
        sheet = page.locator("#rl-story")
        sheet.wait_for(state="visible")
        wait_for_layout(page)
        assert sheet.get_by_role("button", name="Save", exact=True).is_visible()
        assert not page.get_by_test_id("story-rescore").is_visible()
        sheet.locator("textarea").first.fill("Led the green belt project at an invented depot.")
        if SHOTS_FIXD:
            page.screenshot(path=f"{SHOTS_FIXD}/story-from-correction-{theme}-{width}.png")
        sheet.get_by_role("button", name="Save", exact=True).click()
        page.locator(".k-toast", has_text="Saved. Now met").wait_for()
        story_posts = [p for p in posted if p["url"].endswith("/role/story")]
        assert len(story_posts) == 1 and "rescore=0" in story_posts[0]["body"]
        page.get_by_test_id("corrections-strip").wait_for(state="visible")  # Score again follows
        # the plain link still offers Save and re-score
        page.locator("a[data-rl-story]").first.click()
        sheet.wait_for(state="visible")
        assert page.get_by_test_id("story-rescore").is_visible()
        if SHOTS_FIXD:
            page.screenshot(path=f"{SHOTS_FIXD}/story-plain-{theme}-{width}.png")
        assert not errors, errors
    finally:
        ctx.close()


SHOTS_FIXD = os.environ.get("KESTREL_SHOTS", "")  # screenshots only when a folder is given


def test_corrections_save_moves_the_row_and_undo_restores_it(live):
    _scored_by_the_current_prompt(live[2])
    ctx, page, errors = _page(live, "light", 1440)
    try:
        center = page.get_by_test_id("wheel-center")
        before = center.text_content()
        row = _row(page, _PROCESS)
        assert row.locator("xpath=ancestor::section").get_attribute("class").count("rl-card--good")
        row.get_by_test_id("match-pencil").click()
        row.get_by_test_id("pick-not_me").click()
        row.get_by_test_id("match-save").click()
        toast = page.locator(".k-toast", has_text="Saved. Now not met on this role.")
        toast.wait_for()
        moved = _row(page, _PROCESS)
        assert "rl-card--warn" in moved.locator("xpath=ancestor::section").get_attribute("class")
        assert moved.get_by_test_id("match-pill").inner_text() == "You: Not met"
        assert center.text_content() != before
        page.get_by_test_id("corrections-strip").wait_for(state="visible")
        strip = page.get_by_test_id("corrections-strip")
        assert "Score again with my changes" in strip.inner_text()
        # the toast's Undo puts the row back
        toast.get_by_role("button", name="Undo").click()
        page.wait_for_function(
            "() => !document.querySelector('[data-testid=match-pill]')",
            timeout=default_timeout_ms(),
        )
        back = _row(page, _PROCESS)
        assert "rl-card--good" in back.locator("xpath=ancestor::section").get_attribute("class")
        assert page.get_by_test_id("wheel-center").text_content() == before
        page.wait_for_function("() => !document.querySelector('#rl-cx.on')")
        assert not errors, errors
    finally:
        ctx.close()


def test_corrections_save_and_undo_keep_the_keyboard_on_the_row(live):
    """Fable C4: #rl-match is replaced by a Save and by a row Undo; the row takes the
    focus back so the next Tab does not start from the top of the page."""
    ctx, page, errors = _page(live, "light", 1280)
    try:
        row = _row(page, _PROCESS)
        row.get_by_test_id("match-pencil").click()
        row.get_by_test_id("pick-not_me").click()
        row.get_by_test_id("match-save").focus()
        page.keyboard.press("Enter")
        page.locator(".k-toast", has_text="Saved. Now not met on this role.").wait_for()
        page.wait_for_function(
            "document.activeElement.getAttribute('data-testid') === 'match-undo'")
        page.wait_for_timeout(500)  # and it stays there
        assert page.evaluate("document.activeElement.getAttribute('data-testid')") == "match-undo"
        assert page.evaluate("document.activeElement.closest('.rl-mrow').dataset.id") == \
            _row(page, _PROCESS).get_attribute("data-id")
        _row(page, _PROCESS).get_by_test_id("match-undo").focus()
        page.keyboard.press("Enter")
        page.wait_for_function("() => !document.querySelector('[data-testid=match-pill]')")
        page.wait_for_function(
            "document.activeElement.getAttribute('data-testid') === 'match-pencil'")
        page.wait_for_timeout(500)  # and it stays there
        assert page.evaluate("document.activeElement.getAttribute('data-testid')") == "match-pencil"
        assert not errors, errors
    finally:
        ctx.close()


def test_corrections_pencil_by_keyboard_and_escape_closes(live):
    ctx, page, errors = _page(live, "light", 1280)
    try:
        row = _row(page, _PROCESS)
        pen = row.get_by_test_id("match-pencil")
        assert pen.get_attribute("aria-label") == f"Correct: {_PROCESS}"
        box = pen.bounding_box()
        assert box["width"] >= 26 and box["height"] >= 26
        pen.focus()
        page.keyboard.press("Enter")
        panel = row.get_by_test_id("match-panel")
        page.wait_for_timeout(450)
        assert panel.is_visible() and pen.get_attribute("aria-expanded") == "true"
        page.keyboard.press("Escape")
        page.wait_for_timeout(450)
        assert not panel.is_visible()
        assert page.evaluate("document.activeElement.getAttribute('data-testid')") == "match-pencil"
        assert not errors, errors
    finally:
        ctx.close()


def test_corrections_reduced_motion_turns_the_motion_off(live):
    base, browser, ids = live
    ctx = browser.new_context(
        viewport={"width": 1280, "height": 1000}, reduced_motion="reduce"
    )
    page = ctx.new_page()
    try:
        page.goto(f"{base}/opportunities/{ids['strong']}")
        page.wait_for_selector("#rl-match")
        wait_for_layout(page)
        for sel in (".rl-xp", ".rl-mrow", ".rl-mchip", ".rl-pen"):
            assert page.evaluate(
                "s => getComputedStyle(document.querySelector(s)).transitionDuration", sel
            ) in ("0s", "0.001s"), sel
        row = _row(page, _PROCESS)
        row.get_by_test_id("match-pencil").click()
        assert row.get_by_test_id("match-panel").is_visible()  # opens at once, nothing animated
        row.get_by_test_id("pick-not_me").click()
        row.get_by_test_id("match-save").click()
        page.locator(".k-toast", has_text="Saved. Now not met").wait_for()
        assert page.evaluate(
            "() => getComputedStyle(document.querySelector('.rl-mrow.is-flash')"
            " || document.body).animationName"
        ) in ("none",)
    finally:
        ctx.close()


def _seed_correction(opp: int, note: str) -> None:
    """A correction with a note on the strong role's Process row, written as the role page's
    route writes it (a separate engine on the same file; the server reads it next request)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.learning import corrections as corr

    async def go():
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            await corr.save_correction(
                s, opportunity_id=opp, requirement_text=_PROCESS, kestrel_state="met",
                reason="not_me", note=note)
        await engine.dispose()

    # Playwright's sync API holds this thread's loop: the write runs on its own thread's loop.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:
        pool.submit(lambda: asyncio.run(go())).result()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1440, 1024])
def test_the_deeper_read_dialog_lists_the_corrections_it_sends(live, theme, width):
    """Issue 170 review: the Tier 3 ask-first dialog lists the correction lines under What will
    be sent, without overlap or sideways scroll, in both themes and at the narrow width."""
    _seed_correction(live[2]["strong"], "I never ran carriers, only the night shift rota.")
    ctx, page, errors = _page(live, theme, width)
    tag = f"{'narrow-' if width == 1024 else ''}{theme}"
    try:
        page.get_by_test_id("more").click()
        page.get_by_test_id("escalate").click()
        dlg = page.locator("#rl-deeper")
        dlg.wait_for(state="visible")
        page.wait_for_timeout(450)
        listed = dlg.get_by_test_id("deeper-corrections")
        assert listed.is_visible()
        text = listed.inner_text()
        assert _PROCESS in text and "I never ran carriers, only the night shift rota." in text
        items = dlg.evaluate(
            """d => Array.from(d.querySelectorAll('.rl-send li')).filter(e => e.offsetParent)
              .map(e => { const b = e.getBoundingClientRect();
                return {l: b.left, r: b.right, tp: b.top, bt: b.bottom,
                        wide: e.scrollWidth > e.clientWidth + 1,
                        nested: !!e.querySelector('li')}; })"""
        )
        flat = [i for i in items if not i["nested"]]
        assert not any(i["wide"] for i in items), "a line scrolls sideways"
        for i, a in enumerate(flat):
            for c in flat[i + 1 :]:
                assert not _overlaps(a, c), (theme, width, a, c)
        body = dlg.locator(".k-modal__body").first
        assert body.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        _shot(page, f"{tag}-deeper-corrections")
        assert not errors, errors
    finally:
        ctx.close()


_COUNT_ANIMATE_JS = """() => {
  window.__anims = [];
  const real = Element.prototype.animate;
  Element.prototype.animate = function (frames, opts) {
    window.__anims.push(JSON.stringify(frames).slice(0, 60));
    return real.call(this, frames, opts);
  };
}"""


def _save_not_me(page) -> None:
    row = _row(page, _PROCESS)
    row.get_by_test_id("match-pencil").click()
    row.get_by_test_id("pick-not_me").click()
    row.get_by_test_id("match-save").click()
    page.locator(".k-toast", has_text="Saved. Now not met").wait_for()
    page.wait_for_timeout(700)


def test_a_toasts_undo_after_moving_to_another_role_leaves_that_role_alone(live):
    """D-UI-322: Save a correction, go to the next role (the toast stays), press the toast's
    Undo. The undo is applied to the first role; the role now on screen keeps its own rows."""
    _base, _browser, ids = live
    ctx, page, errors = _page(live, "light", 1280)
    try:
        _save_not_me(page)
        page.evaluate(
            "id => htmx.ajax('GET', '/opportunities/' + id, "
            "{target: '#rl-body', swap: 'outerHTML'})", ids["second"])
        page.wait_for_function(
            "id => document.querySelector('#rl-body').getAttribute('data-opp') === String(id)",
            arg=ids["second"])
        page.locator(".k-toast", has_text="Saved. Now not met").get_by_role(
            "button", name="Undo").click()
        page.wait_for_timeout(1200)
        strong = f"/opportunities/{ids['strong']}/"
        assert page.evaluate(
            "u => [...document.querySelectorAll('#rl-body [hx-post]')]"
            ".filter(e => e.getAttribute('hx-post').startsWith(u)).length", strong) == 0
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("app_setting", [True, False])
def test_corrections_motion_follows_the_apps_reduce_motion_setting(live, app_setting):
    """The app's Reduce motion switch (data-reduce-motion) stops the FLIP and the card
    animations even when the OS asks for motion; with it off the move is animated."""
    ctx, page, errors = _page(live, "light", 1280)
    try:
        page.evaluate(
            "v => document.documentElement.setAttribute('data-reduce-motion', v)",
            "1" if app_setting else "0",
        )
        assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches") is False
        page.evaluate(_COUNT_ANIMATE_JS)
        _save_not_me(page)
        moved = [a for a in page.evaluate("window.__anims") if "translate" in a]
        assert (moved == []) if app_setting else (len(moved) > 0), moved
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------- issue 179: an older score only where a correction bears
def _upgrade_and_correct(ids, *, correct: bool) -> None:
    """Every read under the pre-upgrade prompt version, then (optionally) one correction about the
    strong role. Writes the database the live server reads."""
    from sqlalchemy import update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Evaluation
    from kestrel.learning import corrections as corr

    async def run():
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            for track, v in (("employment", "evaluate/v2"),
                             ("consulting", "evaluate_consulting/v2")):
                await s.execute(update(Evaluation).where(Evaluation.track == track)
                                .values(prompt_version=v))
            await s.commit()
            if correct:
                await corr.save_correction(s, opportunity_id=ids["strong"],
                                           requirement_text=_PROCESS, kestrel_state="met",
                                           reason="not_me")
        await engine.dispose()

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:  # Playwright's sync API holds this thread's loop
        pool.submit(asyncio.run, run()).result()


def _no_overlap_in(page, sel: str, label: str) -> None:
    boxes = page.evaluate(_BOXES, sel)
    for i, a in enumerate(boxes):
        for c in boxes[i + 1:]:
            assert not _overlaps(a, c), (label, a, c)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True, label


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1440, 1024])
def test_older_score_mark_only_where_a_correction_bears(live, theme, width):
    base, _browser, ids = live
    tag = f"stale-{'narrow-' if width == 1024 else ''}{theme}"
    for state, correct in (("none", False), ("marked", True)):
        _upgrade_and_correct(ids, correct=correct)
        ctx, page, errors = _page(live, theme, width)
        try:
            older = page.locator('[data-testid="score-older"]')
            assert older.count() == (1 if correct else 0), (state, theme, width)
            card = page.locator('[data-testid="score-card"]')
            card.scroll_into_view_if_needed()
            _no_overlap_in(page, ".rl-card--score > :is(.rl-score, p, details)", f"role {state}")
            clipped = page.evaluate(
                "els => els.some(e => e.scrollWidth > e.clientWidth + 1)",
                older.element_handles())
            assert clipped is False, (state, theme, width)
            _shot(page, f"{tag}-role-{state}")
            page.goto(f"{base}/opportunities")
            page.wait_for_selector('[data-testid="pl-row"]')
            wait_for_layout(page)
            row = page.locator(f'#row-{ids["strong"]}')
            other = page.locator(f'#row-{ids["second"]}')
            warn = row.locator('[data-testid="row-warning"]')
            label = warn.get_attribute("aria-label") if warn.count() else ""
            assert ("older scoring instructions" in (label or "")) is correct, (state, label)
            other_warn = other.locator('[data-testid="row-warning"]')
            other_label = other_warn.get_attribute("aria-label") if other_warn.count() else ""
            assert "older scoring instructions" not in (other_label or ""), other_label
            _no_overlap_in(page, f'#row-{ids["strong"]} .pl-title > *', f"row {state}")
            if correct:
                warn.focus()
                page.wait_for_timeout(250)
            _shot(page, f"{tag}-pipeline-{state}")
            assert not errors, errors
        finally:
            ctx.close()


_FORMATTED = (
    "**Who are we?**\n"
    "Larkspur Logistics runs three distribution centers and a small analytics team.\n\n"
    "## What you will do\n"
    "* Lead **process improvement** across the centers\n"
    "* Build the *weekly* forecast and explain it to site leads\n"
    "  - one review each Monday\n"
    "- Keep the stock sheet honest\n\n"
    "### How to apply\n"
    "1. Send your resume\n"
    "2. Meet the team\n\n"
    "Read more on [our careers page](https://larkspur.example/careers/operations-analyst-2026)."
    "<script>alert(1)</script>"
)


@pytest.mark.parametrize(("theme", "width"), [("light", 1280), ("dark", 1280), ("light", 390),
                                              ("dark", 390)])
def test_the_posting_tab_shows_formatted_text_that_fits(live, theme, width):
    """Issue #210: headings, bold, lists and a link shown as text, with no raw marks, no
    sideways scroll and no overlapping blocks, in light and dark and at phone width."""
    from tests import quick_fixtures as qf

    _, _, ids = live

    async def put(s):
        from kestrel.db.models import Opportunity

        (await s.get(Opportunity, ids["strong"])).description_md = _FORMATTED
        await s.commit()

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:  # Playwright's own loop runs on this thread
        pool.submit(qf.run, put).result()
    ctx, page, errors = _page(live, theme, width, "/posting")
    try:
        desc = page.get_by_test_id("description")
        assert desc.locator("h4.kp-h").inner_text() == "What you will do"
        assert desc.locator("strong").first.inner_text() == "Who are we?"
        assert desc.locator("li.kp-li").count() == 6 and desc.locator("a").count() == 0
        text = desc.inner_text()
        assert "**" not in text and "##" not in text and "<script" not in text
        assert "our careers page (https://larkspur.example/careers/" in text
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        boxes = page.evaluate(_BOXES, ".kp-text > *")
        assert len(boxes) >= 6
        for i, a in enumerate(boxes):
            assert a["r"] <= width + 1, a
            for b in boxes[i + 1:]:
                assert not _overlaps(a, b), (a, b)
        out = os.environ.get("KESTREL_SHOT_DIR")  # review screenshots, when asked for
        if out:
            desc.scroll_into_view_if_needed()
            page.screenshot(path=f"{out}/posting-format-{theme}-{width}.png", full_page=True)
        assert not errors, errors
    finally:
        ctx.close()


def test_the_role_side_column_scrolls_away_with_the_page_in_a_wide_short_window(live):
    """The role page was not meant to gain a sticky side column: a shared page-wrapper change
    must not turn on the `position: sticky` that the stylesheet declares for it."""
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.set_viewport_size({"width": 1680, "height": 600})
        wait_for_layout(page)
        room = page.evaluate("document.documentElement.scrollHeight - innerHeight")
        assert room > 900, room
        page.evaluate("window.scrollTo(0, 700)")
        page.wait_for_function("window.scrollY >= 700")
        top = page.evaluate("document.querySelector('.rl-side').getBoundingClientRect().top")
        assert top < 0, top
        assert not errors, errors
    finally:
        ctx.close()
