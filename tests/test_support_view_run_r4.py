"""Details for support, re-check of 5cd4a210 (#214 slice 2, D-PRIV-959 appended): one time basis.

Every run start, finish, read time and row stamp is compared as an instant (an aware UTC time
with microseconds), never as text: the same instant spelled with Z, +00:00, another offset, no
fraction, a space or no offset at all (the app reads that as UTC) is one time. A row whose stamp
does not parse shows under no run. Every case checks both the task and the quarantine id.

Invented text only. Nothing reaches the network."""

from __future__ import annotations

import pytest

from tests.test_support_view_run_r3 import _expect, _views

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

D = "2026-03-04"


def test_starts_in_different_spellings_are_compared_as_instants(monkeypatch):
    """The reviewer's case: 09:00+00:00 and 10:00+01:00 are the same instant, so the two runs
    share a start and both say hidden."""
    runs = [(f"{D}T09:00:00+00:00", None, "done"), (f"{D}T10:00:00+01:00", None, "done")]
    stamps = {f"{D}T09:30:00+00:00": None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0, 1], "owners": _expect(stamps)}


def test_a_row_at_the_next_start_in_another_spelling_belongs_to_the_next_run(monkeypatch):
    """The reviewer's case: next start 10:00:00Z, row 10:00:00+00:00 (and the same instant in
    +05:30): the next run's, never this one's."""
    runs = [(f"{D}T09:00:00+00:00", None, "done"), (f"{D}T10:00:00Z", None, "done")]
    stamps = {f"{D}T10:00:00+00:00": 1, f"{D}T15:30:00+05:30": 1,
              f"{D}T09:59:59.999999+00:00": 0}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


def test_mixed_spellings_are_each_attributed_by_real_time(monkeypatch):
    """Starts and rows in every accepted spelling: each row under exactly the run its instant
    falls in."""
    runs = [(f"{D}T08:00:00Z", f"{D} 08:45:00", "done"),           # space, naive: UTC
            (f"{D}T14:30:00+05:30", f"{D}T09:45:00.000000+00:00", "done"),   # 09:00 UTC
            (f"{D}T10:00:00.250000+00:00", f"{D}T11:00:00Z", "done")]
    stamps = {
        f"{D}T08:00:00+00:00": 0,             # at run 1's start
        f"{D}T13:40:00+05:30": 0,             # 08:10 UTC
        f"{D} 08:45:00": 0,                   # naive, at run 1's finish
        f"{D}T08:50:00Z": None,               # between runs 1 and 2
        f"{D}T09:00:00": 1,                   # naive, run 2's start
        f"{D}T09:45:00.000001+00:00": None,   # one microsecond after run 2's finish
        f"{D}T10:00:00.249999+00:00": None,   # one microsecond before run 3
        f"{D}T05:00:00.250000-05:00": 2,      # 10:00:00.25 UTC, run 3's start
        f"{D}T10:59:59Z": 2,
        f"{D}T11:00:00.000001Z": None,        # after run 3's finish
    }
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


@pytest.mark.parametrize("stamp", [f"{D}T09:30:99+00:00", f"{D}T09:30:00+25:00",
                                   "not a time", f"{D}T0930"],
                         ids=["seconds", "offset", "words", "shape"])
def test_a_row_whose_stamp_does_not_parse_shows_under_no_run(monkeypatch, stamp):
    runs = [(f"{D}T09:00:00+00:00", f"{D}T11:00:00+00:00", "done")]
    stamps = {stamp: None, f"{D}T09:45:00+00:00": 0}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


def test_a_start_in_another_offset_is_placed_against_the_read_by_its_instant(monkeypatch):
    """The read is 12:00 UTC; 13:00+02:00 is 11:00 UTC (in the past), 12:30+00:00 is not."""
    runs = [(f"{D}T13:00:00+02:00", None, "running")]
    stamps = {f"{D}T11:30:00Z": 0, f"{D}T12:00:00+00:00": 0, f"{D}T12:00:01Z": None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}


def test_a_start_after_the_read_in_another_offset_says_hidden(monkeypatch):
    runs = [(f"{D}T08:30:00-04:00", None, "running")]  # 12:30 UTC, after the 12:00 read
    stamps = {f"{D}T12:15:00Z": None}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [0], "owners": _expect(stamps)}


def test_a_healthy_sequence_in_one_spelling_still_shows_everything(monkeypatch):
    runs = [(f"{D}T08:00:00.000000+00:00", f"{D}T08:30:00.000000+00:00", "done"),
            (f"{D}T09:00:00.000000+00:00", None, "done"),
            (f"{D}T10:00:00.000000+00:00", None, "running")]
    stamps = {f"{D}T08:10:00.000000+00:00": 0, f"{D}T09:10:00.000000+00:00": 1,
              f"{D}T10:10:00.000000+00:00": 2, f"{D}T11:59:59.999999+00:00": 2}
    got = _views(monkeypatch, runs, list(stamps))
    assert got == {"hidden": [], "owners": _expect(stamps)}
