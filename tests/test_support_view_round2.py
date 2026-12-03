"""Details for support, review round 2 (#214, D-PRIV-955).

1. A model name that looks like a path ("private/notes.txt") is hidden: a name with a slash shows
   only when this computer's settings name it, and a prompt version only when the prompt
   registry has it. The per-field matrix covers every field the view shows.
2. A stored value the zip's builders would turn into something else (an e-mail in needs_review
   read as "yes") or choke on (a BLOB, a malformed address) is hidden, never shown and never a
   server error: the narrowing views pass each column through only with its own type and size.
3. The switch never leaves in a backup in any shape (a flat row, a nested "ui" row, settings.yml),
   and a restore keeps this computer's value whatever shape the backup used.

Invented text only. Nothing reaches the network."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import zipfile
from html import unescape

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.services import diagnostics
from kestrel.web import support_view
from tests.test_support_view import _seed, _switch

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

HIDDEN = "hidden"
# Every case of the brief's matrix, for every field.
MATRIX: dict[str, object] = {
    "email": "someone@example.com",
    "url": "https://example.com/private/page",
    "windows path": "C:\\Users\\someone\\notes.txt",
    "unix path": "/home/someone/notes.txt",
    "relative path with a slash": "private/notes.txt",
    "relative path, no extension": "private/notes",
    "file name": "notes.txt",
    "key-shaped": "sk-or-v1-abcdefghijklmnopqrstuvwxyz0123",
    "name with spaces": "Jordan Example",
    "oversize": "a" * 81,
    "list": ["upheld"],
    "dict": {"kind": "comp"},
    "None": None,
    "number": 7,
}
# The fields whose value is a number: a whole number in range shows (7 is in range for these).
NUMERIC = {("header", "role"), ("role", "id"), ("evaluation", "score"),
           ("evaluation", "weighted_score"), ("task", "id"), ("task", "attempts"),
           ("quarantine", "id"), ("quarantine", "attempts")}


def _expected(section: str, field: str, case: str) -> object:
    if case == "None":
        return None
    if case == "number" and (section, field) in NUMERIC:
        return 7
    return HIDDEN


def _client() -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), base_url="http://127.0.0.1",
                      raise_server_exceptions=False, client=("127.0.0.1", 12345))


def _lines(html: str) -> str:
    pre = BeautifulSoup(html, "html.parser").select_one('[data-testid="support-text"]')
    assert pre is not None, html[:400]
    return unescape(pre.get_text())


def _sql(statement: str, args: tuple = ()) -> None:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        con.execute(statement, args)
        con.commit()
    finally:
        con.close()


def _view_text(ids) -> str:
    with _client() as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return _lines(r.text)


# ------------------------------------------------------------------- 1: the field matrix
def matrix() -> dict[tuple[str, str], dict[str, object]]:
    """Every (section, field) and what _pick shows for each case: the table in the report."""
    out: dict[tuple[str, str], dict[str, object]] = {}
    for section, fields in support_view.FIELDS.items():
        for field in fields:
            out[(section, field)] = {
                case: support_view._pick(section, {field: value})[field]
                for case, value in MATRIX.items()
            }
    return out


def test_the_matrix_for_every_field():
    found = matrix()
    for (section, field), row in found.items():
        for case, shown in row.items():
            assert shown == _expected(section, field, case), (section, field, case, shown)


def test_a_path_shaped_model_is_hidden():
    ids = asyncio.run(_seed(model="private/notes.txt"))
    _switch(True)
    text = _view_text(ids)
    assert "private/notes.txt" not in text
    assert text.count("model hidden") == 2  # the scoring pass and the quarantine row


def test_a_model_this_computer_names_still_shows_with_its_slash(monkeypatch):
    from kestrel.config import TierConfig, get_settings
    from kestrel.web.pages import about

    named = "vendor-a/model-b"
    ids = asyncio.run(_seed(model=named))
    base = get_settings()
    tiers = dict(base.llm.tiers)
    tiers["tier2"] = TierConfig(backend=tiers["tier2"].backend, model=named)
    settings = base.model_copy(update={
        "llm": base.llm.model_copy(update={"tiers": tiers}),
        "ui": base.ui.model_copy(update={"support_details": True}),
    })

    async def effective():
        return settings, None, False

    monkeypatch.setattr(about, "_effective", effective)
    text = _view_text(ids)
    # The scoring pass, the quarantine row and the settings line's tier 2 model.
    assert text.count(f"model {named}") == 3 and f"tier 2 model {named}" in text


def test_a_prompt_version_the_registry_does_not_have_is_hidden():
    ids = asyncio.run(_seed())
    _switch(True)
    _sql("UPDATE evaluation SET prompt_version = 'notes/v2' WHERE opportunity_id = ?",
         (ids["role"],))
    text = _view_text(ids)
    assert "notes/v2" not in text and "prompt hidden" in text


# ------------------------------------------- 2: stored values the builders would misread
def test_an_email_in_needs_review_is_hidden_never_yes():
    ids = asyncio.run(_seed())
    _switch(True)
    _sql("UPDATE evaluation SET needs_review = 'someone@example.com' WHERE opportunity_id = ?",
         (ids["role"],))
    text = _view_text(ids)
    assert "needs review hidden" in text and "needs review yes" not in text


def test_a_quarantine_blob_is_not_a_server_error():
    ids = asyncio.run(_seed())
    _switch(True)
    _sql("UPDATE quarantine SET raw_response = ?, error = ? WHERE opportunity_id = ?",
         (b"\x00\x01binary", b"\x02binary", ids["role"]))
    text = _view_text(ids)
    assert "Quarantine " in text and "binary" not in text


def test_a_malformed_role_address_is_not_a_server_error():
    ids = asyncio.run(_seed())
    _switch(True)
    _sql("UPDATE opportunity SET url = 'http://[not-an-address' WHERE id = ?", (ids["role"],))
    text = _view_text(ids)
    assert "not-an-address" not in text and f"Role {ids['role']}:" in text


@pytest.mark.parametrize(("table", "column", "value"), [
    ("opportunity", "stage_reason", b"\x00blob"),
    ("evaluation", "blockers", b"\x00blob"),
    ("evaluation", "dimensions", "{not json"),
    ("task", "last_error", b"\x00blob"),
    ("task", "payload", "{not json"),
    ("task", "payload", json.dumps({"opportunity_id": "someone@example.com",
                                    "rescore": "someone@example.com"})),
], ids=["stage_reason blob", "blockers blob", "dimensions not json", "last_error blob",
        "payload not json", "payload free text"])
def test_other_misshapen_stored_values_are_not_a_server_error(table, column, value):
    ids = asyncio.run(_seed())
    _switch(True)
    key = "id" if table == "opportunity" else "opportunity_id"
    _sql(f"UPDATE {table} SET {column} = ? WHERE {key} = ?", (value, ids["role"]))  # noqa: S608  test constants
    text = _view_text(ids)
    assert "blob" not in text and "someone@example.com" not in text


def test_an_unexpected_builder_error_is_the_plain_not_found(monkeypatch):
    ids = asyncio.run(_seed())
    _switch(True)

    def broken(*_a, **_k):
        raise TypeError("a builder met a value it did not expect")

    monkeypatch.setattr(diagnostics, "quarantine_rows", broken)
    with _client() as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    assert r.status_code == 404 and "did not expect" not in r.text


def test_a_write_or_schema_change_by_a_builder_is_refused(monkeypatch):
    """Beyond reads, the guard admits only SELECT and function calls: no ATTACH."""
    ids = asyncio.run(_seed())
    _switch(True)
    real = diagnostics.task_rows

    def writing(conn, *a, **k):
        try:
            # ATTACH would open the database again under a name no view narrows.
            conn.execute("ATTACH DATABASE ':memory:' AS spare")
        except sqlite3.DatabaseError:
            pass
        return real(conn, *a, **k)

    monkeypatch.setattr(diagnostics, "task_rows", writing)
    with _client() as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    assert r.status_code == 404


# ------------------------------------------------- 3: the switch in every shape it can take
def _rows_text(db) -> str:
    con = sqlite3.connect(str(db))
    try:
        return json.dumps(sorted(con.execute("SELECT key, value FROM setting").fetchall()))
    finally:
        con.close()


def _put_row(key: str, value: object) -> None:
    _sql("INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, '2026-01-01')",
         (key, json.dumps(value)))


SHAPES = {
    "flat row": [("ui.support_details", True)],
    "nested ui row": [("ui", {"support_details": True, "scheme": "teal"})],
    "nested root row": [("", {"ui": {"support_details": True}})],
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_a_backup_carries_the_switch_in_no_shape(tmp_path, shape):
    from kestrel.services.backup import DB_NAME, create_backup

    asyncio.run(_seed())
    for key, value in SHAPES[shape]:
        _put_row(key, value)
    archive = create_backup(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        member = next(n for n in zf.namelist() if n.endswith(DB_NAME))
        zf.extract(member, tmp_path / "out")
    carried = _rows_text(tmp_path / "out" / member)
    assert "support_details" not in carried, carried


def test_a_nested_ui_rows_other_values_still_go_in_the_backup(tmp_path):
    from kestrel.services.backup import DB_NAME, create_backup

    asyncio.run(_seed())
    for key, value in SHAPES["nested ui row"]:
        _put_row(key, value)
    archive = create_backup(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        member = next(n for n in zf.namelist() if n.endswith(DB_NAME))
        zf.extract(member, tmp_path / "out")
    rows = dict(json.loads(_rows_text(tmp_path / "out" / member)))
    assert json.loads(rows["ui"]) == {"scheme": "teal"}  # the portable neighbor still goes


def _crafted(tmp_path, shape: str):
    """A backup made elsewhere that carries the switch ON in `shape` anyway."""
    from kestrel.services.backup import DB_NAME, create_backup

    asyncio.run(_seed())
    archive = create_backup(tmp_path / "made")
    work = tmp_path / "work"
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(work)
        names = zf.namelist()
    db = next(work / n for n in names if n.endswith(DB_NAME))
    con = sqlite3.connect(str(db))
    for key, value in SHAPES[shape]:
        con.execute("INSERT OR REPLACE INTO setting (key, value, updated_at) "
                    "VALUES (?, ?, '2026-01-01')", (key, json.dumps(value)))
    con.commit()
    con.close()
    crafted = tmp_path / "crafted.zip"
    with zipfile.ZipFile(crafted, "w", zipfile.ZIP_DEFLATED) as zf:
        for n in names:
            zf.write(work / n, n)
    return crafted


@pytest.mark.parametrize("ticked", [False, True], ids=["unticked", "ticked"])
@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_a_restore_keeps_this_computers_value_in_every_shape(tmp_path, shape, ticked):
    from kestrel.db.engine import forget_engine, reset_engine
    from kestrel.services.backup import restore_backup

    crafted = _crafted(tmp_path, shape)
    asyncio.run(reset_engine())
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    asyncio.run(_seed())
    _switch(False)
    forget_engine()
    restore_backup(crafted, restore_local_settings=ticked)
    forget_engine()
    assert not asyncio.run(support_view.is_on())


def test_the_narrowed_payload_keeps_the_zips_flag_names():
    from kestrel.web import queries

    assert queries._FLAG_NAMES == diagnostics._TASK_FLAGS


def test_a_flag_stored_true_still_shows_and_one_holding_text_does_not():
    ids = asyncio.run(_seed())
    _switch(True)
    _sql("UPDATE task SET payload = ? WHERE opportunity_id = ?",
         (json.dumps({"opportunity_id": ids["role"], "rescore": True, "lane": 1,
                      "changed": "someone@example.com"}), ids["role"]))
    text = _view_text(ids)
    assert "flags rescore lane" in text and "changed" not in text
