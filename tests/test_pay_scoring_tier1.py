"""Tier 1 and pay with no read (issue 319 change 2, D-SCORE-921): `handle_t1` with a scripted reply.

A confident Tier 1 kill that names pay (`comp_below_floor`, `rate_below_floor`) on a role whose pay
cannot be set against the person's floor is kept and sent to a full read, with the model's own
kill recorded (`forced_by` "t1_pay_no_read"). A kill on comparable pay, a kill naming no pay signal
and a low-confidence kill end as before. The scripted model is a respx mock of the local endpoint;
nothing reaches a network. Invented data only."""

from __future__ import annotations

import json

import httpx
import respx
from httpx import Response
from sqlalchemy import select

from kestrel.config import get_settings
from kestrel.db.models import Evaluation, Opportunity, Org, Source, Task
from kestrel.llm.client import LLMClient
from kestrel.llm.prompts import load_prompt
from kestrel.pipeline.context import build_tier1_values, render_user
from kestrel.pipeline.profile import load_example_profile
from kestrel.pipeline.tier1 import handle_t1

_LOCAL_CHAT = "http://127.0.0.1:11434/v1/chat/completions"
FLOOR, TARGET, RATE_FLOOR, RATE_TARGET = 65_000, 80_000, 600, 900
EMP_FIGURES = ("$65,000", "$80,000")
CON_FIGURES = ("$600/day", "$900/day")
NOTE_T1_EMP = (
    " (This pay cannot be compared with the candidate's floor or target, so both are left out. "
    "Do not use this pay as a reason to kill.)"
)
SENTENCE = (
    "The quick screen tried to turn it down based on pay Kestrel cannot compare with your floor, "
    "so Kestrel sent it to a full read."
)
_PAD = " " + "Details follow about the reporting work. " * 10


def _profiles() -> dict:
    emp = load_example_profile("employment")
    emp.employment_terms.comp_floor_usd = FLOOR
    emp.employment_terms.comp_target_usd = TARGET
    con = load_example_profile("consulting")
    con.consulting_terms.day_rate_floor = RATE_FLOOR
    con.consulting_terms.day_rate_target = RATE_TARGET
    return {"employment": emp, "consulting": con}


def _kill(signal: str, confidence: float = 0.9) -> str:
    return json.dumps({"verdict": "kill", "confidence": confidence,
                       "reason": "the pay is too low", "signals": [signal]})


def _keep() -> str:
    return json.dumps({"verdict": "keep", "confidence": 0.9, "reason": "plausible",
                       "signals": ["function_match"]})


def _reply(content: str) -> Response:
    return Response(200, json={
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10},
    })


async def _seed(sm, *, track: str = "employment", url: str, **kw) -> int:
    async with sm() as s:
        src = Source(track=track, kind="greenhouse", name=f"src {url}", enabled=True)
        org = Org(name="Invented Fernway Ltd", normalized_name=f"invented fernway {url}")
        s.add_all([src, org])
        await s.flush()
        fields = dict(
            track=track,
            opp_type="job_posting" if track == "employment" else "contract_posting",
            source_id=src.id, org_id=org.id, org_name="Invented Fernway Ltd",
            title="Operations Analyst" if track == "employment" else "Reporting cleanup",
            url=url, description_md="Own weekly reporting for two warehouses." + _PAD,
            location_raw="Remote", remote_type="remote",
            stage="t0_pass", version=1, seen_count=1, ghost_score=0.0, pre_score=0.5,
            comp_source="parsed",
        )
        fields.update(kw)
        opp = Opportunity(**fields)
        s.add(opp)
        await s.commit()
        return opp.id


def _pay(cur, known, lo, hi, interval="year", interval_known=True) -> dict:
    return dict(comp_min=lo, comp_max=hi, comp_currency=cur, comp_currency_known=known,
                comp_interval=interval, comp_interval_known=interval_known)


async def _run(sm, oid: int, reply: str):
    """Run Tier 1 on one role against the scripted local model; return the outcome and the
    messages each request carried."""
    settings = get_settings()
    with respx.mock(assert_all_mocked=False, assert_all_called=False) as router:
        route = router.post(_LOCAL_CHAT).mock(return_value=_reply(reply))
        router.route().mock(return_value=Response(404))
        async with httpx.AsyncClient() as http:
            out = await handle_t1(sm, LLMClient(settings, http=http), settings,
                                  opportunity_id=oid, profiles=_profiles())
        sent = [json.loads(c.request.content)["messages"] for c in route.calls]
    return out, sent


async def _state(sm, oid: int):
    async with sm() as s:
        opp = await s.get(Opportunity, oid)
        ev = (await s.execute(
            select(Evaluation).where(Evaluation.opportunity_id == oid, Evaluation.tier == 1)
            .order_by(Evaluation.id.desc())
        )).scalars().first()
        t2 = (await s.execute(
            select(Task).where(Task.type == "t2", Task.opportunity_id == oid)
        )).scalars().all()
    return opp, ev, t2


def _blob(sent) -> str:
    return "\n".join(m.get("content") or "" for msgs in sent for m in msgs)


# --------------------------------------------------------------------------------- T1-1
async def test_t1_1_a_pay_kill_on_a_pound_role_is_kept_and_sent_to_a_full_read(sm):
    low = await _seed(sm, url="https://board.example.test/low", **_pay("GBP", True, 20_000, 25_000))
    high = await _seed(sm, url="https://board.example.test/high",
                       **_pay("GBP", True, 200_000, 250_000))
    out_low, sent_low = await _run(sm, low, _kill("comp_below_floor"))
    out_high, sent_high = await _run(sm, high, _keep())
    assert sent_low and sent_high, "the model was never asked"

    opp, ev, t2 = await _state(sm, low)
    assert opp.stage == "t1_pass", opp.stage_reason
    assert not (opp.stage_reason or "").startswith("t1 kill")
    assert len(t2) == 1
    assert ev.verdict == "keep" and ev.verdict_model == "kill"
    assert ev.forced_by == "t1_pay_no_read"
    assert out_low.action == "t1_pass"

    opp, ev, t2 = await _state(sm, high)
    assert opp.stage == "t1_pass" and len(t2) == 1
    assert ev.verdict == "keep" and ev.verdict_model == "keep" and ev.forced_by is None
    assert out_high.action == "t1_pass"


# --------------------------------------------------------------------------------- T1-2
async def test_t1_2_control_a_pay_kill_on_stated_usd_still_rejects(sm):
    low = await _seed(sm, url="https://board.example.test/low", **_pay("USD", True, 20_000, 25_000))
    high = await _seed(sm, url="https://board.example.test/high",
                       **_pay("USD", True, 200_000, 250_000))
    await _run(sm, low, _kill("comp_below_floor"))
    await _run(sm, high, _keep())

    opp, ev, t2 = await _state(sm, low)
    assert opp.stage == "t1_reject"
    assert opp.stage_reason.startswith("t1 kill: ")
    assert ev.verdict == "kill" and ev.forced_by is None and t2 == []

    opp, ev, t2 = await _state(sm, high)
    assert opp.stage == "t1_pass" and len(t2) == 1


# --------------------------------------------------------------------------------- T1-3
async def test_t1_3_a_kill_naming_no_pay_signal_stands_on_a_no_read_role(sm):
    oid = await _seed(sm, url="https://board.example.test/fn", **_pay("GBP", True, 20_000, 25_000))
    await _run(sm, oid, _kill("function_mismatch"))
    opp, ev, t2 = await _state(sm, oid)
    assert opp.stage == "t1_reject" and opp.stage_reason.startswith("t1 kill: ")
    assert ev.verdict == "kill" and ev.forced_by is None and t2 == []


# --------------------------------------------------------------------------------- T1-4
async def test_t1_4_consulting_an_hourly_lead_is_kept_and_a_stated_day_lead_is_rejected(sm):
    hourly = await _seed(sm, track="consulting", url="https://feed.example.test/hour",
                         **_pay("USD", True, 40, 50, "hour", True))
    daily = await _seed(sm, track="consulting", url="https://feed.example.test/day",
                        **_pay("USD", True, 300, 350, "day", True))
    await _run(sm, hourly, _kill("rate_below_floor"))
    await _run(sm, daily, _kill("rate_below_floor"))

    opp, ev, t2 = await _state(sm, hourly)
    assert opp.stage == "t1_pass", opp.stage_reason
    assert ev.verdict == "keep" and ev.verdict_model == "kill"
    assert ev.forced_by == "t1_pay_no_read" and len(t2) == 1

    opp, ev, t2 = await _state(sm, daily)
    assert opp.stage == "t1_reject" and opp.stage_reason.startswith("t1 kill: ")
    assert ev.forced_by is None and t2 == []


# --------------------------------------------------------------------------------- T1-5
async def test_t1_5_a_low_confidence_pay_kill_keeps_its_own_reason(sm):
    oid = await _seed(sm, url="https://board.example.test/low",
                      **_pay("GBP", True, 20_000, 25_000))
    await _run(sm, oid, _kill("comp_below_floor", confidence=0.2))
    opp, ev, t2 = await _state(sm, oid)
    assert opp.stage == "t1_pass" and len(t2) == 1
    assert ev.verdict == "keep" and ev.verdict_model == "kill"
    assert ev.forced_by == "low_confidence_forced_keep"


# --------------------------------------------------------------------------------- T1-6
def test_t1_6_the_role_page_says_why_the_kill_was_kept():
    from kestrel.web import fit

    assert fit._FORCED_SENTENCES["t1_pay_no_read"] == SENTENCE
    assert fit.forced_words("t1_pay_no_read") == SENTENCE


# --------------------------------------------------------------------------------- T1-7
async def test_t1_7_the_messages_sent_leave_the_floor_out_only_for_a_no_read_role(sm):
    no_read = await _seed(sm, url="https://board.example.test/gbp",
                          **_pay("GBP", True, 71_000, 76_000))
    _out, sent = await _run(sm, no_read, _keep())
    assert len(sent) == 1
    blob = _blob(sent)
    for figure in EMP_FIGURES:
        assert figure not in blob, f"{figure} was sent for a role with no read"
    assert blob.count(NOTE_T1_EMP) == 1

    usd = await _seed(sm, url="https://board.example.test/usd", **_pay("USD", True, 71_000, 76_000))
    _out, sent = await _run(sm, usd, _keep())
    assert len(sent) == 1
    async with sm() as s:
        opp = await s.get(Opportunity, usd)
        org = await s.get(Org, opp.org_id)
        spec = load_prompt("triage/v2")
        values = build_tier1_values(opp=opp, org=org, profile=_profiles()["employment"],
                                    source_name="", n_tokens=1200)
        user = render_user(spec.user, values, trigger_event=False, posted=True)
    got = [(m["role"], m["content"]) for m in sent[0]]
    assert got == [("system", spec.system), ("user", user)]


# --------------------------------------------------------------------------------- T1-8
async def test_t1_8_a_pay_kill_with_no_posted_figure_or_on_a_trigger_is_kept(sm):
    none_posted = await _seed(sm, url="https://board.example.test/none")
    trigger = await _seed(
        sm, track="consulting", url="https://feed.example.test/trigger",
        opp_type="trigger_event", description_md=None, title="Finance lead left",
        event_date="2026-11-01",
        trigger_data={"event_type": "leader_departure", "evidence_quote": "The controller left.",
                      "implied_need": "interim reporting help"},
    )
    _o, sent_none = await _run(sm, none_posted, _kill("comp_below_floor"))
    _o, sent_trigger = await _run(sm, trigger, _kill("rate_below_floor"))

    for oid in (none_posted, trigger):
        opp, ev, t2 = await _state(sm, oid)
        assert opp.stage == "t1_pass", (oid, opp.stage_reason)
        assert ev.verdict == "keep" and ev.verdict_model == "kill"
        assert ev.forced_by == "t1_pay_no_read" and len(t2) == 1
    # Their prompts are unchanged: the floor is still there.
    blob_none, blob_trigger = _blob(sent_none), _blob(sent_trigger)
    assert all(f in blob_none for f in EMP_FIGURES)
    assert all(f in blob_trigger for f in CON_FIGURES)


# --------------------------------------------------------------------------------- T1-9
# The cap on `signals` (five) must never drop the pay signal code reads: a reply that names it
# sixth or later still has its kill kept on a role with no read (review blocker, D-SCORE-921).
_EMP_FIVE = ["level_match", "function_match", "location_ok", "industry_match", "comp_unstated"]
_CON_FIVE = ["size_fit", "sector_fit", "window_open", "buyer_identifiable", "procurement_heavy"]


def _kill_many(signals: list[str]) -> str:
    return json.dumps({"verdict": "kill", "confidence": 0.9, "reason": "the pay is too low",
                       "signals": signals})


async def test_t1_9_an_employment_pay_kill_named_sixth_or_later_is_kept(sm):
    sixth = await _seed(sm, url="https://board.example.test/sixth",
                        **_pay("GBP", True, 20_000, 25_000))
    later = await _seed(sm, url="https://board.example.test/later",
                        **_pay("GBP", True, 20_000, 25_000))
    await _run(sm, sixth, _kill_many([*_EMP_FIVE, "comp_below_floor"]))
    await _run(sm, later, _kill_many([*_EMP_FIVE, "level_match", "comp_ok", "comp_below_floor"]))
    for oid in (sixth, later):
        opp, ev, t2 = await _state(sm, oid)
        assert opp.stage == "t1_pass", (oid, opp.stage_reason)
        assert ev.verdict == "keep" and ev.verdict_model == "kill"
        assert ev.forced_by == "t1_pay_no_read" and len(t2) == 1
        assert "comp_below_floor" in ev.blocks["signals"] and len(ev.blocks["signals"]) == 5


async def test_t1_9_a_consulting_pay_kill_named_sixth_or_later_is_kept(sm):
    sixth = await _seed(sm, track="consulting", url="https://feed.example.test/sixth",
                        **_pay("USD", True, 40, 50, "hour", True))
    later = await _seed(sm, track="consulting", url="https://feed.example.test/later",
                        **_pay("USD", True, 40, 50, "hour", True))
    await _run(sm, sixth, _kill_many([*_CON_FIVE, "rate_below_floor"]))
    await _run(sm, later, _kill_many([*_CON_FIVE, "multi_signal_org", "rate_below_floor"]))
    for oid in (sixth, later):
        opp, ev, t2 = await _state(sm, oid)
        assert opp.stage == "t1_pass", (oid, opp.stage_reason)
        assert ev.verdict == "keep" and ev.verdict_model == "kill"
        assert ev.forced_by == "t1_pay_no_read" and len(t2) == 1
        assert "rate_below_floor" in ev.blocks["signals"] and len(ev.blocks["signals"]) == 5


async def test_t1_9_control_a_pay_kill_named_sixth_on_stated_dollars_still_rejects(sm):
    emp = await _seed(sm, url="https://board.example.test/usd6",
                      **_pay("USD", True, 20_000, 25_000))
    con = await _seed(sm, track="consulting", url="https://feed.example.test/day6",
                      **_pay("USD", True, 300, 350, "day", True))
    await _run(sm, emp, _kill_many([*_EMP_FIVE, "comp_below_floor"]))
    await _run(sm, con, _kill_many([*_CON_FIVE, "rate_below_floor"]))
    for oid in (emp, con):
        opp, ev, t2 = await _state(sm, oid)
        assert opp.stage == "t1_reject" and opp.stage_reason.startswith("t1 kill: ")
        assert ev.verdict == "kill" and ev.forced_by is None and t2 == []


def test_t1_9_the_parse_keeps_the_pay_signals_first_then_caps_at_five():
    from kestrel.llm.schemas import P1CTriageV3, P1Triage

    emp = P1Triage.model_validate({"verdict": "kill", "confidence": 0.9, "reason": "r",
                                   "signals": [*_EMP_FIVE, "comp_ok", "comp_below_floor"]})
    assert emp.signals == ["comp_below_floor", *_EMP_FIVE[:4]]
    con = P1CTriageV3.model_validate({"verdict": "kill", "confidence": 0.9, "reason": "r",
                                      "signals": [*_CON_FIVE, "rate_ok", "rate_below_floor",
                                                  "rate_below_floor"]})
    assert con.signals == ["rate_below_floor", *_CON_FIVE[:4]]
    short = P1Triage.model_validate({"verdict": "keep", "confidence": 0.9, "reason": "r",
                                     "signals": ["level_match", "level_match", "comp_ok"]})
    assert short.signals == ["level_match", "comp_ok"]
