"""Quick presses while the server is slow (D-UI-39811).

INVARIANT: every press is sent exactly once or the person is told; no press replaces another one's
request. Requests a script makes for one part of a page go one at a time in the order pressed, so
an older answer is never drawn over a newer one. Real pages and routes in Chromium and WebKit; the
first answer is held back while the other presses are made.
Threat model: accidents by a future contributor. Invented text only.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from urllib.parse import parse_qs

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from kestrel import paths
from tests import apps_seed
from tests import test_pipeline_browser as pipeline
from tests import test_prep_browser as prep
from tests import test_role_browser as role
from tests import test_settings_browser as settings
from tests import test_sources_browser as sources
from tests.browser import default_timeout_ms, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_dialog_late_answer_browser import VIEW, Held, _until
from tests.test_press_after_swap_browser import _live, launch  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

TOLD = ".k-toast"


def _open(browser, url, wait, clock=False, **context):
    page = browser.new_context(**VIEW, **context).new_page()
    if clock:
        page.clock.install()  # so a test need not wait out the limit
    page.goto(url)
    page.wait_for_selector(wait)
    wait_for_layout(page)
    return page


def _posts(page, end):
    """(path, fields) of every POST whose path ends with `end`, in the order sent."""
    out = []
    page.on("request", lambda r: out.append(
        (r.url.split("?")[0].split("/", 3)[3], parse_qs(r.post_data or "")))
        if r.method == "POST" and r.url.split("?")[0].endswith(end) else None)
    return out


def _wait_for(page, done, what):
    end = time.monotonic() + default_timeout_ms() / 1000
    while time.monotonic() < end:
        if done():
            return
        page.wait_for_timeout(50)
    raise AssertionError(what())


# ------------------------------------------------------------------------------- Sources

@pytest.fixture
def sources_live(launch, monkeypatch, request):  # noqa: F811
    with _live(sources, launch, monkeypatch, monkeypatch, request) as (base, browser, *_rest):
        yield base, browser


def _switches(page):
    return page.eval_on_selector_all(
        "[data-src-toggle]", "els => els.filter(e => e.checked).map(e => e.dataset.srcToggle)")


def _flip(page, source):
    page.evaluate("id => document.querySelector(`[data-src-toggle='${id}']`).click()", source)


def _on(browser, base):
    """The switches that are on, as a page opened now has them from the server."""
    page = _open(browser, f"{base}/sources", ".src-row")
    on = _switches(page)
    page.close()
    return on


def test_three_quick_source_switches_are_all_saved(sources_live):
    base, browser = sources_live
    page = _open(browser, f"{base}/sources", ".src-row")
    picked = _switches(page)[:3]
    sent = _posts(page, "/toggle")
    first = Held(page, "**/sources/*/toggle", {1})
    for source in picked:
        _flip(page, source)
        page.wait_for_timeout(100)
    _until(page, first, 1)
    page.wait_for_timeout(1500)  # each switch slides and its row folds before its save
    first.release()
    _wait_for(page, lambda: len(sent) == 3, lambda: f"only {sent} were sent")
    page.wait_for_timeout(500)
    assert [path for path, _ in sent] == [f"sources/{s}/toggle" for s in picked]
    assert not set(picked) & set(_on(browser, base))
    assert not set(picked) & set(_switches(page)), "the page shows a switch as it was before"


def test_an_answer_never_puts_back_a_switch_still_being_saved(sources_live):
    base, browser = sources_live
    page = _open(browser, f"{base}/sources", ".src-row")
    one, two = _switches(page)[:2]
    saves = Held(page, "**/sources/*/toggle", {1, 2})
    _flip(page, one)
    _flip(page, two)
    _until(page, saves, 1)
    page.wait_for_timeout(1500)
    saves.release()
    _until(page, saves, 2)
    page.wait_for_timeout(500)
    assert two not in _switches(page), "the older list was drawn over the second switch"
    saves.release()
    page.wait_for_function(
        "id => { const b = document.querySelector(`[data-src-toggle='${id}']`);"
        " return b && !b.disabled && !b.checked; }", arg=two)


def test_one_source_switch_is_saved_once_and_undo_puts_it_back(sources_live):
    base, browser = sources_live
    page = _open(browser, f"{base}/sources", ".src-row")
    source = _switches(page)[0]
    sent = _posts(page, "/toggle")
    _flip(page, source)
    page.click(".k-toast__undo")
    page.wait_for_function(
        "id => { const b = document.querySelector(`[data-src-toggle='${id}']`);"
        " return b && !b.disabled && b.checked; }", arg=source)
    assert [path for path, _ in sent] == [f"sources/{source}/toggle"] * 2
    assert source in _on(browser, base)


def test_a_source_switch_that_is_not_saved_is_told_and_drawn_as_it_is(sources_live):
    base, browser = sources_live
    page = _open(browser, f"{base}/sources", ".src-row")
    source = _switches(page)[0]
    page.route("**/sources/*/toggle", lambda r: r.abort())
    _flip(page, source)
    expect(page.locator(TOLD)).to_be_visible()
    assert "Kestrel did not answer, so nothing changed" in page.locator(TOLD).inner_text()
    page.wait_for_function(
        "id => { const b = document.querySelector(`[data-src-toggle='${id}']`);"
        " return b && !b.disabled && b.checked; }", arg=source)


# -------------------------------------------------------------------------- Applications

@pytest.fixture
def board(launch):  # noqa: F811
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = apps_seed.seed("employment")
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch(p)
        yield base, browser, {title: str(i) for title, i in ids.items()}
        browser.close()


CARD = '[data-testid="pcard"]'
PRODUCT, ANALYST, SENIOR = ("Product Operations Manager", "Senior Data Analyst",
                            "Senior Operations Analyst")


# Opens a card's menu and picks from it in one step. A scroll closes an open menu, and with two real
# clicks the first one's own scroll could arrive in between (D-TEST-40506). This menu itself is
# pressed with real clicks in test_applications_browser.py.
_PICK = """(opener, [menu, pick]) => { opener.click();
  const m = document.querySelector(menu), open = !m.hidden;
  m.querySelector(pick).click(); return open; }"""


def _move(page, card, status):
    opener = page.locator(f'.ap-card[data-id="{card}"] [data-stage-menu]')
    assert opener.evaluate(_PICK, ["#ap-menu-stage", f'[data-stage-pick="{status}"]']), status


def _more(page, card, what):
    # Opened without the browser tool's own scroll, for the same reason; the item gets a real click.
    page.locator(f'.ap-card[data-id="{card}"] [data-more]').evaluate("b => b.click()")
    page.locator(f'#ap-menu-more [data-more-pick="{what}"]').click()


def _col(page, card):
    return page.locator(f'.ap-card[data-id="{card}"]').get_attribute("data-col")


def _wait_col(page, card, col):
    expect(page.locator(f'.ap-card[data-id="{card}"]')).to_have_attribute("data-col", col)


def test_three_quick_changes_on_the_board_are_all_saved_in_order(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    target = _col(page, ids[SENIOR])
    was = page.locator(f'.ap-card[data-id="{ids[SENIOR]}"]').get_attribute("data-pri")
    sent = _posts(page, "")
    first = Held(page, "**/pursuits/*/status", {1})
    _move(page, ids[PRODUCT], "applied")
    _until(page, first, 1)
    _more(page, ids[SENIOR], "priority")
    _move(page, ids[ANALYST], "applied")
    page.wait_for_timeout(300)
    first.release()
    _wait_col(page, ids[ANALYST], target)
    assert [path for path, _ in sent if path.startswith("pursuits/")] == [
        f"pursuits/{ids[PRODUCT]}/status", f"pursuits/{ids[SENIOR]}/priority",
        f"pursuits/{ids[ANALYST]}/status"]
    page.reload()
    page.wait_for_selector(CARD)
    assert _col(page, ids[PRODUCT]) == _col(page, ids[ANALYST]) == target
    assert page.locator(f'.ap-card[data-id="{ids[SENIOR]}"]').get_attribute("data-pri") != was


def test_the_last_of_three_moves_of_one_card_wins(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    target = _col(page, ids[SENIOR])
    sent = _posts(page, "/status")
    first = Held(page, "**/pursuits/*/status", {1})
    for status in ("preparing", "screening", "applied"):
        _move(page, ids[PRODUCT], status)
        page.wait_for_timeout(100)
    first.release()
    _wait_col(page, ids[PRODUCT], target)
    assert [f["to_status"] for _, f in sent] == [["preparing"], ["screening"], ["applied"]]


def test_a_removed_card_is_sent_once(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    sent = _posts(page, "/remove")
    _more(page, ids[ANALYST], "remove")
    page.wait_for_selector(f'.ap-card[data-id="{ids[ANALYST]}"]', state="detached")
    page.wait_for_timeout(500)
    assert len(sent) == 1


def test_undo_redraws_the_board_and_the_open_panel(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    card = ids[ANALYST]
    was, target = _col(page, card), _col(page, ids[SENIOR])
    page.locator(f'.ap-card[data-id="{card}"]').click(position={"x": 12, "y": 12})
    page.wait_for_selector("#ap-panel.is-open")
    stage = page.locator("#ap-panel [data-stage-menu]").first
    named = stage.inner_text()
    stage.click()
    page.locator('#ap-menu-stage [data-stage-pick="applied"]').press("Enter")
    _wait_col(page, card, target)
    page.click(".k-toast__undo")
    _wait_col(page, card, was)
    page.wait_for_function(
        "t => document.querySelector('#ap-panel [data-stage-menu]').innerText === t", arg=named)
    page.wait_for_timeout(500)
    assert (_col(page, card), stage.inner_text()) == (was, named)


def test_two_quick_presses_on_a_table_header_show_the_second_order(board):
    base, browser, _ids = board
    page = _open(browser, f"{base}/pursuits?view=table", ".ap-table")
    first = Held(page, "**/pursuits?*", {1})
    page.click("th[data-sort=role] button")
    _until(page, first, 1)
    page.click("th[data-sort=role] button")
    page.wait_for_timeout(200)
    first.release()
    expect(page.locator("#apps-board")).to_have_attribute("data-sortdir", "-1")
    expect(page.locator("#apps-board")).to_have_attribute("data-sortcol", "role")
    page.wait_for_function("() => document.activeElement.closest('th')?.dataset.sort === 'role'")
    page.wait_for_timeout(500)
    assert page.get_attribute("th[data-sort=role]", "aria-sort") == "descending"


def test_a_change_on_the_board_that_gets_no_answer_is_told(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    was = _col(page, ids[PRODUCT])
    page.route("**/pursuits/*/status", lambda r: r.abort())
    _move(page, ids[PRODUCT], "applied")
    expect(page.locator(TOLD)).to_be_visible()
    assert "Kestrel did not answer, so nothing changed" in page.locator(TOLD).inner_text()
    page.unroute("**/pursuits/*/status")
    assert _col(page, ids[PRODUCT]) == was
    _move(page, ids[PRODUCT], "applied")  # and the next press is not held up by it
    _wait_col(page, ids[PRODUCT], _col(page, ids[SENIOR]))


ADD_TITLE = "#ap-add-form [name=title]"


def _add_sheet(page):
    """The add sheet with its text filled in, the titles sent from it, and its Add button."""
    page.get_by_test_id("add-role").click()
    page.wait_for_selector("#ap-add.is-open")
    page.fill("#ap-add-form [name=text]", "An invented posting about keeping lanterns lit. " * 5)
    return _posts(page, "/pursuits/add"), page.locator('#ap-add-form button[type="submit"]')


def _titles(sent):
    return [fields.get("title") for _, fields in sent]


def _add(page, go, title):
    page.fill(ADD_TITLE, title)
    go.click()
    page.wait_for_timeout(100)


def test_a_title_put_back_before_the_first_answer_posts_no_empty_form(board):
    base, browser, _ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    sent, go = _add_sheet(page)
    first = Held(page, "**/pursuits/add", {1})
    _add(page, go, "Invented Lantern Keeper")
    _until(page, first, 1)
    _add(page, go, "Invented Second Lantern")
    page.fill(ADD_TITLE, "Invented Lantern Keeper")
    first.release()
    page.wait_for_selector("#ap-add.is-open", state="detached")
    _wait_for(page, lambda: len(sent) == 2, lambda: f"only {_titles(sent)} were sent")
    page.wait_for_timeout(1500)
    assert _titles(sent) == [["Invented Lantern Keeper"], ["Invented Second Lantern"]]
    assert page.locator("#ap-add-err").text_content() == ""
    assert page.locator("#apps-board .ap-notice").count() == 0


def test_add_sends_what_the_form_held_when_it_was_pressed(board):
    base, browser, _ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    sent, go = _add_sheet(page)
    first = Held(page, "**/pursuits/add", {1})
    _add(page, go, "Invented Lantern Keeper")
    _until(page, first, 1)
    _add(page, go, "Invented Second Lantern")
    page.fill(ADD_TITLE, "Invented Thi")
    first.release()
    _wait_for(page, lambda: len(sent) == 2, lambda: f"only {_titles(sent)} were sent")
    page.wait_for_timeout(1500)
    assert _titles(sent) == [["Invented Lantern Keeper"], ["Invented Second Lantern"]]
    assert page.locator(ADD_TITLE).input_value() == "Invented Thi", "the words being typed went"
    assert page.locator("#ap-add.is-open").count() == 1


def _three_waiting(page, ids):
    first = Held(page, f"**/pursuits/{ids[PRODUCT]}/status", {1})
    for title in (PRODUCT, ANALYST, SENIOR):
        _move(page, ids[title], "screening")
        page.wait_for_timeout(100)
    _until(page, first, 1)
    return first


def test_changes_still_waiting_are_sent_when_another_page_is_opened(board):
    base, browser, ids = board
    # The animated page change crashes the test WebKit on Windows (D-TEST-37102).
    still = sys.platform == "win32" and browser.browser_type.name == "webkit"
    page = _open(browser, f"{base}/pursuits", CARD,
                 reduced_motion="reduce" if still else "no-preference")
    sent = _posts(page, "/status")
    first = _three_waiting(page, ids)
    page.evaluate("KUI.go('/sources')")
    page.wait_for_selector("#src-list")
    first.release()
    _wait_for(page, lambda: len(sent) == 3, lambda: f"only {sent} were sent")
    page.wait_for_timeout(500)
    assert len(sent) == 3
    again = _open(browser, f"{base}/pursuits", CARD)
    assert len({_col(again, ids[t]) for t in (PRODUCT, ANALYST, SENIOR)}) == 1


def test_changes_still_waiting_are_sent_when_the_window_loads_a_new_document(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    # The database is busy, so the server itself is slow: with a route on, the test browser never
    # lets go of what a page sends as it is unloaded.
    busy = sqlite3.connect(paths.db_path(), isolation_level=None)
    busy.execute("BEGIN IMMEDIATE")
    try:
        for title in (PRODUCT, ANALYST, SENIOR):
            _move(page, ids[title], "screening")
            page.wait_for_timeout(100)
        page.goto(f"{base}/about")
        page.wait_for_timeout(300)
    finally:
        busy.rollback()
        busy.close()

    again = _open(browser, f"{base}/pursuits", CARD)
    for _ in range(10):  # the server may still be at it when the first look is taken
        if _col(again, ids[ANALYST]) == _col(again, ids[SENIOR]):
            break
        again.wait_for_timeout(500)
        again.reload()
        again.wait_for_selector(CARD)
    assert _col(again, ids[ANALYST]) == _col(again, ids[SENIOR]), "a waiting change was lost"


def _database_busy():
    con = sqlite3.connect(paths.db_path(), isolation_level=None)
    con.execute("BEGIN IMMEDIATE")
    return con


def _stages(card):
    """The stages the server gave a card, in the order it wrote them."""
    con = sqlite3.connect(paths.db_path())
    try:
        return [row[0] for row in con.execute(
            "select to_status from status_event where pursuit_id = ? order by id", (card,))]
    finally:
        con.close()


STAGES = ("preparing", "screening", "applied")


def test_leaving_with_changes_waiting_asks_first_and_staying_keeps_their_order(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    card, asked = ids[PRODUCT], []
    before = len(_stages(card))
    page.on("dialog", lambda d: (asked.append(d.type), d.dismiss()))
    busy = _database_busy()
    try:
        for stage in STAGES:
            _move(page, card, stage)
            page.wait_for_timeout(100)
        page.evaluate("() => { window.__same = 1; setTimeout(() => location.reload(), 0); }")
        _wait_for(page, lambda: asked, lambda: "the page left without a word")
    finally:
        busy.rollback()
        busy.close()
    _wait_col(page, card, _col(page, ids[SENIOR]))
    _wait_for(page, lambda: len(_stages(card)) == before + 3, lambda: str(_stages(card)))
    assert asked == ["beforeunload"]
    assert page.evaluate("window.__same") == 1
    assert _stages(card)[before:] == list(STAGES)
    page.evaluate("() => setTimeout(() => location.reload(), 0)")  # nothing waits: not asked
    page.wait_for_function("() => !window.__same")
    assert asked == ["beforeunload"]


def test_leaving_all_the_same_sends_the_last_stage_of_each_card(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    first, other = ids[PRODUCT], ids[ANALYST]
    was = {card: len(_stages(card)) for card in (first, other)}
    busy = _database_busy()
    try:
        _move(page, first, "preparing")  # on its way
        for card, stage in ((other, "preparing"), (first, "screening"), (other, "screening"),
                            (first, "applied")):
            page.wait_for_timeout(100)
            _move(page, card, stage)
        page.goto(f"{base}/about")  # the test browser says yes to the question
        page.wait_for_timeout(300)
    finally:
        busy.rollback()
        busy.close()
    _wait_for(page, lambda: len(_stages(first)) >= was[first] + 2
              and len(_stages(other)) >= was[other] + 1,
              lambda: f"{_stages(first)} {_stages(other)}")
    page.wait_for_timeout(1000)  # and no stage that was passed over is sent after them
    assert sorted(_stages(first)[was[first]:]) == ["applied", "preparing"]
    assert _stages(other)[was[other]:] == ["screening"]


def test_the_board_answers_while_a_role_is_being_added(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    sent, go = _add_sheet(page)
    held = []

    def answered_late(route):
        held.append((route, route.fetch()))  # drawn before the move below

    page.route("**/pursuits/add", answered_late)
    _add(page, go, "Invented Lantern Keeper")
    _wait_for(page, lambda: held, lambda: "Add was not sent")
    page.locator("#ap-add-form [data-k-close]").click()
    page.wait_for_selector("#ap-add.is-open", state="detached")
    page.locator(f'.ap-card[data-id="{ids[ANALYST]}"]').click(position={"x": 12, "y": 12})
    page.wait_for_selector("#ap-panel.is-open", timeout=5000)
    page.keyboard.press("Escape")
    page.wait_for_selector("#ap-panel.is-open", state="detached")
    target = _col(page, ids[SENIOR])
    _move(page, ids[PRODUCT], "applied")
    _wait_col(page, ids[PRODUCT], target)
    held[0][0].fulfill(response=held[0][1])
    page.wait_for_selector(f'{CARD}:has-text("Invented Lantern Keeper")')
    page.wait_for_timeout(500)
    assert _col(page, ids[PRODUCT]) == target, "an older board was drawn over the move"
    assert len(sent) == 1


@pytest.mark.parametrize("sheet", ["open", "closed"])
def test_a_role_that_was_not_added_is_told_where_the_person_is(board, sheet):
    base, browser, _ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    page.get_by_test_id("add-role").click()
    page.wait_for_selector("#ap-add.is-open")
    first = Held(page, "**/pursuits/add", {1})
    page.locator('#ap-add-form button[type="submit"]').click()
    _until(page, first, 1)
    if sheet == "closed":
        page.locator("#ap-add-form [data-k-close]").click()
        page.wait_for_selector("#ap-add.is-open", state="detached")
    first.release()
    words = "Paste the posting text or a link to it first."
    page.wait_for_function(
        "t => document.querySelector('#ap-add-err').textContent === t", arg=words)
    page.wait_for_timeout(1200)
    told = [t.strip() for t in page.locator(TOLD).all_inner_texts()]
    assert told == ([] if sheet == "open" else [words])


def test_an_answer_that_never_comes_lets_the_next_press_go_and_is_told(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD)
    sent = _posts(page, "/status")
    first = Held(page, "**/pursuits/*/status", {1})
    _move(page, ids[PRODUCT], "applied")
    _until(page, first, 1)
    _move(page, ids[ANALYST], "applied")
    page.wait_for_selector(f'{TOLD}:has-text("taking too long to answer")', timeout=45000)
    _wait_col(page, ids[ANALYST], _col(page, ids[SENIOR]))
    assert [path for path, _ in sent] == [f"pursuits/{ids[t]}/status" for t in (PRODUCT, ANALYST)]


class Saved:
    """The server does what each request asks at once, and its answer is kept back."""

    def __init__(self, page, url):
        self.kept = []
        page.route(url, lambda route: self.kept.append((route, route.fetch())))

    def answer(self):
        for route, response in self.kept:
            try:
                route.fulfill(response=response)
            except PlaywrightError:
                pass  # the page has given this request up
        self.kept = []


LATE = f'{TOLD}:has-text("taking too long to answer")'


def _gets(page, path):
    out = []
    page.on("request", lambda r: out.append(r.url)
            if r.method == "GET" and r.url.split("?")[0].endswith(path) else None)
    return out


def test_a_late_answer_leaves_the_saved_mark_on_the_card(board):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD, clock=True)
    card = ids[ANALYST]
    marked = f'.ap-card[data-id="{card}"][data-pri="1"]'
    assert page.locator(marked).count() == 0
    sent, reads = _posts(page, "/priority"), _gets(page, "/pursuits")
    late = Saved(page, "**/pursuits/*/priority")
    _more(page, card, "priority")
    _wait_for(page, lambda: late.kept, lambda: "the press was not sent")
    _more(page, card, "priority")  # still "Mark high priority": the same press again
    _add_sheet(page)
    page.locator(ADD_TITLE).fill("Invented Lantern Ke")  # typing elsewhere is kept
    page.clock.fast_forward(31000)
    page.wait_for_selector(LATE)
    page.wait_for_selector(marked, state="attached")
    assert len(reads) == 1
    assert page.evaluate(f"document.activeElement.matches('{ADD_TITLE}')")
    assert page.locator(ADD_TITLE).input_value() == "Invented Lantern Ke"
    late.answer()
    page.wait_for_timeout(700)
    assert (len(sent), len(reads), page.locator(marked).count()) == (1, 1, 1)
    page.unroute("**/pursuits/*/priority")
    page.keyboard.press("Escape")
    page.wait_for_selector("#ap-add", state="hidden")  # the sheet has faded out
    page.locator(f'.ap-card[data-id="{card}"] [data-more]').click(force=True)
    pick = page.locator('#ap-menu-more [data-more-pick="priority"]')
    assert pick.inner_text() == "Remove high priority"
    pick.click()  # and now it is a press of its own
    page.wait_for_selector(marked, state="detached")
    assert len(sent) == 2


@pytest.mark.parametrize("typing", [False, True])
def test_a_late_answer_draws_the_open_panel_but_not_over_typing(board, typing):
    base, browser, ids = board
    page = _open(browser, f"{base}/pursuits", CARD, clock=True)
    card = ids[ANALYST]
    page.locator(f'.ap-card[data-id="{card}"]').click(position={"x": 12, "y": 12})
    page.wait_for_selector("#ap-panel.is-open")
    stage = page.locator("#ap-panel [data-stage-menu]").first
    was, notes = stage.inner_text(), page.locator("#ap-panel textarea[name=notes]")
    sent = _posts(page, "/status")
    late = Saved(page, "**/pursuits/*/status")
    stage.click()
    page.locator('#ap-menu-stage [data-stage-pick="applied"]').press("Enter")
    _wait_for(page, lambda: late.kept, lambda: "the press was not sent")
    if typing:
        notes.fill("Ask about the invented wo")
    page.clock.fast_forward(31000)
    page.wait_for_selector(LATE)
    _wait_col(page, card, _col(page, ids[SENIOR]))
    if not typing:
        page.wait_for_function(
            "t => document.querySelector('#ap-panel [data-stage-menu]').innerText !== t", arg=was)
    page.wait_for_timeout(500)
    assert len(sent) == 1
    assert notes.input_value() == ("Ask about the invented wo" if typing else "")
    assert page.evaluate("document.activeElement.name === 'notes'") is typing


def test_a_late_answer_draws_nothing_on_the_page_opened_since(board):
    base, browser, ids = board
    still = sys.platform == "win32" and browser.browser_type.name == "webkit"
    page = _open(browser, f"{base}/pursuits", CARD, clock=True,
                 reduced_motion="reduce" if still else "no-preference")
    late = Saved(page, "**/pursuits/*/priority")
    _more(page, ids[ANALYST], "priority")
    _wait_for(page, lambda: late.kept, lambda: "the press was not sent")
    page.evaluate("KUI.go('/sources')")
    page.wait_for_selector("#src-list")
    page.wait_for_timeout(700)
    reads = _gets(page, "/pursuits")
    page.clock.fast_forward(31000)
    page.wait_for_selector(LATE)
    page.wait_for_timeout(700)
    assert reads == []
    assert page.locator("#src-list").count() == 1
    assert page.locator("#apps-board").count() == 0


def test_a_role_added_with_a_late_answer_is_shown(board):
    base, browser, _ids = board
    page = _open(browser, f"{base}/pursuits", CARD, clock=True)
    sent, go = _add_sheet(page)
    late = Saved(page, "**/pursuits/add")
    _add(page, go, "Invented Lantern Keeper")
    _wait_for(page, lambda: late.kept, lambda: "Add was not sent")
    page.clock.fast_forward(100_000)  # a link may still be being read
    page.wait_for_timeout(300)
    assert page.locator(LATE).count() == 0
    page.clock.fast_forward(81_000)
    page.wait_for_selector(LATE)
    page.wait_for_selector(f'{CARD}:has-text("Invented Lantern Keeper")', state="attached")
    late.answer()
    page.wait_for_timeout(500)
    assert len(sent) == 1
    assert page.locator("#ap-add-form.htmx-request").count() == 0
    assert page.locator(ADD_TITLE).input_value() == "Invented Lantern Keeper"


@pytest.mark.parametrize("read", ["answers", "fails", "is late"])
def test_a_late_answer_opens_the_folded_source_again(sources_live, read):
    base, browser = sources_live
    page = _open(browser, f"{base}/sources", ".src-row", clock=True)
    source = _switches(page)[0]
    sent, reads = _posts(page, "/toggle"), _gets(page, "/sources/list")
    late = Saved(page, "**/sources/*/toggle")
    if read != "answers":
        page.route("**/sources/list", lambda r: r.abort() if read == "fails" else None)
    _flip(page, source)
    _wait_for(page, lambda: late.kept, lambda: "the switch was not sent")
    page.fill("#src-q", "e")
    page.clock.fast_forward(31000)
    page.wait_for_selector(LATE)
    if read == "is late":
        _wait_for(page, lambda: reads, lambda: "the list was not asked for")
        page.clock.fast_forward(31000)
    page.wait_for_function(
        """id => { const b = document.querySelector(`[data-src-toggle='${id}']`);
          return b && !b.disabled && !b.closest('.k-item-out'); }""", arg=source)
    late.answer()
    page.wait_for_timeout(700)
    assert (len(sent), len(reads)) == (1, 1)
    assert source not in _switches(page)
    assert page.locator(TOLD).count() <= 1
    assert page.evaluate("document.activeElement.id") == "src-q"
    assert page.input_value("#src-q") == "e"


# ------------------------------------------------------------------ Role and Interview prep

def test_an_undo_still_waiting_is_never_drawn_into_the_next_role(launch, monkeypatch):  # noqa: F811
    with _live(role, launch, monkeypatch, monkeypatch) as (base, browser, ids):
        page = _open(browser, f"{base}/opportunities/{ids['strong']}", ".rl-mrow")
        for text in (role._PROCESS, "SQL and forecasting"):
            row = role._row(page, text)
            row.get_by_test_id("match-pencil").click()
            row.get_by_test_id("pick-not_me").click()
            row.get_by_test_id("match-save").click()
            page.wait_for_timeout(1200)
        first = Held(page, "**/role/match*", {1})
        undo = page.locator(".k-toast:not(.is-leaving) .k-toast__undo")
        undo.first.click()
        _until(page, first, 1)
        page.wait_for_timeout(500)
        undo.first.click()
        page.wait_for_timeout(600)
        page.get_by_test_id("rl-next").click()
        page.wait_for_selector("h1:has-text('Process Improvement Lead')")
        page.wait_for_timeout(800)
        rows = page.locator(".rl-mrow").all_inner_texts()
        first.release()
        page.wait_for_timeout(2000)
        assert page.locator(".rl-mrow").all_inner_texts() == rows
        here = page.locator("#rl-body").get_attribute("data-opp")
        posts = page.eval_on_selector_all(
            "#rl-match [hx-post]", "els => els.map(e => e.getAttribute('hx-post'))")
        assert posts and all(p.startswith(f"/opportunities/{here}/") for p in posts), posts


def test_an_undo_still_waiting_is_never_drawn_over_the_tab_opened_since(launch, monkeypatch):  # noqa: F811
    with _live(prep, launch, monkeypatch) as (base, browser, *_rest):
        page = _open(browser, f"{base}/prep", "#pp-layout")
        tab = page.locator("#pp-layout").get_attribute("data-tab")
        other = page.locator(".pp-tab:not(.is-on)").first
        first = Held(page, f"**/prep*?tab={tab}", {1})
        page.route(f"**/prep/*?tab={tab}", first._on)
        page.evaluate("""() => { for (const _ of [1, 2])
          document.dispatchEvent(new CustomEvent('kestrel:undone', { detail: {} })); }""")
        _until(page, first, 1)
        other.click()
        page.wait_for_function(
            "t => document.querySelector('#pp-layout').dataset.tab !== t", arg=tab)
        now = page.locator("#pp-layout").get_attribute("data-tab")
        page.wait_for_timeout(500)
        first.release()
        page.wait_for_timeout(1500)
        assert page.locator("#pp-layout").get_attribute("data-tab") == now


# ------------------------------------------------------------------------------ Pipeline

def test_three_quick_bulk_actions_are_all_sent(launch, monkeypatch):  # noqa: F811
    with _live(pipeline, launch, monkeypatch) as (base, browser, *_rest):
        page = _open(browser, f"{base}/opportunities", '[data-testid="pl-row"]')
        sent = _posts(page, "/mark-reviewed")
        first = Held(page, "**/pipeline/bulk/*", {1})
        for n in range(3):
            page.click(f".pl-row >> nth={n} >> .pl-ck")
            page.wait_for_selector("#pl-bulk.is-on")
            page.click("#pl-bulk [data-bulk=mark-reviewed]")
            page.wait_for_timeout(100)
            page.click(f".pl-row >> nth={n} >> .pl-ck")
            page.wait_for_function("() => !document.querySelector('#pl-bulk.is-on')")
        _until(page, first, 1)
        first.release()
        _wait_for(page, lambda: len(sent) == 3, lambda: f"only {sent} were sent")
        page.wait_for_timeout(300)
        assert len({f["ids"][0] for _, f in sent}) == len(sent) == 3


def test_a_late_bulk_answer_asks_for_the_list_once(launch, monkeypatch):  # noqa: F811
    with _live(pipeline, launch, monkeypatch) as (base, browser, *_rest):
        page = _open(browser, f"{base}/opportunities", '[data-testid="pl-row"]', clock=True)
        sent, reads = _posts(page, "/mark-reviewed"), _gets(page, "/opportunities")
        late = Saved(page, "**/pipeline/bulk/*")
        page.click(".pl-row >> nth=0 >> .pl-ck")
        page.wait_for_selector("#pl-bulk.is-on")
        page.click("#pl-bulk [data-bulk=mark-reviewed]")
        _wait_for(page, lambda: late.kept, lambda: "the action was not sent")
        before = len(reads)
        page.clock.fast_forward(31000)
        page.wait_for_selector(LATE)
        _wait_for(page, lambda: len(reads) > before, lambda: "the list was not asked for")
        late.answer()
        page.wait_for_timeout(700)
        assert (len(sent), len(reads)) == (1, before + 1)


# ------------------------------------------------------------------------------ Settings

ACCESS = '[data-testid="st-access-switch"]'


@pytest.fixture
def settings_live(launch, monkeypatch):  # noqa: F811
    """Settings with Access from other devices on."""
    monkeypatch.setattr("kestrel.web.auth.lan_host_ip", lambda: "192.168.1.20")
    with _live(settings, launch, monkeypatch) as (base, browser):
        httpx.post(f"{base}/settings/privacy/access", data={"on": "1", "ack": "on"})
        yield base, browser


def _access_on(base):
    """Whether the server lets other devices in."""
    card = httpx.get(f"{base}/settings/privacy/access").text
    return "checked" in card.split('role="switch"', 1)[1].split(">", 1)[0]


def _turn_off(page):
    page.click(f"{ACCESS} + .k-switch__track")


def test_turning_off_access_is_sent_while_settings_is_still_loading(settings_live):
    base, browser = settings_live
    page = browser.new_context(**VIEW).new_page()
    sent = _posts(page, "/privacy/access")
    slow = Held(page, "**/settings/section/roles", {1})  # loads quietly, once the page is up
    page.goto(f"{base}/settings#privacy")
    _until(page, slow, 1)
    page.wait_for_timeout(300)
    _turn_off(page)
    page.evaluate("location.hash = '#preferences'")
    with page.expect_response("**/settings/ui"):
        page.locator("[data-st-avatar]:not(.is-on)").first.click()  # draws the picture again
    page.wait_for_timeout(500)
    slow.release()
    _wait_for(page, lambda: sent, lambda: "access was never turned off")
    page.wait_for_function("""() => ['roles', 'scoring'].every(
        s => document.querySelector('#st-sec-' + s + ' .st-card'))""")
    page.wait_for_function(f"() => !document.querySelector('{ACCESS}').checked")
    assert [form for _, form in sent] == [{"on": ["0"]}]
    assert not _access_on(base)


def test_turning_off_access_is_sent_once_and_undo_puts_it_back(settings_live):
    base, browser = settings_live
    page = _open(browser, f"{base}/settings#privacy", ACCESS, reduced_motion="reduce")
    sent = _posts(page, "/privacy/access")
    _turn_off(page)
    page.wait_for_selector(f'{TOLD}:has-text("can no longer open Kestrel")')
    assert not page.is_checked(ACCESS) and not _access_on(base)
    page.click(".k-toast__undo")
    page.wait_for_function(f"() => document.querySelector('{ACCESS}').checked")
    assert len(sent) == 1 and _access_on(base)


@pytest.mark.parametrize("answer", ["fails", "is refused", "is late"])
def test_access_that_was_not_turned_off_is_told_and_shown_as_it_is(settings_live, answer):
    base, browser = settings_live
    page = _open(browser, f"{base}/settings#privacy", ACCESS, clock=True, reduced_motion="reduce")
    held = []
    page.route("**/settings/privacy/access", lambda r: r.continue_() if r.request.method == "GET"
               else {"fails": r.abort, "is refused": lambda: r.fulfill(status=500, body=""),
                     "is late": lambda: held.append(r)}[answer]())
    _turn_off(page)
    if answer == "is late":
        _wait_for(page, lambda: held, lambda: "the press was not sent")
        page.clock.fast_forward(31000)
    expect(page.locator(TOLD)).to_be_visible()
    page.wait_for_function(f"() => document.querySelector('{ACCESS}').checked")
    page.wait_for_timeout(500)
    assert page.is_checked(ACCESS) and _access_on(base)
    assert page.locator(TOLD).count() == 1


@pytest.mark.parametrize("how", ["opened", "loaded quietly"])
def test_a_section_that_took_too_long_is_loaded_when_it_is_opened(settings_live, how):
    base, browser = settings_live
    page = browser.new_context(**VIEW).new_page()
    page.clock.install()
    slow = Held(page, "**/settings/section/roles", {1})
    page.goto(f"{base}/settings" + ("#roles" if how == "opened" else ""))
    page.wait_for_selector('[data-testid="st-nav-computer"]')
    _until(page, slow, 1)
    page.clock.fast_forward(31000)
    if how == "opened":
        expect(page.locator(LATE)).to_be_visible()
        page.evaluate("location.hash = '#computer'")
        page.wait_for_selector("#st-sec-roles", state="hidden")
    page.wait_for_timeout(300)
    page.evaluate("location.hash = '#roles'")
    expect(page.locator("#st-sec-roles .st-card").first).to_be_visible()
    assert slow.n == 2


@pytest.mark.parametrize("how", ["opened", "loaded quietly"])
def test_a_section_that_failed_says_so_and_is_loaded_when_it_is_opened_again(settings_live, how):
    base, browser = settings_live
    page = browser.new_context(**VIEW).new_page()
    asked: list[str] = []

    def answer(route):
        asked.append(route.request.url)
        if len(asked) == 1:
            route.fulfill(status=500, body="no")
        else:
            route.continue_()

    page.route("**/settings/section/roles", answer)
    with page.expect_response("**/settings/section/roles") as first:
        page.goto(f"{base}/settings" + ("#roles" if how == "opened" else ""))
    assert first.value.status == 500
    if how == "opened":
        page.wait_for_selector('#st-sec-roles :text("could not load this page")')
        page.evaluate("location.hash = '#computer'")
        page.wait_for_selector("#st-sec-roles", state="hidden")
    page.wait_for_timeout(300)
    page.evaluate("location.hash = '#roles'")
    page.wait_for_selector("#st-sec-roles .st-card")
    assert len(asked) == 2
