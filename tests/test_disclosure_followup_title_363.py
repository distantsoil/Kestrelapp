"""Two online sends the disclosure did not name in full (issue #363, D-PRIV-36304).

INVARIANT: nothing is sent online without the confirmed dialog, and every kind of data a captured
request carries is named by the line that dialog shows. A follow-up draft sends the application's
stage, dates and next-action note, and a title suggestion run sends the titles the person
dismissed and the stage of each role they pursued; before 0.7.9 no line named them.
Each request is captured through the code that sends it (follow_up.drain, drain_title_suggestions).
Every seeded value carries a ZQX marker owned by one kind; a marker no kind owns fails.
Threat model: accidents by a future contributor. Invented text only; no network."""
from __future__ import annotations

import re
from datetime import date

from kestrel.config import disclosure_summary
from kestrel.db.models import Opportunity, Pursuit, TitleSuggestion
from kestrel.services import follow_up as drafts
from kestrel.services import title_suggest as ts
from kestrel.services.online_consent import destination_id
from kestrel.web.pages.profile import _SUGGEST_SENDS
from tests.test_follow_up import FakeClient, loader, settings_for
from tests.test_hosted_mode import _hosted_settings
from tests.test_title_suggestions import _Client, _seed_master, _write_profile

_MARKER = re.compile(r"(?i)zqx[a-z]+")


def _today() -> str:
    return date.today().isoformat()


# kind -> (what marks it in the request, words that name it in a line)
def _follow_up_kinds() -> dict:
    return {
        "the job": (("ZQXFUTITLE", "ZQXFUORG"), ("opportunity",), ("job",)),
        "the stage": (("Applied",), ("stage",), ("stage",)),
        "the dates": (("2026-11-03", "2026-11-20", _today()), ("dates",), ("dates",)),
        "the next-action note": (("ZQXFUNOTE",), ("next-action note",), ("next-action note",)),
    }


TITLE_KINDS = {
    "your resume text": (("ZQXBULLET",), ("resume text",)),
    "your target titles": (("ZQXTARGET",), ("target titles",)),
    "the titles you dismissed": (("ZQXDISMISSED",), ("dismissed",)),
    "the titles of roles you pursued": (("ZQXPURSUED",), ("pursued",)),
    "the stage of each pursued role": (("interviewing",), ("stages",)),
}


def _owned(kinds) -> set[str]:
    return {m.lower() for v in kinds.values() for mark in v[0] for m in _MARKER.findall(mark)}


def _unnamed(request: str, kinds: dict, lines: tuple[str, ...]) -> list[str]:
    out = []
    for kind, (marks, *word_sets) in kinds.items():
        if not any(m in request for m in marks):
            continue
        for words, line in zip(word_sets, lines, strict=True):
            if not any(w in line for w in words):
                out.append(f"{kind} is sent but this line does not name it: {line[:60]}")
    for mark in sorted({m.lower() for m in _MARKER.findall(request)} - _owned(kinds)):
        out.append(f"{mark} is sent and belongs to no kind")
    return out


async def test_a_follow_up_request_carries_only_what_the_tier3_lines_name(sm, monkeypatch):
    settings = settings_for(online=True)
    loader(monkeypatch, settings)
    async with sm() as s:
        opp = Opportunity(track="employment", opp_type="job_posting", title="ZQXFUTITLE",
                          org_name="ZQXFUORG")
        s.add(opp)
        await s.flush()
        s.add(Pursuit(opportunity_id=opp.id, track="employment", status="applied",
                      applied_at="2026-11-03T09:00:00+00:00",
                      last_activity_at="2026-11-20T09:00:00+00:00",
                      next_action="Follow up ZQXFUNOTE", next_action_at=_today()))
        await s.commit()
        pid = opp.id
    async with sm() as s:
        pursuit = await s.get(Pursuit, pid)
        fields = {
            "route_stamp": drafts.stamp(drafts.routing(settings)),
            "facts_stamp": drafts.stamp(await drafts.facts_for(s, pursuit)),
            "model": settings.llm.tiers["tier3"].model, "confirmed": "1",
        }
        form = drafts.DraftRequest(**fields)
        assert await drafts.request_draft(s, pursuit, settings, form) is None
        await s.commit()
    client = FakeClient(settings)
    assert await drafts.drain(sm, lambda _cfg: client) == 1
    request = next(m["content"] for m in client.calls[0]["messages"] if m["role"] == "user")
    assert "ZQXFUTITLE" in request and "ZQXFUNOTE" in request
    hm = settings.llm.hosted_mode
    long_ = hm.disclosure_terms()["sends"]["tier3"]
    short = dict(disclosure_summary(hm)["steps"])["tier3"]
    assert _unnamed(request, _follow_up_kinds(), (long_, short)) == []


async def test_a_title_suggestion_request_carries_only_what_its_dialog_names(sm):
    settings = _hosted_settings("tier2")
    _write_profile(["ZQXTARGET Planner"])
    await _seed_master(sm, bullets=("ZQXBULLET cut the weekly report time.",))
    async with sm() as s:
        s.add(TitleSuggestion(title="ZQXDISMISSED Lead", why="x", evidence=[],
                              status="dismissed", prompt_version="v"))
        opp = Opportunity(track="employment", opp_type="job_posting", title="ZQXPURSUED Analyst")
        s.add(opp)
        await s.flush()
        s.add(Pursuit(opportunity_id=opp.id, track="employment", status="interviewing"))
        await ts.request_title_suggestions(s, "manual", consent={
            "consented_model": settings.llm.tiers["tier2"].model,
            "consented_destination": destination_id(settings, "tier2"),
        })
        await s.commit()
    client = _Client(settings=settings)
    assert await ts.drain_title_suggestions(sm, client, settings) == 1
    request = next(m["content"] for m in client.calls[0]["messages"] if m["role"] == "user")
    assert "ZQXDISMISSED" in request and "interviewing" in request
    assert _unnamed(request, TITLE_KINDS, (_SUGGEST_SENDS,)) == []


def test_the_guard_fails_on_a_kind_the_line_does_not_name():
    request = "Applied ZQXFUNOTE"
    assert _unnamed(request, _follow_up_kinds(), ("the opportunity", "the job")) == [
        "the stage is sent but this line does not name it: the opportunity",
        "the stage is sent but this line does not name it: the job",
        "the next-action note is sent but this line does not name it: the opportunity",
        "the next-action note is sent but this line does not name it: the job",
    ]
    assert _unnamed("ZQXNEW", TITLE_KINDS, ("x",)) == ["zqxnew is sent and belongs to no kind"]
