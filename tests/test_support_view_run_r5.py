"""Details for support, re-check of 0fa3e81e (#214 slice 2, D-PRIV-959 appended).

1. One strict time parser: a stored time is the ASCII ISO shape with a calendar date, a clock in
   range, a fraction of one to six digits, and an offset that is Z or +HH:MM / -HH:MM with HH 00
   to 23 and MM 00 to 59, or none (UTC). Anything else does not parse: such a row shows under no
   run and such a run start hides the run. Python's own fromisoformat is not the judge (3.12
   reads +00:60 as +01:00 and drops a seventh fraction digit).
2. No query in the whole support path reads a task or quarantine row except through the
   narrowed views: the time filter runs inside the views, not in a read beforehand.

Every case checks both the task and the quarantine id. Invented text only. Nothing reaches the
network."""

from __future__ import annotations

import sqlite3

import pytest

from kestrel.services import diagnostics
from kestrel.web import queries, support_view
from tests.test_support_view import _switch
from tests.test_support_view_run import _seed
from tests.test_support_view_run_r3 import _expect, _views

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

D = "2026-03-04"
# Read at 12:00 (r1's NOW). 08:00 to 11:00 UTC, so that a misread offset (09:05+00:60 read as
# 08:05, -00:60 as 10:05) still lands inside and would show.
RUNS = [(f"{D}T08:00:00Z", f"{D}T11:00:00Z", "done")]

BAD_ROW_STAMPS = {
    "offset minute 60": f"{D}T09:05:00+00:60",
    "offset hour 24": f"{D}T09:05:00+24:00",
    "negative minute 60": f"{D}T09:05:00-00:60",
    "offset hour one digit": f"{D}T09:05:00+5:30",
    "offset with seconds": f"{D}T09:05:00+05:30:15",
    "offset hour 99": f"{D}T09:05:00+99:99",
    "lowercase z": f"{D}T09:05:00z",
    "fraction of 7": f"{D}T09:05:00.1234567+00:00",
    "fraction of 8": f"{D}T09:05:00.12345678Z",
    "fraction of 9": f"{D}T09:05:00.123456789Z",
    "empty fraction": f"{D}T09:05:00.Z",
}


@pytest.mark.parametrize("case", sorted(BAD_ROW_STAMPS))
def test_a_row_stamp_the_strict_parser_refuses_shows_under_no_run(monkeypatch, case):
    stamps = {BAD_ROW_STAMPS[case]: None, f"{D}T09:45:00Z": 0}
    got = _views(monkeypatch, RUNS, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


@pytest.mark.parametrize("digits", range(1, 7))
def test_a_fraction_of_one_to_six_digits_is_a_time(monkeypatch, digits):
    stamps = {f"{D}T09:05:00.{'1' * digits}Z": 0, f"{D}T09:05:00.{'1' * digits}+00:00": 0}
    got = _views(monkeypatch, RUNS, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


@pytest.mark.parametrize("offset", ["+23:59", "-23:59", "+00:00", "+05:30", "Z", ""])
def test_offsets_in_range_are_times(monkeypatch, offset):
    """09:30 in each offset is a different instant; the expected run is worked out by hand:
    only +00:00, Z and no offset (UTC) put 09:30 inside 08:00 to 11:00 UTC (+05:30 is 04:00,
    +23:59 is 09:31 the day before, -23:59 is 09:29 the day after)."""
    inside = offset in ("+00:00", "Z", "")
    stamps = {f"{D}T09:30:00{offset}": 0 if inside else None}
    got = _views(monkeypatch, RUNS, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


@pytest.mark.parametrize("start", [f"{D}T09:00:00+00:60", f"{D}T09:00:00.1234567Z",
                                   f"{D}T09:00:00z"], ids=["offset", "fraction", "z"])
def test_a_run_start_the_strict_parser_refuses_hides_the_run(monkeypatch, start):
    runs = [(start, f"{D}T11:00:00Z", "done")]
    stamps = {f"{D}T09:45:00Z": None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0], "owners": _expect(stamps)}


@pytest.mark.parametrize("value", [f"{D}T09:05:00+00:60", f"{D}T09:05:00.1234567Z"])
def test_a_shown_time_the_strict_parser_refuses_is_hidden(value):
    assert support_view._pick("task", {"updated_at": value})["updated_at"] == "hidden"


# ------------------------------------- 2: no read of task or quarantine outside the views
def test_no_query_in_the_support_path_reads_a_task_or_quarantine_row_directly(monkeypatch):
    """Every statement the support connection runs is recorded (its text, by a trace callback,
    and every read SQLite authorizes, from connect to close): a task or quarantine read must come
    through a narrowing view, never from main.task or main.quarantine directly."""
    ids = _seed()
    _switch(True)
    reads: list[tuple] = []
    statements: list[str] = []

    def recorder(action, table, column, db, source):
        if action == sqlite3.SQLITE_READ:
            reads.append((table, db, source))
        return sqlite3.SQLITE_OK

    real_connect = diagnostics._connect

    def connect():
        conn = real_connect()
        conn.set_trace_callback(statements.append)
        conn.set_authorizer(recorder)
        return conn

    real_guard = support_view._guard

    def guard(refused, *a, **k):
        inner = real_guard(refused, *a, **k)

        def authorize(action, table, column, db, source):
            recorder(action, table, column, db, source)
            return inner(action, table, column, db, source)
        return authorize

    monkeypatch.setattr(diagnostics, "_connect", connect)
    monkeypatch.setattr(support_view, "_guard", guard)
    from kestrel.config import get_settings

    text = support_view.build_run(ids["run"], get_settings(), None, False)
    assert text is not None and "Task 1:" in text  # the view really ran
    narrowed = {t for t, _c in queries.SUPPORT_RUN_NARROWED}
    direct = [r for r in reads
              if r[0] in ("task", "quarantine") and r[1] == "main" and r[2] not in narrowed]
    assert direct == []
    texts = [s for s in statements if not s.lstrip().upper().startswith("CREATE TEMP VIEW")]
    assert not [s for s in texts if "main.task" in s or "main.quarantine" in s]
    assert any(r[0] == "task" and r[2] == "task" for r in reads)  # reads went through the view
