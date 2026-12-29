"""GATE (any environment): 30 fixture opportunities per track through Tiers 0, 1, 2 with a mocked
LLM, asserting stage transitions, rule attribution, weighted-score computation, needs_review
flagging, blocker and legitimacy forcing, quarantine promotion of a failed Tier 1, and that
consulting evaluations write signals back to the org."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from kestrel.config import get_settings
from kestrel.db.base import utcnow_iso
from kestrel.db.models import Evaluation, Opportunity, Org, Quarantine, Run, Source, Task
from kestrel.pipeline.profile import load_profile
from kestrel.pipeline.tier2 import handle_t2
from kestrel.pipeline.worker import Worker
from kestrel.services import tracks
from tests.pipeline_fakes import FakeLLM


@pytest.fixture(autouse=True)
def _both_tracks_on(monkeypatch):
    """These runs score both tracks, so both must be switched on (D-TEST-22). The choice is a
    process-global cache (tracks._cache) that every app startup fills from its own database: an
    earlier test's fresh database leaves ("employment",) behind, a switched-off consulting track
    holds every consulting task (D-UI-68) and the worker scores nothing. Set it here, restored
    after."""
    monkeypatch.setitem(tracks._cache, "value", tracks.BOTH)

_PAD = " " + "Details follow. " * 20  # a real posting body, over the Tier 2 stub floor


# A posting date that is always inside max_posting_age_days, so the stale blocker never
# time-bombs this gate (it did: a hardcoded July date went red on 2026-09-13).
def _recent() -> str:
    return (datetime.now(UTC) - timedelta(days=3)).date().isoformat()

# index -> marker; the rest are plain keep/apply survivors. 30 per track.
_MARKS = {
    22: "LOWCONF", 23: "KILL", 24: "QUAR1", 25: "QUAR2",
    26: "BLOCK", 27: "REJECT", 28: "SUSPECT", 29: "DIVERGE",
}


def _title(i: int, base: str) -> str:
    mark = _MARKS.get(i)
    return f"{base} #{i}" + (f" [{mark}]" if mark else "")


async def _seed(sm) -> tuple[int, int]:
    async with sm() as s:
        emp = Source(track="employment", kind="greenhouse", name="emp", enabled=True)
        con = Source(track="consulting", kind="greenhouse", name="con", enabled=True)
        s.add_all([emp, con])
        await s.flush()
        emp_id, con_id = emp.id, con.id
        for i in range(30):
            s.add(
                Opportunity(
                    track="employment", opp_type="job_posting", source_id=emp_id,
                    title=_title(i, "VP of IT"), comp_max=250000, comp_source="parsed",
                    remote_type="hybrid", state="OH", city="Columbus", location_raw="Columbus, OH",
                    date_posted=_recent(), seen_count=1, ghost_score=0.1, stage="new",
                    description_md="Own IT leadership, budget and vendor accountability, security."
                    + _PAD,
                )
            )
        for i in range(30):
            org = Org(name=f"Beacon {i}", normalized_name=f"beacon {i}", sector="healthcare",
                      ownership="pe_backed", size_band="500-1000", signals=[])
            s.add(org)
            await s.flush()
            s.add(
                Opportunity(
                    track="consulting", opp_type="contract_posting", source_id=con_id,
                    org_id=org.id, title=_title(i, "Fractional CIO"), comp_max=2500,
                    comp_interval="day", comp_source="parsed", remote_type="remote", country="US",
                    location_raw="Remote (US)", seen_count=1, ghost_score=0.1, stage="new",
                    description_md="Interim IT leadership after an acquisition; consolidate."
                    + _PAD,
                )
            )
        await s.commit()
    return emp_id, con_id


async def _by_title(sm) -> dict[str, Opportunity]:
    async with sm() as s:
        return {o.title: o for o in (await s.execute(select(Opportunity))).scalars().all()}


async def _evals(sm, opp_id: int, tier: int) -> list[Evaluation]:
    async with sm() as s:
        return list(
            (
                await s.execute(
                    select(Evaluation).where(
                        Evaluation.opportunity_id == opp_id, Evaluation.tier == tier
                    )
                )
            ).scalars()
        )


@pytest.mark.timeout(240)  # near 60 s on GitHub's Windows computer (D-TEST-40495)
async def test_full_pipeline_both_tracks(sm):
    from kestrel.services.tracks import BOTH, save_enabled

    async with sm() as s:  # a new install is employment-only; this test runs both
        await save_enabled(s, BOTH)
        await s.commit()
    await _seed(sm)
    settings = get_settings()
    worker = Worker(sm, FakeLLM(settings), settings)
    stats = await worker.run()

    assert stats.tier0["pass"] == 60  # every seeded opportunity survives Tier 0
    assert stats.tier1.completed > 0 and stats.tier2.completed > 0

    opps = await _by_title(sm)

    # --- Tier 1 behaviors -----------------------------------------------------------------
    kill = opps["VP of IT #23 [KILL]"]
    assert kill.stage == "t1_reject"
    assert not await _evals(sm, kill.id, 2)  # never reached Tier 2

    lowconf = opps["VP of IT #22 [LOWCONF]"]
    assert lowconf.stage == "t2_done"  # forced keep escalated it
    t1 = (await _evals(sm, lowconf.id, 1))[0]
    assert t1.verdict == "keep" and t1.forced_by == "low_confidence_forced_keep"

    # --- Quarantine promotion (hard rule 4) -----------------------------------------------
    quar1 = opps["VP of IT #24 [QUAR1]"]
    assert quar1.stage == "t2_done"  # promoted past a Tier 1 structural failure
    t1q = (await _evals(sm, quar1.id, 1))[0]
    assert t1q.forced_by == "t1_quarantine_promoted"
    async with sm() as s:
        qrows = (
            await s.execute(select(Quarantine).where(Quarantine.opportunity_id == quar1.id))
        ).scalars().all()
    assert any(q.tier == 1 for q in qrows)

    # --- Tier 2 quarantine terminal -------------------------------------------------------
    quar2 = opps["VP of IT #25 [QUAR2]"]
    assert quar2.stage == "quarantined"
    async with sm() as s:
        q2 = (
            await s.execute(select(Quarantine).where(Quarantine.opportunity_id == quar2.id))
        ).scalars().all()
    assert any(q.tier == 2 for q in q2)

    # --- Tier 2 overrides -----------------------------------------------------------------
    # A model blocker never forces pass on its own (D-SCORE-28): with no profile.yml there is
    # nothing to uphold it, so the read keeps its threshold verdict and the blocker is stored as
    # a Worth checking note with its check. tests/test_blocker_check.py covers the upheld case.
    block = (await _evals(sm, opps["VP of IT #26 [BLOCK]"].id, 2))[0]
    assert block.verdict != "pass" and block.forced_by is None
    assert [(b["kind"], b["check"]) for b in block.blockers] == [("location", "needs_confirming")]

    reject = (await _evals(sm, opps["VP of IT #27 [REJECT]"].id, 2))[0]
    assert reject.verdict == "pass" and "legitimacy_reject" in reject.forced_by

    suspect = (await _evals(sm, opps["VP of IT #28 [SUSPECT]"].id, 2))[0]
    # Round 7 (D-SCORE-31): "suspect" with no signal the data can check upholds no cap, so the
    # stored status is clean and the score stands (the cap itself: tests/test_legitimacy_check).
    assert suspect.score == 4.8 and suspect.legitimacy["status"] == "clean"
    assert suspect.legitimacy["model_status"] == "suspect"

    diverge = (await _evals(sm, opps["VP of IT #29 [DIVERGE]"].id, 2))[0]
    assert diverge.needs_review is True

    # --- weighted-score computation on a clean survivor -----------------------------------
    clean = (await _evals(sm, opps["VP of IT #0"].id, 2))[0]
    assert clean.weighted_score == 4.2  # dims all 4.2, employment weights sum to 1.0
    assert clean.verdict == "apply" and clean.verdict_model == "apply"

    # --- consulting writes situation + buyers back to the org -----------------------------
    con0 = opps["Fractional CIO #0"]
    assert con0.stage == "t2_done"
    async with sm() as s:
        org = await s.get(Org, con0.org_id)
        cats = [sig["category"] for sig in (org.signals or [])]
    assert "situation" in cats and cats.count("buyer") >= 2  # economic_buyer + influencer

    # --- the run recorded per-tier throughput --------------------------------------------
    async with sm() as s:
        run = (await s.execute(select(Run).order_by(Run.id.desc()))).scalars().first()
    assert run.status == "done"
    assert "per_minute" in run.counts["tier1"] and "per_minute" in run.counts["tier2"]


class _RecordingLLM(FakeLLM):
    """Captures every payload per tier so the test can inspect what a hosted tier would send."""

    def __init__(self, settings) -> None:
        super().__init__(settings)
        self.sent: list[tuple[str, str]] = []

    async def complete(self, *, tier, messages, **kw):
        self.sent.append((tier, "\n".join(m.get("content", "") for m in messages)))
        return await super().complete(tier=tier, messages=messages, **kw)


async def test_hosted_tiers_redact_the_employer_in_every_worker_payload(sm):
    """Hosted mode (SPEC 6.4): with Tier 1 and Tier 2 on a hosted backend, confidential mode on,
    and a redaction map, the worker's full run never puts the current employer in any payload,
    and the run still completes end to end (nothing is refused when a map exists)."""
    from kestrel.db.models import DocMaster, DocSection

    await _seed(sm)
    employer = "Beacon 3"  # the org of one consulting opportunity is the operator's employer
    async with sm() as s:
        dm = DocMaster(track="employment", name="resume", doc_kind="resume")
        s.add(dm)
        await s.flush()
        s.add(DocSection(doc_master_id=dm.id, section_kind="role", org_label=employer,
                         org_label_redacted="[Confidential]"))
        await s.commit()
    settings = get_settings()
    settings.confidential_mode = True
    settings.llm.hosted_mode.enabled = True
    settings.llm.hosted_mode.acknowledged_at = "2026-10-12T10:00:00+00:00"
    settings.llm.hosted_mode.acknowledged_terms = settings.llm.hosted_mode.disclosure_terms()
    for tier in ("tier1", "tier2"):
        settings.llm.tiers[tier].backend = "frontier"
        settings.llm.tiers[tier].model = "qwen/qwen3-8b:free"
    fake = _RecordingLLM(settings)
    stats = await Worker(sm, fake, settings).run(track="consulting")

    assert stats.tier1.completed == 30 and stats.tier2.completed > 0
    hosted_payloads = [text for tier, text in fake.sent if tier in ("tier1", "tier2")]
    assert hosted_payloads
    assert all(employer.lower() not in text.lower() for text in hosted_payloads)
    from kestrel.privacy import _LIVE

    assert any(any(c in text for c in _LIVE) for text in hosted_payloads)
    assert (await _by_title(sm))["Fractional CIO #3"].stage == "t2_done"


@pytest.mark.timeout(240)  # near 60 s on GitHub's Windows computer (D-TEST-40495)
async def test_changed_reeval_is_idempotent_on_the_same_version(sm):
    """A `changed` Tier 2 task that finds an evaluation already made against the opportunity's
    current content version must skip, so a re-leased/duplicate task cannot double-evaluate."""
    await _seed(sm)
    settings = get_settings()
    fake = FakeLLM(settings)
    worker = Worker(sm, fake, settings)
    await worker.run(track="consulting")

    con0 = (await _by_title(sm))["Fractional CIO #0"]
    async with sm() as s:
        org_before = await s.get(Org, con0.org_id)
        signals_before = len(org_before.signals or [])
        n_evals_before = len(await _evals(sm, con0.id, 2))

    # Re-deliver the SAME-version changed task twice (simulating a crash/redo and a duplicate).
    profiles = {t: load_profile(t) for t in ("employment", "consulting")}
    for _ in range(2):
        out = await handle_t2(
            sm, fake, settings, opportunity_id=con0.id, profiles=profiles, changed=True
        )
        assert out.action == "skip"

    async with sm() as s:
        org_after = await s.get(Org, con0.org_id)
        assert len(org_after.signals or []) == signals_before  # no signal inflation
    assert len(await _evals(sm, con0.id, 2)) == n_evals_before  # no duplicate evaluation


async def test_resume_does_not_duplicate_or_lose_work(sm):
    """A crash between a handler's commit and its task-completion must resume cleanly: the re-leased
    task sees the advanced stage, skips the model call, and no second Tier 2 task is created."""
    await _seed(sm)
    settings = get_settings()
    worker = Worker(sm, FakeLLM(settings), settings)
    await worker.run(track="employment", limit=5)

    # Every t1/t2 task should be terminal (done); re-running produces no new work and no dup evals.
    async with sm() as s:
        clean = (
            await s.execute(
                select(Opportunity).where(Opportunity.title == "VP of IT #0")
            )
        ).scalar_one()
        before = len(
            (
                await s.execute(select(Evaluation).where(Evaluation.opportunity_id == clean.id))
            ).scalars().all()
        )
    # A second full run over the same data must not re-evaluate the already-finished opportunity.
    worker2 = Worker(sm, FakeLLM(settings), settings)
    await worker2.run(track="employment", limit=5)
    async with sm() as s:
        after = len(
            (
                await s.execute(select(Evaluation).where(Evaluation.opportunity_id == clean.id))
            ).scalars().all()
        )
    assert after == before  # no duplicate evaluation on resume/re-run


async def test_a_long_running_task_keeps_its_lease_renewed(sm, monkeypatch):
    """A scoring task that outlives its lease must be renewed while it runs.

    Without the renewal the lease expires mid-call, `claimable()` reports the row as available,
    and the next worker run reclaims and re-leases it while the first handler is still scoring:
    two handlers write duplicate Evaluations and race on `opp.stage`, so a role one wrote as
    `t1_reject` can lose to a `t1_pass` (hard rule 4). The lease here is deliberately much
    shorter than the task so the expiry is unambiguous, and the renewal is what keeps it held.
    """
    import asyncio

    import kestrel.pipeline.worker as worker_mod
    from kestrel.queue.queue import TaskQueue, claimable

    monkeypatch.setattr(worker_mod, "_RENEW_S", 0.05)
    monkeypatch.setattr(worker_mod, "_TASK_LEASE_S", 2)

    await _seed(sm)
    queue = TaskQueue(sm)
    async with sm() as s:
        opp = (
            await s.execute(select(Opportunity).where(Opportunity.title == "VP of IT #0"))
        ).scalar_one()
        await queue.enqueue("t1", opp.id)
        await s.commit()

    task = await queue.lease("w1", types=["t1"], lease_seconds=1)
    assert task is not None

    beat = asyncio.create_task(worker_mod._renew_lease(queue, task.id, "w1"))
    try:
        # Well past the 1s lease the task was taken with.
        await asyncio.sleep(2.5)
        # Still held by the renewal alone: read straight from the row, before anything else
        # touches it, so no lock retry can stretch the gap (a 1s margin lost that race on the
        # Windows runner).
        async with sm() as s:
            still_leased = (
                await s.execute(
                    select(Task).where(
                        Task.id == task.id,
                        claimable(utcnow_iso()),
                    )
                )
            ).scalar_one_or_none()
        assert still_leased is None, "the task became claimable while its handler was running"
        # The owner's heartbeat still succeeds, and a competing worker cannot claim the task.
        assert await queue.heartbeat(task.id, "w1", lease_seconds=60) is True
        assert await queue.lease("intruder", types=["t1"]) is None
    finally:
        beat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await beat


async def test_a_finished_run_with_deep_reads_queues_the_one_first_run_story_build(sm):
    """D-STORY-700: the run's end asks for the first run's story build once, after its Tier 2
    reads; a second run adds nothing."""
    from kestrel.services import onboarding as ob

    await _seed(sm)
    async with sm() as s:
        assert await ob.mark_first_run_break(s)
        await s.commit()
    settings = get_settings()
    await Worker(sm, FakeLLM(settings), settings).run(track="employment", limit=5)
    await Worker(sm, FakeLLM(settings), settings).run(track="employment", limit=5)
    async with sm() as s:
        builds = (await s.execute(select(Task).where(Task.type == "build_stories"))).scalars().all()
        assert len(builds) == 1
        assert not await ob.first_run_stories_due(s)
