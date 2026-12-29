"""What a backup that was killed part way leaves behind is removed by the next one (D-DATA-39110).

Invariant: the next backup removes only a file Kestrel itself made for a backup (the exact name,
in the backup folder) that no backup still owns. A file a backup has open, one written to within
the hour, a name that only looks alike, a folder and a finished backup all stay. Cloud-safe: no
network."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from kestrel.services import backup as bk
from tests import test_notice_owed_368 as n

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

LEFTOVER = "kestrel-backup-20260101T000000Z.zip.partial"


def _old(path: Path) -> Path:
    """PATH last written to a day ago."""
    then = time.time() - 86400
    os.utime(path, (then, then))
    return path


def _file(out: Path, name: str) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    path = out / name
    path.write_bytes(b"invented half of a backup")
    return _old(path)


@pytest.mark.parametrize("name", [LEFTOVER, "kestrel-backup-20260101T000000Z-2.zip.partial"])
def test_a_leftover_is_removed_when_the_next_backup_starts(tmp_path, name):
    n._fresh_db()
    out = tmp_path / "out"
    leftover = _file(out, name)
    archive = bk.create_backup(out)
    assert not leftover.exists()
    assert [p.name for p in out.iterdir()] == [archive.name]


def test_a_file_a_backup_still_has_open_is_kept(tmp_path):
    """Another backup, in this process or another, has its file open and held as `create_backup`
    does. The file is old: a backup can go a long time without writing to it."""
    n._fresh_db()
    out = tmp_path / "out"
    running = _file(out, LEFTOVER)
    with open(running, "rb") as still_open:  # what Windows goes by
        held = bk._hold_partial(running)  # what macOS and Linux go by
        try:
            bk.create_backup(out)
            assert still_open.read() == b"invented half of a backup"
            assert running.exists()
        finally:
            bk._let_go(held)


def test_a_file_written_to_within_the_hour_is_kept(tmp_path):
    n._fresh_db()
    out = tmp_path / "out"
    fresh = _file(out, LEFTOVER)
    os.utime(fresh)
    bk.create_backup(out)
    assert fresh.exists()


@pytest.mark.parametrize("name", [
    "kestrel-backup-20260101T000000Z.zip",
    "kestrel-backup-notes.zip.partial",
    "my-kestrel-backup-20260101T000000Z.zip.partial",
    "kestrel-backup-20260101T000000Z.zip.partial.txt",
    "KESTREL-BACKUP-20260101T000000Z.ZIP.PARTIAL",
    # Digits that are not ASCII: never a name Kestrel made.
    "kestrel-backup-\uff12\uff10\uff12\uff16\uff10\uff11\uff10\uff11T000000Z.zip.partial",
])
def test_a_finished_backup_and_a_name_that_only_looks_alike_are_kept(tmp_path, name):
    n._fresh_db()
    out = tmp_path / "out"
    kept = _file(out, name)
    bk.create_backup(out)
    assert kept.read_bytes() == b"invented half of a backup"


def test_a_folder_with_the_name_is_kept(tmp_path):
    n._fresh_db()
    out = tmp_path / "out"
    folder = out / LEFTOVER
    folder.mkdir(parents=True)
    (folder / "inside.txt").write_text("invented", encoding="utf-8")
    _old(folder)
    bk.create_backup(out)
    assert (folder / "inside.txt").read_text(encoding="utf-8") == "invented"


def test_a_leftover_in_another_folder_is_not_looked_for(tmp_path):
    n._fresh_db()
    elsewhere = _file(tmp_path / "elsewhere", LEFTOVER)
    bk.create_backup(tmp_path / "out")
    assert elsewhere.exists()
