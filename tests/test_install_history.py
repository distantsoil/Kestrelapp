"""The install ID's history (#204 part 2, D-INST-33 to D-INST-35): the builder's own tests, beside
the spec-blind ones (tests/test_install_history_specblind.py).

The invariant: the history never leaves this computer, and what a restored backup says of itself is
read through an allowlist and shown as the backup gives it, never taken as this install's past. A
stray post never replaces the ID. All IDs, names and dates are invented."""

from __future__ import annotations

import sqlite3

import pytest

from kestrel.services import install_history as ih

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

HERE = "d4d4d4d4-2222-4222-9222-00000000000d"


def test_a_made_row_stored_later_still_reads_first():
    """New install ID stores the "Install ID made" row only when it first replaces the ID, so the
    row's id is later than the events before it; the history is in time order all the same."""
    stored = [
        {"kind": ih.BACKUP, "at": "2026-05-01T10:00:00+00:00", "file_name": "invented-a.zip"},
        {"kind": ih.MADE, "at": "2026-03-14T12:00:00+00:00", "version": "0.7.7"},
        {"kind": ih.NEW_ID, "at": "2026-06-01T10:00:00+00:00", "other_short": "K-D4D4-D4D4"},
    ]
    assert [r["kind"] for r in ih.with_made(stored, None)] == [ih.MADE, ih.BACKUP, ih.NEW_ID]


def test_the_made_row_comes_from_the_record_until_one_is_stored():
    rec = {"id": HERE, "created_at": "2026-03-14T12:00:00+00:00", "version": "0.7.7"}
    shown = ih.with_made([{"kind": ih.BACKUP, "at": "2026-05-01T10:00:00+00:00",
                           "file_name": "invented-a.zip"}], rec)
    assert shown[0] == {"kind": ih.MADE, "at": "2026-03-14T12:00:00+00:00", "version": "0.7.7"}


@pytest.mark.parametrize("raw", [
    {"kind": "invented", "at": "2026-05-01T10:00:00+00:00"},
    {"kind": ih.BACKUP, "at": "2026-05-01T10:00:00+00:00", "file_name": "folder/invented.zip"},
    {"kind": ih.BACKUP, "at": "2026-05-01T10:00:00+00:00", "file_name": "C:\\x\\invented.zip"},
    {"kind": ih.BACKUP, "at": "not a date", "file_name": "invented.zip"},
    {"kind": ih.BACKUP, "at": "2026-05-01T10:00:00", "file_name": "invented.zip"},  # no zone
    {"kind": ih.NEW_ID, "at": "2026-05-01T10:00:00+00:00", "other_short": HERE},
    {"kind": ih.RESTORED, "at": "2026-05-01T10:00:00+00:00", "source": "invented"},
    {"kind": ih.RESTORED, "at": "2026-05-01T10:00:00+00:00", "source": "other",
     "other_short": "<b>K-1</b>"},
])
def test_a_row_that_is_not_one_this_module_writes_is_skipped(raw):
    assert ih._row(raw) is None


def _backup_db(path, at, version) -> None:
    con = sqlite3.connect(str(path))
    try:
        con.execute("CREATE TABLE install_history (id INTEGER PRIMARY KEY, kind TEXT, at TEXT, "
                    "version TEXT)")
        con.execute("INSERT INTO install_history (kind, at, version) VALUES ('backup', ?, ?)",
                    (at, version))
        con.commit()
    finally:
        con.close()


@pytest.mark.parametrize(("at", "version", "expected"), [
    ("2026-05-01T10:00:00+00:00", "0.7.7", ("2026-05-01T10:00:00+00:00", "0.7.7")),
    ("2026-05-01T12:00:00+02:00", "0.8.0rc1", ("2026-05-01T10:00:00+00:00", "0.8.0rc1")),
    ("yesterday", "<script>", (None, None)),
    ("2026-05-01T10:00:00+00:00", "0.7.7 " + "x" * 300, ("2026-05-01T10:00:00+00:00", None)),
    (12345, 7, (None, None)),
])
def test_a_backup_says_when_and_by_which_version_only_through_the_allowlist(
        tmp_path, at, version, expected):
    db = tmp_path / "invented-backup.db"
    _backup_db(db, at, version)
    assert ih.backup_details(db) == expected


def test_a_backup_with_no_history_table_reads_unknown(tmp_path):
    db = tmp_path / "invented-old.db"
    sqlite3.connect(str(db)).close()
    assert ih.backup_details(db) == (None, None)


@pytest.fixture
def migrated():
    """This test's own database at head, so each route test sets its own precondition."""
    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.db.engine import forget_engine

    forget_engine()
    migrate.run_migrations(paths.db_path())
    forget_engine()


def _client(**kw):
    from starlette.testclient import TestClient

    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), base_url="http://127.0.0.1", **kw)


def _stored_id() -> str:
    from kestrel import paths

    con = sqlite3.connect(str(paths.db_path()))
    try:
        return con.execute("SELECT install_id FROM install_identity WHERE slot = 1").fetchone()[0]
    finally:
        con.close()


def test_a_post_without_the_confirm_value_changes_nothing(migrated):
    with _client() as c:
        c.get("/about/install")
        before = _stored_id()
        for data in ({}, {"confirm": "invented"}, {"confirm": "NEW"}):
            r = c.post("/about/install/new-id", data=data, headers={"HX-Request": "true"})
            assert r.status_code == 400
        page = c.get("/about/install").text
    assert _stored_id() == before
    assert "New install ID made on" not in page


def test_another_device_cannot_make_a_new_id(migrated):
    from kestrel.web import auth

    with _client() as c:
        c.get("/about/install")
    before = _stored_id()
    auth.set_cached_key("k204-history-own-key")
    try:
        with _client(raise_server_exceptions=False, client=("192.168.1.50", 1)) as c:
            r = c.post("/about/install/new-id", data={"confirm": "new"},
                       headers={"X-Kestrel-Key": "k204-history-own-key"})
    finally:
        auth.reset_cache()
    assert r.status_code == 403
    assert _stored_id() == before


def test_a_post_with_the_confirm_value_replaces_the_id_once(migrated):
    with _client() as c:
        c.get("/about/install")
        before = _stored_id()
        r = c.post("/about/install/new-id", data={"confirm": "new"},
                   headers={"HX-Request": "true"})
        assert r.status_code == 200
        after = _stored_id()
        assert after != before
        body = r.text
    from kestrel.services.install_id import short_form

    assert f"The previous one was {short_form(before)}." in body
    assert short_form(after) in body


def _archive_rows(archive) -> list[tuple]:
    import zipfile

    from kestrel.services.backup import DB_NAME

    out = archive.parent / (archive.name + ".db")
    with zipfile.ZipFile(archive) as z:
        out.write_bytes(z.read(DB_NAME))
    con = sqlite3.connect(str(out))
    try:
        return con.execute("SELECT kind, file_name, version FROM install_history").fetchall()
    finally:
        con.close()


def test_an_archive_carries_only_its_own_backup_row(tmp_path, migrated):
    """D-INST-37: a restore reads only what a backup says of itself (H6) and never adopts its
    history (H10), so the archive carries one row, its own, and none of this install's past
    (earlier backups, restores, new IDs), which is never needed and would travel with the file."""
    import kestrel
    from kestrel.services.backup import create_backup

    first = create_backup(tmp_path / "invented-one")
    with _client() as c:  # a new ID, so the live history has a row that names an old ID
        c.post("/about/install/new-id", data={"confirm": "new"}, headers={"HX-Request": "true"})
    second = create_backup(tmp_path / "invented-two")
    assert _archive_rows(first) == [("backup", first.name, kestrel.__version__)]
    assert _archive_rows(second) == [("backup", second.name, kestrel.__version__)]


def test_an_older_kestrel_refuses_a_backup_with_the_history_clearly_and_changes_nothing(
        tmp_path, migrated, monkeypatch):
    """D-INST-37 with D-RR1-7: a build that ships no 0043 (an older Kestrel) refuses this build's
    backup with the newer-version sentence before anything is touched, as it does for every
    backup made after a migration it does not ship."""
    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.services import backup

    archive = backup.create_backup(tmp_path / "invented-new")
    before = paths.db_path().read_bytes()
    shipped = migrate.known_revisions()
    assert shipped is not None and "0043" in shipped
    # An older build ships no 0043 and so none after it either: 0044 sits on 0043 (D-DB-4).
    older = frozenset(r for r in shipped if r < "0043")
    monkeypatch.setattr(migrate, "known_revisions", lambda: older)
    with pytest.raises(backup.InvalidBackupError) as refused:
        backup.restore_backup(archive)
    assert str(refused.value) == backup.NEWER_BACKUP
    assert paths.db_path().read_bytes() == before
    assert not list(paths.db_path().parent.glob("kestrel.db.pre-restore*"))


def test_an_archive_keeps_no_bytes_of_the_history_rows_it_left_out(tmp_path, migrated):
    """D-INST-38: the rows the archive leaves out (D-INST-37) leave no bytes behind either. The
    snapshot copies this computer's pages verbatim, so the history is cleared before the scrub
    that rebuilds the copy with no free space; otherwise the previous ID's short form stays in
    the archive's free pages though SQL shows only the backup's own row."""
    import zipfile

    from kestrel.services.backup import DB_NAME, create_backup
    from kestrel.services.install_id import short_form

    with _client() as c:
        c.get("/about/install")
        old = _stored_id()
        create_backup(tmp_path / "invented-first")  # a backup row in the live history too
        r = c.post("/about/install/new-id", data={"confirm": "new"},
                   headers={"HX-Request": "true"})
        assert r.status_code == 200
    archive = create_backup(tmp_path / "invented-second")
    with zipfile.ZipFile(archive) as z:
        raw = z.read(DB_NAME)
    assert short_form(old).encode() not in raw
    assert b"invented-first" not in raw and b"kestrel-backup-" in raw  # its own row stays
    assert _archive_rows(archive) == [("backup", archive.name, _version())]


def _version() -> str:
    import kestrel

    return kestrel.__version__
