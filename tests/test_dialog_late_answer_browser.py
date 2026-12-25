"""A dialog a person closed stays closed until they open it (D-UI-20312).

INVARIANT: an answer asked for before a dialog was closed never opens it again, whatever page fills
that dialog. The real pages, their real scripts and the real answers of their routes are used; only
the time an answer arrives belongs to the test.
Threat model: accidents by a future contributor. Invented text only.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from datetime import timedelta

import pytest
from sqlalchemy import select

from tests import tailor_seed
from tests import test_pipeline_view as T
from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("example_operator_profile"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]

SCAN = "[data-testid=run-now-dialog]"
OPEN = "dialog[open], .k-modal.is-open, .k-slideover.is-open"
# WebKit does not hand a test the requests that pass through a service worker, so none runs here.
VIEW = {"viewport": {"width": 1280, "height": 900}, "service_workers": "block"}
ANSWERS = """() => { window.kAnswers = 0;
  document.addEventListener('htmx:afterRequest', (e) => {
    if (/choose|late=/.test(e.detail.pathInfo.requestPath)) window.kAnswers += 1; }); }"""


async def _new_today(s):
    """Two roles first seen today, so Today shows two cards."""
    org = (await s.execute(select(T.Org))).scalars().first()
    src = (await s.execute(select(T.Source))).scalars().first()
    rows = [T._opp(org, src, f"late{i}", title=f"Invented Program Lead {i}",
                   first_seen_at=T.iso(T._now() - timedelta(minutes=5))) for i in range(2)]
    s.add_all(rows)
    await s.flush()
    s.add_all([T._ev(r) for r in rows])
    await s.commit()


def _serve(engine, ids):
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    with running_server(worker=False) as base, sync_playwright() as p:
        if engine == "webkit":
            try:
                browser = _wrap_browser(p.webkit.launch())
            except Error as exc:  # not installed: say so, never pass silently
                pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
        else:
            browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


async def _real_rows(s):
    """The rows the dialogs' own routes read: a failed step, the document and the source."""
    from kestrel.db.models import DocMaster, Quarantine

    role = (await s.execute(select(T.Opportunity.id))).scalars().first()
    failed = Quarantine(opportunity_id=role,
                        tier=2, error="invalid JSON: Expecting value")
    s.add(failed)
    await s.commit()
    return {"failed": failed.id,
            "master": (await s.execute(select(DocMaster.id))).scalars().first(),
            "source": (await s.execute(select(T.Source.id))).scalars().first()}


@pytest.fixture(params=["chromium", "webkit"])
def live(request, monkeypatch):
    from kestrel.web.pages import documents, rescore

    # No question to a model server that may run on this computer.
    monkeypatch.setattr(rescore, "_local_models", lambda _settings: ([], None))
    monkeypatch.setattr(documents, "_local_assess_models", lambda _settings: ([], None))
    ids = asyncio.run(T._seed())
    asyncio.run(T._with_session(_new_today))
    ids |= asyncio.run(T._with_session(_real_rows))
    yield from _serve(request.param, ids)


@pytest.fixture(params=["chromium", "webkit"])
def live_render(request):
    """A tailored resume, the only page with the Tailor dialog."""
    yield from _serve(request.param, tailor_seed.seed())


class Held:
    """Holds the answers whose number is in `hold` until `release`; the others go straight on."""

    def __init__(self, page, url, hold):
        self.n, self.held, self.hold = 0, [], hold
        page.route(url, self._on)

    def _on(self, route):
        self.n += 1
        if self.n in self.hold:
            self.held.append(route)
        else:
            route.continue_()

    def release(self):
        for route in self.held:
            route.continue_()
        self.held = []


def _until(page, held, n):
    """Wait until request `n` has been made and is being held."""
    for _ in range(200):
        if held.n >= n:
            return
        page.wait_for_timeout(50)
    raise AssertionError(f"request {n} was never made ({held.n} were)")


def _stays_closed(page, answers):
    page.wait_for_function("n => window.kAnswers >= n", arg=answers)
    page.wait_for_timeout(500)  # every opener runs within a settle and a timer of the swap
    return page.locator(OPEN).count() == 0


def _today(browser, base, **kw):
    ctx = browser.new_context(**VIEW, **kw)
    page = ctx.new_page()
    page.goto(f"{base}/")
    page.wait_for_selector("[data-testid=scan-now]")
    wait_for_layout(page)
    page.evaluate(ANSWERS)
    return ctx, page


def _close(page, way):
    if way == "escape":
        page.keyboard.press("Escape")
    elif way == "button":
        page.locator(f"{SCAN} [data-score-again-cancel]").first.click()
    else:
        page.mouse.click(5, 5)
    page.wait_for_selector(SCAN, state="detached")


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_the_scan_dialog_stays_closed_when_a_second_answer_is_late(live, motion):
    """Pressed twice, so two answers are on their way; the person closes what the first opened."""
    base, browser, _ids = live
    reopened = []
    for way in ("escape", "button", "outside"):
        ctx, page = _today(browser, base, reduced_motion=motion)
        try:
            held = Held(page, "**/scan/choose*", {2})
            page.get_by_test_id("scan-now").dblclick()
            page.wait_for_selector(SCAN)
            _until(page, held, 2)
            _close(page, way)
            held.release()
            if not _stays_closed(page, 2):
                reopened.append(way)
                continue
            page.get_by_test_id("scan-now").click()  # a new press still opens it
            page.wait_for_selector(SCAN)
        finally:
            ctx.close()
    assert reopened == []


def test_escape_before_the_answer_cancels_it_and_a_new_press_opens_once(live):
    base, browser, _ids = live
    ctx, page = _today(browser, base)
    try:
        held = Held(page, "**/scan/choose*", {1, 2})
        page.get_by_test_id("scan-now").click()
        _until(page, held, 1)
        page.keyboard.press("Escape")
        page.get_by_test_id("scan-now").click()  # waits its turn behind the first
        held.release()
        _until(page, held, 2)
        assert _stays_closed(page, 1), "the canceled press opened the dialog"
        held.release()
        page.wait_for_selector(SCAN)
        assert page.locator(SCAN).count() == 1
        _close(page, "escape")
        assert _stays_closed(page, 2)
    finally:
        ctx.close()


def test_a_slow_answer_never_opens_on_the_next_page(live, monkeypatch):
    """The server itself is slow, as it is on a busy computer."""
    from kestrel.web.pages import rescore

    base, browser, _ids = live
    if sys.platform == "win32" and browser.browser_type.name == "webkit":
        pytest.skip("Playwright's WebKit for Windows crashes on every move to another page of the"
                    " app, with nothing held; the macOS WebKit is the one that counts")
    go, calls = threading.Event(), []

    def slow(_settings):
        calls.append(1)
        go.wait(30)
        return [], None

    monkeypatch.setattr(rescore, "_local_models", slow)
    ctx, page = _today(browser, base)
    try:
        page.get_by_test_id("scan-now").dblclick()
        for _ in range(200):
            if calls:
                break
            page.wait_for_timeout(50)
        assert calls, "the scan dialog was never asked for"
        page.locator('a[href="/runs"]').first.click()
        page.wait_for_url("**/runs")
        page.wait_for_selector("#rn-dialog", state="attached")
        go.set()
        page.wait_for_timeout(1500)
        assert page.locator(f"dialog, {OPEN}").count() == 0
    finally:
        go.set()
        ctx.close()


# Every place an answer is swapped into and opened from: page, place, the route that fills it.
PLACES = [
    ("/", "#update-modal", "/updates/details"),
    ("/documents", "#assess-dialog-slot", "/documents/{master}/assess/choose"),
    ("/analytics", "#an-dialog", "/analytics/narrative/online?track=employment&range=90"),
    ("/offers", "#of-dialog", "/offers/new"),
    ("/prep/{a}", "#pp-dialog", "/stories/sheet?from=bank"),
    ("/opportunities/{a}", "#rl-dialog", "/opportunities/{a}/role/deeper"),
    ("/quarantine", "#rt-dialog", "/quarantine/{failed}/anyway"),
    ("/runs", "#rn-dialog", "/runs/start/choose"),
    ("/settings", "#st-dialog", "/settings/data/contacts/how"),
    ("/sources", "#sources-check-slot", "/sources/check-all/choose"),
    ("/sources", "#src-drawer-slot", "/sources/{source}/drawer"),
    ("/sources", "#src-sheet-slot", "/sources/add"),
]
SHUT = "[data-k-close], [data-sf-close], [data-assess-cancel], [data-score-again-cancel]"


def test_every_dialog_filled_by_an_answer_stays_closed(live):
    result = _late_answers(live, PLACES)
    assert set(result.values()) == {"stays closed"}, result


def test_the_tailor_dialog_stays_closed(live_render):
    pick = [("/renders/{render}", "#tl-dialog", "/renders/{render}/pick")]
    result = _late_answers(live_render, pick)
    assert result == {"#tl-dialog": "stays closed"}


def _late_answers(live, places):
    """What each dialog did when an answer arrived after it was closed."""
    base, browser, ids = live
    result = {}
    for path, place, route in places:
        ctx = browser.new_context(**VIEW)
        try:
            page = ctx.new_page()
            page.goto(base + path.format(**ids))
            page.wait_for_selector(place, state="attached")
            wait_for_layout(page)
            page.evaluate(ANSWERS)
            route = route.format(**ids)
            route += "&late=" if "?" in route else "?late="
            held = Held(page, lambda url: "late=" in url, {2})
            # Its own source: Settings loads its sections from <body>, and htmx keeps only the
            # last request waiting behind one source.
            ask = ("([r, t]) => { htmx.ajax('GET', r,"
                   " {source: t, target: t, swap: 'innerHTML'}); }")
            page.evaluate(ask, [route + "1", place])
            page.evaluate(ask, [route + "2", place])
            page.wait_for_selector(OPEN)
            _until(page, held, 2)
            page.locator(OPEN).locator(SHUT).first.click()
            page.wait_for_selector(OPEN, state="hidden")
            held.release()
            closed = _stays_closed(page, 2)
            if closed:
                page.evaluate(ask, [route + "3", place])
                page.wait_for_selector(OPEN)
            result[place] = "stays closed" if closed else "opened again"
        finally:
            ctx.close()
    return result


def test_score_again_stays_closed(live):
    base, browser, ids = live
    ctx = browser.new_context(**VIEW)
    try:
        page = ctx.new_page()
        page.goto(f"{base}/opportunities/{ids['a']}")
        wait_for_layout(page)
        page.evaluate(ANSWERS)
        # The button and slot of partials/score_again.html, on a real page.
        page.evaluate("""id => { const box = document.createElement('span');
          box.className = 'score-again';
          box.innerHTML = '<button class="btn score-again-btn" type="button" id="late-again"'
            + ' hx-get="/rescore/choose?opp_ids=' + id + '" hx-target="next .score-again-slot"'
            + ' hx-swap="innerHTML">Score again</button><span class="score-again-slot"></span>';
          document.querySelector('#main main.container').prepend(box);
          htmx.process(box); }""", ids["a"])
        button = page.locator("#late-again")
        held = Held(page, "**/rescore/choose*", {2})
        button.dblclick()
        page.wait_for_selector("[data-testid=score-again-dialog]")
        _until(page, held, 2)
        page.keyboard.press("Escape")
        page.wait_for_selector("[data-testid=score-again-dialog]", state="detached")
        held.release()
        assert _stays_closed(page, 2)
    finally:
        ctx.close()


# Panels a page script fills itself: page, what is pressed, the panel, its answer's address.
PANELS = [
    ("/", "#td-track .td-card [data-td-review]", "#td-drawer.is-open", "**/today/roles/*/summary"),
    ("/opportunities", "#pipeline-list .pl-row[data-id]", "#pl-panel.is-open",
     "**/opportunities/*/panel"),
    ("/pursuits", "[data-testid=pcard]", "#ap-panel.is-open", "**/pursuits/*/panel*"),
]


@pytest.mark.parametrize("path,press,panel,url", PANELS, ids=["today", "pipeline", "applications"])
def test_a_panel_a_page_fills_stays_closed(live, path, press, panel, url):
    base, browser, _ids = live
    ctx = browser.new_context(**VIEW)
    try:
        page = ctx.new_page()
        page.goto(base + path)
        page.wait_for_selector(press)
        wait_for_layout(page)
        held = Held(page, url, {2})
        page.locator(press).first.click()
        page.wait_for_selector(panel)
        # The panel is open; ask for the next one the way its own script does, then close it.
        page.locator(press).nth(1 if page.locator(press).count() > 1 else 0).dispatch_event("click")
        _until(page, held, 2)
        page.keyboard.press("Escape")
        page.wait_for_selector(panel, state="hidden")
        held.release()
        page.wait_for_timeout(700)
        assert page.locator(panel).count() == 0
    finally:
        ctx.close()
