"""The route crawl's copy of its template world stops with what it found when the copy cannot be
the template (issue #180, D-TEST-861). The crawl once failed with "no such table: doc_render":
sqlite3.connect on a missing file makes an empty one, so the error named a table instead of the
missing or foreign database. These tests build tiny invented databases; no world is built."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kestrel import paths
from tests import _crawl_support as cs


def _template(root: Path, tables: tuple[str, ...] = ("doc_render", "prep_pack")) -> Path:
    db = root / "data" / "kestrel.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    try:
        for t in tables:
            con.execute(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, pdf_path TEXT)")  # noqa: S608
        con.commit()
    finally:
        con.close()
    return root


def test_the_template_is_copied_and_its_tables_are_there(tmp_path):
    cs.copy_world(_template(tmp_path / "tpl"), paths.data_home())
    con = sqlite3.connect(paths.db_path())
    try:
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    finally:
        con.close()
    assert {"doc_render", "prep_pack"} <= names


def test_a_database_already_in_the_fresh_home_stops_the_copy_and_is_named(tmp_path):
    stray = paths.db_path().with_name("kestrel.db-wal")
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_bytes(b"left by something else")
    with pytest.raises(AssertionError) as got:
        cs.copy_world(_template(tmp_path / "tpl"), paths.data_home())
    message = str(got.value)
    assert "already holds a database" in message
    assert "kestrel.db-wal" in message and "live threads" in message
    assert not paths.db_path().exists()  # nothing was copied over the stray file


def test_a_template_without_a_database_stops_and_creates_none(tmp_path):
    empty = tmp_path / "tpl"
    (empty / "data").mkdir(parents=True)  # the data folder is there, the database is not
    (empty / "data" / "invented.txt").write_text("no database here", encoding="utf-8")
    with pytest.raises(AssertionError, match="has no database"):
        cs.copy_world(empty, paths.data_home())
    assert not paths.db_path().exists()


def test_a_copy_without_the_template_tables_stops_with_the_count(tmp_path):
    with pytest.raises(AssertionError, match="is not the template's: it has 1 tables"):
        cs.copy_world(_template(tmp_path / "tpl", tables=("other",)), paths.data_home())


def test_repointing_never_creates_a_database(tmp_path):
    paths.db_path().parent.mkdir(parents=True, exist_ok=True)  # where a connect would create it
    assert not paths.db_path().exists()
    with pytest.raises(sqlite3.OperationalError):
        cs.repoint_files(tmp_path / "old", tmp_path / "new")
    assert not paths.db_path().exists()


def test_a_second_copy_into_the_same_home_is_allowed(tmp_path):
    """A caller may copy the world twice into one home (read the forms, then crawl)."""
    tpl = _template(tmp_path / "tpl")
    cs.copy_world(tpl, paths.data_home())
    cs.copy_world(tpl, paths.data_home())
    assert paths.db_path().exists()


def test_a_data_home_with_a_hash_in_its_path_is_opened_as_itself(tmp_path, monkeypatch):
    """The database is opened by URI; an unquoted '#' would end the path there and name another
    file (a fragment), so a home under such a folder could not be opened or, worse, would open a
    different database."""
    home = tmp_path / "home#1"
    monkeypatch.setenv("KESTREL_DATA_HOME", str(home))
    cs.copy_world(_template(tmp_path / "tpl"), paths.data_home())
    cs.repoint_files(tmp_path / "old", home)  # opens the copy through the same URI
    assert str(paths.db_path()).startswith(str(home))
