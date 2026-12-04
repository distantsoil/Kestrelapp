"""#305: the resume import is never a dead end.

After a file is read, its text can be edited; the chosen file can be removed in one visible step;
when a file and pasted text both exist the screen says which one Kestrel will read, and text
pasted after the file wins. The server's read and proposal answers are stubbed in the browser;
nothing leaves the machine. Gated like the other live-browser tests: KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from tests import profile_seed
from tests.browser import launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_TEXT = "Pat Example\n## Experience\nAcme | Town, ST  Jan 2020 - Dec 2022\n- Ran the desk.\n"
_FILE = {"name": "cv.txt", "mimeType": "text/plain", "buffer": _TEXT.encode()}


_DRAFT = "Sam Sample\n- Pasted line.\n"


@pytest.fixture(params=["chromium", "webkit"])
def live(request):
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    master_id = profile_seed.seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        if request.param == "webkit":
            try:
                browser = p.webkit.launch()
            except PlaywrightError as exc:  # not installed here: say so, never pass silently
                pytest.skip(f"Browser unavailable: webkit ({type(exc).__name__})")
        else:
            browser = launch_sync(p)
        yield base, browser, master_id
        browser.close()


class Sent(list):
    """What the server's read step received, one record per request: the `source` field, the
    uploaded file's name ("" when none) and the pasted text."""

    def source(self) -> str:
        return self[-1]["source"]

    def text(self) -> str:
        return self[-1]["text"].replace("\r\n", "\n")

    def file(self) -> str:
        return self[-1]["file"]


@pytest.fixture
def page(live, monkeypatch):
    import asyncio

    from kestrel.web.pages import documents

    async def _never_answers(request, track):  # the proposal is "processing" for the whole test
        await asyncio.sleep(3600)

    monkeypatch.setattr(documents, "_import_markdown", _never_answers)
    base, browser, master_id = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = ctx.new_page()
    pg.set_default_timeout(4000)
    pg.sent = Sent()
    real = documents._read_source

    async def spy(form):
        up = form.get("file")
        pg.sent.append({"source": str(form.get("source") or ""),
                        "text": str(form.get("text") or ""),
                        "file": str(getattr(up, "filename", "") or "")})
        return await real(form)

    monkeypatch.setattr(documents, "_read_source", spy)
    pg.goto(f"{base}/documents?master_id={master_id}")
    pg.wait_for_selector("#import-form")
    wait_for_layout(pg)
    yield pg
    ctx.close()


def _files(pg) -> int:
    return pg.evaluate("document.querySelector('#import-form input[type=file]').files.length")


def _say(pg) -> str:
    return pg.inner_text('[data-testid="import-source"]').lower()


def _submit(pg):
    n = len(pg.sent)
    pg.click("#import-form button[type=submit]")
    for _ in range(40):
        if len(pg.sent) > n:
            return
        pg.wait_for_timeout(50)
    raise AssertionError("the read request was never sent")


def _read_once(pg):
    pg.set_input_files("#import-form input[type=file]", _FILE)
    _submit(pg)
    pg.wait_for_selector('[data-testid="import-edit-text"]')


def test_the_read_text_can_be_edited(page):
    _read_once(page)
    page.click('[data-testid="import-edit-text"]')
    box = page.locator("#import-form textarea[name=text]")
    assert box.input_value().strip() == _TEXT.strip()
    box.fill(box.input_value() + "- Added by hand.\n")
    assert _files(page) == 0  # the edited text, not the file, is what is read next
    assert page.query_selector('[data-testid="import-extracted"]') is None
    _submit(page)
    assert page.sent.source() == "paste" and page.sent.file() == ""
    assert "Added by hand" in page.sent.text()


def test_a_chosen_file_can_be_removed_in_one_step(page):
    page.set_input_files("#import-form input[type=file]", _FILE)
    assert _files(page) == 1
    page.click('[data-testid="import-remove-file"]')
    assert _files(page) == 0
    assert not page.is_visible('[data-testid="import-remove-file"]')


def test_text_pasted_after_a_file_wins_and_the_screen_says_so(page):
    page.set_input_files("#import-form input[type=file]", _FILE)
    assert "cv.txt" in _say(page)
    page.fill("#import-form textarea[name=text]", _DRAFT)
    assert _files(page) == 0 and "pasted text" in _say(page)
    _submit(page)
    assert page.sent.source() == "paste" and page.sent.file() == ""
    assert page.sent.text() == _DRAFT


def test_a_file_chosen_after_pasting_can_be_swapped_back_to_the_pasted_text(page):
    page.fill("#import-form textarea[name=text]", _DRAFT)
    page.set_input_files("#import-form input[type=file]", _FILE)
    assert "cv.txt" in _say(page)
    _submit(page)
    assert page.sent.source() == "file" and page.sent.file() == "cv.txt"
    page.click('[data-testid="import-use-pasted"]')
    assert _files(page) == 0 and "pasted text" in _say(page)
    _submit(page)
    assert page.sent.source() == "paste" and page.sent.file() == ""
    assert page.sent.text() == _DRAFT


@pytest.mark.parametrize("how", ["start-over", "remove-file"])
def test_removing_after_a_read_clears_everything_and_frees_the_form(page, how):
    _read_once(page)
    page.wait_for_selector('[data-testid="import-processing"]')
    assert page.is_disabled("#import-form button[type=submit]")  # one import at a time
    if how == "start-over":
        page.click('[data-testid="import-start-over"]')
    else:
        page.click('[data-testid="import-remove-file"]')
    assert _files(page) == 0
    assert page.query_selector('[data-testid="import-extracted"]') is None
    assert page.query_selector('[data-testid="import-processing"]') is None
    assert page.inner_text("#import-proposal").strip() == ""
    assert page.is_enabled("#import-form button[type=submit]")
    assert page.evaluate("document.activeElement.tagName") != "BODY"
    page.fill("#import-form textarea[name=text]", _DRAFT)
    _submit(page)
    assert page.sent.source() == "paste" and page.sent.file() == ""


def test_the_controls_are_reachable_by_tab_and_the_status_is_live(page):
    assert page.get_attribute('[data-testid="import-source"]', "aria-live") == "polite"
    page.set_input_files("#import-form input[type=file]", _FILE)
    page.focus("#import-form input[type=file]")
    for _ in range(8):
        page.keyboard.press("Tab")
        if page.evaluate("document.activeElement.dataset.testid") == "import-remove-file":
            break
    assert page.evaluate("document.activeElement.dataset.testid") == "import-remove-file"
    page.keyboard.press("Enter")
    assert _files(page) == 0
    assert page.evaluate("document.activeElement.tagName") != "BODY"


def test_after_a_reload_the_status_matches_the_boxes(page):
    page.fill("#import-form textarea[name=text]", _DRAFT)
    page.set_input_files("#import-form input[type=file]", _FILE)
    page.reload()
    page.wait_for_selector("#import-form")
    box = page.input_value("#import-form textarea[name=text]").strip()
    says = _say(page)
    expected = "kestrel will read your pasted text." if box else ""
    assert says.strip() == expected
    assert _files(page) == 0
    assert page.get_attribute("#import-form [data-imp-source-field]", "value") == (
        "paste" if box else "")


# ---- Edit never replaces what is in the box (round 4) -----------------------------------------
_BOX = "#import-form textarea[name=text]"
_MARK = "--- text read from cv.txt ---"
_BOTH = ("Your pasted text and the text read from the file are both in the box below, separated "
         "by a line. Delete what you do not want, then read again.")


def test_edit_with_an_empty_box_just_fills_it(page):
    _read_once(page)
    page.click('[data-testid="import-edit-text"]')
    assert page.input_value(_BOX).strip() == _TEXT.strip()
    assert _MARK not in page.input_value(_BOX)
    assert _BOTH.lower() not in _say(page)


def test_edit_with_text_in_the_box_adds_the_read_text_below_it_and_says_so(page):
    page.fill(_BOX, _DRAFT)
    _read_once(page)
    page.click('[data-testid="import-edit-text"]')
    box = page.input_value(_BOX).replace("\r\n", "\n")
    expected = _DRAFT.rstrip() + "\n" + _MARK + "\n" + _TEXT.strip()  # both, one marker
    assert box == expected
    assert _BOTH.lower() in _say(page)
    assert page.query_selector('[data-testid="import-restore-draft"]') is None  # no saved list


def test_typing_after_an_edit_loses_nothing(page):
    page.fill(_BOX, _DRAFT)
    _edit_after_read(page)
    page.click(_BOX)
    page.keyboard.type("XYZ")
    page.keyboard.press("Escape")
    box = page.input_value(_BOX)
    assert "XYZ" in box and _DRAFT.strip() in box and _MARK in box
    assert _TEXT.strip() in box.replace("XYZ", "")  # the caret sat inside the read text
    _submit(page)
    assert page.sent.source() == "paste" and page.sent.file() == ""
    assert _MARK in page.sent.text()


def _edit_after_read(pg):
    _read_once(pg)
    pg.click('[data-testid="import-edit-text"]')


def test_remove_and_start_again_never_touch_the_box(page):
    for control in ("import-start-over", "import-remove-file"):
        page.fill(_BOX, _DRAFT)
        _read_once(page)
        page.click(f'[data-testid="{control}"]')
        assert page.input_value(_BOX) == _DRAFT


def test_nothing_is_kept_outside_the_page(page):
    page.fill(_BOX, _DRAFT)
    _edit_after_read(page)
    held = page.evaluate("""() => [window.sessionStorage, window.localStorage].flatMap(
      (st) => Object.keys(st).map((k) => k + "=" + st.getItem(k)))""")
    assert not [h for h in held if "Pasted line" in h or "Ran the desk" in h or "kImport" in h]


def test_after_a_reload_the_status_describes_the_box_it_finds(page):
    page.fill(_BOX, _DRAFT)
    _edit_after_read(page)
    page.reload()
    page.wait_for_selector("#import-form")
    box = page.input_value(_BOX)  # whatever the browser restored
    both = _BOTH.lower() in _say(page)
    assert both == (_MARK in box)
    assert page.query_selector('[data-testid="import-restore-draft"]') is None


def test_an_accepted_import_clears_nothing_it_does_not_own(page):
    page.fill(_BOX, _DRAFT)
    _edit_after_read(page)
    before = (page.input_value(_BOX), _say(page))
    page.evaluate("""() => {
      const f = document.createElement('form');
      f.setAttribute('hx-post', '/api/documents/import/accept');
      document.body.appendChild(f);
      document.body.dispatchEvent(new CustomEvent('htmx:afterRequest',
        { bubbles: true, detail: { elt: f, successful: true } }));
    }""")
    assert (page.input_value(_BOX), _say(page)) == before
