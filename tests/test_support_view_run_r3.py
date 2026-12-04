"""Details for support, final re-check (#214 slice 2, D-PRIV-959 appended).

One rule: a run's task and quarantine rows are shown only when this run and the runs next to it
(the runs before and after it by id) all have valid, past, strictly increasing starts that agree
with their ids; otherwise its lines say "Tasks: hidden" and "Quarantine: hidden". Every case
below checks that no task or quarantine row ever shows under a run it does not belong to, and
which runs say hidden.

Invented text only. Nothing reaches the network."""

from __future__ import annotations

import asyncio
import re

import pytest

from kestrel.web import support_view
from tests.test_support_view_run_r1 import NOW, _scratch_async, t

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


def _views(monkeypatch, runs, stamps) -> dict:
    """Every run's lines, which runs say hidden, and for each stamp which runs show its task and
    its quarantine row."""
    from kestrel.config import get_settings

    monkeypatch.setattr(support_view, "_now", lambda: NOW)
    run_ids, task_ids, quarantine_ids = asyncio.run(_scratch_async(runs, stamps))
    texts = [support_view.build_run(rid, get_settings(), None, False) for rid in run_ids]
    assert all(text is not None for text in texts)
    hidden = [i for i, text in enumerate(texts)
              if {"Tasks: hidden", "Quarantine: hidden"} <= set(text.splitlines())]
    owners = {}
    for prefix, ids in (("Task", task_ids), ("Quarantine", quarantine_ids)):
        shown = [set(map(int, re.findall(rf"^{prefix} (\d+):", text, re.M))) for text in texts]
        for at in stamps:
            owners[(prefix, at)] = [i for i, seen in enumerate(shown) if ids[at] in seen]
    return {"hidden": hidden, "owners": owners}


def _expect(stamps: dict[str, int | None]) -> dict:
    return {(prefix, at): ([] if want is None else [want])
            for prefix in ("Task", "Quarantine") for at, want in stamps.items()}


def test_two_runs_with_the_same_start_both_say_hidden(monkeypatch):
    """The reviewer's case: rows written in run 1, then run 2 with the same start: no row moves
    to run 2, and neither run can own the shared rows."""
    runs = [(t("09:00"), t("10:00"), "done"), (t("09:00"), t("10:00"), "done")]
    stamps = {t("09:00"): None, t("09:30"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0, 1], "owners": _expect(stamps)}


def test_a_next_run_starting_after_the_read_hides_this_run_too(monkeypatch):
    """The reviewer's case: read at 12:00, run 1 finished at 13:00, run 2 starts at 13:00."""
    runs = [(t("09:00"), t("13:00"), "done"), (t("13:00"), None, "running")]
    stamps = {t("09:30"): None, t("11:59"): None, t("13:00"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0, 1], "owners": _expect(stamps)}


def test_this_run_starting_after_the_read_says_hidden(monkeypatch):
    runs = [(t("13:00"), None, "running")]
    stamps = {t("13:00"): None, t("13:30"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0], "owners": _expect(stamps)}


@pytest.mark.parametrize("bad", ["not a time", "2026-03-04T10:00:99+00:00", ""],
                         ids=["words", "seconds", "empty"])
def test_a_next_start_that_is_not_a_time_hides_this_run_too(monkeypatch, bad):
    runs = [(t("09:00"), None, "done"), (bad, t("10:30"), "done"),
            (t("11:00"), t("11:30"), "done")]
    stamps = {t("09:30"): None, t("10:15"): None, t("11:15"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0, 1, 2], "owners": _expect(stamps)}


def test_starts_that_go_against_the_ids_hide_both_runs(monkeypatch):
    runs = [(t("10:00"), t("11:00"), "done"), (t("09:00"), t("09:30"), "done")]
    stamps = {t("09:15"): None, t("10:15"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0, 1], "owners": _expect(stamps)}


def test_a_healthy_sequence_gives_each_row_to_exactly_one_run(monkeypatch):
    runs = [(t("08:00"), t("08:30"), "done"), (t("09:00"), None, "interrupted"),
            (t("10:00"), t("11:00"), "done")]
    stamps = {t("08:00"): 0, t("08:30"): 0, t("08:45"): None, t("09:00"): 1, t("09:59"): 1,
              t("10:00"): 2, t("11:00"): 2, t("11:30"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


def test_the_last_run_with_a_past_start_is_healthy_up_to_the_read(monkeypatch):
    runs = [(t("09:00"), t("09:30"), "done"), (t("10:00"), None, "running")]
    stamps = {t("09:15"): 0, t("10:00"): 1, t("12:00"): 1, t("12:01"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


def test_a_finish_after_the_read_ends_the_window_at_the_read(monkeypatch):
    runs = [(t("09:00"), t("13:00"), "done")]
    stamps = {t("11:00"): 0, t("12:00"): 0, t("12:30"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


def test_a_run_whose_neighbors_look_right_is_still_hidden_when_a_later_run_started_earlier(
        monkeypatch):
    """Run 1 (10:00) and its neighbor run 2 (11:00) agree, but run 3 started at 09:00: a clock
    was set back, so no run's rows can be placed."""
    runs = [(t("10:00"), t("10:30"), "done"), (t("11:00"), t("11:30"), "done"),
            (t("09:00"), t("09:30"), "done")]
    stamps = {t("09:15"): None, t("10:15"): None, t("11:15"): None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0, 1, 2], "owners": _expect(stamps)}
