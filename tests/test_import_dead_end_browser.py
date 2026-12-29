"""#305: the resume import is never a dead end.

After a file is read, its text can be edited; the chosen file can be removed in one visible step;
when a file and pasted text both exist the screen says which one Kestrel will read, and text
pasted after the file wins. The server's read and proposal answers are stubbed in the browser;
nothing leaves the machine. Gated like the other live-browser tests: KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
import sys

import pytest

from tests import profile_seed
from tests.browser import default_timeout_ms, launch_sync, wait_for_layout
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
            if sys.platform == "win32":
                pytest.skip("WebKit is not run on Windows in this file (D-TEST-3327, #355)")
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
    pg.set_default_timeout(default_timeout_ms())  # the suite's setting, not 4 s (D-TEST-3323)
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
    for _ in range(default_timeout_ms() // 50):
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


def test_an_import_left_midway_can_be_started_again(page):
    """Leaving Documents ends the import, so a new one is sent and shows it (D-UI-20313)."""
    imports = []
    page.on("request", lambda r: imports.append(r.url)
            if r.url.endswith("/api/documents/import") else None)
    _read_once(page)
    page.wait_for_selector('[data-testid="import-working"]')
    assert len(imports) == 1
    page.evaluate("() => document.querySelector('a[href=\"/runs\"]').click()")
    page.wait_for_selector("#rn-dialog", state="attached")
    page.go_back()
    page.wait_for_selector("#import-form")
    _read_once(page)
    page.wait_for_selector('[data-testid="import-working"]')
    assert len(imports) == 2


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


_HELD = """() => [['session', window.sessionStorage], ['local', window.localStorage]].flatMap(
  ([where, st]) => Object.keys(st).map((k) => [where, k, st.getItem(k)]))"""
_KEY = "kestrel-import-draft"


def test_nothing_is_kept_outside_the_page(page):
    """D-UI-997 (#310) changed this: the box's text is kept, but only as one localStorage entry
    under the one Kestrel key; nothing in sessionStorage and no other key holds it."""
    page.fill(_BOX, _DRAFT)
    _edit_after_read(page)
    held = page.evaluate(_HELD)
    holding = [(w, k) for w, k, v in held if "Pasted line" in v or "Ran the desk" in v]
    assert holding == [("local", _KEY)]
    assert not [k for _w, k, _v in held if "kImport" in k]


# ---- #310: the box keeps a local draft across a reload (D-UI-997) -------------------------------
def test_a_reload_restores_the_draft_and_the_status(page):
    page.fill(_BOX, _DRAFT)
    page.reload()
    page.wait_for_selector("#import-form")
    assert page.input_value(_BOX).replace("\r\n", "\n") == _DRAFT
    assert _say(page).strip() == "kestrel will read your pasted text."


def test_clearing_the_box_drops_the_draft(page):
    page.fill(_BOX, _DRAFT)
    page.fill(_BOX, "")
    assert page.evaluate(f"window.localStorage.getItem('{_KEY}')") is None
    page.reload()
    page.wait_for_selector("#import-form")
    assert page.input_value(_BOX) == ""


def test_an_accepted_import_drops_the_draft_and_a_failed_one_keeps_it(page):
    page.fill(_BOX, _DRAFT)
    # A failed accept answers with no event: the draft stays.
    page.evaluate("""() => document.body.dispatchEvent(new CustomEvent('htmx:afterRequest',
      { bubbles: true, detail: { successful: false } }))""")
    assert _held_text(page) == _DRAFT
    # The accept response's HX-Trigger event, as htmx fires it on the accept form.
    page.evaluate("""() => document.body.dispatchEvent(
      new CustomEvent('kestrel-import-accepted', { bubbles: true }))""")
    assert page.evaluate(f"window.localStorage.getItem('{_KEY}')") is None
    page.reload()
    page.wait_for_selector("#import-form")
    assert page.input_value(_BOX) == ""


def test_an_old_draft_never_replaces_what_is_being_typed(page):
    page.fill(_BOX, _DRAFT)
    page.evaluate(f"""() => window.localStorage.setItem('{_KEY}', JSON.stringify({{
      epoch: document.documentElement.getAttribute('data-k-epoch'),
      text: 'An older invented draft.' }}))""")
    page.evaluate("() => window.dispatchEvent(new Event('pageshow'))")
    assert page.input_value(_BOX).replace("\r\n", "\n") == _DRAFT


def _held_text(pg) -> str | None:
    """The text the stored draft holds, or None when there is no draft text."""
    return pg.evaluate(f"""() => {{
      const v = window.localStorage.getItem('{_KEY}');
      if (v === null) return null;
      try {{ const o = JSON.parse(v); return (o && o.text) ? o.text.replace(/\\r\\n/g, '\\n')
                                                          : null; }}
      catch (e) {{ return v; }}
    }}""")


# ---- the review's blocker (D-UI-998 amendment 2): a second tab open during a reset ------------
def test_a_second_tab_open_during_a_reset_cannot_bring_the_draft_back(page, live):
    base = live[0]
    page.fill(_BOX, _DRAFT)  # tab B
    tab_a = page.context.new_page()
    r = tab_a.request.post(f"{base}/onboarding/restart",
                           form={"choice": "clear", "confirm": "RESET", "keep_keys": "on"})
    assert r.ok
    tab_a.goto(f"{base}/documents")  # the first page of the cleared data
    page.click(_BOX)
    page.keyboard.press("End")
    page.keyboard.type("x")  # one keystroke in the tab that was open during the reset
    assert _held_text(page) is None
    fresh = page.context.new_page()
    fresh.goto(f"{base}/documents")
    fresh.wait_for_selector("#import-form")
    assert fresh.input_value(_BOX) == ""
    assert _held_text(fresh) is None


# ---- the round 2 review's blocker (D-UI-998 amendment 3): a restore in this same tab ------------
_SAME_DOC = "() => window.__k310 === 1"


def _documents_in_place(pg, base, master_id):
    """Back to Documents the way the app moves between pages: in place, the same document."""
    # The old page's form is marked, so the wait is for the new page's form (from Documents to
    # Documents the old one would match at once, mid-swap).
    pg.evaluate("""() => { window.__k310 = 1;
      const f = document.getElementById('import-form');
      if (f) f.setAttribute('data-k310-old', '1'); }""")
    pg.evaluate(f"window.KUI.navigate('{base}/documents?master_id={master_id}')")
    pg.wait_for_selector("#import-form:not([data-k310-old])")
    wait_for_layout(pg)
    assert pg.evaluate(_SAME_DOC)  # no full page load happened


def test_a_restore_from_settings_in_this_tab_cannot_bring_the_draft_back(page, live, tmp_path):
    from kestrel.services.backup import create_backup

    base, _browser, master_id = live
    archive = create_backup(tmp_path)
    page.fill(_BOX, _DRAFT)
    assert _held_text(page) == _DRAFT
    before = page.get_attribute("html", "data-k-epoch")
    page.goto(f"{base}/settings#data")
    page.wait_for_selector('[data-testid="st-nav-data"]')
    wait_for_layout(page)
    page.set_input_files("#st-restore-file", str(archive))
    page.wait_for_selector('#st-restore-dialog[aria-hidden="false"]')
    wait_for_layout(page)
    page.click('[data-testid="st-restore-go"]')
    page.wait_for_selector('#st-restore-res [data-testid="st-restored"]')
    page.wait_for_function(
        f"() => document.documentElement.getAttribute('data-k-epoch') !== '{before}'")
    assert _held_text(page) is None  # gone with the answer, before any other page
    _documents_in_place(page, base, master_id)
    assert page.input_value(_BOX) == ""
    assert _held_text(page) is None


def test_an_in_place_page_of_restored_data_never_restores_the_old_draft(page, live, tmp_path):
    """No answer reaches this tab (the restore ran elsewhere): the in-place page change alone
    carries the new epoch."""
    from kestrel.services.backup import create_backup

    base, _browser, master_id = live
    archive = create_backup(tmp_path)
    page.fill(_BOX, _DRAFT)
    r = page.request.post(f"{base}/settings/restore",
                          multipart={"from_settings": "1",
                                     "backup_file": {"name": "kestrel-backup.zip",
                                                     "mimeType": "application/zip",
                                                     "buffer": archive.read_bytes()}})
    assert r.ok and "warnbox" not in r.text()
    page.fill(_BOX, "")
    page.fill(_BOX, _DRAFT)  # typed again on the replaced data's page: kept under its old epoch
    _documents_in_place(page, base, master_id)
    assert page.input_value(_BOX) == ""
    assert _held_text(page) is None


def test_leaving_settings_mid_restore_and_typing_cannot_re_save_the_old_draft(page, live,
                                                                             tmp_path,
                                                                             monkeypatch):
    """#353: the restore's answer moves the tab to the new epoch while a box filled from the old
    data is still on screen; a keystroke there must not re-label the old text as new."""
    import asyncio
    import threading

    from kestrel.services import backup as backup_mod
    from kestrel.services.backup import create_backup

    # The server holds the restore until we say (not page.route: WebKit does not hand this
    # upload to it).
    go, real = threading.Event(), backup_mod.restore_while_running

    async def held_restore(path):
        await asyncio.to_thread(go.wait, 30)
        return await real(path)

    monkeypatch.setattr(backup_mod, "restore_while_running", held_restore)
    base, _browser, master_id = live
    archive = create_backup(tmp_path)
    page.fill(_BOX, _DRAFT)
    before = page.get_attribute("html", "data-k-epoch")
    page.goto(f"{base}/settings#data")
    page.wait_for_selector('[data-testid="st-nav-data"]')
    wait_for_layout(page)
    page.set_input_files("#st-restore-file", str(archive))
    page.wait_for_selector('#st-restore-dialog[aria-hidden="false"]')
    wait_for_layout(page)
    page.click('[data-testid="st-restore-go"]')
    _documents_in_place(page, base, master_id)  # this page belongs to the old data
    assert page.input_value(_BOX).replace("\r\n", "\n") == _DRAFT
    assert page.get_attribute("html", "data-k-epoch") == before  # still unanswered
    go.set()
    page.wait_for_function(
        f"() => document.documentElement.getAttribute('data-k-epoch') !== '{before}'")
    page.click(_BOX)
    page.keyboard.press("End")
    page.keyboard.type("x")
    assert _held_text(page) is None  # nothing is saved under the new epoch
    _documents_in_place(page, base, master_id)
    assert page.input_value(_BOX) == ""
    page.fill(_BOX, _DRAFT)  # a box of the current data still keeps its draft in this tab
    assert _held_text(page) == _DRAFT
    page.goto(f"{base}/documents")
    page.wait_for_selector("#import-form")
    assert page.input_value(_BOX).replace("\r\n", "\n") == _DRAFT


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
