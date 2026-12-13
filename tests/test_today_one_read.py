"""One reading of "today" per render (issue #299): a render that crosses local midnight is
consistent. The Role page's I applied block, the Pursuits panel (alone and beside its board) and
the cached active-learning order each take one reading of today and derive every default from it.

The clock here is a stand-in `date` whose `today()` gives day T on its first reading and the day
after on every later one: midnight passes right after the first read. It replaces each module's
own `date` name (never the global class), so the code under test is unchanged. Cloud-safe: a
throwaway database of fictional roles, no model, no network."""

from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import HTMLResponse

from kestrel.config import get_settings
from kestrel.db.models import Pursuit
from kestrel.learning import uncertain_cache
from kestrel.rules import helpers
from kestrel.services import pursuit_board as board_svc
from kestrel.web.pages import pursuits as pursuits_page
from kestrel.web.pages import role as role_page
from tests import quick_fixtures as qf

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

_REAL_DATE = date  # the clock plugin rebinds `date`, not this alias
T = date(2026, 11, 30)  # a fixed day, never the machine's
FIRST_SEEN = date(2026, 10, 20)  # quick_fixtures.seed's first_seen_at


def _midnight_after_first_read(monkeypatch, *modules) -> list[date]:
    """Give each module a `date` whose today() is T on the first reading (across all of them)
    and T + 1 day after. Returns the list of days handed out, in order."""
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


def _seed_pursuit(*, status: str = "applied") -> tuple[int, int]:
    """One fictional role and its pursuit, whose follow-up falls due on day T. (opp id, pursuit
    id)."""
    opp_id = qf.seed(1)[0]

    async def go(s):
        p = Pursuit(
            opportunity_id=opp_id,
            track="employment",
            status=status,
            applied_at=None,
            last_activity_at="2026-11-20T09:00:00+00:00",
            next_action="Follow up",
            next_action_at=board_svc.day_stamp(T),
        )
        s.add(p)
        await s.commit()
        return p.id

    return opp_id, qf.run(go)


def test_the_applied_block_reads_today_once(monkeypatch):
    opp_id, pid = _seed_pursuit()

    async def go(s):
        pursuit = await s.get(Pursuit, pid)
        # role.py reads today through board_svc.today() (the request pin, #299)
        handed = _midnight_after_first_read(monkeypatch, board_svc)
        return await role_page.applied_view(s, opp_id, pursuit), handed

    view, handed = qf.run(go)
    assert handed[0] == T
    assert view["applied_on_default"] == T.isoformat()
    assert view["applied_yesterday"] == (T - timedelta(days=1)).isoformat()
    assert view["follow_up_default"] == (T + timedelta(days=board_svc.FOLLOW_UP_DAYS)).isoformat()
    # The follow-up falls due on T: on T it is not yet overdue.
    assert view["follow_phrase"] == f"Follow up {board_svc.short_date(board_svc.day_stamp(T))}"


def test_the_pursuits_panel_reads_today_once(monkeypatch):
    _opp_id, pid = _seed_pursuit()

    async def go(s):
        handed = _midnight_after_first_read(monkeypatch, pursuits_page, board_svc)
        return await pursuits_page._panel_ctx(s, pid), handed

    ctx, handed = qf.run(go)
    assert handed[0] == T
    assert ctx["today"] == T.isoformat()
    assert ctx["follow_up"] == (T + timedelta(days=board_svc.FOLLOW_UP_DAYS)).isoformat()
    # The card the panel shows is drawn on the same day: its follow-up falls due on T, so it is
    # not yet quiet (on T + 1 it would read 11 days quiet, counted from Nov 20).
    assert ctx["c"]["quiet_days"] is None


def test_the_board_and_its_open_panel_share_one_today(monkeypatch):
    """`_render_board` draws the board and, out of band, the open panel in one response: both
    print the same day."""
    _opp_id, pid = _seed_pursuit()
    seen: list[dict] = []

    class _Templates:
        def TemplateResponse(self, request, name, ctx):  # noqa: N802, ANN001, ANN201
            seen.append(ctx)
            return HTMLResponse("")

    monkeypatch.setattr(pursuits_page, "templates", lambda: _Templates())
    handed = _midnight_after_first_read(monkeypatch, pursuits_page, board_svc)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/pursuits",
            "query_string": f"panel={pid}".encode(),
            "headers": [],
        }
    )
    asyncio.run(pursuits_page._render_board(request, "employment"))
    assert len(seen) == 1
    ctx = seen[0]
    assert handed[0] == T
    assert ctx["panel"] is not None
    assert (ctx["today"], ctx["panel"]["today"]) == (T.isoformat(), T.isoformat())
    want = (T + timedelta(days=board_svc.FOLLOW_UP_DAYS)).isoformat()
    assert (ctx["follow_up"], ctx["panel"]["follow_up"]) == (want, want)


def test_the_cached_order_is_keyed_by_the_day_it_was_ranked_on(monkeypatch):
    """The cache key names a day and the order's recency is counted from a day: they are the
    same day, even when midnight passes during the ranking."""
    qf.seed(6, n_labeled=1)
    uncertain_cache.clear()
    handed = _midnight_after_first_read(monkeypatch, uncertain_cache, helpers)

    async def go(s):
        return await uncertain_cache.ranked(s, "employment", get_settings(), limit=50)

    got = qf.run(go)
    assert handed[0] == T
    entry = uncertain_cache._cache["employment"]
    key_days = [k for k in entry.key if isinstance(k, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", k)]
    assert key_days == [T.isoformat()]
    want = round(1.0 - min(1.0, (T - FIRST_SEEN).days / 90.0), 3)
    assert len(got) == 5
    assert [u.components["recency"] for u in got] == [want] * 5
    assert [parts["recency"] for _o, _e, _u, parts in entry.order] == [want] * 5
    uncertain_cache.clear()


def test_a_reminder_for_today_is_drawn_on_the_day_it_was_set(monkeypatch):
    """+ Add a reminder (today) stores its date and redraws the board in one request: the board
    is drawn on the day the reminder was set for, so it never shows as overdue."""
    from kestrel.web.app import build_app

    _opp_id, pid = _seed_pursuit()
    seen: list[dict] = []

    class _Templates:
        def TemplateResponse(self, request, name, ctx):  # noqa: N802, ANN001, ANN201
            seen.append(ctx)
            return HTMLResponse("")

    with TestClient(build_app(worker=False)) as c:
        monkeypatch.setattr(pursuits_page, "templates", lambda: _Templates())
        handed = _midnight_after_first_read(monkeypatch, pursuits_page, board_svc)
        r = c.post(
            "/pursuits/reminder",
            headers={"HX-Request": "true"},
            data={"pursuit_id": str(pid), "what": "Call the recruiter", "days": "0"},
        )
    assert r.status_code == 200
    assert handed[0] == T

    async def stored(s):
        return (await s.get(Pursuit, pid)).next_action_at

    assert qf.run(stored) == T.isoformat()
    assert len(seen) == 1
    assert seen[0]["today"] == T.isoformat()
