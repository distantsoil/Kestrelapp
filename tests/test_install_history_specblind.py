"""Spec-blind tests for #204 part 2, the "About this install" page, written before it exists.

Written only from the owner-approved texts and choices for #204 part 2 (H1 to H17, the public bug
form field, Q1 to Q3) and the issue's proposal, without any implementation to read. The public
interface used is what already ships: the About page, Settings > Your data, the backup and restore
services (`create_backup`, `restore_backup`, `RestoreResult`), `install_id.short_form` and the
public issue template. The new page is found the way a person finds it, by the "About this
install" link on About, so no route name is assumed; the New install ID control is found by its
label on that page.

The invariant: the install ID and its history never leave this computer unless the person copies
them, and details read from a restored backup are shown as the backup gives them and never taken
as this install's own past.

Choices fixed here: a restore records its history row inside `restore_backup` and a backup inside
`create_backup` (every caller, the CLI, Settings and a reset, goes through them); dates are
written in the person's date format (`ui_settings.format_date`, D-UI-109), and a day on either
side is accepted so a time zone near midnight cannot fail a test.

All IDs, file names, folders and text are invented. Nothing reaches the network."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import zipfile
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import pytest
import yaml

import kestrel
from kestrel.services import install_id
from kestrel.ui_settings import DEFAULT_DATE_FORMAT, format_date
from tests.test_install_id_contract import recorder  # noqa: F401 - a fixture

pytestmark = pytest.mark.usefixtures("_isolate_data_home", "fake_pdf_maker")

SOURCE_ID = "c3c3c3c3-1111-4111-8111-00000000000c"  # the install a backup came from
HERE_ID = "d4d4d4d4-2222-4222-9222-00000000000d"  # this computer
EARLIER_ID = "e5e5e5e5-3333-4333-a333-00000000000e"  # the source's ID before it made a new one

LINK_TEXT = "About this install"  # H1
TITLE = "About this install"  # H2
HISTORY = "History"  # H4
H10 = "Details of a restored backup are shown as the backup gives them."
H13 = ("Your install ID is a random code made on this computer. It says nothing about you or "
       "this computer, and it never leaves this computer unless you copy it.")
H14 = ("To include it in a bug report, copy it here and paste it into the report's Install ID "
       "field.")
H15_BUTTON = "New install ID"
H15_HELP = "Gives this install a new random ID. Your history keeps the old one."
H16_TITLE = "Make a new install ID?"
H16_BODY = "Reports you already sent will show the old ID."
H16_OK = "Make a new ID"
H16_CANCEL = "Cancel"
H17 = "New install ID made."
BUG_LABEL = "Install ID (optional)"
BUG_HELP = ("Copy it from Kestrel's About page (it looks like K-7F3A-91C2). Leave it blank if you "
            "prefer. On its own it says nothing about you.")


# ----------------------------------------------------------------------------- page reading
_BLOCK = {"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "th",
          "section", "article", "header", "footer", "main", "nav", "aside", "br", "summary",
          "details", "button", "dt", "dd", "dl", "table", "form", "dialog", "label", "title"}
_SKIP = {"script", "style", "template"}


class _Text(HTMLParser):
    """The page's text as a person reads it: block elements separate, inline ones run on."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skip += 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _lines(html: str) -> list[str]:
    """Each block of visible text on one line, whitespace collapsed."""
    p = _Text()
    p.feed(html)
    out = []
    for raw in "".join(p.parts).split("\n"):
        line = re.sub(r"\s+", " ", raw).strip()
        line = re.sub(r"\s+([,.:;])", r"\1", line)
        if line:
            out.append(line)
    return out


def _text(html: str) -> str:
    return "\n".join(_lines(html))


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._buf = []

    def handle_data(self, data):
        if self._href is not None:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((re.sub(r"\s+", " ", "".join(self._buf)).strip(), self._href))
            self._href = None


def _links(html: str) -> list[tuple[str, str]]:
    p = _Links()
    p.feed(html)
    return p.links


def _page_url(c) -> str:
    """The new page's address, from the H1 link on About (the way a person reaches it)."""
    about = c.get("/about")
    assert about.status_code == 200
    hrefs = [href for label, href in _links(about.text) if label == LINK_TEXT]
    assert hrefs, f'About has no "{LINK_TEXT}" link (H1)'
    return hrefs[0]


def _client(**kw):
    from starlette.testclient import TestClient

    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), base_url="http://127.0.0.1", **kw)


def _page() -> str:
    with _client() as c:
        r = c.get(_page_url(c))
    assert r.status_code == 200
    return r.text


def _days(day: date) -> list[str]:
    return [re.escape(format_date(day + timedelta(days=d), DEFAULT_DATE_FORMAT))
            for d in (-1, 0, 1)]


def _date_re(*days: date) -> str:
    return "(?:" + "|".join(x for d in days for x in _days(d)) + ")"


def _today() -> date:
    return datetime.now(UTC).date()


def _iso_day(stamp: str) -> date:
    return datetime.fromisoformat(stamp).date()


def _has(lines: list[str], pattern: str) -> bool:
    rx = re.compile(pattern)
    return any(rx.fullmatch(line) for line in lines)


# ------------------------------------------------------------------------------ the data
def _fresh_db() -> None:
    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.db.engine import forget_engine

    forget_engine()
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    migrate.run_migrations(paths.db_path())
    forget_engine()


def _home(monkeypatch, folder: Path) -> None:
    """Move to another install: its own data home and a fresh database."""
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("KESTREL_DATA_HOME", str(folder))
    _fresh_db()


def _set_record(full: str | None, created_at: str | None = "2026-02-03T12:00:00+00:00",
                version: str | None = "0.6.1") -> None:
    from kestrel import paths

    con = sqlite3.connect(str(paths.db_path()))
    try:
        con.execute("DELETE FROM install_identity")
        if full is not None:
            con.execute("INSERT INTO install_identity (slot, install_id, created_at, version, "
                        "updated_at) VALUES (1, ?, ?, ?, '2026-02-03')",
                        (full, created_at, version))
        con.commit()
    finally:
        con.close()


def _stored() -> dict | None:
    from kestrel import paths

    con = sqlite3.connect(str(paths.db_path()))
    try:
        row = con.execute("SELECT install_id, created_at, version FROM install_identity "
                          "WHERE slot = 1").fetchone()
    finally:
        con.close()
    return None if row is None else {"id": row[0], "created_at": row[1], "version": row[2]}


def _ensure() -> dict:
    from kestrel.db.engine import forget_engine, get_sessionmaker

    async def go():
        async with get_sessionmaker()() as s:
            rec = await install_id.ensure(s)
            await s.commit()
            return rec

    forget_engine()
    try:
        return asyncio.run(go())
    finally:
        forget_engine()


def _content() -> tuple[int, int]:
    """Settings files and two documents in this data home; returns (config files, documents)."""
    from kestrel import paths

    paths.seed_config()
    docs = paths.data_dir() / "documents"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "invented-resume-a.pdf").write_bytes(b"%PDF-1.4 invented a")
    (docs / "invented-resume-b.pdf").write_bytes(b"%PDF-1.4 invented b")
    n = sum(1 for p in paths.config_dir().rglob("*") if p.suffix in (".yml", ".yaml"))
    return n, 2


def _backup(folder: Path) -> Path:
    from kestrel.db.engine import forget_engine
    from kestrel.services.backup import create_backup

    forget_engine()
    try:
        return create_backup(folder)
    finally:
        forget_engine()


def _restore(archive: Path):
    from kestrel.db.engine import forget_engine
    from kestrel.services.backup import restore_backup

    forget_engine()
    try:
        result = restore_backup(archive)
    finally:
        forget_engine()
    assert result.db_restored is True
    return result


def _older_backup(folder: Path, name: str, *, source: str | None) -> Path:
    """An archive in the shape the current release writes: the database, with the source's ID
    (or none) in its own table and no date or version of its own anywhere, under a name the
    person chose (so the file name carries no date either). Built from this data home."""
    from kestrel import paths
    from kestrel.services.backup import DB_NAME, snapshot_database

    folder.mkdir(parents=True, exist_ok=True)
    snap = folder / "snap.db"
    snapshot_database(paths.db_path(), snap)
    con = sqlite3.connect(str(snap))
    try:
        con.execute("DELETE FROM install_identity")
        if source is not None:
            con.execute("INSERT INTO install_identity (slot, install_id, created_at, version, "
                        "updated_at) VALUES (1, ?, NULL, NULL, 'u')", (source,))
        con.commit()
    finally:
        con.close()
    archive = folder / name
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(snap, DB_NAME)
    snap.unlink()
    return archive


def _short(full: str) -> str:
    return install_id.short_form(full)


def _restored_from(tmp_path, monkeypatch, *, source_history: bool = False):
    """A backup made by another install (SOURCE_ID), restored onto this one (HERE_ID).
    With `source_history`, the source first made a new ID (from EARLIER_ID) and an earlier
    backup, so its own past is in the archive to be wrongly adopted."""
    _home(monkeypatch, tmp_path / "source-home")
    if source_history:
        _set_record(EARLIER_ID)
        _post_new_id()
        _set_record(SOURCE_ID)  # the new ID, set to a known value
        _backup(tmp_path / "source-earlier-folder")
    else:
        _set_record(SOURCE_ID, created_at="2025-07-08T12:00:00+00:00", version="0.1.9")
    counts = _content()
    archive = _backup(tmp_path / "source-backups")
    _home(monkeypatch, tmp_path / "here-home")
    _set_record(HERE_ID, created_at="2026-03-14T12:00:00+00:00", version="0.7.7")
    result = _restore(archive)
    return result, counts, archive


# ------------------------------------------------------------------------- new install ID
class _Controls(HTMLParser):
    """Every button and form on the page, with the <details> summaries it sits inside."""

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[dict] = []
        self.summaries: list[str | None] = []
        self.forms: list[dict] = []
        self.buttons: list[dict] = []
        self._summary: list[str] | None = None
        self._button: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "details":
            self.summaries.append(None)
        elif tag == "summary":
            self._summary = []
        elif tag == "form":
            self.forms.append({"attrs": a, "inputs": {}})
        elif tag == "input" and self.forms and a.get("type") == "hidden" and a.get("name"):
            self.forms[-1]["inputs"][a["name"]] = a.get("value") or ""
        elif tag == "button":
            self._button = {"attrs": a, "text": [], "in": list(self.summaries),
                            "form": self.forms[-1] if self.forms else None}

    def handle_endtag(self, tag):
        if tag == "details" and self.summaries:
            self.summaries.pop()
        elif tag == "summary" and self._summary is not None:
            if self.summaries:
                self.summaries[-1] = re.sub(r"\s+", " ", "".join(self._summary)).strip()
            self._summary = None
        elif tag == "button" and self._button is not None:
            self._button["text"] = re.sub(r"\s+", " ", "".join(self._button["text"])).strip()
            self.buttons.append(self._button)
            self._button = None

    def handle_data(self, data):
        if self._summary is not None:
            self._summary.append(data)
        if self._button is not None:
            self._button["text"].append(data)


def _controls(html: str) -> _Controls:
    p = _Controls()
    p.feed(html)
    return p


def _new_id_buttons(html: str) -> list[dict]:
    return [b for b in _controls(html).buttons if b["text"] == H15_BUTTON]


def _post_new_id() -> None:
    """Press New install ID as the page wires it (hx-post or its form), past the confirm."""
    with _client() as c:
        html = c.get(_page_url(c)).text
        buttons = _new_id_buttons(html)
        assert buttons, f'the page has no "{H15_BUTTON}" button (H15)'
        b = buttons[0]
        a = b["attrs"]
        form = b["form"] or {"attrs": {}, "inputs": {}}
        url = a.get("hx-post") or a.get("formaction") or form["attrs"].get("hx-post") \
            or form["attrs"].get("action")
        assert url, "the New install ID button posts nowhere"
        data = dict(form["inputs"])
        if a.get("hx-vals"):
            data.update(json.loads(a["hx-vals"]))
        if a.get("name"):
            data[a["name"]] = a.get("value") or ""
        r = c.post(url, data=data, headers={"HX-Request": "true"})
    assert r.status_code in (200, 204, 303), r.status_code


# =============================================================================== the tests
def test_about_links_to_the_new_page_titled_about_this_install():
    """H1 and H2: About carries the link; the page it opens is titled "About this install"."""
    _fresh_db()
    _ensure()
    with _client() as c:
        url = _page_url(c)
        r = c.get(url)
    assert r.status_code == 200
    lines = _lines(r.text)
    assert TITLE in lines, "the page has no 'About this install' title (H2)"
    assert re.search(r"<h1[^>]*>\s*About this install\s*</h1>", r.text), "H2 is not the heading"


def test_the_page_says_when_and_by_which_version_the_id_was_made():
    """H3, H4, H5: "Made on {date} by Kestrel {version}.", the History heading and its first
    row "Install ID made on {date} by Kestrel {version}.", from this install's own record."""
    _fresh_db()
    rec = _ensure()
    lines = _lines(_page())
    when = _date_re(_iso_day(rec["created_at"]))
    version = re.escape(rec["version"])
    assert rec["version"] == kestrel.__version__
    assert _has(lines, rf"Made on {when} by Kestrel {version}\."), lines
    assert HISTORY in lines
    assert _has(lines, rf"Install ID made on {when} by Kestrel {version}\."), lines


def test_the_page_shows_the_id_and_explains_it():
    """H13 and H14 word for word, beside this install's short ID."""
    _fresh_db()
    rec = _ensure()
    html = _page()
    text = _text(html)
    assert H13 in text
    assert H14 in text
    assert _short(rec["id"]) in text


def test_a_restore_from_another_install_shows_it_as_the_backup_gives_it(tmp_path, monkeypatch):
    """H6 with every part known, H9 with the counts restored, and H10 beside them."""
    result, (n_cfg, n_docs), _archive = _restored_from(tmp_path, monkeypatch)
    lines = _lines(_page())
    today = _date_re(_today())
    version = re.escape(kestrel.__version__)
    assert _has(lines, rf"Restored on {today} from {re.escape(_short(SOURCE_ID))}, a backup made "
                       rf"on {today} by Kestrel {version}\."), lines
    n, m = len(result.config_files), len(result.document_files)
    assert n == n_cfg and m == n_docs and n >= 2 and m >= 2  # plural on both sides (H9)
    assert f"Restored: your data, {n} settings files and {m} documents." in lines, lines
    assert H10 in _text(_page())


def test_a_restore_of_an_older_backup_names_the_unknown_date_and_version(tmp_path, monkeypatch):
    """H6 with the unknown parts: a backup that carries another install's ID but no date or
    version of its own reads "an unknown date" and "an unknown version"."""
    _home(monkeypatch, tmp_path / "source-home")
    _set_record(SOURCE_ID)
    archive = _older_backup(tmp_path / "older", "invented-copy.zip", source=SOURCE_ID)
    _home(monkeypatch, tmp_path / "here-home")
    _set_record(HERE_ID)
    _restore(archive)
    lines = _lines(_page())
    assert _has(lines, rf"Restored on {_date_re(_today())} from "
                       rf"{re.escape(_short(SOURCE_ID))}, a backup made on an unknown date by "
                       rf"Kestrel an unknown version\."), lines


def test_a_restore_of_this_installs_own_backup(tmp_path, monkeypatch):
    """H7, with the H9 counts."""
    _home(monkeypatch, tmp_path / "here-home")
    _set_record(HERE_ID)
    _content()
    archive = _backup(tmp_path / "own-backups")
    result = _restore(archive)
    lines = _lines(_page())
    assert _has(lines, rf"Restored on {_date_re(_today())} from a backup of this install\."), lines
    n, m = len(result.config_files), len(result.document_files)
    assert n >= 2 and m >= 2
    assert f"Restored: your data, {n} settings files and {m} documents." in lines, lines
    assert _stored()["id"] == HERE_ID


def test_a_restore_of_a_backup_with_no_install_id(tmp_path, monkeypatch):
    """H8: a backup from before install IDs existed."""
    _home(monkeypatch, tmp_path / "source-home")
    archive = _older_backup(tmp_path / "older", "invented-no-id.zip", source=None)
    _home(monkeypatch, tmp_path / "here-home")
    _set_record(HERE_ID)
    _restore(archive)
    lines = _lines(_page())
    assert _has(lines, rf"Restored on {_date_re(_today())} from a backup with no install "
                       rf"ID\."), lines
    assert _stored()["id"] == HERE_ID


def test_a_restored_backups_past_is_never_taken_as_this_installs_own(tmp_path, monkeypatch):
    """H10: the source's own history (its earlier backup, its new ID, when its ID was made) is
    not shown as this install's past; this install's Made on line and made row are its own."""
    _result, _counts, archive = _restored_from(tmp_path, monkeypatch, source_history=True)
    html = _page()
    lines = _lines(html)
    text = _text(html)
    # This install's own record, untouched by the restore.
    assert _stored()["id"] == HERE_ID
    assert _has(lines, rf"Made on {_date_re(date(2026, 3, 14))} by Kestrel 0\.7\.7\."), lines
    assert _has(lines, rf"Install ID made on {_date_re(date(2026, 3, 14))} by Kestrel "
                       rf"0\.7\.7\."), lines
    # The source's past is not this install's: no backup it made, no new ID it made.
    assert not any(line.startswith("Backup made on") for line in lines), lines
    assert not any(line.startswith("New install ID made on") for line in lines), lines
    assert archive.name not in text
    assert _short(EARLIER_ID) not in text
    # The source is named only in the restore row, as the backup gave it.
    restored = [line for line in lines if line.startswith("Restored on")]
    assert len(restored) == 1 and _short(SOURCE_ID) in restored[0], lines


def test_a_backup_row_names_the_file_and_never_the_folder(tmp_path, monkeypatch):
    """H11 and Q2: the row gives the file name; the folder is in no page and nowhere in the
    database."""
    _home(monkeypatch, tmp_path / "here-home")
    _set_record(HERE_ID)
    folder = tmp_path / "Invented Folder QzK7"
    archive = _backup(folder)
    html = _page()
    lines = _lines(html)
    assert _has(lines, rf"Backup made on {_date_re(_today())}: {re.escape(archive.name)}\."), lines
    assert "QzK7" not in html and str(folder) not in html
    from kestrel import paths

    files = [paths.db_path().with_name(paths.db_path().name + s) for s in ("", "-wal")]
    blobs = [f.read_bytes() for f in files if f.exists()]
    assert blobs  # the database itself is read
    assert [b for b in blobs if b"QzK7" in b or str(folder).encode() in b] == []


def test_a_backup_saved_from_settings_is_a_history_row(tmp_path, monkeypatch):
    """H11 for the backup a person saves from Settings > Your data: the row names the file the
    browser saved, never the temporary folder it was built in."""
    _home(monkeypatch, tmp_path / "here-home")
    _set_record(HERE_ID)
    with _client() as c:
        r = c.get("/settings/data/backup")
        assert r.status_code == 200
        m = re.search(r'filename="?([^";]+)"?', r.headers.get("content-disposition", ""))
        assert m, r.headers
        name = m.group(1)
        html = c.get(_page_url(c)).text
    lines = _lines(html)
    assert _has(lines, rf"Backup made on {_date_re(_today())}: {re.escape(name)}\."), lines
    assert "kestrel-dbsnap-" not in html and "/tmp" not in html and "\\Temp" not in html


def test_new_install_id_is_only_on_the_new_page_behind_show_details():
    """Q1 and H15: the button and its help sit inside Show details on the new page, and nowhere
    on About or in Settings."""
    _fresh_db()
    _ensure()
    with _client() as c:
        html = c.get(_page_url(c)).text
        others = {p: c.get(p).text for p in ("/about", "/settings", "/settings/section/data")}
    buttons = _new_id_buttons(html)
    assert len(buttons) == 1, f'expected one "{H15_BUTTON}" button (H15)'
    assert "Show details" in buttons[0]["in"], "the button is not behind Show details (Q1)"
    assert H15_HELP in _text(html)
    for path, page in others.items():
        assert H15_BUTTON not in _text(page), f"{path} offers {H15_BUTTON} (Q1)"


def test_the_confirm_texts_and_the_toast_are_the_approved_ones():
    """H16 and H17: the confirm's title, body and two buttons, and the toast, are in the page as
    written (the browser test presses them)."""
    _fresh_db()
    _ensure()
    with _client() as c:
        html = c.get(_page_url(c)).text
    for words in (H16_TITLE, H16_BODY, H16_OK, H17):
        assert words in html, words
    assert H16_CANCEL in html


def test_new_install_id_makes_a_new_id_and_the_history_keeps_the_old(tmp_path, monkeypatch):
    """H12: a new random ID replaces the old, and the history names the old one."""
    _home(monkeypatch, tmp_path / "here-home")
    _set_record(HERE_ID, created_at="2026-03-14T12:00:00+00:00", version="0.7.7")
    _post_new_id()
    new = _stored()["id"]
    assert install_id.is_valid(new) and new != HERE_ID
    html = _page()
    lines = _lines(html)
    assert _has(lines, rf"New install ID made on {_date_re(_today())}\. The previous one was "
                       rf"{re.escape(_short(HERE_ID))}\."), lines
    assert _has(lines, rf"Install ID made on {_date_re(date(2026, 3, 14))} by Kestrel "
                       rf"0\.7\.7\."), lines  # the history keeps the first row
    assert _short(new) in _text(html)


def test_another_device_gets_neither_the_id_nor_its_history(tmp_path, monkeypatch):
    """The page served to a key holder on another device carries no form of this install's ID,
    the previous one, or the restored source's."""
    from kestrel.web import auth

    _restored_from(tmp_path, monkeypatch)
    _post_new_id()
    now = _stored()["id"]
    with _client() as c:
        url = _page_url(c)
    auth.set_cached_key("k204-history-key")
    try:
        with _client(raise_server_exceptions=False, client=("192.168.1.50", 1)) as c:
            r = c.get(url, headers={"X-Kestrel-Key": "k204-history-key"})
    finally:
        auth.reset_cache()
    assert r.status_code in (200, 403)
    for full in (now, HERE_ID, SOURCE_ID):
        bare = full.replace("-", "")
        for form in (full, _short(full), bare, bare[:8].upper(), bare[:8]):
            assert form not in r.text and form.lower() not in r.text.lower(), form


@pytest.mark.timeout(240)  # sweeps every route, like test_install_id_egress (D-TEST-797)
@pytest.mark.usefixtures("no_pdf_browser")  # the sweep reaches the PDF routes (D-TEST-3338)
def test_no_route_sends_the_id_or_its_history(tmp_path, monkeypatch, recorder):  # noqa: F811
    """Every route, every method, with a history that names this install's ID, the previous one
    and a restored source's: no request Kestrel makes carries any of them."""
    from tests import route_driver

    _restored_from(tmp_path, monkeypatch)
    _post_new_id()
    now = _stored()["id"]
    with _client() as c:
        shown = c.get(_page_url(c)).text
    assert _short(SOURCE_ID) in shown and _short(HERE_ID) in shown  # the history is really there
    route_driver.seed()
    from starlette.testclient import TestClient

    from kestrel.web.app import build_app

    app = build_app(worker=False)
    with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False) as c:
        driven = route_driver.drive(c, app)
    assert driven
    for full in (now, HERE_ID, SOURCE_ID):
        assert recorder.leaks(full) == [], full
    assert recorder.sockets == [] and recorder.lookups == []


def test_the_public_bug_form_has_an_optional_install_id_field():
    """The public bug report form: an optional single-line Install ID field with the approved
    label and help."""
    root = Path(__file__).resolve().parents[1]
    form = yaml.safe_load((root / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml")
                          .read_text(encoding="utf-8"))
    fields = [f for f in form["body"] if (f.get("attributes") or {}).get("label") == BUG_LABEL]
    assert len(fields) == 1, f'no "{BUG_LABEL}" field in the bug form'
    f = fields[0]
    assert f["type"] == "input"
    assert f["attributes"].get("description") == BUG_HELP
    assert not (f.get("validations") or {}).get("required", False)
