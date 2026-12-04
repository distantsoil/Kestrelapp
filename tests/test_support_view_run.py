"""Details for support on a run, in the run drawer (#214 slice 2, D-PRIV-957).

The invariant: the run's fold shows IDs and states only, to this computer only, and only while the
Settings switch is on; no prompt, reply, posting text, run note, document name, key or free-text
error (a registered error code only) ever shows, and its lines are built by the diagnostics zip's
own row builders, narrowed to the run's time window by TEMP views under a read guard that fails
closed. Tasks are matched to the run by time, and the lines say so.

Each rule has its own test. All text is invented. Nothing reaches the network."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import UTC, datetime
from html import unescape

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import make_async_engine
from kestrel.db.models import Opportunity, Quarantine, Run, Task
from kestrel.errors import coded_record
from kestrel.llm.failure_kind import UNREADABLE, tag
from kestrel.services import diagnostics
from kestrel.web import auth, queries, support_view
from kestrel.web.auth import LOCAL_ONLY_CHANGE
from tests.test_support_view import _switch

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

KEY = "s3cret-key-for-214-s2"
LAN_PEER = "192.168.1.52"
CODE = "STA-001"  # a registered code (kestrel.error_codes)
NOTE_LINE = "Tasks are matched to this run by time, not by a stored link."

TITLE = "Senior Driftwood Archivist"
ORG = "Quillmere Shipping"
POSTING = "Posting body about driftwood ledgers."
PROMPT = "PROMPT-TEXT-s2-sentinel: rate this driftwood posting."
REPLY = "RAW-REPLY-s2-sentinel: a strong driftwood fit."
ERROR_TEXT = "FREE-TEXT-ERROR-s2-sentinel quoting the driftwood posting"
RUN_NOTE = "RUN-NOTE-s2-sentinel: switched while reading the driftwood role"
DOC_NAME = "Resume-for-Quillmere-s2-sentinel.pdf"
SAVED_KEY = "sk-or-v1-zyxwvutsrqponmlkjihgfedcba9876"
EMPLOYER = "Fenwhistle"  # one token, so only the redaction map can hide it
NEVER = (TITLE, ORG, POSTING, PROMPT, REPLY, ERROR_TEXT, RUN_NOTE, DOC_NAME, SAVED_KEY,
         "sentinel", "Quillmere", "driftwood")

# The run under test owns [09:00, 10:00]; the next run starts at 11:00.
START = "2026-02-01T09:00:00+00:00"
FINISH = "2026-02-01T10:00:00+00:00"
NEXT_START = "2026-02-01T11:00:00+00:00"


async def _seed_async(model: str) -> dict[str, int]:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel.db.engine import forget_engine

    migrate.run_migrations()
    engine = make_async_engine(paths.db_path())
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        role = Opportunity(track="employment", opp_type="job_posting", title=TITLE, org_name=ORG,
                           description_md=POSTING, stage="t2_done")
        s.add(role)
        await s.flush()
        run = Run(name="desktop", status="done", mode="local", started_at=START,
                  finished_at=FINISH, notes=RUN_NOTE,
                  counts={"tier0": {"seen": 4},
                          "embed": {"completed": 2, "errors": 0, "per_minute": 1.5},
                          "tier1": {"completed": 3, "errors": 0, "per_minute": 2.0},
                          "tier2": {"completed": 1, "errors": 1, "per_minute": 0.5},
                          SAVED_KEY: {"completed": 9}})
        nxt = Run(name="desktop", status="done", mode="local", started_at=NEXT_START,
                  finished_at="2026-02-01T12:00:00+00:00", counts={})
        s.add_all([run, nxt])
        s.add_all([
            # Inside the run's window: shown, as IDs and states only.
            Task(type="t2", status="failed", attempts=3,
                 payload={"opportunity_id": role.id, "doc_name": DOC_NAME, "note": RUN_NOTE},
                 last_error=coded_record("Scoring stopped.", CODE,
                                         RuntimeError(f"{ERROR_TEXT} {SAVED_KEY}")),
                 created_at="2026-02-01T08:50:00+00:00",
                 updated_at="2026-02-01T09:30:00+00:00"),
            Quarantine(opportunity_id=role.id, tier=2, model=model, prompt=PROMPT,
                       raw_response=REPLY, error=tag(f"{ERROR_TEXT} {DOC_NAME}", UNREADABLE),
                       attempts=2, created_at="2026-02-01T09:40:00+00:00"),
            # Before the run and in the next run: never shown on this run.
            Task(type="embed", status="done", attempts=1, payload={},
                 updated_at="2026-02-01T08:00:00+00:00"),
            Task(type="scrape", status="done", attempts=1, payload={},
                 updated_at="2026-02-01T11:30:00+00:00"),
            Quarantine(opportunity_id=role.id, tier=1, model="model-of-the-next-run", prompt="x",
                       raw_response="y", error="z", attempts=1,
                       created_at="2026-02-01T11:40:00+00:00"),
        ])
        await s.commit()
        ids = {"role": role.id, "run": run.id, "next": nxt.id}
    await engine.dispose()
    forget_engine()
    return ids


def _seed(model: str = "kestrel-tier2-s2") -> dict[str, int]:
    return asyncio.run(_seed_async(model))


def _client(peer: str = "127.0.0.1") -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), base_url="http://127.0.0.1",
                      raise_server_exceptions=False, client=(peer, 12345))


def _sql(statement: str, args: tuple = ()) -> None:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        con.execute(statement, args)
        con.commit()
    finally:
        con.close()


def _lines(html: str) -> str:
    pre = BeautifulSoup(html, "html.parser").select_one('[data-testid="run-support-text"]')
    assert pre is not None, html[:400]
    return unescape(pre.get_text())


def _view(run_id: int) -> str:
    with _client() as c:
        r = c.get(f"/runs/{run_id}/support")
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return _lines(r.text)


@pytest.fixture(autouse=True)
def _reset_key():
    yield
    auth.reset_cache()


@pytest.fixture
def builds(monkeypatch) -> list[int]:
    """Every call that reads a run's rows for the view."""
    calls: list[int] = []
    real = support_view.build_run

    def spy(run_id, *a, **k):
        calls.append(run_id)
        return real(run_id, *a, **k)

    monkeypatch.setattr(support_view, "build_run", spy)
    return calls


# ------------------------------------------------------------------ rule 1: this computer only
def test_another_device_is_refused_and_reads_nothing(builds):
    ids = _seed()
    _switch(True)
    auth.set_cached_key(KEY)
    with _client(LAN_PEER) as c:
        h = {"X-Kestrel-Key": KEY}
        r = c.get(f"/runs/{ids['run']}/support", headers=h)
        assert r.status_code == 403 and r.text == LOCAL_ONLY_CHANGE
        drawer = c.get(f"/runs/{ids['run']}/drawer", headers=h)
    assert drawer.status_code == 200
    fold = BeautifulSoup(drawer.text, "html.parser").select_one(
        '[data-testid="run-support-details"]')
    assert fold is not None
    assert fold.select_one('[data-testid="run-support-away"]').get_text() == support_view.AWAY
    assert fold.select_one("[hx-get]") is None and "run-support-text" not in drawer.text
    assert builds == []


def test_the_route_is_guarded_by_the_local_only_dependency():
    from kestrel.web.app import build_app
    from tests.test_contracts import _walk

    route = next(r for path, r in _walk(build_app(worker=False).routes)
                 if path == "/runs/{run_id}/support")
    assert any(getattr(d.call, "kestrel_local_only", False) for d in route.dependant.dependencies)


# --------------------------------------------------------------- rule 2: off hides everything
def test_switch_off_hides_the_fold_and_the_route_is_the_plain_not_found(builds):
    ids = _seed()
    with _client() as c:
        drawer = c.get(f"/runs/{ids['run']}/drawer")
        r = c.get(f"/runs/{ids['run']}/support")
        unknown = c.get(f"/runs/{ids['run']}/no-such-view")
    assert drawer.status_code == 200
    assert "Details for support" not in drawer.text and "run-support" not in drawer.text
    assert r.status_code == 404 == unknown.status_code
    assert r.text == unknown.text
    assert builds == []


def test_switch_on_shows_a_closed_fold_in_the_drawer(builds):
    ids = _seed()
    _switch(True)
    with _client() as c:
        drawer = c.get(f"/runs/{ids['run']}/drawer")
        r = c.get(f"/runs/{ids['run']}/support")
    fold = BeautifulSoup(drawer.text, "html.parser").select_one(
        '[data-testid="run-support-details"]')
    assert fold is not None and fold.name == "details" and not fold.has_attr("open")
    assert fold.select_one("summary").get_text() == "Details for support"
    body = fold.select_one('[data-testid="run-support-body"]')
    assert body["hx-get"] == f"/runs/{ids['run']}/support"
    assert r.status_code == 200 and builds == [ids["run"]]
    assert BeautifulSoup(r.text, "html.parser").select_one('[data-testid="run-support-copy"]')


def test_no_such_run_is_the_plain_not_found():
    _seed()
    _switch(True)
    with _client() as c:
        r = c.get("/runs/999999/support")
        unknown = c.get("/runs/999999/no-such-view")
    assert r.status_code == 404 and r.text == unknown.text


# ------------------------------------------------------- rule 3: ids and states, never text
def test_the_lines_hold_ids_and_states_only():
    ids = _seed()
    _switch(True)
    text = _view(ids["run"])
    for needle in NEVER:
        assert needle not in text, needle
    assert f"code {CODE}" in text  # the code of a failure, never its message
    assert "kind unreadable" in text  # the typed kind of a quarantined reply
    assert f"Run {ids['run']}: name desktop, status done, mode local" in text
    assert f"role {ids['role']}" in text
    assert "tier 2 completed 1, tier 2 errors 1" in text


def test_the_allowlist_is_exactly_this():
    assert support_view.RUN_FIELDS == {
        "header": ("version", "run"),
        "run": ("id", "name", "status", "mode", "started_at", "finished_at"),
        "counts": ("embed_completed", "embed_errors", "tier1_completed", "tier1_errors",
                   "tier2_completed", "tier2_errors"),
        "task_count": ("type", "status", "count"),
        "task": ("id", "role", "type", "status", "attempts", "flags", "updated_at", "code"),
        "quarantine": ("id", "role", "tier", "model", "attempts", "created_at", "kind",
                       "code"),
        "settings": support_view.FIELDS["settings"],
    }


def test_every_run_field_has_its_own_check():
    assert {s: set(v) for s, v in support_view.RUN_VALIDATORS.items()} == {
        s: set(v) for s, v in support_view.RUN_FIELDS.items()}


# --------------------------------------------------------- rule 4: matched by time, said so
def test_tasks_are_matched_by_time_and_the_lines_say_so():
    ids = _seed()
    _switch(True)
    text = _view(ids["run"])
    lines = text.splitlines()
    assert NOTE_LINE in lines
    assert len(re.findall(r"^Task \d+:", text, re.M)) == 1 and "type t2" in text
    assert "type embed" not in text and "type scrape" not in text  # outside the window
    assert re.findall(r"^Quarantine \d+: role \d+, tier (\d)", text, re.M) == ["2"]
    assert "model-of-the-next-run" not in text
    nxt = _view(ids["next"])
    assert "type scrape" in nxt and "type t2" not in nxt
    # The next run's own quarantine row (tier 1); its model is not this computer's: hidden.
    assert re.findall(r"^Quarantine \d+: role \d+, tier (\d)", nxt, re.M) == ["1"]


def test_the_window_runs_from_the_start_to_the_next_runs_start(monkeypatch):
    """(start, last, next): a run with no finish ends where the next run starts (exclusive) and
    at the latest at the read; the last run ends at its own finish (D-PRIV-958, D-PRIV-959)."""
    read = "2026-02-02T00:00:00+00:00"
    monkeypatch.setattr(support_view, "_now", lambda: read)
    ids = _seed()
    _sql("UPDATE run SET finished_at = NULL WHERE id = ?", (ids["run"],))
    conn = diagnostics._connect()
    try:
        # Written by hand from the rule, never through the product's own parser (D-PRIV-959):
        # START 09:00 UTC, the read 2026-02-02 00:00 UTC, NEXT_START 11:00 UTC; the next run
        # finished at 12:00 UTC and has no run after it.
        assert support_view.run_window(conn, ids["run"]) == (
            datetime(2026, 2, 1, 9, 0, tzinfo=UTC), datetime(2026, 2, 2, 0, 0, tzinfo=UTC),
            datetime(2026, 2, 1, 11, 0, tzinfo=UTC))
        assert support_view.run_window(conn, ids["next"]) == (
            datetime(2026, 2, 1, 11, 0, tzinfo=UTC), datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
            None)
    finally:
        conn.close()


def test_a_run_with_no_usable_start_matches_no_task():
    ids = _seed()
    _switch(True)
    _sql("UPDATE run SET started_at = ? WHERE id = ?", ("x' OR 1=1 --", ids["run"]))
    text = _view(ids["run"])
    assert "Tasks: hidden" in text and "Quarantine: hidden" in text  # D-PRIV-958
    assert "started hidden" in text and "1=1" not in text


# --------------------------------------------------- rule 5: every stored value, by type
HOSTILE = {
    "list": ["done"],
    "dict": {"status": "done"},
    "number": 7,
    "long": "x" * 10_000,
    "email": "someone@example.com",
    "url": "https://example.com/private/page",
    "path": "C:\\Users\\someone\\notes.txt",
    "unix path": "/home/someone/notes.txt",
    "key": SAVED_KEY,
    "blob": b"\x89blob-bytes",
}


@pytest.mark.parametrize("case", sorted(HOSTILE))
@pytest.mark.parametrize(("table", "column"), [
    ("run", "name"), ("run", "status"), ("run", "mode"), ("run", "started_at"),
    ("run", "finished_at"), ("run", "counts"), ("run", "notes"), ("run", "track"),
    ("task", "type"), ("task", "status"), ("task", "attempts"), ("task", "last_error"),
    ("task", "payload"), ("task", "opportunity_id"), ("quarantine", "model"),
    ("quarantine", "tier"), ("quarantine", "error"), ("quarantine", "attempts"),
    ("quarantine", "opportunity_id"),
])
def test_a_stored_value_of_any_shape_is_hidden_never_a_server_error(table, column, case):
    ids = _seed()
    _switch(True)
    raw = HOSTILE[case]
    value = json.dumps(raw) if isinstance(raw, (list, dict)) else raw
    where = {"run": "id = ?", "task": "type = 't2' AND id > ?",
             "quarantine": "tier = 2 AND id > ?"}[table]
    _sql(f"UPDATE {table} SET {column} = ? WHERE {where}",  # noqa: S608  test constants
         (value, ids["run"] if table == "run" else 0))
    text = _view(ids["run"])  # a 200 with the placeholder, never a 500 and never a 404
    shown_as_text = raw if isinstance(raw, str) else "\x00no text form\x00"
    assert shown_as_text not in text
    for needle in NEVER:
        assert needle not in text, needle


@pytest.mark.parametrize("column", ["counts", "notes"])
def test_a_stored_value_nested_too_deep_is_not_a_server_error(column):
    ids = _seed()
    _switch(True)
    _sql(f"UPDATE run SET {column} = ? WHERE id = ?",  # noqa: S608  test constants
         ("[" * 5000 + "]" * 5000, ids["run"]))
    text = _view(ids["run"])
    assert "[[[" not in text


def test_the_field_matrix():
    """Each run field, given every hostile shape, prints the placeholder (or a number field the
    number), never the value."""
    numeric = {("header", "run"), ("run", "id"), ("task_count", "count"), ("task", "id"),
               ("task", "role"), ("task", "attempts"), ("quarantine", "id"),
               ("quarantine", "role"), ("quarantine", "attempts")} | {
        ("counts", f) for f in support_view.RUN_FIELDS["counts"]}
    for section, fields in support_view.RUN_FIELDS.items():
        for field in fields:
            for case, value in HOSTILE.items():
                shown = support_view._pick(section, {field: value}, table="run")[field]
                number_field = case == "number" and (section, field) in numeric
                expected = 7 if number_field else "hidden"
                assert shown == expected, (section, field, case, shown)


# ------------------------------------------------------- rule 6: the zip's builders, guarded
def test_the_lines_come_from_the_zips_own_builders(monkeypatch):
    called: list[str] = []
    for name in ("recent_runs", "task_rows", "quarantine_rows"):
        real = getattr(diagnostics, name)

        def spy(*a, _real=real, _name=name, **k):
            called.append(_name)
            return _real(*a, **k)

        monkeypatch.setattr(diagnostics, name, spy)
    ids = _seed()
    _switch(True)
    _view(ids["run"])
    assert sorted(called) == ["quarantine_rows", "recent_runs", "task_rows"]


def test_every_table_the_run_builders_read_is_narrowed_or_listed(monkeypatch):
    from kestrel.config import get_settings

    ids = _seed()
    read: set[str] = set()
    real = support_view._guard

    def recording(refused, *a, **k):
        inner = real(refused, *a, **k)

        def authorize(action, table, column, db, source):
            if action == sqlite3.SQLITE_READ:
                read.add(table)
            return inner(action, table, column, db, source)
        return authorize

    monkeypatch.setattr(support_view, "_guard", recording)
    conn = diagnostics._connect()
    try:
        rows = support_view.run_builder_rows(conn, ids["run"], get_settings(), None, False)
    finally:
        conn.close()
    narrowed = {t for t, _c in queries.SUPPORT_RUN_NARROWED}
    assert read, "the guard saw no reads"
    assert read <= narrowed | set(support_view.RUN_GLOBAL_TABLES), read - narrowed
    assert rows["tasks"]["recent"] and rows["runs"]


# The seeded run's window in whole microseconds since 1970 UTC, written by hand: 2026-02-01
# 09:00 UTC to 11:00 UTC (the next run's start, exclusive; the same instant as the last bound).
_US_0900 = 1769936400 * 1_000_000
_US_1100 = 1769943600 * 1_000_000
WINDOW_US = (_US_0900, _US_1100, _US_1100)


def _narrow(conn, run_id: int) -> None:
    queries.support_register_instant(conn, support_view.instant_us)
    queries.support_narrow_run(conn, run_id, WINDOW_US)


def test_the_hand_written_window_is_the_seeded_one():
    assert datetime.fromtimestamp(_US_0900 // 1_000_000, UTC) == datetime(2026, 2, 1, 9, 0,
                                                                          tzinfo=UTC)
    assert datetime.fromtimestamp(_US_1100 // 1_000_000, UTC) == datetime(2026, 2, 1, 11, 0,
                                                                          tzinfo=UTC)


def test_each_run_narrowed_table_shows_the_window_only():
    ids = _seed()
    conn = diagnostics._connect()
    try:
        _narrow(conn, ids["run"])
        assert [r[0] for r in conn.execute("SELECT id FROM run")] == [ids["run"]]
        assert [r[0] for r in conn.execute("SELECT type FROM task")] == ["t2"]
        assert [r[0] for r in conn.execute("SELECT tier FROM quarantine")] == [2]
        assert len(conn.execute("SELECT id FROM main.task").fetchall()) == 3
    finally:
        conn.close()


# A number is not here: the columns' text affinity stores 7 as the text '7', which the Python
# field checks hide (test_a_stored_value_of_any_shape_is_hidden_never_a_server_error).
@pytest.mark.parametrize("value", [b"\x89blob-bytes", "x" * 10_000], ids=["blob", "long"])
def test_the_run_view_passes_each_column_only_with_its_own_type(value):
    """The SQL layer on its own: before any Python check, a run column of the wrong type or size
    reaches the builder as the marker every field check refuses, and the note never at all."""
    ids = _seed()
    for column in ("name", "status", "mode", "finished_at"):
        _sql(f"UPDATE run SET {column} = ? WHERE id = ?", (value, ids["run"]))  # noqa: S608  test constants
    conn = diagnostics._connect()
    try:
        _narrow(conn, ids["run"])
        row = conn.execute("SELECT name, status, mode, finished_at, notes FROM run").fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("(hidden)",) * 4 + (None,)


def test_a_window_bound_that_is_not_a_whole_number_is_refused_before_any_sql():
    """The views take the window's bounds written into their SQL, in whole microseconds:
    anything but an int is refused before any view is made (D-PRIV-959)."""
    _seed()
    conn = diagnostics._connect()
    try:
        for bad in (("1) OR (1=1", 0, None), (1.5, 2, None), (0, True, None), (0, 1, "2")):
            with pytest.raises(ValueError):
                queries.support_narrow_run(conn, 1, bad)
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master WHERE type = 'view'").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("query", [
    "SELECT id, last_error FROM main.task",       # a qualified name skips the view
    "SELECT COUNT(*) FROM opportunity",            # a table the run view does not narrow
    "SELECT notes FROM main.run",
    "SELECT name FROM source",                     # on the role view's list, not the run's
    "ATTACH DATABASE ':memory:' AS spare",         # a second database no view narrows
    "PRAGMA table_info(task)",                     # a PRAGMA reads past the views
], ids=["main.task", "opportunity", "main.run", "source", "attach", "pragma"])
def test_a_read_the_run_views_do_not_narrow_is_refused_and_the_view_fails_closed(
        monkeypatch, query):
    ids = _seed()
    _switch(True)
    real = diagnostics.task_rows
    leaked: list = []

    def later_builder(conn, *a, **k):
        try:
            leaked.extend(conn.execute(query).fetchall())
        except sqlite3.DatabaseError:
            pass  # a builder that swallows the refusal must still stop the view
        return real(conn, *a, **k)

    monkeypatch.setattr(diagnostics, "task_rows", later_builder)
    with _client() as c:
        r = c.get(f"/runs/{ids['run']}/support")
    assert leaked == []
    assert r.status_code == 404 and "run-support-text" not in r.text


# ------------------------------------------------------------------ rule 7: confidential mode
def test_confidential_mode_hides_the_current_employer(monkeypatch):
    from kestrel.config import get_settings
    from kestrel.web.pages import about

    ids = _seed(model=f"{EMPLOYER}-tuned")
    base = get_settings()
    # The run view shows a model only when this computer's settings name it (D-PRIV-958).
    tiers = dict(base.llm.tiers)
    tiers["tier2"] = tiers["tier2"].model_copy(update={"model": f"{EMPLOYER}-tuned"})
    settings = base.model_copy(update={
        "confidential_mode": True,
        "ui": base.ui.model_copy(update={"support_details": True}),
        "llm": base.llm.model_copy(update={"tiers": tiers}),
    })

    async def effective():
        return settings, {EMPLOYER: "FirmA"}, False

    monkeypatch.setattr(about, "_effective", effective)
    text = _view(ids["run"])
    assert EMPLOYER not in text
    assert "model FirmA-tuned" in text
    assert re.search(r"^Quarantine \d+: .*model FirmA-tuned,", text, re.M)
    assert "confidential mode yes" in text


# ------------------------------------------------------------------------ rule 8: Copy
def test_copy_puts_exactly_the_lines_shown():
    """The Copy button sits beside the lines and the page's script copies that element's text,
    which is copy_text: one string, rendered once."""
    from kestrel.config import get_settings

    ids = _seed()
    _switch(True)
    with _client() as c:
        html = c.get(f"/runs/{ids['run']}/support").text
    soup = BeautifulSoup(html, "html.parser")
    pre = soup.select_one('[data-testid="run-support-text"]')
    button = soup.select_one('[data-testid="run-support-copy"]')
    assert button.has_attr("data-rn-sup-copy") and "rn-sup" in pre["class"]
    expected = support_view.build_run(ids["run"], get_settings(), None, False)
    assert unescape(pre.get_text()) == expected
