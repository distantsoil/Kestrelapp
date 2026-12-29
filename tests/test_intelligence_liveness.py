"""Liveness (D-INTEL-1): a posting closes only after two consecutive expired reads (a 404/410 or a
"position filled" page), with the reason stored and one notification; a live read resets the
count; a transient error touches nothing. Offline (a fake HTTP client, no network)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from kestrel.db.base import iso, utcnow_iso
from kestrel.db.models import Notification, Opportunity, Org, Pursuit, Setting, Source
from kestrel.errors import RobotsDisallowed
from kestrel.ingest.http import NOT_FOUND_MSG, TOO_BIG_MSG, UNSAFE_MSG, UnsafeURLError
from kestrel.intelligence import liveness
from kestrel.intelligence.liveness import check_liveness, due_for_liveness, run_liveness_cycle


class _Status:
    def __init__(self, status: int) -> None:
        self.status = status

    async def get_text(self, url: str, **kw) -> str:
        req = httpx.Request("GET", url)
        resp = httpx.Response(self.status, request=req)
        raise httpx.HTTPStatusError(f"{self.status}", request=req, response=resp)


class _Body:
    def __init__(self, body: str) -> None:
        self._body = body

    async def get_text(self, url: str, **kw) -> str:
        return self._body


async def _seed(sm, *, url="https://x/1", checked_at=None) -> int:
    async with sm() as s:
        org = Org(name="Acme", normalized_name="acme")
        src = Source(track="employment", kind="greenhouse", name="board", enabled=True)
        s.add_all([org, src])
        await s.flush()
        opp = Opportunity(
            track="employment", opp_type="job_posting", org_id=org.id, source_id=src.id,
            title="VP IT", org_name="Acme", url=url, liveness="live",
            liveness_checked_at=checked_at,
        )
        s.add(opp)
        await s.flush()
        s.add(Pursuit(opportunity_id=opp.id, track="employment", status="shortlisted"))
        await s.commit()
        return opp.id


async def _check(sm, opp_id, http):
    async with sm() as s:
        opp = await s.get(Opportunity, opp_id)
        state = await check_liveness(s, http, opp)
        await s.commit()
    return state


async def _row(sm, opp_id):
    async with sm() as s:
        return await s.get(Opportunity, opp_id)


async def _notes(sm):
    async with sm() as s:
        return (await s.execute(select(Notification))).scalars().all()


async def test_one_404_is_a_strike_not_a_close(sm):
    opp_id = await _seed(sm)
    assert await _check(sm, opp_id, _Status(404)) == "live"
    opp = await _row(sm, opp_id)
    assert opp.liveness == "live" and opp.liveness_strikes == 1 and opp.closed_reason is None
    assert opp.liveness_checked_at is not None
    assert await _notes(sm) == []


async def test_two_consecutive_404s_close_with_reason_and_one_notification(sm):
    opp_id = await _seed(sm)
    await _check(sm, opp_id, _Status(404))
    assert await _check(sm, opp_id, _Status(404)) == "closed"
    opp = await _row(sm, opp_id)
    assert opp.liveness == "closed" and opp.closed_reason == "http_404"
    assert opp.liveness_strikes == 2
    notes = await _notes(sm)
    assert len(notes) == 1 and notes[0].kind == "liveness_closed"
    assert notes[0].opportunity_id == opp_id
    assert "not found twice" in notes[0].body and "\u2014" not in notes[0].body
    # A third expired read on a closed row neither re-notifies nor changes the reason.
    await _check(sm, opp_id, _Status(410))
    assert len(await _notes(sm)) == 1
    assert (await _row(sm, opp_id)).closed_reason == "http_404"


async def test_410_reason_is_recorded(sm):
    opp_id = await _seed(sm)
    await _check(sm, opp_id, _Status(410))
    await _check(sm, opp_id, _Status(410))
    assert (await _row(sm, opp_id)).closed_reason == "http_410"


async def test_position_filled_text_needs_two_reads_and_records_page_text(sm):
    opp_id = await _seed(sm)
    page = _Body("Sorry, this position has been filled.")
    assert await _check(sm, opp_id, page) == "live"
    assert (await _row(sm, opp_id)).liveness_strikes == 1
    assert await _check(sm, opp_id, page) == "closed"
    opp = await _row(sm, opp_id)
    assert opp.closed_reason == "page_text"
    assert "page said the role is filled twice" in (await _notes(sm))[0].body


async def test_expired_live_expired_does_not_close(sm):
    opp_id = await _seed(sm)
    await _check(sm, opp_id, _Status(404))
    await _check(sm, opp_id, _Body("We are actively hiring for this role."))
    opp = await _row(sm, opp_id)
    assert opp.liveness_strikes == 0 and opp.closed_reason is None
    await _check(sm, opp_id, _Status(404))
    opp = await _row(sm, opp_id)
    assert opp.liveness == "live" and opp.liveness_strikes == 1
    assert await _notes(sm) == []


async def test_transient_error_between_two_expired_reads_does_not_reset(sm):
    opp_id = await _seed(sm)
    await _check(sm, opp_id, _Status(404))
    await _check(sm, opp_id, _Status(503))
    assert (await _row(sm, opp_id)).liveness_strikes == 1
    assert await _check(sm, opp_id, _Status(404)) == "closed"


async def test_a_live_read_clears_a_closed_reason(sm):
    opp_id = await _seed(sm)
    await _check(sm, opp_id, _Status(404))
    await _check(sm, opp_id, _Status(404))
    await _check(sm, opp_id, _Body("We are actively hiring for this role."))
    opp = await _row(sm, opp_id)
    assert opp.liveness == "live" and opp.closed_reason is None and opp.liveness_strikes == 0


async def test_a_one_strike_row_is_not_closed_for_the_ghost_model(sm):
    """req_reappeared counts a DIFFERENT posting of the same requisition that is closed. One strike
    is not closed, so it must not raise the signal; the second strike does."""
    from kestrel.intelligence import ghost

    first, second = await _seed_many(sm, [None, None])
    async with sm() as s:
        for oid in (first, second):
            opp = await s.get(Opportunity, oid)
            opp.external_id = "REQ-1"
        await s.commit()
    await _check(sm, second, _Status(404))
    async with sm() as s:
        assert await ghost.req_reappeared(s, await s.get(Opportunity, first)) is False
    await _check(sm, second, _Status(404))
    async with sm() as s:
        assert await ghost.req_reappeared(s, await s.get(Opportunity, first)) is True


async def test_due_for_liveness_rechecks_a_strike_row_after_recheck_hours(sm):
    ids = await _seed_many(sm, [None, None])
    now = datetime.now(UTC)
    two_days = (now - timedelta(days=2)).isoformat()
    ten_hours = (now - timedelta(hours=10)).isoformat()
    thirty_hours = (now - timedelta(hours=30)).isoformat()
    async with sm() as s:
        a, b = await s.get(Opportunity, ids[0]), await s.get(Opportunity, ids[1])
        a.liveness_strikes, a.liveness_checked_at = 1, thirty_hours  # one strike, past 24 h
        b.liveness_strikes, b.liveness_checked_at = 1, ten_hours  # one strike, too soon
        await s.commit()
    async with sm() as s:
        due = await due_for_liveness(s, cadence_days=3, recheck_hours=24)
    assert [o.id for o in due] == [ids[0]]
    # A clean row checked two days ago is not due on a three-day cadence, strike or no strike.
    async with sm() as s:
        a = await s.get(Opportunity, ids[0])
        a.liveness_strikes, a.liveness_checked_at = 0, two_days
        await s.commit()
        assert await due_for_liveness(s, cadence_days=3, recheck_hours=24) == []


async def test_cycle_gives_a_strike_row_its_second_read_and_counts_the_close(sm):
    from kestrel.config import get_settings

    stale = "2026-01-01T00:00:00.000000+00:00"
    (oid,) = await _seed_many(sm, [stale])
    settings = get_settings()
    counts = await run_liveness_cycle(sm, settings, _Status(404))
    assert counts == {"due": 1, "checked": 1, "closed": 0, "errors": 0}
    async with sm() as s:  # age the strike so it is due again
        opp = await s.get(Opportunity, oid)
        opp.liveness_checked_at = stale
        await s.commit()
    counts = await run_liveness_cycle(sm, settings, _Status(404))
    assert counts == {"due": 1, "checked": 1, "closed": 1, "errors": 0}


async def test_transient_error_leaves_liveness_unchanged(sm):
    opp_id = await _seed(sm)
    async with sm() as s:
        opp = await s.get(Opportunity, opp_id)
        state = await check_liveness(s, _Status(503), opp)
        await s.commit()
    assert state == "live"  # a 503 is transient, not a closed role
    async with sm() as s:
        opp = await s.get(Opportunity, opp_id)
        notes = (await s.execute(select(Notification))).scalars().all()
    assert opp.liveness == "live"
    assert notes == []


async def test_live_page_stays_live_no_notification(sm):
    opp_id = await _seed(sm)
    async with sm() as s:
        opp = await s.get(Opportunity, opp_id)
        state = await check_liveness(s, _Body("We are actively hiring for this role."), opp)
        await s.commit()
    assert state == "live"
    async with sm() as s:
        notes = (await s.execute(select(Notification))).scalars().all()
    assert notes == []


async def _seed_many(sm, checked_ats: list[str | None], *, url="https://x/1") -> list[int]:
    """Several pursued opportunities under one org, in rowid order of `checked_ats`. A `{}` in
    the url takes the number, so each role is on a site of its own."""
    async with sm() as s:
        org = Org(name="Acme", normalized_name="acme")
        src = Source(track="employment", kind="greenhouse", name="board", enabled=True)
        s.add_all([org, src])
        await s.flush()
        ids = []
        for i, checked in enumerate(checked_ats):
            opp = Opportunity(
                track="employment", opp_type="job_posting", org_id=org.id, source_id=src.id,
                title=f"Role {i}", org_name="Acme", url=f"{url.format(i)}/{i}", liveness="live",
                liveness_checked_at=checked,
            )
            s.add(opp)
            await s.flush()
            s.add(Pursuit(opportunity_id=opp.id, track="employment", status="shortlisted"))
            ids.append(opp.id)
        await s.commit()
        return ids


async def test_due_filter_runs_before_the_limit(sm):
    """A fresh row on a low rowid must not shadow a stale row beyond the limit: the due filter is
    applied in SQL, before the limit, oldest check first."""
    fresh = utcnow_iso()
    stale = "2026-01-01T00:00:00.000000+00:00"
    ids = await _seed_many(sm, [fresh, fresh, stale, None])
    async with sm() as s:
        due = await due_for_liveness(s, cadence_days=3, limit=1)
        assert [o.id for o in due] == [ids[3]]  # never checked comes first
        due = await due_for_liveness(s, cadence_days=3, limit=2)
        assert [o.id for o in due] == [ids[3], ids[2]]
        assert ids[0] not in {o.id for o in due} and ids[1] not in {o.id for o in due}


class _Raising:
    async def get_text(self, url: str, **kw) -> str:
        raise RuntimeError("unexpected failure, not an httpx error")


async def test_run_liveness_cycle_checks_everything_due_and_survives_one_failure(sm):
    from kestrel.config import get_settings

    stale = "2026-01-01T00:00:00.000000+00:00"
    ids = await _seed_many(sm, [stale, None, utcnow_iso()])
    settings = get_settings()
    assert (await run_liveness_cycle(sm, settings, _Status(404)))["closed"] == 0  # one strike each
    async with sm() as s:  # age the strikes so both are due for the second read
        for oid in ids[:2]:
            (await s.get(Opportunity, oid)).liveness_checked_at = stale
        await s.commit()
    counts = await run_liveness_cycle(sm, settings, _Status(404))
    assert counts == {"due": 2, "checked": 2, "closed": 2, "errors": 0}
    async with sm() as s:
        for oid in ids[:2]:
            opp = await s.get(Opportunity, oid)
            assert opp.liveness == "closed" and opp.liveness_checked_at is not None
        fresh = await s.get(Opportunity, ids[2])
        assert fresh.liveness == "live"  # not due: untouched
        notes = (await s.execute(select(Notification))).scalars().all()
        assert len(notes) == 2
    # A second pass finds nothing due (closed rows are excluded); it never re-notifies.
    assert (await run_liveness_cycle(sm, settings, _Status(404)))["due"] == 0


async def test_run_liveness_cycle_counts_an_item_error_and_continues(sm):
    from kestrel.config import get_settings

    stale = "2026-01-01T00:00:00.000000+00:00"
    await _seed_many(sm, [stale, stale])
    counts = await run_liveness_cycle(sm, get_settings(), _Raising())
    assert counts["due"] == 2 and counts["errors"] == 2 and counts["checked"] == 0


async def test_due_for_liveness_selects_stale_shortlisted(sm):
    # Checked long ago -> due; and one never checked -> due.
    old = "2026-01-01T00:00:00+00:00"
    opp_id = await _seed(sm, checked_at=old)
    async with sm() as s:
        due = await due_for_liveness(s, cadence_days=3, now=utcnow_iso())
    assert any(o.id == opp_id for o in due)


def test_migration_0020_adds_and_drops_the_liveness_columns(tmp_path):
    from alembic import command
    from sqlalchemy import create_engine, inspect, text

    from kestrel import paths
    from kestrel.db import migrate

    db = tmp_path / "kestrel.db"
    with paths.resource_path(paths.packaged_migrations()) as mig_dir:
        cfg = migrate._config(str(mig_dir), db)
        command.upgrade(cfg, "0019")
        engine = create_engine(f"sqlite:///{db.as_posix()}")
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO opportunity (id, track, opp_type, title, remote_type, "
                    "comp_source, description_tokens, first_seen_at, last_seen_at, seen_count, "
                    "ghost_score, version, is_canonical, liveness, stage, pre_score) VALUES "
                    "(1, 'employment', 'job_posting', 'VP IT', 'unknown', 'none', 0, "
                    "'2026-10-01', '2026-10-01', 1, 0.0, 1, 1, 'live', 'new', 0.0)"))
            command.upgrade(cfg, "0020")
            cols = {c["name"]: c for c in inspect(engine).get_columns("opportunity")}
            assert cols["liveness_strikes"]["nullable"] is False
            assert cols["closed_reason"]["nullable"] is True
            with engine.connect() as conn:  # an existing row backfills to zero strikes
                row = conn.execute(text(
                    "SELECT liveness_strikes, closed_reason FROM opportunity WHERE id = 1")).one()
            assert tuple(row) == (0, None)
            command.downgrade(cfg, "0019")
            cols = {c["name"] for c in inspect(engine).get_columns("opportunity")}
            assert "liveness_strikes" not in cols and "closed_reason" not in cols
        finally:
            engine.dispose()


def test_closed_reasons_are_the_documented_set():
    from kestrel.db.enums import CLOSED_REASONS

    assert CLOSED_REASONS == ("http_404", "http_410", "page_text", "ats_missing")


# --------------------------------------------------- a failed check waits its turn (D-INTEL-39871)
class _Site:
    """Answers per URL: a status code, an exception to raise, or a page. Counts every ask."""

    def __init__(self, answers: dict, default="We are actively hiring for this role.") -> None:
        self.answers, self.default, self.asked = answers, default, []

    async def get_text(self, url: str, **kw) -> str:
        self.asked.append(url)
        answer = self.answers.get(url, self.default)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return await _Status(answer).get_text(url)
        return answer


async def _cycles(sm, http, times: int) -> dict:
    from kestrel.config import get_settings

    counts: dict = {}
    for _ in range(times):
        counts = await run_liveness_cycle(sm, get_settings(), http)
    return counts


async def _due_ids(sm, *, later: timedelta) -> list[int]:
    async with sm() as s:
        return [o.id for o in await due_for_liveness(s, now=iso(datetime.now(UTC) + later))]


@pytest.mark.parametrize("answer", [
    403, 429, 500, 503, RobotsDisallowed(), httpx.ReadTimeout("slow"),
    UnsafeURLError(TOO_BIG_MSG), RuntimeError("unexpected"),
], ids=["403", "429", "500", "503", "robots", "read-timeout", "too-big", "unexpected"])
async def test_a_failed_check_waits_like_a_finished_one(sm, answer):
    (oid,) = await _seed_many(sm, [None])
    site = _Site({"https://x/1/0": answer})
    await _cycles(sm, site, 3)
    assert site.asked == ["https://x/1/0"]  # one ask, not one an hour
    opp = await _row(sm, oid)
    assert (opp.liveness, opp.liveness_strikes, opp.closed_reason) == ("live", 0, None)
    # Nothing was read, so no page may say the role was checked (the Company page chip reads this).
    assert opp.liveness_checked_at is None
    assert await _due_ids(sm, later=timedelta(days=2)) == []
    assert await _due_ids(sm, later=timedelta(days=4)) == [oid]


async def test_a_failed_check_of_a_role_with_a_strike_waits_the_shorter_time(sm):
    (oid,) = await _seed_many(sm, ["2026-01-01T00:00:00.000000+00:00"])
    async with sm() as s:
        (await s.get(Opportunity, oid)).liveness_strikes = 1
        await s.commit()
    site = _Site({"https://x/1/0": 503})
    await _cycles(sm, site, 3)
    assert len(site.asked) == 1 and (await _row(sm, oid)).liveness_strikes == 1
    assert await _due_ids(sm, later=timedelta(hours=20)) == []
    assert await _due_ids(sm, later=timedelta(hours=30)) == [oid]


async def test_refused_roles_do_not_keep_the_others_from_being_checked(sm):
    ids = await _seed_many(sm, [None] * 201)  # one more than a pass takes
    site = _Site({f"https://x/1/{i}": 403 for i in range(200)})
    await _cycles(sm, site, 3)
    assert len(site.asked) == len(set(site.asked)) == 201
    assert (await _row(sm, ids[200])).liveness_checked_at is not None


@pytest.mark.parametrize("gone", [
    httpx.ConnectError("no route"), httpx.ConnectTimeout("no answer"),
    UnsafeURLError(NOT_FOUND_MSG), UnsafeURLError(UNSAFE_MSG),
], ids=["connect", "connect-timeout", "name", "sign-in-network"])
async def test_no_network_on_this_computer_uses_up_no_turn(sm, gone):
    ids = await _seed_many(sm, [None, None, None])
    await _cycles(sm, _Site({}, default=gone), 2)
    assert await _due_ids(sm, later=timedelta(0)) == ids
    back = _Site({})
    await _cycles(sm, back, 1)  # the next pass, with the network back
    assert len(back.asked) == 3
    assert [(await _row(sm, i)).liveness_checked_at is not None for i in ids] == [True] * 3


async def test_one_site_that_cannot_be_reached_waits_when_others_answer(sm):
    await _seed_many(sm, [None, None, None], url="https://s{}")
    gone = httpx.ConnectError("no route")
    site = _Site({"https://s0/0": gone, "https://s1/1": gone})
    await _cycles(sm, site, 3)
    assert len(site.asked) == 3


@pytest.mark.timeout(240)  # near 60 s on GitHub's Windows computer (D-TEST-40495)
async def test_unreachable_roles_do_not_keep_the_others_from_being_checked(sm):
    ids = await _seed_many(sm, [None] * 201)
    site = _Site({f"https://x/1/{i}": httpx.ConnectError("no route") for i in range(200)})
    await _cycles(sm, site, 2)
    assert "https://x/1/200" in site.asked
    assert (await _row(sm, ids[200])).liveness_checked_at is not None


async def test_a_read_after_a_failed_check_ends_the_wait(sm):
    (oid,) = await _seed_many(sm, [None])
    await _check(sm, oid, _Status(403))
    assert await _due_ids(sm, later=timedelta(0)) == []
    await _check(sm, oid, _Body("We are actively hiring for this role."))
    async with sm() as s:
        kept = (await s.execute(select(Setting.key))).scalars().all()
    assert [k for k in kept if k.startswith("liveness_wait.")] == []


async def test_a_dead_site_waits_once_the_network_is_back(sm):
    ids = await _seed_many(sm, [None, None], url="https://s{}")
    gone = httpx.ConnectError("no route")
    await _cycles(sm, _Site({}, default=gone), 1)
    back = _Site({"https://s0/0": gone})
    await _cycles(sm, back, 3)
    assert sorted(back.asked) == ["https://s0/0", "https://s1/1"]
    assert (await _row(sm, ids[0])).liveness_checked_at is None


@pytest.mark.parametrize("first", ["Join us.", 403], ids=["read", "refused"])
async def test_a_network_lost_in_mid_pass_uses_up_no_turn(sm, first):
    ids = await _seed_many(sm, [None] * 10, url="https://s{}")
    gone = httpx.ConnectError("no route")
    await _cycles(sm, _Site({"https://s0/0": first}, default=gone), 1)
    back = _Site({})
    await _cycles(sm, back, 1)
    assert sorted(back.asked) == sorted(f"https://s{i}/{i}" for i in range(1, 10))
    assert (await _row(sm, ids[9])).liveness_checked_at is not None


@pytest.mark.parametrize("later", ["same-site", "robots"])
async def test_only_an_answer_from_another_site_proves_the_network_was_up(sm, later):
    """A robots.txt refusal may come from the copy read before the network went."""
    url = "https://s" if later == "same-site" else "https://s{}"
    ids = await _seed_many(sm, [None, None], url=url)
    async with sm() as s:
        urls = [(await s.get(Opportunity, i)).url for i in ids]
    answer = RobotsDisallowed() if later == "robots" else "Join us."
    site = _Site({urls[0]: httpx.ConnectError("no route"), urls[1]: answer})
    await _cycles(sm, site, 2)
    assert site.asked == [urls[0], urls[1], urls[0]]


async def test_the_wait_goes_away_with_its_role(sm):
    (oid,) = await _seed_many(sm, [None])
    await _check(sm, oid, _Status(403))
    async with sm() as s:
        pursuit = (await s.execute(select(Pursuit))).scalar_one()
        await s.delete(pursuit)
        await s.flush()
        await s.delete(await s.get(Opportunity, oid))
        await s.commit()
    async with sm() as s:
        kept = (await s.execute(select(Setting.key))).scalars().all()
    assert [k for k in kept if k.startswith("liveness_wait.")] == []


async def test_a_clock_that_was_ahead_does_not_lengthen_the_wait(sm, monkeypatch):
    (oid,) = await _seed_many(sm, [None])
    with monkeypatch.context() as m:
        m.setattr(liveness, "utcnow_iso", lambda: iso(datetime.now(UTC) + timedelta(days=60)))
        await _check(sm, oid, _Status(403))
    assert await _due_ids(sm, later=timedelta(days=4)) == [oid]


# ------------------------------------------------ only what a visitor can read (D-INTEL-39872)
_GONE = "This job is no longer available"
_OPEN = "<body><h1>Pastry Chef</h1><p>Join our kitchen.</p><a href='/a'>Apply now</a>{}</body>"


def _ld(**job) -> str:
    return ('<script type="application/ld+json">'
            + json.dumps({"@type": "JobPosting", "title": "Pastry Chef", **job}) + "</script>")


@pytest.mark.parametrize("hidden", [
    '<script>var t = {"closed": "' + _GONE + '"};</script>',
    '<script type="application/json">{"closed": "' + _GONE + '"}</script>',
    '<script type="application/ld+json">{"@type": "FAQPage", "text": "' + _GONE + '"}</script>',
    "<style>.closed::after { content: '" + _GONE + "'; }</style>",
    "<!-- <p>" + _GONE + "</p> -->",
    "<template><p>" + _GONE + "</p></template>",
    "<noscript>" + _GONE + "</noscript>",
    "<div hidden><p>" + _GONE + "</p></div>",
    '<div style="color: red; display : none"><b>' + _GONE + "</b></div>",
    '<div style="visibility:hidden">' + _GONE + "</div>",
    '<div class="banner hidden">' + _GONE + "</div>",
    "<dialog><p>" + _GONE + "</p></dialog>",
    '<div data-closed-text="' + _GONE + '"></div>',
], ids=["script", "json", "other-ld", "style", "comment", "template", "noscript", "hidden",
        "display", "visibility", "class", "dialog", "attribute"])
async def test_text_a_visitor_cannot_see_never_closes_a_role(sm, hidden):
    opp_id = await _seed(sm)
    page = _Body(_OPEN.format(hidden))
    await _check(sm, opp_id, page)
    assert await _check(sm, opp_id, page) == "live"
    opp = await _row(sm, opp_id)
    assert opp.liveness_strikes == 0 and opp.closed_reason is None
    assert await _notes(sm) == []


@pytest.mark.parametrize("page", [
    "<body><p>" + _GONE + ".</p></body>",
    "<body style='display:none'><p>" + _GONE + ".</p></body>",  # shown by the page's own script
    "<body><script>var a = 1;</script><div>This job\n  is closed</div></body>",
    "<body><p>We are no&nbsp;longer accepting applications.</p></body>",
    "<title>Position filled</title><body><p>Thank you.</p></body>",
    "<body><h1>Pastry Chef</h1>" + _ld(description="<p>This position has been filled.</p>"),
], ids=["text", "body-hidden-until-ready", "wrapped", "entity", "title",
        "structured-text"])
async def test_a_page_that_says_it_is_closed_is_still_found(sm, page):
    opp_id = await _seed(sm)
    await _check(sm, opp_id, _Body(page))
    assert await _check(sm, opp_id, _Body(page)) == "closed"
    assert (await _row(sm, opp_id)).closed_reason == "page_text"


@pytest.mark.parametrize("data", [
    _ld(validThrough="2999-01-31", description="Bake."),
    _ld(description="Bake."),
    # Employers leave an old closing date on an open role: the date alone closes nothing.
    _ld(validThrough="2026-01-31", description="Bake."),
    # A list of similar roles: one that ended says nothing about this one.
    _ld(description="This position has been filled.") + _ld(description="Bake."),
    '<script type="application/ld+json">{not json</script>',
], ids=["still-open", "no-date", "old-date", "one-of-two", "malformed"])
async def test_structured_data_of_an_open_role_closes_nothing(sm, data):
    opp_id = await _seed(sm)
    assert await _check(sm, opp_id, _Body(_OPEN.format(data))) == "live"
    assert (await _row(sm, opp_id)).liveness_strikes == 0


# Whether a visitor sees the notice cannot be told without a browser: some of these pages show it
# and some hide it. So the read is neither closed nor live.
_UNCLEAR = {
    "hidden-p-unclosed": "<p hidden>Loading<p>" + _GONE,
    "hidden-li-unclosed": "<ul><li hidden>x<li>" + _GONE + "</ul>",
    "class-p-unclosed": "<p class='hidden'>x<div>" + _GONE + "</div>",
    "hidden-unclosed": "<div hidden><p>" + _GONE,
    "hidden-self-closed": "<div hidden/>" + _GONE + "</div>",
    "hidden-crossed": "<b hidden><p></b>" + _GONE + "</p>",
    "hidden-cell-crossed": "<div hidden><table><tr><td></div>" + _GONE,
    "hidden-in-svg": "<svg><div hidden/>x</svg>" + _GONE,
    "hidden": "<div hidden>" + _GONE + "</div>",
    "backface": "<div style='backface-visibility:hidden'>" + _GONE + "</div>",
    "display-none": "<main style='display:none'>" + _GONE + "</main>",
    "opacity": "<div style='opacity:0'>" + _GONE + "</div>",
    "some-sizes": "<div class='hidden md:block'>" + _GONE + "</div>",
    "own-stylesheet": ("<style>.msg{display:none}</style><div class='msg'>" + _GONE
                       + "</div><a href='/a'>Apply now</a>"),
    "aria-hidden": "<div aria-hidden='true'>" + _GONE + "</div>",
    "modal": ("<div class='modal fade' role='dialog' aria-hidden='true'><div class='modal-body'>"
              + _GONE + "</div></div>"),
    "tab": "<div class='tab-pane fade' role='tabpanel'>" + _GONE + "</div>",
    "dialog": "<dialog open>" + _GONE + "</dialog>",
    "details": "<details><summary>Status</summary>" + _GONE + "</details>",
    "iframe": "<iframe src='/x'>" + _GONE + "</iframe>",
    "comment-unclosed": "<!-- <p>" + _GONE + "</p>",
}


@pytest.mark.parametrize("strikes", [0, 1])
@pytest.mark.parametrize("piece", list(_UNCLEAR.values()), ids=list(_UNCLEAR))
async def test_a_notice_that_may_be_hidden_is_neither_closed_nor_live(sm, piece, strikes):
    before = "2026-01-01T00:00:00.000000+00:00"
    (oid,) = await _seed_many(sm, [before])
    async with sm() as s:
        (await s.get(Opportunity, oid)).liveness_strikes = strikes
        await s.commit()
    site = _Site({}, default="<body><h1>Pastry Chef</h1>" + piece)
    await _cycles(sm, site, 3)
    assert len(site.asked) == 1
    opp = await _row(sm, oid)
    assert (opp.liveness, opp.liveness_strikes, opp.closed_reason) == ("live", strikes, None)
    assert opp.liveness_checked_at == before  # no page may say it was seen listed today
    assert await _notes(sm) == []
    assert await _due_ids(sm, later=timedelta(days=4)) == [oid]


@pytest.mark.parametrize("piece", [
    "<div><div><p>" + _GONE, "</div></p><p>" + _GONE + "</p>",
    "<div class='a'>x</div><p>" + _GONE + "</p>",
    "<svg class='i'><path d='M0'/></svg><p>" + _GONE + "</p>",
    "<noscript><img src='/p'><div class='x'></noscript><p>" + _GONE + "</p>",
    "<p>" + "filler " * 20000 + _GONE + "</p>",
], ids=["unclosed", "stray-end", "after-a-class", "after-an-icon", "after-noscript", "long"])
async def test_a_plain_notice_beside_other_markup_is_found(sm, piece):
    opp_id = await _seed(sm)
    await _check(sm, opp_id, _Body("<body>" + piece))
    assert await _check(sm, opp_id, _Body("<body>" + piece)) == "closed"


@pytest.mark.parametrize("piece", ["<p hidden>", "<p>", "<a x='", "<!--", "</a", "<!x"])
def test_a_hostile_page_is_unclear_within_counted_work(piece):
    """2 MB is the most the client reads. Before, 160 KB of nested tags took 4 s."""
    assert liveness.page_verdict(piece * (2_000_000 // len(piece)) + _GONE) == "unclear"
