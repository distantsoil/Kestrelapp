"""A refused or failed save is told also when its dialog was closed (D-UI-20313).

INVARIANT: a dialog or panel the person closed stays closed, one they opened always opens, and a
refused or failed save is shown to them while they stay on the page. Leaving a page ends the
requests of its own controls, so what they would have said is not told. The real pages, routes and
answers are used; only the time an answer arrives, and a lost connection or a server error, belong
to the test.
Threat model: accidents by a future contributor. Invented text only.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
import sys

import pytest

from tests.browser import wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_dialog_late_answer_browser import OPEN, VIEW, Held, _until, live  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("example_operator_profile"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]

TOLD = ".k-toast"
ADD = "#src-sheet.is-open [data-testid=add-go]"
GENERIC = {"500": "That did not go through, so nothing changed.",
           "no connection": "Kestrel did not answer, so nothing changed."}


def _page(browser, base, path):
    page = browser.new_context(**VIEW).new_page()
    page.goto(base + path)
    wait_for_layout(page)
    return page


def _fill_sheet(page):
    page.evaluate("() => { htmx.ajax('GET', '/sources/add/boards',"
                  " {target: '#src-sheet-slot', swap: 'innerHTML'}); }")
    page.wait_for_selector("#src-sheet.is-open #sh-title")
    page.fill("#sh-title", "Invented Lantern Keeper")


def _add_source(page):
    """Add the invented search for real and give its row's id."""
    _fill_sheet(page)
    page.locator(ADD).click()
    page.wait_for_selector("#src-sheet.is-open", state="detached")
    row = page.locator("[id^=src-row-]", has_text="Invented Lantern").first
    row.wait_for(state="attached")
    page.wait_for_timeout(600)  # the closed sheet is back in its place
    page.evaluate("() => document.querySelectorAll('.k-toast').forEach(t => t.remove())")
    return row.get_attribute("id").removeprefix("src-row-")


def _leave(page, how):
    """Close what is open, or go to another page of the app."""
    if how == "escape":
        page.keyboard.press("Escape")
    elif how == "button":
        page.locator("#src-sheet .k-modal__foot [data-k-close]").click()
    elif how == "outside":
        page.mouse.click(5, 5)
    else:
        page.evaluate("() => document.querySelector('a[href=\"/runs\"]').click()")
        page.wait_for_selector("#rn-dialog", state="attached")
    page.wait_for_function("s => !document.querySelector(s)", arg=OPEN)
    page.wait_for_timeout(500)  # the closed sheet is back in its place


def _refused_add(live, how):  # noqa: F811
    base, browser, _ids = live
    page = _page(browser, base, "/sources")
    _add_source(page)
    _fill_sheet(page)
    held = Held(page, "**/sources/add/boards", {1})
    page.locator(ADD).click()
    _until(page, held, 1)
    _leave(page, how)
    held.release()
    page.wait_for_selector(TOLD)
    page.wait_for_timeout(700)
    assert page.locator(OPEN).count() == 0
    assert page.locator(TOLD).count() == 1
    assert "is already one of your sources." in page.locator(TOLD).inner_text()
    return page


@pytest.mark.parametrize("how", ["escape", "button", "outside"])
def test_a_refused_add_is_told_and_its_sheet_stays_closed(live, how):  # noqa: F811
    page = _refused_add(live, how)
    assert not page.evaluate("document.body.classList.contains('busy')"), "the bar still runs"


def test_a_refused_add_is_told_when_the_page_was_left_with_its_sheet_open(live):  # noqa: F811
    """An open sheet lives outside the page, so its request does not end with the page."""
    if sys.platform == "win32" and live[1].browser_type.name == "webkit":
        pytest.skip("Playwright's WebKit for Windows crashes on every move to another page")
    page = _refused_add(live, "page")
    assert page.evaluate("location.pathname") == "/runs"


def test_a_refused_add_with_its_sheet_still_open_is_said_there_only(live):  # noqa: F811
    base, browser, _ids = live
    page = _page(browser, base, "/sources")
    _add_source(page)
    _fill_sheet(page)
    page.locator(ADD).click()
    page.wait_for_selector("#src-sheet.is-open [data-testid=add-error]")
    page.wait_for_timeout(1200)
    assert page.locator("#src-sheet.is-open").count() == 1
    assert page.locator(TOLD).count() == 0


@pytest.mark.parametrize("how", ["escape", "page"])
@pytest.mark.parametrize("answer", ["500", "no connection"])
def test_a_failed_add_is_told(live, answer, how):  # noqa: F811
    base, browser, _ids = live
    if "page" in how and sys.platform == "win32" and browser.browser_type.name == "webkit":
        pytest.skip("Playwright's WebKit for Windows crashes on every move to another page")
    page = _page(browser, base, "/sources")
    _fill_sheet(page)
    held = Held(page, "**/sources/add/boards", {1})
    page.locator(ADD).click()
    _until(page, held, 1)
    _leave(page, how)
    if answer == "500":
        held.held[0].fulfill(status=500, content_type="text/plain", body="invented failure")
    else:
        held.held[0].abort()
    page.wait_for_selector(TOLD)
    page.wait_for_timeout(500)
    assert page.locator(OPEN).count() == 0
    assert page.locator(TOLD).count() == 1
    assert GENERIC[answer] in page.locator(TOLD).inner_text()


# What the drawer sends, and the words of its refusal (None: it was accepted).
DRAWER = {"check": None, "check refused": "the run failed", "edit": None,
          "edit refused": "JSON"}


@pytest.mark.parametrize("what", list(DRAWER))
def test_the_source_drawer_stays_closed_and_the_list_updates(live, what, monkeypatch):  # noqa: F811
    from kestrel.web.pages import sources as pg

    async def ran(_id, *_a, **_k):
        return "queued, but the run failed: invented reason" if what == "check refused" else "ran"

    monkeypatch.setattr(pg, "_trigger_run", ran)
    base, browser, _ids = live
    page = _page(browser, base, "/sources")
    sid = _add_source(page)
    page.evaluate("id => { htmx.ajax('GET', '/sources/' + id + '/drawer',"
                  " {target: '#src-drawer-slot', swap: 'innerHTML'}); }", sid)
    page.wait_for_selector("#src-drawer.is-open")
    url = f"**/sources/{sid}/check" if what.startswith("check") else f"**/sources/{sid}"
    held = Held(page, url, {1})
    if what.startswith("check"):
        page.get_by_test_id("check-now").click()
    else:
        page.get_by_test_id("drawer-edit").click()
        page.wait_for_selector("#ed-cfg", state="visible")
        page.fill("#ed-name", "Invented Renamed Lantern")
        if what == "edit refused":
            page.fill("#ed-cfg", "{not json")
        page.locator(".src-edit button[type=submit]").click()
    _until(page, held, 1)
    page.keyboard.press("Escape")
    page.wait_for_function("s => !document.querySelector(s)", arg=OPEN)
    page.wait_for_timeout(500)
    page.evaluate("""() => { window.kList = document.getElementById('src-list');
      window.kOob = 0;
      document.addEventListener('htmx:oobAfterSwap', (e) => {
        if (e.detail.target && e.detail.target.id === 'src-list') window.kOob += 1; }); }""")
    held.release()
    page.wait_for_function("() => document.getElementById('src-list') !== window.kList")
    page.wait_for_timeout(1200)
    assert page.locator(OPEN).count() == 0, "the drawer opened again"
    assert page.evaluate("window.kOob") == 1  # sources.js applies its filters on this event
    renamed = page.locator("#src-list", has_text="Invented Renamed Lantern").count()
    assert renamed == (1 if what == "edit" else 0)
    told = page.locator(TOLD).all_inner_texts()
    words = DRAWER[what]
    assert len(told) == (0 if words is None else 1), told
    assert words is None or words in told[0]


def test_a_refusal_sent_into_a_closed_sheet_is_told(live):  # noqa: F811
    """The offer sheet's refusal goes to a line inside the sheet, which nobody sees once closed."""
    base, browser, _ids = live
    page = _page(browser, base, "/offers")
    page.evaluate("() => { htmx.ajax('GET', '/offers/new',"
                  " {target: '#of-dialog', swap: 'innerHTML'}); }")
    page.wait_for_selector(OPEN)
    page.evaluate("""() => { const s = document.querySelector('#of-dialog select[name=status], '
      + '.k-modal.is-open select[name=status]');
      s.add(new Option('invented', 'invented')); s.value = 'invented'; }""")
    held = Held(page, lambda url: url.endswith("/offers"), {1})
    page.evaluate("""() => { const f = document.querySelector('.k-modal.is-open form');
      f.noValidate = true; f.requestSubmit(); }""")
    _until(page, held, 1)
    page.keyboard.press("Escape")
    page.wait_for_function("s => !document.querySelector(s)", arg=OPEN)
    page.wait_for_timeout(500)
    held.release()
    page.wait_for_selector(TOLD)
    assert page.locator(TOLD).inner_text().strip() == "Unknown offer status."
    assert page.locator(OPEN).count() == 0


# Every opener that could ignore a second press: page, what is pressed, what opens, its answer.
AGAIN = [
    ("/", "#td-track .td-card [data-td-review]", "#td-drawer.is-open", "**/today/roles/*/summary"),
    ("/", "[data-testid=scan-now]", "[data-testid=run-now-dialog]", "**/scan/choose*"),
    ("/opportunities", "#pipeline-list .pl-row[data-id]", "#pl-panel.is-open",
     "**/opportunities/*/panel"),
    ("/pursuits", "[data-testid=pcard]", "#ap-panel.is-open", "**/pursuits/*/panel*"),
    ("/documents", "#assess-btn", "dialog.assess-model[open]", "**/documents/*/assess/choose"),
]


@pytest.mark.parametrize("path,press,opens,url", AGAIN,
                         ids=["today", "scan", "pipeline", "applications", "assess"])
def test_pressing_again_after_escape_opens_it(live, path, press, opens, url):  # noqa: F811
    base, browser, _ids = live
    page = _page(browser, base, path)
    page.wait_for_selector(press)
    held = Held(page, url, {1})
    page.locator(press).first.click()
    _until(page, held, 1)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    # A real press where the control is: a disabled one ignores it, as it does for a person.
    box = page.locator(press).first.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.wait_for_timeout(300)
    held.release()
    page.wait_for_selector(opens)
    assert page.locator(opens).count() == 1


@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["in order", "out of order"])
def test_the_newest_summary_wins(live, order):  # noqa: F811
    base, browser, _ids = live
    page = _page(browser, base, "/")
    cards = page.locator("#td-track .td-card [data-td-review]")
    cards.nth(1).wait_for(state="attached")
    newest = cards.nth(1).get_attribute("data-td-review")
    held = Held(page, "**/today/roles/*/summary", {1, 2})
    for i in (0, 1):
        cards.nth(i).dispatch_event("click")
        _until(page, held, i + 1)
    for i in order:
        held.held[i].continue_()
        page.wait_for_timeout(700)
    page.wait_for_selector("#td-drawer.is-open")
    links = page.locator("#td-drawer a[href*='/opportunities/']").evaluate_all(
        "ns => ns.map(n => n.getAttribute('href'))")
    assert links
    assert {h.split("/opportunities/")[1].split("?")[0].split("/")[0] for h in links} == {newest}


def test_escape_in_a_field_leaves_an_answer_on_its_way(live):  # noqa: F811
    """Escape there clears the field; it was not meant for the dialog that is still coming."""
    base, browser, _ids = live
    page = _page(browser, base, "/sources")
    held = Held(page, "**/sources/check-all/choose*", {1})
    page.get_by_test_id("check-all").click()
    _until(page, held, 1)
    page.locator("#src-q").focus()
    page.keyboard.press("Escape")
    held.release()
    page.wait_for_selector(OPEN)
    assert page.locator(OPEN).count() == 1
