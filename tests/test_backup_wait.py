"""A backup is a consistent, readable copy that records the version that made it, and taking one
never changes or blocks the live data (D-DATA-20301 to D-DATA-20303).

The named cases: an open write transaction, a stream of short writes, a full disk or a target
that cannot be written, the app closing part way, an older database, a restore of the result, and
two backups at once. Each test seeds its own database; nothing here touches the network."""

from __future__ import annotations

import errno
import os
import sqlite3
import tempfile
import threading
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command

import kestrel
from kestrel import paths
from kestrel.db import migrate
from kestrel.services import backup as backup_service
from kestrel.services.backup import create_backup, restore_backup

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

_REAL_DATETIME = datetime  # the stress clock rebinds `datetime`, not this alias
SEEDED = {"invented one", "invented two"}


def _add_org(con: sqlite3.Connection, name: str) -> None:
    con.execute(
        "INSERT INTO org (name, normalized_name, first_seen_at, last_seen_at) "
        "VALUES (?, ?, '2026-10-12', '2026-10-12')", (name.title(), name))


def _seed() -> Path:
    migrate.run_migrations(paths.db_path())
    con = sqlite3.connect(paths.db_path())
    try:
        for name in sorted(SEEDED):
            _add_org(con, name)
        con.commit()
    finally:
        con.close()
    return paths.db_path()


def _rows(db: Path, sql: str) -> list[tuple]:
    con = sqlite3.connect(db)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _orgs(db: Path) -> set[str]:
    return {r[0] for r in _rows(db, "SELECT normalized_name FROM org")}


def _noted(db: Path) -> list[str]:
    """The backups this database's history names."""
    return [r[0] for r in _rows(
        db, "SELECT file_name FROM install_history WHERE kind = 'backup' ORDER BY id")]


def _copy(archive: Path, tmp_path: Path) -> Path:
    """The archive's database, checked whole and sound, unpacked beside the test."""
    with zipfile.ZipFile(archive) as zf:
        assert zf.testzip() is None
        out = tmp_path / f"{archive.stem}-unpacked.db"
        out.write_bytes(zf.read("kestrel.db"))
    assert _rows(out, "PRAGMA integrity_check") == [("ok",)]
    return out


def _record_an_older_release(db: Path) -> None:
    con = sqlite3.connect(db)
    try:
        con.execute("DELETE FROM setting WHERE key = ?", (migrate.SAVED_BY_KEY,))
        con.execute("INSERT INTO setting (key, value, updated_at) VALUES (?, '\"0.0.1\"', ?)",
                    (migrate.SAVED_BY_KEY, "2026-10-12T00:00:00+00:00"))
        con.commit()
    finally:
        con.close()


# --------------------------------------------------------------------- the version on the copy
def test_a_backup_records_this_version_on_its_copy_and_leaves_the_live_settings_alone(
        tmp_path, monkeypatch):
    db = _seed()
    _record_an_older_release(db)
    settings_before = _rows(db, "SELECT key, value, updated_at FROM setting ORDER BY key")

    def not_at_head(*args, **kwargs):
        raise AssertionError("the migration step ran on a database already at head")

    monkeypatch.setattr(migrate, "run_migrations", not_at_head)

    archive = create_backup(tmp_path / "out")

    copy = _copy(archive, tmp_path)
    assert migrate.saved_by_version(copy) == kestrel.__version__
    assert _rows(copy, "SELECT version FROM install_history WHERE kind = 'backup'") == [
        (kestrel.__version__,)]
    assert _rows(db, "SELECT key, value, updated_at FROM setting ORDER BY key") == settings_before
    assert _orgs(db) == SEEDED
    assert _noted(db) == [archive.name]  # the one row a backup adds here (D-INST-37)


def test_a_backup_of_an_older_database_is_brought_up_to_this_version(tmp_path):
    paths.ensure_dirs()
    db = paths.db_path()
    with paths.resource_path(paths.packaged_migrations()) as mig_dir:
        command.upgrade(migrate._config(str(mig_dir), db), "head-1")
    older = migrate.current_revision(db)
    assert older is not None and older != migrate.head_revision()

    archive = create_backup(tmp_path / "out")

    copy = _copy(archive, tmp_path)
    assert migrate.current_revision(copy) == migrate.head_revision()
    assert migrate.saved_by_version(copy) == kestrel.__version__


# ----------------------------------------------------------------------- while something writes
def test_a_backup_under_a_stream_of_short_writes_is_consistent_and_is_noted(tmp_path):
    db = _seed()
    stop, written = threading.Event(), []

    def write() -> None:
        con = sqlite3.connect(db)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            while not stop.is_set():
                _add_org(con, f"stream {len(written)}")
                con.commit()
                written.append(len(written))
                stop.wait(0.005)  # a stream of writes, not one writer that never lets go
        finally:
            con.close()

    writer = threading.Thread(target=write, name="invented-writer")
    writer.start()
    try:
        while not written and writer.is_alive():  # the stream is running before the copy starts
            time.sleep(0.01)
        archive = create_backup(tmp_path / "out")
    finally:
        stop.set()
        writer.join()

    streamed = sorted(int(n.split()[1]) for n in _orgs(_copy(archive, tmp_path)) - SEEDED)
    assert streamed == list(range(len(streamed)))  # every write up to one moment, none after it
    assert _orgs(_copy(archive, tmp_path)) >= SEEDED
    assert _orgs(db) == SEEDED | {f"stream {n}" for n in written}  # no write was lost or refused
    assert _noted(db) == [archive.name]

    assert restore_backup(archive).db_restored is True  # and the result restores
    assert _orgs(db) == SEEDED | {f"stream {n}" for n in streamed}


# -------------------------------------------------------------------------- no half of a backup
@pytest.mark.parametrize("stopped_by", [
    OSError(errno.ENOSPC, "No space left on device"),  # the disk fills
    KeyboardInterrupt(),  # the app closes
], ids=["disk-full", "app-closing"])
def test_a_backup_that_stops_part_way_leaves_no_file_and_no_history_row(
        tmp_path, monkeypatch, stopped_by):
    db = _seed()
    paths.seed_config()  # a settings file, so the archive has an entry after the database
    out = tmp_path / "out"
    seen: list[str] = []

    def stop(self, *args, **kwargs):
        seen.extend(p.name for p in out.iterdir())
        raise stopped_by

    monkeypatch.setattr(zipfile.ZipFile, "writestr", stop)
    with pytest.raises(type(stopped_by)) as info:
        create_backup(out)

    assert info.value is stopped_by
    # While it is being written the file is not named as a backup, so a process that is killed
    # outright leaves nothing that reads as one either.
    assert seen and not [name for name in seen if name.endswith(".zip")]
    assert list(out.iterdir()) == []
    assert _noted(db) == []
    assert _orgs(db) == SEEDED


def test_a_backup_to_a_place_that_cannot_be_written_fails_and_changes_nothing(tmp_path):
    db = _seed()
    target = tmp_path / "invented-not-a-folder"
    target.write_bytes(b"invented file where the folder should be")

    with pytest.raises(OSError):
        create_backup(target)

    assert target.read_bytes() == b"invented file where the folder should be"
    assert _noted(db) == []
    assert _orgs(db) == SEEDED


def _a_folder_that_refuses_new_files(monkeypatch) -> list[str]:
    """Every new backup file is refused, as a folder without write permission refuses it. The
    calls are returned; a temp-file helper that would try name after name fails the test, since
    on Windows it never stops trying (D-DATA-20304)."""
    calls: list[str] = []
    real_open = os.open

    def refuse(path, flags, *args, **kwargs):
        if str(path).endswith(".partial"):
            calls.append(Path(path).name)
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    def never(*args, **kwargs):
        raise AssertionError("a temp-file helper was used in a folder the person chose")

    monkeypatch.setattr(os, "open", refuse)
    monkeypatch.setattr(tempfile, "mkstemp", never)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", never)
    return calls


def test_a_backup_into_a_folder_that_refuses_new_files_fails_at_the_first_try(
        tmp_path, monkeypatch):
    db = _seed()
    out = tmp_path / "out"
    calls = _a_folder_that_refuses_new_files(monkeypatch)

    with pytest.raises(PermissionError):
        create_backup(out)

    assert len(calls) == 1  # one try, never a second name
    assert list(out.iterdir()) == []
    assert _noted(db) == []


def test_a_name_another_backup_is_letting_go_of_is_taken_not_refused(tmp_path, monkeypatch):
    """Windows answers "permission denied" for a file another backup of the same second is renaming
    or removing at that moment (D-DATA-37405). Simulated here: the real answer needs that race."""
    _seed()
    out = tmp_path / "out"
    real_open = os.open
    asked: list[str] = []

    def letting_go(path, flags, *args, **kwargs):
        if str(path).endswith(".partial"):
            asked.append(Path(path).name)
            if len(asked) == 1:
                Path(path).with_name(asked[0].removesuffix(".partial")).write_bytes(b"the other")
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", letting_go)
    archive = create_backup(out)

    assert archive.stem.endswith("-2") and zipfile.is_zipfile(archive)
    assert (out / asked[0].removesuffix(".partial")).read_bytes() == b"the other"


def test_a_reset_whose_backup_folder_refuses_new_files_stops_with_nothing_deleted(monkeypatch):
    from kestrel.services import reset

    db = _seed()
    calls = _a_folder_that_refuses_new_files(monkeypatch)

    with pytest.raises(reset.ResetBackupFailed):
        reset.reset_everything()

    assert len(calls) == 1
    assert _orgs(db) == SEEDED


def test_no_database_and_no_readable_migrations_is_an_error_not_an_empty_backup(
        tmp_path, monkeypatch):
    def unreadable(*args, **kwargs):
        raise RuntimeError("invented: the packaged migrations cannot be read")

    monkeypatch.setattr(migrate, "head_revision", lambda: None)
    monkeypatch.setattr(migrate, "run_migrations", unreadable)
    assert not paths.db_path().exists()

    with pytest.raises(RuntimeError, match="invented"):
        create_backup(tmp_path / "out")

    assert not (tmp_path / "out").exists() or list((tmp_path / "out").iterdir()) == []


# ------------------------------------------------------------------------------- two at once
def test_two_backups_at_the_same_moment_each_give_a_whole_archive(tmp_path, monkeypatch):
    db = _seed()
    out = tmp_path / "out"

    class OneMoment(_REAL_DATETIME):
        @classmethod
        def now(cls, tz=None):
            return _REAL_DATETIME(2026, 10, 12, 9, 30, 0, tzinfo=UTC)

    monkeypatch.setattr(backup_service, "datetime", OneMoment)  # the same name for both archives
    start = threading.Barrier(2)
    made: list[Path] = []
    failed: list[BaseException] = []

    def take() -> None:
        try:
            start.wait()
            made.append(create_backup(out))
        except BaseException as exc:  # noqa: BLE001 - shown by the assertion below
            failed.append(exc)

    takers = [threading.Thread(target=take, name=f"invented-taker-{n}") for n in range(2)]
    for taker in takers:
        taker.start()
    for taker in takers:
        taker.join()

    assert failed == []
    assert len(made) == 2 and made[0] != made[1]  # each has a file of its own
    assert sorted(p.name for p in out.iterdir()) == sorted(p.name for p in made)  # and no other
    for archive in made:
        copy = _copy(archive, tmp_path)
        assert _orgs(copy) == SEEDED
        assert _noted(copy) == [archive.name]
    assert sorted(_noted(db)) == sorted(p.name for p in made)
