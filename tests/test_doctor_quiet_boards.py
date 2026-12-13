"""#219 slice 10 (116a): the health check lists one "Source finds nothing" row per quiet board.

Invariants under test:
- A quiet board is exactly the one the Sources page calls Quiet (source_view.quiet_streak), so the
  two surfaces cannot disagree about which boards, or how many checks.
- The rows are read from checks that already ran: no request, no write, and an unmigrated data
  file gives no row and no crash.
- A quiet board is a note (INFO), never a warning or a failure: an empty board may simply have no
  openings (hard rule 4, uncertain means general).
Offline; board names and rows are invented."""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy.orm import Session

from kestrel import doctor, paths
from kestrel.db import migrate
from kestrel.db.engine import make_sync_engine
from kestrel.db.models import ScrapeRun, Source

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ROW = "Source finds nothing"


def _stamp(day: int, second_of_day: int, extra: int = 0) -> str:
    """A fixed, ordered timestamp: later `day` and larger `second_of_day` are newer."""
    secs = second_of_day * 2 + extra
    return f"2026-01-{day:02d}T{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}+00:00"


def _seed(boards: list[dict]) -> None:
    """boards: name, enabled, runs (newest first; each a (status, fetched) pair), kind, config."""
    paths.ensure_dirs()
    migrate.run_migrations()
    engine = make_sync_engine(paths.db_path())
    try:
        with Session(engine) as session:
            for b in boards:
                src = Source(
                    track="employment",
                    kind=b.get("kind", "greenhouse"),
                    name=b["name"],
                    config=b.get("config", {"token": "x"}),
                    enabled=b.get("enabled", True),
                    origin="custom",
                )
                session.add(src)
                session.flush()
                total = len(b["runs"])
                day = b.get("day", 1)  # a later day is newer than every run of an earlier one
                for i, (status, fetched) in enumerate(b["runs"]):
                    counts = {"new": 0, "errors": 0}
                    if fetched is not None:
                        counts["fetched"] = fetched
                    session.add(
                        ScrapeRun(
                            source_id=src.id,
                            # index 0 is the newest, so it gets the latest fixed timestamp
                            started_at=_stamp(day, total - i),
                            finished_at=_stamp(day, total - i, 30),
                            status=status,
                            counts=counts,
                        )
                    )
            session.commit()
    finally:
        engine.dispose()


def _rows() -> list[doctor.CheckResult]:
    rep = doctor.DoctorReport()
    doctor._check_quiet_boards(rep)
    return rep.results


EMPTY = ("ok", 0)


def test_a_quiet_board_gets_the_owner_approved_row():
    _seed([{"name": "Brightfield Labs", "runs": [EMPTY] * 5}])
    (row,) = _rows()
    assert row.name == ROW
    assert row.status == doctor.INFO
    assert row.detail == (
        "Brightfield Labs found nothing in its last 5 checks. "
        "Open Sources to check its settings or turn it off."
    )
    assert row.code == "" and row.blocking is False


def test_the_count_is_the_streak_the_sources_page_shows():
    _seed([{"name": "Brightfield Labs", "runs": [EMPTY] * 7 + [("ok", 3)]}])
    (row,) = _rows()
    assert "in its last 7 checks." in row.detail


def test_only_quiet_boards_get_a_row_each_in_name_order():
    _seed(
        [
            {"name": "Zephyr Works", "runs": [EMPTY] * 6},
            {"name": "Almond Freight", "runs": [EMPTY] * 5},
            {"name": "Four Short", "runs": [EMPTY] * 4},
            {"name": "Broke Mid", "runs": [EMPTY] * 3 + [("failed", None)] + [EMPTY] * 3},
            {"name": "Switched Off", "enabled": False, "runs": [EMPTY] * 5},
            {"name": "Busy Board", "runs": [("ok", 4)] + [EMPTY] * 5},
            {"name": "Removed One", "config": {"_removed": True}, "runs": [EMPTY] * 5},
        ]
    )
    assert [(r.name, r.detail.split(" found nothing")[0]) for r in _rows()] == [
        (ROW, "Almond Freight"),
        (ROW, "Zephyr Works"),
    ]


def test_a_search_of_boards_that_always_find_nothing_is_not_listed():
    _seed(
        [
            {
                "name": "Sites That Never Answer",
                "kind": "jobspy",
                "config": {"site_name": ["zip_recruiter", "google"]},
                "runs": [EMPTY] * 5,
            }
        ]
    )
    assert _rows() == []


def test_no_quiet_board_means_no_row():
    _seed([{"name": "Busy Board", "runs": [("ok", 4)] * 5}])
    assert _rows() == []


def test_an_unmigrated_data_file_gives_no_row_and_no_crash():
    assert _rows() == []


def test_the_read_writes_nothing_and_sends_nothing(monkeypatch):
    _seed([{"name": "Brightfield Labs", "runs": [EMPTY] * 5}])
    from kestrel.ingest import http

    sent: list[str] = []
    monkeypatch.setattr(
        http.HttpClient, "__init__", lambda self, *a, **k: sent.append("client"), raising=True
    )

    def fingerprint() -> str:
        engine = make_sync_engine(paths.db_path())
        try:
            with Session(engine) as session:
                rows = session.query(ScrapeRun).order_by(ScrapeRun.id).all()
                return hashlib.sha256(
                    repr([(r.id, r.status, r.counts, r.started_at) for r in rows]).encode()
                ).hexdigest()
        finally:
            engine.dispose()

    before = fingerprint()
    first = [(r.name, r.detail) for r in _rows()]
    second = [(r.name, r.detail) for r in _rows()]
    assert first == second and len(first) == 1  # reading twice changes nothing
    assert fingerprint() == before
    assert sent == []


def test_a_name_with_a_newline_cannot_start_a_second_line_in_the_row():
    _seed([{"name": "Odd\nName", "runs": [EMPTY] * 5}])
    (row,) = _rows()
    assert "\n" not in row.detail


# ----------------------------------------------- one window for the page and the doctor (KF-038)
def _page_quiet_names() -> list[str]:
    """The boards the Sources page would mark Quiet, from its own loader of recent checks."""
    import asyncio

    from sqlalchemy import select as sa_select

    from kestrel.db.engine import get_sessionmaker, reset_engine
    from kestrel.web import source_view as sv
    from kestrel.web.pages import sources as pg

    async def go() -> list[str]:
        try:
            async with get_sessionmaker()() as s:
                rows = list((await s.execute(sa_select(Source).order_by(Source.name))).scalars())
                recent = await pg._recent_runs(s, rows)
                return [r.name for r in rows if sv.quiet_streak(r, recent.get(r.id, []))]
        finally:
            await reset_engine()

    return asyncio.run(go())


def test_a_quiet_board_behind_a_very_busy_one_is_quiet_on_both_surfaces():
    # 520 newer checks of one board fill the page's old global window of 500 runs; the quiet
    # board's five checks then fall outside it, so only the doctor would have named it.
    _seed(
        [
            {"name": "Quiet Heron", "day": 1, "runs": [EMPTY] * 5},
            {"name": "Busy Swan", "day": 2, "runs": [("ok", 4)] * 520},
        ]
    )
    assert [r.detail.split(" found nothing")[0] for r in _rows()] == ["Quiet Heron"]
    assert _page_quiet_names() == ["Quiet Heron"]


def test_the_two_surfaces_agree_on_the_count_for_every_board():
    _seed(
        [
            {"name": "Alpha", "day": 1, "runs": [EMPTY] * 9 + [("ok", 2)] * 3},
            {"name": "Beta", "day": 2, "runs": [EMPTY] * 5},
            {"name": "Gamma", "day": 3, "runs": [("ok", 1)] * 400},
        ]
    )
    shown = {r.detail.split(" found nothing")[0]: r.detail for r in _rows()}
    assert sorted(shown) == ["Alpha", "Beta"] == _page_quiet_names()
    assert "in its last 9 checks" in shown["Alpha"]
