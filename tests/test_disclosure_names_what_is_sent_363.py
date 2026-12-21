"""The online disclosure names what each step really sends (issue #363).

INVARIANT: nothing is sent online without the confirmed disclosure, including retries and
scheduled work. Before 0.7.9 the Quick screen line did not name the profile it sends, and the
Full review line did not name the job's history, the pay on similar jobs, the source, the link
or the trigger event. 0.7.9 names them, so an acceptance given under the 0.7.8 wording no longer
covers a Quick screen or Full review send: that work waits in the queue, unsent and not dropped,
until the person accepts the new wording, and then it runs.

The guard: each step's request is captured through the code that sends it (the worker's drain
for Quick screen and Full review, the preview and confirmed send for a Deeper read), for both
tracks and both kinds of Full review prompt. Every seeded value carries a ZQX marker and belongs
to one kind of data; the test fails when a request carries a kind its step's lines (the long
form the person accepts and the short form on the page) do not name, or a marker no kind owns.

Threat model: guards catch accidents by a future contributor; test code is not a security
boundary. Invented text only; nothing reaches the network (the provider is a mocked route).
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
import respx
from httpx import Response
from sqlalchemy import select, update

from kestrel import paths
from kestrel.config import bind_disclosure, disclosure_summary, get_settings
from kestrel.db.models import (
    CompObservation,
    Opportunity,
    Org,
    Quarantine,
    Setting,
    Source,
    Task,
)
from kestrel.llm.client import LLMClient
from kestrel.pipeline.tier1 import handle_t1
from kestrel.pipeline.tier2 import handle_t2
from kestrel.pipeline.tier3 import build_escalation_preview, transmit_escalation
from kestrel.pipeline.worker import TierStats, Worker
from kestrel.queue.queue import TaskQueue, release_holds
from tests.pipeline_fakes import _p1, _p2, _p2c

_OR_CHAT = "https://openrouter.ai/api/v1/chat/completions"
_ACK = "2026-10-12T10:00:00+00:00"

# The acknowledgement record 0.7.8 wrote (default install), written out: what an upgraded
# person ticked. It must not cover a 0.7.9 Quick screen or Full review send.
TERMS_078 = {
    "provider_reads": (
        "Online models will periodically check the model list and your balance "
        "with your provider. Nothing else is sent."
    ),
    "sends": {
        "docsel": "your resume variant texts and the opportunity summary",
        "frontier": "the Tier 2 prompt for one opportunity, only after you preview and confirm it",
        "tier1": "title, organization, location, and the first 1200 tokens of the description",
        "tier2": (
            "the description slice (up to 16000 tokens in hosted mode), the organization context "
            "Kestrel has gathered, your confirmed labels used as examples, your full profile, "
            "lines from your current resume (your skills groups and up to 20 of your bullets, as "
            "you wrote them), and the corrections you made to how Kestrel read a requirement, "
            "with their notes; and, only when you click Assess on Profile > Documents or Suggest "
            "again on Profile, your resume text"
        ),
        "tier3": (
            "the opportunity, the research gathered on it, and your profile, for cover "
            "letters, engagement outlines, research summaries, contact finding and "
            "negotiation prep"
        ),
        "trigger": (
            "the public filing or feed item being classified for the consulting track "
            "(SEC EDGAR, RSS, PE portfolio pages)"
        ),
    },
    "tier1_head_tokens": 1200,
    "tier2_ceiling_tokens": 16000,
}

PROFILE = """
employment:
  track: employment
  first_name: "ZQXFIRST"
  last_name: "ZQXLAST"
  email: "zqxemail@example.invalid"
  phone: "+1-555-0100"
  location: "ZQXHOMETOWN"
  headline: "ZQXHEADLINE night editor"
  work_auth: "ZQXWORKAUTH"
  requires_sponsorship: false
  narrative: "ZQXNARRATIVE"
  must_have: ["ZQXMUSTHAVE"]
  must_avoid: ["ZQXMUSTAVOID"]
  proof_points:
    - key: k1
      claim: "ZQXPROOF"
      evidence: "ZQXEVIDENCE"
      metric: "1"
  employment_terms:
    target_titles: ["ZQXTARGETTITLE"]
    anti_titles: ["ZQXANTITITLE"]
    seniority_floor: "ZQXLEVEL"
    comp_floor_usd: 123457
    comp_target_usd: 234568
    work_modes: ["ZQXWORKMODE"]
  geo_rules: &geo
    remote_ok: true
    remote_country_allowlist: [US]
    onsite_states: []
    onsite_metros: ["ZQXMETRO"]
    relocation_acceptable: true
consulting:
  track: consulting
  first_name: "ZQXFIRST"
  last_name: "ZQXLAST"
  email: "zqxemail@example.invalid"
  location: "ZQXHOMETOWN"
  headline: "ZQXCHEADLINE practice"
  work_auth: "ZQXCWORKAUTH"
  requires_sponsorship: false
  narrative: "ZQXCNARRATIVE"
  must_have: ["ZQXCMUSTHAVE"]
  must_avoid: ["ZQXCMUSTAVOID"]
  proof_points:
    - key: c1
      claim: "ZQXCPROOF"
      evidence: "ZQXCEVIDENCE"
      metric: "1"
  consulting_terms:
    day_rate_floor: 1357
    day_rate_target: 2468
    min_engagement_days: 37
    service_lines: ["ZQXSERVICELINE"]
    target_org_size: ["ZQXORGSIZE"]
    target_sectors: ["ZQXTARGETSECTOR"]
    excluded_sectors: ["ZQXEXCLSECTOR"]
  geo_rules: *geo
"""

# Each kind of data a request can carry: what marks it in the request, and the words that name
# it in the long line (any one) and in the short line (any one). A value that belongs to no kind
# fails the test, so a field a prompt starts sending is classified, and disclosed, first.
KINDS: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "the job's title": (("ZQXJOBTITLE", "ZQXCTITLE"), ("title",), ("title",)),
    "the organization's name": (("ZQXORG Ltd",), ("organization",), ("company",)),
    "the job's location": (("ZQXJOBLOCATION", "ZQXCLOCATION"), ("location",), ("location",)),
    "the employment type": (("ZQXEMPTYPE",), ("employment type",), ("type",)),
    "the posted pay": (("$111,111",), ("posted pay",), ("pay",)),
    "the posted date": (("2026-12-01",), ("posted date",), ("posted date",)),
    "the description": (("ZQXDESCRIPTION", "ZQXCDESCRIPTION"), ("description",), ("description",)),
    "your profile": (
        (
            "ZQXHEADLINE",
            "ZQXLEVEL",
            "ZQXTARGETTITLE",
            "ZQXANTITITLE",
            "ZQXWORKMODE",
            "ZQXWORKAUTH",
            "ZQXMUSTHAVE",
            "ZQXMUSTAVOID",
            "ZQXMETRO",
            "ZQXHOMETOWN",
            "ZQXNARRATIVE",
            "ZQXPROOF",
            "ZQXEVIDENCE",
            "ZQXCHEADLINE",
            "ZQXCWORKAUTH",
            "ZQXCMUSTHAVE",
            "ZQXCMUSTAVOID",
            "ZQXCNARRATIVE",
            "ZQXCPROOF",
            "ZQXCEVIDENCE",
            "ZQXSERVICELINE",
            "ZQXORGSIZE",
            "ZQXTARGETSECTOR",
            "ZQXEXCLSECTOR",
            "$1,357",
            "37 days",
            "$123,457",
            "$234,568",
        ),
        ("profile",),
        ("profile",),
    ),
    "the organization's details": (
        ("ZQXORGSECTOR", "ZQXSIZEBAND", "ZQXOWNERSHIP"),
        ("sector", "organization context"),
        ("sector", "gathered about the company"),
    ),
    "signals on the organization": (
        ("ZQXSIGCAT", "ZQXSIGSTATEMENT", "zqxsigurl"),
        ("signals", "organization context"),
        ("signals", "gathered about the company"),
    ),
    "the trigger event": (
        ("ZQXEVENTTYPE", "ZQXEVIDENCEQUOTE", "ZQXIMPLIEDNEED", "zqxtrigurl", "2026-12-02"),
        ("trigger event",),
        ("trigger event",),
    ),
    "the job's history in Kestrel": (
        ("Times seen across distinct scrapes", "Ghost score:", "2026-11-03", "2026-11-29"),
        ("ghost score",),
        ("ghost score",),
    ),
    "pay on similar jobs": (("observed corpus",), ("similar jobs",), ("similar jobs",)),
    "the source's name": (("ZQXSOURCE", "ZQXCSOURCE"), ("source",), ("source",)),
    "the job's link": (("zqxurl", "zqxcurl"), ("link",), ("link",)),
}
# Never sent by any of these steps (the general card says so).
NEVER = ("ZQXFIRST", "ZQXLAST", "zqxemail", "+1-555-0100")
_MARKER = re.compile(r"(?i)zqx[a-z]+")


def _settings(terms: dict | None = None, *, version: str | None = None):
    s = get_settings()
    if version is not None:
        s.scoring.evaluate_version = version
        bind_disclosure(s)
    for t in ("tier1", "tier2"):
        s.llm.tiers[t].backend = "frontier"
        s.llm.tiers[t].model = "vendor/invented-model:free"
    s.llm.hosted_mode.enabled = True
    s.llm.hosted_mode.acknowledged_at = _ACK
    s.llm.hosted_mode.acknowledged_terms = (
        terms if terms is not None else s.llm.hosted_mode.disclosure_terms()
    )
    return s


async def _write_consent(sm, settings) -> None:
    """The consent rows as the store holds them (the worker re-reads them before a send)."""
    hm = settings.llm.hosted_mode
    async with sm() as s:
        for key, value in (
            ("llm.hosted_mode.enabled", True),
            ("llm.hosted_mode.acknowledged_at", hm.acknowledged_at),
            ("llm.hosted_mode.acknowledged_terms", hm.acknowledged_terms),
        ):
            await s.merge(Setting(key=key, value=value))
        await s.commit()


async def _seed(sm, stage: str) -> tuple[int, int]:
    """One employment job and one consulting trigger at `stage`, with every value marked."""
    async with sm() as s:
        s.add(Setting(key="confidential_mode", value=False))
        src_e = Source(track="employment", kind="greenhouse", name="ZQXSOURCE", enabled=True)
        src_c = Source(track="consulting", kind="edgar", name="ZQXCSOURCE", enabled=True)
        org = Org(
            name="ZQXORG Ltd",
            normalized_name="zqxorg ltd",
            sector="ZQXORGSECTOR",
            size_band="ZQXSIZEBAND",
            ownership="ZQXOWNERSHIP",
            signals=[
                {
                    "category": "ZQXSIGCAT",
                    "statement": "ZQXSIGSTATEMENT",
                    "date": "2026-11-01",
                    "url": "https://zqxsigurl.invalid/a",
                }
            ],
        )
        s.add_all([src_e, src_c, org])
        await s.flush()
        job = Opportunity(
            track="employment",
            opp_type="job_posting",
            source_id=src_e.id,
            org_id=org.id,
            org_name="ZQXORG Ltd",
            title="ZQXJOBTITLE",
            url="https://zqxurl.invalid/1",
            location_raw="ZQXJOBLOCATION",
            remote_type="hybrid",
            employment_type="ZQXEMPTYPE",
            comp_min=111111,
            comp_max=122222,
            date_posted="2026-12-01",
            first_seen_at="2026-11-03T00:00:00+00:00",
            last_seen_at="2026-11-29T00:00:00+00:00",
            description_md="ZQXDESCRIPTION " + "Details follow. " * 40,
            stage=stage,
            version=3,
            seen_count=7,
            ghost_score=0.42,
            pre_score=0.5,
        )
        trig = Opportunity(
            track="consulting",
            opp_type="trigger",
            source_id=src_c.id,
            org_id=org.id,
            org_name="ZQXORG Ltd",
            title="ZQXCTITLE",
            url="https://zqxcurl.invalid/2",
            location_raw="ZQXCLOCATION",
            event_date="2026-12-02",
            trigger_data={
                "event_type": "ZQXEVENTTYPE",
                "evidence_quote": "ZQXEVIDENCEQUOTE",
                "implied_need": "ZQXIMPLIEDNEED",
                "source_url": "https://zqxtrigurl.invalid/f",
            },
            description_md="ZQXCDESCRIPTION " + "Details follow. " * 40,
            stage=stage,
            version=1,
            seen_count=1,
            ghost_score=0.0,
            pre_score=0.5,
        )
        s.add_all([job, trig])
        # Five observations of the job's title, so the pay on similar jobs is stated.
        for i in range(5):
            s.add(
                CompObservation(
                    normalized_title="zqxjobtitle",
                    min=90000 + i,
                    max=100000 + i,
                    source="posted",
                    geo_bucket="unknown",
                )
            )
        await s.commit()
        return job.id, trig.id


def _reply(content: str) -> Response:
    return Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        },
    )


async def _drain(sm, settings, task: str, handler, reply: str) -> tuple[TierStats, list]:
    with respx.mock:
        route = respx.post(_OR_CHAT).mock(return_value=_reply(reply))
        async with httpx.AsyncClient() as http:
            worker = Worker(sm, LLMClient(settings, http=http), settings)
            stats = TierStats()
            await worker.drain_tier(task, 1, handler, stats)
    return stats, [json.loads(c.request.content) for c in route.calls]


def _first_user(body: dict) -> str:
    """The request's operator content: the first user message (a repair adds later ones)."""
    return next(m["content"] for m in body["messages"] if m["role"] == "user")


def _lines(settings, step: str) -> tuple[str, str]:
    """The long line (the accepted record) and the short line (the page) for `step`."""
    hm = settings.llm.hosted_mode
    long_ = hm.disclosure_terms()["sends"][step]
    short = dict(disclosure_summary(hm)["steps"])[step]
    return long_, short


def _undisclosed(request: str, long_: str, short: str) -> list[str]:
    """Every kind `request` carries that a line does not name, and every marker no kind owns."""
    missing: list[str] = []
    owned = {
        m.lower()
        for marks, _l, _s in KINDS.values()
        for mark in marks
        for m in _MARKER.findall(mark)
    }
    for kind, (marks, long_words, short_words) in KINDS.items():
        # A whole value only: ZQXEVIDENCE (a proof point) is not ZQXEVIDENCEQUOTE (a trigger).
        found = [m for m in marks if re.search(re.escape(m) + r"(?![A-Za-z])", request)]
        if not found:
            continue
        if not any(w in long_ for w in long_words):
            missing.append(f"{kind} ({found[0]}) is sent but the long line does not name it")
        if not any(w in short for w in short_words):
            missing.append(f"{kind} ({found[0]}) is sent but the short line does not name it")
    for mark in sorted({m.lower() for m in _MARKER.findall(request)} - owned):
        missing.append(f"{mark} is sent and belongs to no kind: add it to KINDS")
    missing += [f"{m} is sent and must never be" for m in NEVER if m in request]
    return missing


@pytest.fixture
def _profile(sm, monkeypatch):  # after `sm`, which sets up the isolated data home
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented-0000")
    (paths.config_dir() / "profile.yml").write_text(PROFILE, encoding="utf-8")


# --------------------------------------------------------------------------- the guard (step 3)
@pytest.mark.usefixtures("_profile")
async def test_every_quick_screen_request_carries_only_what_its_lines_name(sm):
    job, trig = await _seed(sm, "t0_pass")
    q = TaskQueue(sm)
    for oid in (job, trig):
        await q.enqueue("t1", {"opportunity_id": oid})
    settings = _settings()
    _stats, bodies = await _drain(sm, settings, "t1", handle_t1, _p1(None))
    requests = {_first_user(b) for b in bodies}
    # Both tracks were sent (a repair repeats a first message, so the set dedupes it).
    assert any("ZQXJOBTITLE" in r for r in requests) and any("ZQXEVENTTYPE" in r for r in requests)
    long_, short = _lines(settings, "tier1")
    for request in requests:
        assert _undisclosed(request, long_, short) == []


@pytest.mark.parametrize("version", ["v3", "v5"])
@pytest.mark.usefixtures("_profile")
async def test_every_full_review_request_carries_only_what_its_lines_name(sm, version):
    job, trig = await _seed(sm, "t1_pass")
    q = TaskQueue(sm)
    for oid in (job, trig):
        await q.enqueue("t2", {"opportunity_id": oid})
    settings = _settings(version=version)
    _stats, bodies = await _drain(sm, settings, "t2", handle_t2, _p2(None))
    requests = {_first_user(b) for b in bodies}
    assert any("ZQXJOBTITLE" in r for r in requests) and any("ZQXEVENTTYPE" in r for r in requests)
    long_, short = _lines(settings, "tier2")
    for request in requests:
        assert _undisclosed(request, long_, short) == []


@pytest.mark.parametrize("version", ["v3", "v5"])
@pytest.mark.usefixtures("_profile")
async def test_every_deeper_read_request_carries_only_what_its_lines_name(sm, version):
    """The Deeper read line refers to the Full review request, so it is held to that line."""
    ids = await _seed(sm, "t2_done")
    settings = _settings(version=version)
    long_ref, short_ref = _lines(settings, "frontier")
    assert "Tier 2 prompt" in long_ref and "Full review request" in short_ref
    long_, short = _lines(settings, "tier2")
    sent = []
    for oid in ids:
        with respx.mock:
            route = respx.post(_OR_CHAT).mock(return_value=_reply(_p2(None)))
            async with httpx.AsyncClient() as http, sm() as s:
                preview = await build_escalation_preview(s, settings, oid)
                assert preview.unavailable is None and not preview.error
                result = await transmit_escalation(
                    s,
                    LLMClient(settings, http=http),
                    settings,
                    oid,
                    confirmation_token=preview.confirmation_token,
                )
            sent += [_first_user(json.loads(c.request.content)) for c in route.calls]
        assert result.sent, result.error
    assert any("ZQXJOBTITLE" in r for r in sent) and any("ZQXEVENTTYPE" in r for r in sent)
    for request in set(sent):
        assert _undisclosed(request, long_, short) == []


@pytest.mark.parametrize(("version", "sent"), [("v3", False), ("v5", True)])
@pytest.mark.usefixtures("_profile")
async def test_the_deeper_read_lines_name_the_resume_lines_only_when_it_sends_them(
    sm, version, sent
):
    """D-PRIV-36304 amendment 2: the Deeper read carries the resume lines (skills groups and
    bullets) under evaluate v4 and v5, so its own lines name them then, and only then."""
    from sqlalchemy import update as sa_update

    from kestrel.db.models import DocMaster
    from tests.test_title_suggestions import _seed_master

    ids = await _seed(sm, "t2_done")
    mid = await _seed_master(sm, bullets=("ZQXRESUMEBULLET ran the night desk.",))
    async with sm() as s:
        await s.execute(sa_update(DocMaster).where(DocMaster.id == mid).values(skill_groups=[
            {"label": "ZQXSKILLGROUP", "items": ["ZQXSKILLITEM"], "default_visible": True}]))
        await s.commit()
    settings = _settings(version=version)
    long_, short = _lines(settings, "frontier")
    requests = []
    with respx.mock:
        route = respx.post(_OR_CHAT).mock(return_value=_reply(_p2(None)))
        async with httpx.AsyncClient() as http, sm() as s:
            preview = await build_escalation_preview(s, settings, ids[0])
            result = await transmit_escalation(
                s, LLMClient(settings, http=http), settings, ids[0],
                confirmation_token=preview.confirmation_token,
            )
        requests = [_first_user(json.loads(c.request.content)) for c in route.calls]
    assert result.sent, result.error
    carries = any("ZQXRESUMEBULLET" in r and "ZQXSKILLITEM" in r for r in requests)
    assert carries is sent
    assert ("lines from your current resume" in long_) is sent
    assert ("lines from your resume" in short) is sent


def test_the_guard_fails_on_a_kind_the_line_does_not_name():
    """The guard can fail: the 0.7.8 Quick screen line against a request with a profile in it."""
    request = "CANDIDATE\nTargets: ZQXTARGETTITLE\nPOSTING\nTitle: ZQXJOBTITLE\nZQXDESCRIPTION"
    old_long = TERMS_078["sends"]["tier1"]
    old_short = "the job's title, company, location and the start of its description."
    assert _undisclosed(request, old_long, old_short) == [
        "your profile (ZQXTARGETTITLE) is sent but the long line does not name it",
        "your profile (ZQXTARGETTITLE) is sent but the short line does not name it",
    ]
    assert _undisclosed("ZQXNEWFIELD", "title", "title") == [
        "zqxnewfield is sent and belongs to no kind: add it to KINDS"
    ]


# ------------------------------------------------------------------------- the invariant
@pytest.mark.usefixtures("_profile")
async def test_a_078_acceptance_holds_quick_screen_and_full_review_until_accepted_again(sm):
    """Scheduled Quick screen and Full review work, and a retry, queued under a 0.7.8
    acceptance: nothing is sent, nothing is dropped, failed or quarantined, and the roles keep
    their stage. Accepting the 0.7.9 wording lets the same tasks run."""
    job, trig = await _seed(sm, "t0_pass")
    async with sm() as s:
        await s.execute(update(Opportunity).where(Opportunity.id == trig).values(stage="t1_pass"))
        await s.commit()
    q = TaskQueue(sm)
    t1 = await q.enqueue("t1", {"opportunity_id": job})
    t2 = await q.enqueue("t2", {"opportunity_id": trig})
    async with sm() as s:  # the Quick screen task is a retry: one earlier try failed
        await s.execute(
            update(Task)
            .where(Task.id == t1)
            .values(attempts=1, last_error="request error: invented timeout")
        )
        await s.commit()
    old = _settings(TERMS_078)
    await _write_consent(sm, old)

    for task, handler, reply in (("t1", handle_t1, _p1(None)), ("t2", handle_t2, _p2c(None))):
        _stats, bodies = await _drain(sm, old, task, handler, reply)
        assert bodies == [], f"{task} was sent under the 0.7.8 acceptance"

    async with sm() as s:
        tasks = {t.id: t for t in (await s.execute(select(Task))).scalars()}
        stages = {o.id: o.stage for o in (await s.execute(select(Opportunity))).scalars()}
        quarantined = (await s.execute(select(Quarantine))).scalars().all()
    assert {tasks[t1].status, tasks[t2].status} == {"pending"}
    assert tasks[t1].attempts <= 1 and tasks[t2].attempts == 0
    assert stages == {job: "t0_pass", trig: "t1_pass"}
    assert quarantined == []

    assert await release_holds(sm, old) == 0  # the worker's per-cycle release keeps them held

    new = _settings()  # the person accepts the 0.7.9 wording
    await _write_consent(sm, new)
    assert await release_holds(sm, new) == 2
    _s1, sent1 = await _drain(sm, new, "t1", handle_t1, _p1(None))
    _s2, sent2 = await _drain(sm, new, "t2", handle_t2, _p2c(None))
    assert sent1 and sent2
    async with sm() as s:
        assert (await s.get(Task, t1)).status == "done"
        assert (await s.get(Task, t2)).status == "done"
