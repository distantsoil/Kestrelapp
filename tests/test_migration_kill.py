"""Stopping Kestrel during a database upgrade never leaves a database that will not upgrade
(D-DB-39601). Each migration and its version stamp are one transaction, so a kill at any statement
leaves the database at the last finished migration, and the next start carries on from there with
every row kept. No network, no model, throwaway databases only."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from kestrel.db import migrate
from tests.test_selection_override_detach import _go, _ins, _seed

_WRITES = ("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE")

# The child process is killed (os._exit, no cleanup of any kind) just before the first statement
# that starts with argv[2].
_CHILD = """
import os, sys
from sqlalchemy import event
from sqlalchemy.engine import Engine

@event.listens_for(Engine, "before_cursor_execute")
def die(conn, cur, statement, params, ctx, many):
    if statement.lstrip().startswith(sys.argv[2]):
        os._exit(9)

from kestrel.db import migrate
migrate.run_migrations(sys.argv[1])
"""


class _Killed(Exception):
    pass


def _rev(db) -> str | None:
    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()
    return row[0] if row else None


def _upgrade_stopped_at(db, target: str, k: int) -> bool:
    """Upgrade to target, stopped before the k-th write statement or commit of this run. The
    connection is dropped with its work uncommitted, which is what a kill leaves behind. True
    when the upgrade finished before reaching k."""
    seen = 0

    def tick() -> None:
        nonlocal seen
        seen += 1
        if seen == k:
            raise _Killed

    def before(conn, cur, statement, params, ctx, many) -> None:
        if statement.lstrip().upper().startswith(_WRITES):
            tick()

    def commit(conn) -> None:
        tick()

    event.listen(Engine, "before_cursor_execute", before)
    event.listen(Engine, "commit", commit)
    try:
        _go(db, "up", target)
    except _Killed:
        return False
    finally:
        event.remove(Engine, "before_cursor_execute", before)
        event.remove(Engine, "commit", commit)
    return True


def _upgrade_stopped_everywhere(db, target: str) -> int:
    """Upgrade to target, stopped once at every write statement and every commit of every
    migration on the way, starting again after each stop. Returns how many stops it took."""
    stops, k, rev = 0, 1, _rev(db)
    while not _upgrade_stopped_at(db, target, k):
        stops += 1
        now = _rev(db)
        k = 1 if now != rev else k + 1  # a migration finished: the next run starts after it
        rev = now
    return stops


def _seed_old(db) -> None:
    """Rows a real database holds at 0024, including a choice whose resume is gone (0025 sets it
    aside and puts it back) and pay figures (0045 rewrites them)."""
    _seed(db)
    con = sqlite3.connect(db)  # foreign keys are off here, as when the orphan row got in
    _ins(con, "selection_override", id=9, doc_render_id=77, opportunity_id=1, slot_key="r1_a",
         model_choice="original", operator_choice="r1")
    con.execute("UPDATE opportunity SET comp_min = 90000, comp_max = 120000, pre_score = 0.5"
                " WHERE id = 1")
    _ins(con, "comp_observation", id=1, opportunity_id=1)
    con.commit()
    con.close()


def _contents(db) -> dict[str, list]:
    """The schema and every row. One time stamp a migration writes from the clock is left out,
    and a table's lines are sorted: a rebuilt table lists its constraints in no fixed order."""
    con = sqlite3.connect(db)
    try:
        out: dict[str, list] = {"": [
            (kind, name, sorted(line.rstrip(", ") for line in (sql or "").splitlines()))
            for kind, name, sql in con.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")]}
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        for table in tables:
            cols = [c[1] for c in con.execute(f"PRAGMA table_info({table})")
                    if not (table == "setting" and c[1] == "updated_at")]
            out[table] = con.execute(
                f"SELECT {', '.join(cols)} FROM {table} ORDER BY {', '.join(cols)}").fetchall()
    finally:
        con.close()
    return out


@pytest.mark.timeout(180)
@pytest.mark.parametrize("stop_before", [
    "UPDATE comp_observation SET",  # 0045, after its two ADD COLUMNs
    "UPDATE alembic_version SET version_num='0045'",  # the version stamp itself
])
def test_a_kill_inside_a_migration_leaves_a_database_the_next_start_upgrades(tmp_path, stop_before):
    db = tmp_path / "killed.db"
    child = subprocess.run(
        [sys.executable, "-c", _CHILD, str(db), stop_before],
        env={**os.environ, "KESTREL_DATA_HOME": str(tmp_path / "home")},
        capture_output=True, text=True, encoding="utf-8", timeout=150,
    )
    assert child.returncode == 9, child.stderr[-2000:]
    assert _rev(db) == "0044"

    migrate.run_migrations(db)  # the next start

    assert _rev(db) == "0045"
    con = sqlite3.connect(db)
    cols = [c[1] for c in con.execute("PRAGMA table_info(comp_observation)")]
    con.close()
    assert cols.count("currency_known") == 1 and cols.count("interval_known") == 1


@pytest.mark.timeout(240)
def test_a_stop_at_every_statement_of_every_migration_ends_like_an_upgrade_never_stopped(tmp_path):
    control, db = tmp_path / "control.db", tmp_path / "stopped.db"
    _go(control, "up", "0024")
    _seed_old(control)
    _go(control, "up", "head")

    empty_stops = _upgrade_stopped_everywhere(db, "0024")  # a new install, stopped everywhere
    assert _rev(db) == "0024"
    _seed_old(db)
    old_stops = _upgrade_stopped_everywhere(db, "head")  # an old database with rows in it

    assert _rev(db) == migrate.head_revision()
    # More stops than migrations: the stops really landed inside them, not only between them.
    assert empty_stops > 24 * 2 and old_stops > 17 * 2
    want, got = _contents(control), _contents(db)
    assert got.keys() == want.keys()
    for table in want:
        assert got[table] == want[table], table
    assert len(got["selection_override"]) == 4  # the three choices and the one with no resume


def test_foreign_keys_stay_on_while_a_migration_runs(tmp_path):
    """What must not change: the upgrade connection enforces foreign keys, set before any
    transaction starts (the setting has no effect once one is open)."""
    seen: set[int] = set()

    def before(conn, cur, statement, params, ctx, many) -> None:
        if statement.lstrip().upper().startswith(_WRITES):
            seen.add(cur.connection.execute("PRAGMA foreign_keys").fetchone()[0])

    event.listen(Engine, "before_cursor_execute", before)
    try:
        _go(tmp_path / "fk.db", "up", "head")
    finally:
        event.remove(Engine, "before_cursor_execute", before)
    assert seen == {1}


def test_an_upgrade_waits_for_another_writer_to_finish(tmp_path):
    """Another Kestrel process is writing when the upgrade starts (D-DB-39604): the upgrade
    waits under the connection's busy timeout, as it did before each migration was one
    transaction, and does not fail at once."""
    db = tmp_path / "busy.db"
    _go(db, "up", "0044")
    writer = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO setting (key, value, updated_at) VALUES ('invented', '\"kept\"', '')")
    release = threading.Timer(1.0, writer.execute, args=("COMMIT",))  # well inside the 5 s wait
    release.start()
    try:
        _go(db, "up", "head")
    finally:
        release.join()
        writer.close()
    assert _rev(db) == migrate.head_revision()
    con = sqlite3.connect(db)
    kept = con.execute("SELECT value FROM setting WHERE key = 'invented'").fetchone()
    con.close()
    assert kept == ('"kept"',)  # and the other writer's row is there


def test_an_upgrade_runs_while_another_process_only_reads(tmp_path):
    """What must not change: a reader with a transaction open does not hold the upgrade up."""
    db = tmp_path / "read.db"
    _go(db, "up", "0044")
    reader = sqlite3.connect(db, isolation_level=None)
    reader.execute("BEGIN")
    assert reader.execute("SELECT count(*) FROM setting").fetchone() == (0,)
    try:
        _go(db, "up", "head")
    finally:
        reader.close()
    assert _rev(db) == migrate.head_revision()


def test_a_start_with_nothing_to_upgrade_does_not_wait_for_another_writer(tmp_path):
    """Nothing is pending, so the start takes no write lock (D-DB-39607): it finishes while
    another process still holds the database for writing."""
    db = tmp_path / "idle.db"
    _go(db, "up", "head")
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO setting (key, value, updated_at) VALUES ('invented', '\"kept\"', '')")
    try:
        _go(db, "up", "head")  # the writer has not let go
    finally:
        writer.execute("COMMIT")
        writer.close()
    assert _rev(db) == migrate.head_revision()


# A second start: it reports how many times it ran the 0045 column change itself.
_SECOND = """
import sys
from sqlalchemy import event
from sqlalchemy.engine import Engine

ran = []

@event.listens_for(Engine, "before_cursor_execute")
def count(conn, cur, statement, params, ctx, many):
    if statement.lstrip().startswith("ALTER TABLE comp_observation ADD COLUMN currency_known"):
        ran.append(1)

from kestrel.db import migrate
migrate.run_migrations(sys.argv[1])
print("ran", len(ran))
"""


@pytest.mark.timeout(180)
def test_two_starts_at_once_run_a_pending_migration_once(tmp_path):
    """The second start waits for the lock and then looks again: the migration is done, so it
    runs nothing and does not fail on a column that is already there."""
    db = tmp_path / "two.db"
    _go(db, "up", "0044")
    inside, go_on = threading.Event(), threading.Event()
    first_ran: list[int] = []

    def before(conn, cur, statement, params, ctx, many) -> None:
        if statement.lstrip().startswith("UPDATE comp_observation SET"):
            first_ran.append(1)
            inside.set()  # the first start is inside 0045, holding the write lock
            go_on.wait(60)

    failed: list[BaseException] = []

    def first() -> None:
        try:
            _go(db, "up", "head")
        except BaseException as exc:  # noqa: BLE001 - handed to the test's own assert
            failed.append(exc)

    event.listen(Engine, "before_cursor_execute", before)
    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert inside.wait(60)
        second = subprocess.Popen(
            [sys.executable, "-c", _SECOND, str(db)],
            env={**os.environ, "KESTREL_DATA_HOME": str(tmp_path / "home")},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        threading.Timer(1.5, go_on.set).start()  # the second start is waiting by now, or soon is
        out, err = second.communicate(timeout=120)
    finally:
        go_on.set()
        thread.join(60)
        event.remove(Engine, "before_cursor_execute", before)
    assert failed == [] and first_ran == [1]
    assert second.returncode == 0, err[-2000:]
    assert out.strip().splitlines()[-1] == "ran 0"
    assert _rev(db) == migrate.head_revision()
