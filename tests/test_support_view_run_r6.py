"""Details for support: what leaves SQLite (#214 slice 2, D-PRIV-959 appended).

The invariant the narrowing views promise is about what is RETURNED to Python: SQLite reads each
candidate row's stamp inside the engine to decide whether it is in the window, and nothing from a
row outside the window (no id, no stamp, no text) ever leaves it. These tests watch every row
SQLite hands back on the support connection, through the real routes, from connect to close.

How: a row factory records each returned row as a TUPLE, by position (so two columns of one name
cannot hide a value), and every value of every row is checked by VALUE, whatever its column name
or alias, against a forbidden set built from the seeded rows outside the view: their ids (moved to
numbers nothing else in the database has), their stamps (as text and as instants), and text only
they carry (a posting-title-like string, an error-message-like string, a type word used nowhere
else). An integer is forbidden as itself and inside any returned text; a string when it contains
a forbidden string; a stamp when its text or its instant matches.

Covered: GET /runs/{id}/support and GET /opportunities/{id}/role/support end to end (every query of
the support path: existence checks, window and run-start reads, view creation, the zip's builders,
the blocker and needs-review reads). Not covered: the run drawer and the role tab themselves (they
read no task or quarantine row; the fold's lines come only from these routes), and the app's own
engine, which these routes never use. Invented text only."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime

import pytest

from kestrel import paths
from kestrel.services import diagnostics
from tests.test_support_view import _seed as _seed_role
from tests.test_support_view import _switch
from tests.test_support_view_run import _client, _lines, _seed

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

OUT_TITLE = "Outside-posting-zq7 Senior Gullwing Surveyor"
OUT_ERROR = "Outside-error-zq7: gullwing feed timed out"
OUT_TYPE = "gullsweepzq"  # a type word used nowhere else
OUT_MODEL = "outside-model-zq7"


def _sql(statement: str, args: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        rows = con.execute(statement, args).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def _instant(text: str) -> datetime | None:
    """An independent reading of a returned string as a time (not the product's parser)."""
    try:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC)


def _probe(monkeypatch) -> list[tuple[str, tuple]]:
    """Every row the support connection returns to Python, as a tuple, with its statement. The
    column names of each row go to NAMES (same order, for the role-id check by name)."""
    returned: list[tuple[str, tuple]] = []
    NAMES.clear()
    last: list[str] = [""]
    real = diagnostics._connect

    def connect():
        conn = real()
        if conn is None:
            return None
        conn.set_trace_callback(lambda sql: last.__setitem__(0, sql))

        def factory(cursor, row):
            returned.append((last[0], tuple(row)))
            NAMES.append(tuple(d[0] for d in cursor.description))
            return sqlite3.Row(cursor, row)

        conn.row_factory = factory
        return conn

    monkeypatch.setattr(diagnostics, "_connect", connect)
    return returned


NAMES: list[tuple[str, ...]] = []  # each returned row's column names, in _probe's order


def _leaks(returned, *, ids: set[int], stamps: set[str], texts: set[str]) -> list:
    """Every returned value, by position, that is or carries a forbidden value."""
    instants = {_instant(s) for s in stamps}
    words = texts | stamps | {str(i) for i in ids}
    out = []
    for sql, row in returned:
        for pos, value in enumerate(row):
            if isinstance(value, bytes):
                value = value.decode("utf-8", "replace")
            hit = (
                (isinstance(value, int) and not isinstance(value, bool) and value in ids)
                or (isinstance(value, str) and (any(w in value for w in words)
                                                or _instant(value) in instants))
            )
            if hit:
                out.append((sql[:80], pos, value))
    return out


def _outside_run_rows() -> dict:
    """Give every task and quarantine row outside run 1's window (09:00 to 10:00) numbers and
    text nothing else has: the next run's task (11:30) and quarantine row (11:40), and the task
    before the run (08:00)."""
    plan = {"task": [("scrape", 987001, "2026-02-01T11:30:05+00:00"),
                     ("embed", 987003, "2026-02-01T08:00:05+00:00")]}
    for kind, new_id, at in plan["task"]:
        _sql("UPDATE task SET id = ?, type = ?, updated_at = ?, last_error = ?, payload = ? "
             "WHERE type = ?", (new_id, OUT_TYPE, at, OUT_ERROR,
                                f'{{"title": "{OUT_TITLE}"}}', kind))
    _sql("UPDATE quarantine SET id = 987002, created_at = ?, model = ?, error = ?, "
         "raw_response = ? WHERE tier = 1",
         ("2026-02-01T11:40:05+00:00", OUT_MODEL, OUT_ERROR, OUT_TITLE))
    return {"ids": {987001, 987002, 987003},
            "stamps": {"2026-02-01T11:30:05+00:00", "2026-02-01T11:40:05+00:00",
                       "2026-02-01T08:00:05+00:00"},
            "texts": {OUT_TITLE, OUT_ERROR, OUT_TYPE, OUT_MODEL}}


def test_the_run_route_returns_no_value_of_another_runs_rows(monkeypatch):
    ids = _seed()
    _switch(True)
    forbidden = _outside_run_rows()
    inside_task = _sql("SELECT id FROM task WHERE type = 't2'")[0][0]
    assert _sql("SELECT COUNT(*) FROM task WHERE id > 987000")[0][0] == 2
    assert _sql("SELECT COUNT(*) FROM quarantine WHERE id = 987002")[0][0] == 1
    returned = _probe(monkeypatch)
    with _client() as c:
        r = c.get(f"/runs/{ids['run']}/support")
    assert r.status_code == 200
    assert _leaks(returned, **forbidden) == []
    # Not vacuous: the view's own task row came back and shows.
    assert any(inside_task in row and "task" in sql.lower() for sql, row in returned)
    assert f"Task {inside_task}:" in _lines(r.text)


OTHER_ROLE = 987201  # the other role's id, moved to a number nothing else has


def _outside_role_rows(other: int) -> dict:
    """Give the other role, and every row of it, numbers and text nothing else has: its
    opportunity id (and every task, quarantine and evaluation row pointing at it), its task and
    quarantine ids, stamps and text, and its title."""
    _sql("UPDATE opportunity SET id = ?, title = ? WHERE id = ?", (OTHER_ROLE, OUT_TITLE, other))
    _sql("UPDATE evaluation SET opportunity_id = ? WHERE opportunity_id = ?", (OTHER_ROLE, other))
    _sql("UPDATE task SET id = 987101, type = ?, last_error = ?, updated_at = ?, "
         "payload = json_set(payload, '$.opportunity_id', ?), opportunity_id = ? "
         "WHERE opportunity_id = ?",
         (OUT_TYPE, OUT_ERROR, "2026-01-05T10:07:05+00:00", OTHER_ROLE, OTHER_ROLE, other))
    _sql("UPDATE quarantine SET id = 987102, opportunity_id = ?, model = ?, error = ?, "
         "raw_response = ?, created_at = ? WHERE opportunity_id = ?",
         (OTHER_ROLE, OUT_MODEL, OUT_ERROR, OUT_TITLE, "2026-01-05T10:08:05+00:00", other))
    assert _sql("SELECT COUNT(*) FROM task WHERE id = 987101 AND opportunity_id = ?",
                (OTHER_ROLE,))[0][0] == 1
    assert _sql("SELECT COUNT(*) FROM quarantine WHERE id = 987102 AND opportunity_id = ?",
                (OTHER_ROLE,))[0][0] == 1
    assert _sql("SELECT COUNT(*) FROM opportunity WHERE id = ?", (OTHER_ROLE,))[0][0] == 1
    return {"ids": {987101, 987102, OTHER_ROLE},
            "stamps": {"2026-01-05T10:07:05+00:00", "2026-01-05T10:08:05+00:00"},
            "texts": {OUT_TITLE, OUT_ERROR, OUT_TYPE, OUT_MODEL}}


def _other_role_ids(returned, role: int) -> list:
    """The first probe's role check, restored: a returned opportunity_id (by its column name, in
    any statement) that is not this role's id."""
    return [(sql[:80], pos, value)
            for (sql, row), names in zip(returned, NAMES, strict=True)
            for pos, (name, value) in enumerate(zip(names, row, strict=True))
            if name == "opportunity_id" and value is not None and value != role]


def test_the_role_route_returns_no_value_of_another_role(monkeypatch):
    ids = asyncio.run(_seed_role())
    _switch(True)
    forbidden = _outside_role_rows(ids["other"])
    returned = _probe(monkeypatch)
    with _client() as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    assert r.status_code == 200
    assert _leaks(returned, **forbidden) == []
    assert _other_role_ids(returned, ids["role"]) == []
    # Not vacuous: rows of this role came back, under its own opportunity_id.
    assert any(name == "opportunity_id" and value == ids["role"]
               for (_sql_text, row), names in zip(returned, NAMES, strict=True)
               for name, value in zip(names, row, strict=True))
