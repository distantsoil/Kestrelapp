"""Details for support on a run, review round 1 (#214 slice 2, D-PRIV-958).

1. Every task and quarantine row belongs to at most one run's view. The window is half-open at
   the next run: from the run's start up to (not including) the next run's start, where runs with
   the same start are ordered by id; a finish time that is malformed, empty or before the start
   counts as none; the last run with no valid finish ends at the time of the read, never open.
   A run whose own start is not a time shows "hidden" for its tasks and quarantine rows.
2. A task type shows only when the app writes it (the closed list of task types), a model only
   when this computer's settings name it; anything else is "hidden", and the task counts add an
   unknown type under "hidden", never under its own name.

Invented text only. Nothing reaches the network."""

from __future__ import annotations

import asyncio
import re

import pytest

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import make_async_engine
from kestrel.db.models import Opportunity, Quarantine, Run, Task
from kestrel.web import support_view
from tests.test_support_view import _switch
from tests.test_support_view_run import _seed, _view

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

DAY = "2026-03-04T"
NOW = f"{DAY}12:00:00+00:00"  # the time of the read, for a run still in progress


def t(clock: str) -> str:
    return f"{DAY}{clock}:00+00:00"


async def _scratch_async(runs, stamps) -> tuple[list[int], dict[str, int], dict[str, int]]:
    """Runs as (start, finish, status), and one task and one quarantine row at each stamp."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel.db.engine import forget_engine

    migrate.run_migrations()
    engine = make_async_engine(paths.db_path())
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        role = Opportunity(track="employment", opp_type="job_posting", title="Invented role",
                           org_name="Invented org", description_md="Invented.", stage="t2_done")
        s.add(role)
        await s.flush()
        rows = [Run(name="desktop", status=status, mode="local", started_at=start,
                    finished_at=finish, counts={}) for start, finish, status in runs]
        s.add_all(rows)
        tasks = {at: Task(type="t2", status="done", attempts=1,
                          payload={"opportunity_id": role.id}, updated_at=at) for at in stamps}
        quarantine = {at: Quarantine(opportunity_id=role.id, tier=2, model="kestrel-tier2",
                                     error="x", attempts=1, created_at=at) for at in stamps}
        s.add_all([*tasks.values(), *quarantine.values()])
        await s.commit()
        out = ([r.id for r in rows], {k: v.id for k, v in tasks.items()},
               {k: v.id for k, v in quarantine.items()})
    await engine.dispose()
    forget_engine()
    return out


def _owners(monkeypatch, runs, expected: dict[str, int | None]) -> list[tuple]:
    """Build every run's view; return every stamp whose task or quarantine row does not show
    under exactly the expected run (an index into `runs`), or under none: [] when all do."""
    from kestrel.config import get_settings

    monkeypatch.setattr(support_view, "_now", lambda: NOW, raising=False)
    run_ids, task_ids, quarantine_ids = asyncio.run(_scratch_async(runs, list(expected)))
    texts = [support_view.build_run(rid, get_settings(), None, False) for rid in run_ids]
    wrong: list[tuple] = [("no view", i) for i, text in enumerate(texts) if text is None]
    for prefix, ids in (("Task", task_ids), ("Quarantine", quarantine_ids)):
        shown = [set(map(int, re.findall(rf"^{prefix} (\d+):", text or "", re.M)))
                 for text in texts]
        for at, want in expected.items():
            owners = [i for i, seen in enumerate(shown) if ids[at] in seen]
            if owners != ([] if want is None else [want]):
                wrong.append((prefix, at, owners))
    return wrong


# ------------------------------------------------------- 1: one run owns each row, or none
def test_a_row_at_the_next_runs_exact_start_belongs_only_to_the_next_run(monkeypatch):
    runs = [(t("09:00"), t("11:00"), "done"), (t("11:00"), t("12:00"), "done")]
    assert _owners(monkeypatch, runs, {
        t("09:00"): 0, t("10:59"): 0, t("11:00"): 1, t("11:30"): 1, t("12:00"): 1,
        t("12:01"): None}) == []


def test_two_runs_with_the_same_start_never_share_a_row(monkeypatch):
    """Neither can own a row: both say hidden (the final re-check's rule, D-PRIV-959)."""
    runs = [(t("09:00"), t("10:00"), "done"), (t("09:00"), t("10:00"), "done")]
    assert _owners(monkeypatch, runs, {t("09:00"): None, t("09:30"): None, t("10:00"): None}) \
        == []


@pytest.mark.parametrize("finish", [t("08:00"), "garbage", ""],
                         ids=["backward clock", "malformed", "empty"])
def test_a_finish_that_is_not_a_finish_ends_the_window_at_the_next_run(monkeypatch, finish):
    runs = [(t("09:00"), finish, "done"), (t("11:00"), t("12:00"), "done")]
    assert _owners(monkeypatch, runs, {t("09:30"): 0, t("10:59"): 0, t("11:00"): 1}) == []


def test_a_run_still_in_progress_ends_at_the_time_of_the_read(monkeypatch):
    runs = [(t("09:00"), t("10:00"), "done"), (t("11:00"), None, "running")]
    assert _owners(monkeypatch, runs, {
        t("09:30"): 0, t("11:30"): 1, t("12:00"): 1, t("13:00"): None}) == []


@pytest.mark.parametrize("finish", [None, "garbage", t("08:00")],
                         ids=["no finish", "malformed", "backward clock"])
def test_the_last_run_without_a_valid_finish_is_never_open_ended(monkeypatch, finish):
    runs = [(t("09:00"), finish, "interrupted")]
    assert _owners(monkeypatch, runs, {t("09:30"): 0, t("12:00"): 0, t("12:30"): None}) == []


def test_the_last_finished_run_ends_at_its_finish(monkeypatch):
    runs = [(t("09:00"), t("10:00"), "done")]
    assert _owners(monkeypatch, runs, {t("09:30"): 0, t("10:00"): 0, t("10:30"): None}) == []


def test_a_run_whose_start_is_not_a_time_owns_no_row(
        monkeypatch):
    runs = [(t("09:00"), None, "done"), ("not a time", t("10:30"), "done"),
            (t("11:00"), t("12:00"), "done")]
    # Its neighbors cannot be told apart from it either (D-PRIV-959): no row shows anywhere.
    assert _owners(monkeypatch, runs, {t("09:30"): None, t("10:15"): None, t("11:00"): None}) \
        == []


def test_a_start_that_is_not_a_time_prints_hidden_for_tasks_and_quarantine():
    ids = _seed()
    _switch(True)
    from tests.test_support_view_run import _sql

    _sql("UPDATE run SET started_at = ? WHERE id = ?", ("x' OR 1=1 --", ids["run"]))
    text = _view(ids["run"])
    lines = text.splitlines()
    assert "Tasks: hidden" in lines and "Quarantine: hidden" in lines
    assert not re.search(r"^(Task|Quarantine) \d+:|^Task count:", text, re.M)


# ------------------------------------------------- 2: closed lists, never a word of its own
def _put_task_types(run_id: int, *types: str) -> None:
    from tests.test_support_view_run import _sql

    for kind in types:
        _sql("INSERT INTO task (type, status, priority, attempts, max_attempts, payload, "
             "created_at, updated_at) VALUES (?, 'failed', 0, 1, 3, '{}', ?, ?)",
             (kind, "2026-02-01T09:10:00+00:00", "2026-02-01T09:10:00+00:00"))


def test_a_task_type_the_app_does_not_write_is_hidden_and_counted_as_hidden():
    ids = _seed()
    _switch(True)
    _put_task_types(ids["run"], "driftwood", "kelpline")
    text = _view(ids["run"])
    assert "driftwood" not in text and "kelpline" not in text
    assert "Task count: type hidden, status failed, count 2" in text.splitlines()
    assert "Task count: type t2, status failed, count 1" in text.splitlines()
    assert len(re.findall(r"^Task \d+: role none, type hidden,", text, re.M)) == 2


def test_every_task_type_the_app_writes_still_shows():
    from kestrel.services import online_consent as oc

    for kind in sorted(oc.ONLINE_TASK_TYPES | oc.LOCAL_TASK_TYPES):
        assert support_view._pick("task", {"type": kind}, table="run")["type"] == kind
        assert support_view._pick("task", {"type": kind})["type"] == kind


@pytest.mark.parametrize("table", ["run", "role"])
def test_a_word_shaped_task_type_is_hidden_in_either_view(table):
    assert support_view._pick("task", {"type": "driftwood"}, table=table)["type"] == "hidden"
    assert support_view._pick("task_count" if table == "run" else "task",
                              {"type": "driftwood"}, table=table)["type"] == "hidden"


def test_a_model_this_computer_does_not_name_is_hidden_in_the_run_view():
    ids = _seed(model="driftwood-model")
    _switch(True)
    text = _view(ids["run"])
    assert "driftwood" not in text and "model hidden" in text


def test_a_model_this_computer_names_still_shows_in_the_run_view():
    ids = _seed(model="kestrel-tier2")  # the shipped tier 2 model name
    _switch(True)
    text = _view(ids["run"])
    assert re.search(r"^Quarantine \d+: .*model kestrel-tier2,", text, re.M)
