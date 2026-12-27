"""Only a real, open offer is a competing offer (D-UI-39751), a draft never carries a competing
offer nobody recorded (D-LLM-39753), and an amount a person typed is saved as typed or refused with
everything kept (D-UI-39756). Both tracks. The model is a stand-in; nothing touches the network."""

from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime, time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db.engine import make_async_engine
from kestrel.db.models import EngagementOffer, Offer, Opportunity, Pursuit, Source
from kestrel.negotiation import benchmark
from kestrel.negotiation.benchmark import benchmark_offer
from kestrel.pinned_day import pinned_today
from tests import offers_seed

TRACKS = ("employment", "consulting")
_ON = date(2026, 3, 10)


def _offer(track: str, pursuit_id: int, amount: float = 200000, **kw):
    kw = {"status": "written", "received_at": "2026-03-01", **kw}
    if track == "consulting":
        return EngagementOffer(pursuit_id=pursuit_id, day_rate=amount, days_committed=1, **kw)
    return Offer(pursuit_id=pursuit_id, base=amount, **kw)


async def _two(sm, track: str, offers: list[dict], **pursuit) -> tuple[int, int]:
    """A pursuit with an open offer, and a second one holding `offers`; returns both ids."""
    async with sm() as s:
        src = Source(track=track, kind="greenhouse", name="board", enabled=True)
        s.add(src)
        await s.flush()
        ids = []
        for n, fields in enumerate(({}, pursuit)):
            opp = Opportunity(track=track, opp_type="job_posting", source_id=src.id,
                              title="Operations Lead", org_name=f"Fernhill {n}",
                              url=f"https://x.example/{n}")
            s.add(opp)
            await s.flush()
            p = Pursuit(opportunity_id=opp.id, track=track, **{
                "status": "offer" if track == "employment" else "negotiating", **fields})
            s.add(p)
            await s.flush()
            ids.append(p.id)
        s.add(_offer(track, ids[0]))
        for kw in offers:
            s.add(_offer(track, ids[1], **kw))
            await s.flush()
        await s.commit()
    return ids[0], ids[1]


async def _competing(sm, pursuit_id: int) -> list[dict]:
    with pinned_today(_ON):
        async with sm() as s:
            return (await benchmark_offer(s, pursuit_id)).competing


# ---------------------------------------------------------------------------- competing offers
@pytest.mark.parametrize("track", TRACKS)
@pytest.mark.parametrize("case", ["closed", "closed_without_a_date", "deadline", "older"])
async def test_a_dead_offer_is_never_a_competing_offer(sm, track, case):
    ended = "withdrawn" if track == "employment" else "lost"
    offers, pursuit = {
        "closed": ([{}], {"status": ended, "closed_at": "2026-03-05T10:00:00+00:00"}),
        # An imported application, or one closed through the MCP server, has no closing date.
        "closed_without_a_date": ([{}], {"status": ended}),
        "deadline": ([{"deadline": "2026-03-09"}], {}),
        "older": ([{}, {"status": "declined", "received_at": "2026-03-04"}], {}),
    }[case]
    mine, _other = await _two(sm, track, offers, **pursuit)
    assert await _competing(sm, mine) == []


@pytest.mark.parametrize("track", TRACKS)
@pytest.mark.parametrize("deadline", [None, "2026-03-10", "2026-03-20", "end of the month"])
async def test_an_open_offer_still_counts(sm, track, deadline):
    mine, other = await _two(sm, track, [{"status": "verbal", "deadline": deadline}])
    got = await _competing(sm, mine)
    assert [(c["pursuit_id"], c["status"], c["value"]) for c in got] == [(other, "verbal", 200000)]


@pytest.mark.parametrize("track", TRACKS)
async def test_only_the_newest_offer_of_an_application_counts(sm, track):
    mine, other = await _two(sm, track, [
        {"amount": 180000, "status": "verbal"},
        {"amount": 210000, "received_at": "2026-03-04"},
    ])
    got = await _competing(sm, mine)
    assert [(c["pursuit_id"], c["value"]) for c in got] == [(other, 210000)]


def test_the_closed_statuses_are_the_boards():
    from kestrel.services.pursuit_board import CLOSED_STATUSES

    here = getattr(benchmark, "_CLOSED_PURSUIT", ())
    assert set(here) == {st for sts in CLOSED_STATUSES.values() for st in sts}


# ----------------------------------------------------------------------------- typed amounts
def _app() -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False))


def _app_sm() -> async_sessionmaker:
    return async_sessionmaker(make_async_engine(paths.db_path()), expire_on_commit=False)


async def _row(model, offer_id: int):
    async with _app_sm()() as s:
        return await s.get(model, offer_id)


_COMPANY = {"employment": "Larkspur Logistics", "consulting": "Meadowbrook Foods"}
_MODEL = {"employment": Offer, "consulting": EngagementOffer}
# (track, field, its label on the sheet)
_NUMBERS = [
    ("employment", "base", "Base salary"),
    ("employment", "bonus_target_pct", "Bonus target %"),
    ("employment", "signing", "Signing bonus"),
    ("employment", "equity_value_estimate", "Equity value"),
    ("employment", "pto_days", "Time off (days)"),
    ("consulting", "day_rate", "Day rate"),
    ("consulting", "days_committed", "Days committed"),
    ("consulting", "duration_weeks", "Length in weeks"),
]


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
@pytest.mark.parametrize(("track", "field", "label"), _NUMBERS)
async def test_a_number_that_cannot_be_read_is_refused_and_names_its_field(track, field, label):
    ids = (await offers_seed.seed_async())[_COMPANY[track]]
    model = _MODEL[track]
    before = getattr(await _row(model, ids["offer"]), field)
    async with _app_sm()() as s:
        count = len((await s.execute(select(model))).scalars().all())
    with _app() as c:
        sheet = c.get(f"/offers/{track}/{ids['offer']}/edit").text
        assert re.search(rf'{re.escape(label)}<input[^>]*name="{field}"', sheet)
        for typed in ("inf", "1e999", "nan", "-5", "120 to 140", "about ten", "9" * 40):
            for url in (f"/offers/{track}/{ids['offer']}/edit", "/offers"):
                r = c.post(url, data={"pursuit_id": ids["pursuit"], "status": "verbal",
                                      field: typed})
                assert f"could not read {label}." in r.text, (typed, url)
                # The answer goes into the sheet's own message: the sheet and its boxes stay.
                assert r.headers["HX-Retarget"] == "#of-form-error"
                assert "HX-Trigger" not in r.headers
    row = await _row(model, ids["offer"])
    assert getattr(row, field) == before and row.status == "written"
    async with _app_sm()() as s:
        assert len((await s.execute(select(model))).scalars().all()) == count


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
@pytest.mark.parametrize(("track", "field", "typed", "stored"), [
    ("employment", "base", "180k", 180000),
    ("employment", "base", "150000/yr", 150000),
    ("employment", "base", "2.01k", 2010),
    ("employment", "signing", "$1.005m", 1005000),
    ("employment", "bonus_target_pct", "12.5%", 12.5),
    ("employment", "signing", "10k", 10000),
    ("employment", "equity_value_estimate", "$1.2m", 1200000),
    ("employment", "pto_days", "22 days", 22),
    ("consulting", "day_rate", "$650 a day", 650),
    ("consulting", "days_committed", "30 days", 30),
    ("consulting", "duration_weeks", "12 weeks", 12),
])
async def test_an_amount_as_people_type_it_is_saved(track, field, typed, stored):
    ids = (await offers_seed.seed_async())[_COMPANY[track]]
    with _app() as c:
        r = c.post(f"/offers/{track}/{ids['offer']}/edit", data={field: typed})
    assert "Offer updated." in r.headers["HX-Trigger"]
    assert getattr(await _row(_MODEL[track], ids["offer"]), field) == stored


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
@pytest.mark.parametrize(("track", "field", "typed", "stored"), [
    ("employment", "base", "185,000", 185000), ("employment", "base", "0", 0),
    ("employment", "base", "136000.0", 136000), ("employment", "base", "  ", None),
    ("employment", "bonus_target_pct", "8", 8), ("consulting", "day_rate", "650.50", 650.5),
])
async def test_plain_zero_and_blank_numbers_are_saved_as_before(track, field, typed, stored):
    ids = (await offers_seed.seed_async())[_COMPANY[track]]
    with _app() as c:
        c.post(f"/offers/{track}/{ids['offer']}/edit", data={field: typed})
    assert getattr(await _row(_MODEL[track], ids["offer"]), field) == stored


@pytest.mark.parametrize(("kind", "typed"), [
    ("yearly", "150 000"), ("yearly", "150000usd"), ("yearly", "1e5"), ("yearly", "650,50"),
    ("yearly", "€150,000"), ("yearly", "150k cad"), ("yearly", "$75 an hour"),
    ("yearly", "2k a week"), ("yearly", "12k/month"), ("yearly", "$12k a month"),
    ("yearly", "12k monthly"), ("yearly", "(5,000)"), ("daily", "150k a year"),
    ("once", "10k a month"), ("days", "15.5"), ("days", "4 weeks"), ("weeks", "6 months"),
    ("percent", "10k"), ("yearly", "1" + " " * 5000 + "x"),
])
def test_an_amount_that_means_something_else_is_not_guessed(kind, typed):
    from kestrel.web import offers_view as ov

    read = getattr(ov, "read_number", lambda text, _kind: text)
    assert read(typed, kind) is None


def test_a_figure_inside_a_longer_one_is_not_an_amount():
    from kestrel.web.offers_view import parse_amount

    assert parse_amount("150000usd") is None  # was read as 15,000
    assert parse_amount("$150k/yr").value == 150000


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
@pytest.mark.parametrize(("track", "field"), [
    ("employment", "base"), ("employment", "bonus_target_pct"), ("employment", "signing"),
    ("employment", "equity_value_estimate"), ("consulting", "day_rate"),
])
async def test_a_row_that_already_holds_infinity_still_opens_and_can_be_fixed(track, field):
    ids = (await offers_seed.seed_async())[_COMPANY[track]]
    async with _app_sm()() as s:
        setattr(await s.get(_MODEL[track], ids["offer"]), field, math.inf)
        await s.commit()
    with _app() as c:
        assert c.get(f"/offers?tab=history&track={track}").status_code == 200
        for tab in ("compare", "negotiate"):
            r = c.get(f"/offers?tab={tab}&pursuit={ids['pursuit']}&track={track}")
            assert r.status_code == 200
            assert _COMPANY[track] in r.text
            assert "$inf" not in r.text and "inf%" not in r.text
        sheet = c.get(f"/offers/{track}/{ids['offer']}/edit").text
        assert re.search(rf'name="{field}" value=""', sheet)
        c.post(f"/offers/{track}/{ids['offer']}/edit", data={field: "500"})
    assert getattr(await _row(_MODEL[track], ids["offer"]), field) == 500


# ------------------------------------------------------------- which offer of an application counts
_PAIR = {"employment": ("Larkspur Logistics", "Northwind Health"),
         "consulting": ("Meadowbrook Foods", "Tidewater Freight Group")}


def _pay(track: str, amount: int) -> dict:
    return {"base": amount} if track == "employment" else {"day_rate": amount, "days_committed": 1}


async def _now_competing(pursuit_id: int) -> list[tuple]:
    async with _app_sm()() as s:
        got = (await benchmark_offer(s, pursuit_id)).competing
    return [(c["status"], c["value"]) for c in got]


async def _newest_id(track: str) -> int:
    async with _app_sm()() as s:
        return max((await s.execute(select(_MODEL[track].id))).scalars())


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
@pytest.mark.parametrize("track", TRACKS)
@pytest.mark.parametrize("clock", [None, time(0, 5), time(23, 55)], ids=["now", "early", "late"])
@pytest.mark.parametrize("received", ["", "today"])
async def test_a_written_offer_replaces_the_verbal_one(monkeypatch, track, clock, received):
    """Through the page: a verbal offer, then a written one, then the written one opened and saved.
    A blank Received is stored in UTC, and near midnight that is another day than the person's."""
    day = date.today()
    if clock:
        at = datetime.combine(day, clock).astimezone().astimezone(UTC).isoformat()
        monkeypatch.setattr("kestrel.web.pages.offers.utcnow_iso", lambda: at)
    ids = await offers_seed.seed_async()
    mine, other = (ids[c]["pursuit"] for c in _PAIR[track])
    with _app() as c:
        def record(status, amount, on):
            # Pressed twice: the same offer recorded again changes nothing here.
            for _ in range(2):
                c.post("/offers", data={"pursuit_id": other, "status": status,
                                        "received_at": on, **_pay(track, amount)})

        record("verbal", 200000, "")
        assert await _now_competing(mine) == [("verbal", 200000)]
        record("written", 150000, day.isoformat() if received else "")
        assert await _now_competing(mine) == [("written", 150000)]
        written = await _newest_id(track)
        url = f"/offers/{track}/{written}/edit"
        box = re.search(r'name="received_at" value="([^"]*)"', c.get(url).text)
        assert (box.group(1) if box else day.isoformat()) == day.isoformat()
        for _ in range(2):
            c.post(url, data={"status": "written", "received_at": day.isoformat(),
                              **_pay(track, 150000)})
        assert await _now_competing(mine) == [("written", 150000)]
        page = c.get(f"/offers?track={track}").text
        assert f'id="of-card-{track}-{written}"' in page  # the card shows the same offer


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
@pytest.mark.parametrize("track", TRACKS)
@pytest.mark.parametrize(("verbal_on", "written_on"), [
    ("", "2026-01-05"), ("today", "2026-01-05"), ("2099-01-05", "today"), ("2099-01-05", ""),
    ("2026-01-05", "2099-01-05"),
])
async def test_the_offer_recorded_last_is_the_current_one(track, verbal_on, written_on):
    """Whatever the dates say (the owner's choice, D-UI-39758)."""
    day = date.today().isoformat()
    ids = await offers_seed.seed_async()
    mine, other = (ids[c]["pursuit"] for c in _PAIR[track])
    my_own = await _now_competing(other)  # what the other application sees: my open offer
    assert len(my_own) == 1
    with _app() as c:
        def current() -> str:
            return c.get(f"/offers?track={track}").text

        for status, amount, on in (("verbal", 200000, verbal_on), ("written", 150000, written_on)):
            c.post("/offers", data={"pursuit_id": other, "status": status,
                                    "received_at": day if on == "today" else on,
                                    **_pay(track, amount)})
        written = await _newest_id(track)
        assert await _now_competing(mine) == [("written", 150000)]
        assert f'id="of-card-{track}-{written}"' in current()
        # Editing the older one, even to a later date, does not make it the current one.
        c.post(f"/offers/{track}/{written - 1}/edit",
               data={"status": "verbal", "received_at": "2099-12-01", **_pay(track, 210000)})
        assert await _now_competing(mine) == [("written", 150000)]
        assert f'id="of-card-{track}-{written}"' in current()
        assert f'id="of-card-{track}-{written - 1}"' not in current()
    assert await _now_competing(other) == my_own  # two applications still compete


# ------------------------------------------------------------------- what a draft says about offers
_LINE = "You have no other open offer recorded, so do not say you do."
_LEFT_OUT = "Kestrel left out a draft that mentioned another offer, because you have none recorded."


def _drafts(monkeypatch, script: str) -> None:
    """The real drafting code with a stand-in for the model's reply."""
    async def fake(_s, _c, spec, messages, **_kw):
        reply = spec.model_cls.model_validate({
            "situation_read": "Movable.", "leverage_inventory": [], "risks": [],
            "scripts": [{"scenario": "counter_below_target", "script": script,
                         "justification_basis": "Your result.", "likely_pushback": "Fixed.",
                         "response_to_pushback": "Understood."}]})
        return type("R", (), {"ok": True, "value": reply, "error": None})()

    monkeypatch.setattr("kestrel.negotiation.scripts.run_prompt_hosted", fake)


async def _draft_page(monkeypatch, script: str, *, close_other: bool) -> str:
    ids = await offers_seed.seed_async()
    _drafts(monkeypatch, script)
    if close_other:
        async with _app_sm()() as s:
            (await s.get(Offer, ids["Northwind Health"]["offer"])).status = "declined"
            await s.commit()
    with _app() as c:
        return c.post(f"/offers/{ids['Larkspur Logistics']['pursuit']}/scripts",
                      data={"walk_away": "140000", "situation": "counter_below_target"}).text


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
async def test_a_draft_says_when_no_other_offer_is_recorded(monkeypatch):
    page = await _draft_page(monkeypatch, "I would like 150.", close_other=True)
    assert "I would like 150." in page and page.count(_LINE) == 1 and _LEFT_OUT not in page


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
async def test_a_draft_with_a_real_second_offer_has_no_such_line(monkeypatch):
    page = await _draft_page(monkeypatch, "I have another offer.", close_other=False)
    assert "I have another offer." in page and _LINE not in page


@pytest.mark.usefixtures("_isolate_data_home", "example_operator_profile")
async def test_a_draft_left_out_says_why(monkeypatch):
    page = await _draft_page(monkeypatch, "I have a second offer in hand.", close_other=True)
    assert "second offer in hand" not in page and f"{_LEFT_OUT} Try again." in page
