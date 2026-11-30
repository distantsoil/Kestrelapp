"""today_seed.pin_today keeps the roles a test seeds as "found today" inside the app's "new today"
cut when local midnight passes during the test (D-TEST-880). Without it a browser test that
started just before midnight found Today empty (the Today remount test, D-TEST-876).

The clock is moved through the queries module's own `datetime` alias (D-TEST-2); everything is
invented and the database is the test's own."""

from __future__ import annotations

import asyncio
from datetime import datetime as real_datetime
from datetime import timedelta

from kestrel.db.engine import get_sessionmaker
from kestrel.web import queries
from tests import today_seed


class _AfterMidnight(real_datetime):
    """The queries module's clock, 10 s after the next local midnight."""

    @classmethod
    def now(cls, tz=None):
        local = real_datetime.now().astimezone()
        nxt = (local + timedelta(days=1)).replace(hour=0, minute=0, second=10, microsecond=0)
        return nxt.astimezone(tz) if tz else nxt.replace(tzinfo=None)


def _found_today() -> int:
    async def go() -> int:
        async with get_sessionmaker()() as s:
            page = await queries.list_opportunities(
                s, queries.OppFilters(track="employment", new_today=True))
        return page.total

    return asyncio.run(go())


def test_the_seeded_roles_are_found_today_before_midnight():
    asyncio.run(today_seed.seed())
    assert _found_today() >= 5  # the mockup's day: five roles found today


def test_without_the_pin_midnight_empties_today(monkeypatch):
    """The failure the pin exists for, shown here so the next test can be trusted."""
    asyncio.run(today_seed.seed())
    monkeypatch.setattr(queries, "datetime", _AfterMidnight)
    assert _found_today() == 0


def test_with_the_pin_the_seeded_roles_stay_today_after_midnight(monkeypatch):
    today_seed.pin_today(monkeypatch)
    asyncio.run(today_seed.seed())
    monkeypatch.setattr(queries, "datetime", _AfterMidnight)
    assert _found_today() >= 5


def test_an_explicit_time_is_not_pinned(monkeypatch):
    today_seed.pin_today(monkeypatch)
    at = real_datetime(2026, 1, 15, 18, 0).astimezone()
    start = real_datetime.fromisoformat(queries.local_day_start_iso(at))
    assert queries.local_day_start_iso(at) != queries.local_day_start_iso()  # not the pinned day
    assert start <= at and at - start < timedelta(days=1)  # the start of that time's own day
