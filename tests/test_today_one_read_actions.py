"""One reading of "today" per request for the actions that write a date and then redraw (issue
#299, follow-up). tests/test_today_one_read.py covers the renders; these are the requests that
first record something dated from today and then draw the board or the I applied block in the
same response:

- a card verb (`/pursuits/{id}/act/{verb}`: board_svc.apply_verb, then the board redraw);
- a stage move (`/pursuits/{id}/status`: board_svc.move_to_status, then the board redraw);
- I applied on the Role page (`/opportunities/{id}/role/applied`: the date check, apply_verb,
  the toast's follow-up phrase, then the I applied block);
- Edit date (`/opportunities/{id}/role/applied/edit`: board_svc.edit_applied_dates, then the
  I applied block).

The clock is the same stand-in as tests/test_today_one_read.py: a `date` whose today() is day T
on its first reading and the day after on every later one, set on each module's own `date`
name (D-TEST-2), so midnight passes right after the request's first reading. Each test checks
that the stored dates and what is drawn in the same response name day T. Cloud-safe: a
throwaway database of fictional roles, no model, no network."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from starlette.responses import HTMLResponse

from kestrel.db.models import Pursuit
from kestrel.services import pursuit_board as board_svc
from kestrel.web.pages import pursuits as pursuits_page
from kestrel.web.pages import role as role_page
from tests import quick_fixtures as qf

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

_REAL_DATE = date  # the clock plugin rebinds `date`, not this alias
T = date(2026, 11, 30)  # a fixed day, never the machine's
FOLLOW = T + timedelta(days=board_svc.FOLLOW_UP_DAYS)


def _midnight_after_first_read(monkeypatch, *modules) -> list[date]:
    """Each module's `date` gives T on the first reading (across all of them) and T + 1 after.
    Returns the days handed out, in order."""
    handed: list[date] = []

    class SteppingDate(_REAL_DATE):
        @classmethod
        def today(cls):  # noqa: ANN206
            day = T if not handed else T + timedelta(days=1)
            handed.append(day)
            return day

    for mod in modules:
        monkeypatch.setattr(mod, "date", SteppingDate)
    return handed


def _seed(*, status: str, applied_at: str | None, next_action_at: str | None) -> tuple[int, int]:
    """One fictional role and its pursuit. (opp id, pursuit id)."""
    opp_id = qf.seed(1)[0]

    async def go(s):
        p = Pursuit(
            opportunity_id=opp_id,
            track="employment",
            status=status,
            applied_at=applied_at,
            last_activity_at="2026-11-20T09:00:00+00:00",
            next_action="Follow up" if next_action_at else None,
            next_action_at=next_action_at,
        )
        s.add(p)
        await s.commit()
        return p.id

    return opp_id, qf.run(go)


def _stored(pid: int) -> tuple[str | None, str | None]:
    async def go(s):
        p = await s.get(Pursuit, pid)
        return p.applied_at, p.next_action_at

    return qf.run(go)


class _BoardSpy:
    """Stands in for the Pursuits templates and keeps each board context drawn."""

    def __init__(self) -> None:
        self.seen: list[dict] = []

    def TemplateResponse(self, request, name, ctx, **_kw):  # noqa: N802, ANN001, ANN201
        self.seen.append(ctx)
        return HTMLResponse("")


def _post_board(monkeypatch, url: str, data: dict) -> tuple[_BoardSpy, list[date], int]:
    from kestrel.web.app import build_app

    spy = _BoardSpy()
    with TestClient(build_app(worker=False)) as c:
        monkeypatch.setattr(pursuits_page, "templates", lambda: spy)
        handed = _midnight_after_first_read(monkeypatch, pursuits_page, board_svc)
        r = c.post(url, headers={"HX-Request": "true"}, data=data)
    return spy, handed, r.status_code


def test_a_card_verb_and_the_board_drawn_after_it_share_one_day(monkeypatch):
    """Follow up again sets the follow-up FOLLOW_UP_DAYS from today and redraws the board: the
    board is drawn on the day the follow-up was counted from."""
    _opp, pid = _seed(
        status="applied", applied_at="2026-11-20T00:00:00+00:00", next_action_at=T.isoformat()
    )
    spy, handed, status = _post_board(monkeypatch, f"/pursuits/{pid}/act/follow_again", {})
    assert status == 200
    assert handed[0] == T
    assert _stored(pid) == ("2026-11-20T00:00:00+00:00", FOLLOW.isoformat())
    assert [ctx["today"] for ctx in spy.seen] == [T.isoformat()]
    assert [ctx["follow_up"] for ctx in spy.seen] == [FOLLOW.isoformat()]


def test_a_stage_move_and_the_board_drawn_after_it_share_one_day(monkeypatch):
    """Moving a shortlisted card to Applied stamps applied today and a follow-up from it, then
    redraws the board: both name the same day."""
    _opp, pid = _seed(status="shortlisted", applied_at=None, next_action_at=None)
    spy, handed, status = _post_board(
        monkeypatch, f"/pursuits/{pid}/status", {"to_status": "applied"}
    )
    assert status == 200
    assert handed[0] == T
    assert _stored(pid) == (board_svc.day_stamp(T), FOLLOW.isoformat())
    assert [ctx["today"] for ctx in spy.seen] == [T.isoformat()]


def _capture_applied_view(monkeypatch) -> list[dict]:
    views: list[dict] = []
    real = role_page.applied_view

    async def spy(session, opp_id, pursuit):  # noqa: ANN001, ANN202
        view = await real(session, opp_id, pursuit)
        views.append(view)
        return view

    monkeypatch.setattr(role_page, "applied_view", spy)
    return views


def _post_role(monkeypatch, url: str, data: dict) -> tuple[list[dict], list[date], object]:
    from kestrel.web.app import build_app

    with TestClient(build_app(worker=False)) as c:
        views = _capture_applied_view(monkeypatch)
        handed = _midnight_after_first_read(monkeypatch, board_svc)  # role reads through it
        r = c.post(url, headers={"HX-Request": "true"}, data=data)
    return views, handed, r


def _toast(r) -> str:  # noqa: ANN001
    return json.loads(r.headers["HX-Trigger"])["k-toast"]["message"]


def test_i_applied_on_the_role_page_records_and_draws_one_day(monkeypatch):
    """I applied with no date: the date check, the recorded applied date, the toast and the I
    applied block drawn after it all name the request's first day."""
    opp_id, pid = _seed(status="shortlisted", applied_at=None, next_action_at=None)
    views, handed, r = _post_role(monkeypatch, f"/opportunities/{opp_id}/role/applied", {})
    assert r.status_code == 200
    assert handed[0] == T
    assert _stored(pid) == (board_svc.day_stamp(T), FOLLOW.isoformat())
    assert _toast(r) == (
        f"Marked applied on {board_svc.short_date(T.isoformat())}. "
        f"Follow up {board_svc.short_date(FOLLOW.isoformat())}."
    )
    assert [v["applied_on_default"] for v in views] == [T.isoformat()]
    assert [v["follow_up_default"] for v in views] == [FOLLOW.isoformat()]


def test_edit_date_records_and_draws_one_day(monkeypatch):
    """Edit date with the applied date left blank (today) and no follow-up: the saved dates and
    the I applied block drawn after them name the request's first day."""
    opp_id, pid = _seed(
        status="applied",
        applied_at="2026-11-20T00:00:00+00:00",
        next_action_at="2026-11-27",
    )
    views, handed, r = _post_role(
        monkeypatch, f"/opportunities/{opp_id}/role/applied/edit", {"applied_on": ""}
    )
    assert r.status_code == 200
    assert handed[0] == T
    assert _stored(pid) == (board_svc.day_stamp(T), FOLLOW.isoformat())
    assert [v["applied_on_default"] for v in views] == [T.isoformat()]
    assert [v["applied_yesterday"] for v in views] == [(T - timedelta(days=1)).isoformat()]


def test_the_pin_lasts_one_request_and_a_nested_pin_keeps_the_outer_day(monkeypatch):
    """The pin is this request's only: it ends when the handler returns or raises, and a pinned
    handler called inside another keeps the outer day."""
    import asyncio

    from kestrel.rules import helpers

    handed = _midnight_after_first_read(monkeypatch, board_svc)
    seen: list[date] = []

    @board_svc.one_day_per_request
    async def inner() -> None:
        seen.append(board_svc.today())

    @board_svc.one_day_per_request
    async def outer() -> None:
        seen.append(board_svc.today())
        await inner()
        seen.append(board_svc.today())

    @board_svc.one_day_per_request
    async def fails() -> None:
        raise RuntimeError("invented failure")

    async def one_task() -> tuple:
        # Awaited in one task, so a pin that outlived its handler would still be visible here.
        await outer()
        after = (helpers.pinned_day(), board_svc.today())
        with pytest.raises(RuntimeError, match="invented failure"):
            await fails()
        return after, helpers.pinned_day()

    after, after_failure = asyncio.run(one_task())
    assert seen == [T, T, T]
    assert after == (None, T + timedelta(days=1))  # unpinned: the clock again
    assert after_failure is None
    assert handed == [T, T + timedelta(days=1), T + timedelta(days=1)]


def _stepping_everywhere(monkeypatch, *modules) -> list[date]:
    """As _midnight_after_first_read, but the stand-in still recognizes real dates
    (`isinstance(d, date)` stays true), so it can replace the name in a formatter that checks
    what it was given (kestrel.date_display)."""
    handed: list[date] = []
    real = _REAL_DATE

    class _Meta(type):
        def __instancecheck__(cls, obj):  # noqa: ANN001, ANN204
            return isinstance(obj, real)

    class SteppingDate(real, metaclass=_Meta):
        @classmethod
        def today(cls):  # noqa: ANN206
            day = T if not handed else T + timedelta(days=1)
            handed.append(day)
            return day

    for mod in modules:
        monkeypatch.setattr(mod, "date", SteppingDate)
    return handed


def test_i_applied_reads_the_clock_once_including_the_toast_dates(monkeypatch):
    """The toast formats its two dates with date_display; the formatter must not take its own
    reading of today (it read one for a style it was not asked for)."""
    from kestrel import date_display
    from kestrel.web.app import build_app

    opp_id, pid = _seed(status="shortlisted", applied_at=None, next_action_at=None)
    with TestClient(build_app(worker=False)) as c:
        handed = _stepping_everywhere(monkeypatch, board_svc, date_display)
        r = c.post(f"/opportunities/{opp_id}/role/applied", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert _stored(pid) == (board_svc.day_stamp(T), FOLLOW.isoformat())
    assert _toast(r) == (
        f"Marked applied on {board_svc.short_date(T.isoformat())}. "
        f"Follow up {board_svc.short_date(FOLLOW.isoformat())}."
    )
    assert handed == [T]


def test_the_year_is_left_off_by_the_pinned_day_not_a_fresh_reading(monkeypatch):
    """"Dec 31" or "Dec 31, 2026": the year is shown when the date is not in this year. Inside a
    request pinned on Dec 31, a clock that has already passed into the new year must not add it."""
    from kestrel import date_display
    from kestrel.rules.helpers import pinned_today

    eve = date(2026, 12, 31)
    real = _REAL_DATE

    class _Meta(type):
        def __instancecheck__(cls, obj):  # noqa: ANN001, ANN204
            return isinstance(obj, real)

    class NewYear(real, metaclass=_Meta):
        @classmethod
        def today(cls):  # noqa: ANN206
            return real(2027, 1, 1)

    monkeypatch.setattr(date_display, "date", NewYear)
    with pinned_today(eve):
        assert date_display.format_display(eve, "short_year_optional") == "Dec 31"
    assert date_display.format_display(eve, "short_year_optional") == "Dec 31, 2026"
