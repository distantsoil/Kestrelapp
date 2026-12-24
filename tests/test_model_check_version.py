"""Model check runs the app's active scoring instructions (D-SCORE-924): Rating and Deeper read
send the prompt Tier 2 uses for the active `scoring.evaluate_version`, rendered byte for byte as
the pipeline renders it, and post-process as the app does. `kestrel bench` keeps its v3 baseline.
From v4 on the prompt carries lines from the resume, so an online send happens only when the
confirmation named them. Offline: fake model clients and scripted runners, invented text only."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from kestrel.bench import check, harness
from kestrel.config import bind_disclosure, load_settings
from kestrel.db.models import Label, Opportunity, Task
from kestrel.pipeline import resume_digest as rd
from kestrel.pipeline import scoring
from kestrel.pipeline._shared import prompt_spec
from kestrel.pipeline.context import build_tier2_values, render_user
from kestrel.pipeline.profile import load_profile
from kestrel.pipeline.tier2 import evaluate_versions
from tests.test_bench import (
    GOOD_MODEL,
    FakeBenchClient,
    _consulting_rows,
    _employment_rows,
    _write_goldset,
)

DIGEST = "Lines from a resume\n- Ran a fictional lantern workshop for twelve apprentices"


def _settings(version: str):
    s = load_settings()
    s.scoring.evaluate_version = version
    bind_disclosure(s)
    s.llm.tiers["tier1"] = s.llm.tiers["tier1"].model_copy(update={"model": "cur-quick"})
    s.llm.tiers["tier2"] = s.llm.tiers["tier2"].model_copy(update={"model": "cur-rate"})
    s.llm.tiers["tier3"] = s.llm.tiers["tier3"].model_copy(update={"model": "cur-deep"})
    return s


@pytest.fixture
def digests(monkeypatch):
    async def fake(session, track, profile_block):
        return f"{DIGEST} ({track})"

    monkeypatch.setattr(rd, "resume_digest", fake)


def _pipeline_messages(settings, track: str, entry, digest: str) -> list[dict]:
    """What Tier 2 sends for this role: its own prompt for the active version, rendered by the
    pipeline's own functions."""
    spec = prompt_spec(evaluate_versions(settings)[track])
    values = build_tier2_values(
        opp=harness._synthetic_opportunity(entry),
        org=None,
        profile=load_profile(track),
        source_name="bench-harness",
        max_jd_tokens=settings.pipeline.max_jd_tokens,
        few_shot="",
        comp_intel=None,
        resume_digest=digest,
    )
    user = render_user(
        spec.user,
        values,
        trigger_event=False,
        posted=True,
        org_signals="(no accumulated signals on this organization yet)",
    )
    return [{"role": "system", "content": spec.system}, {"role": "user", "content": user}]


@pytest.mark.parametrize("version", ["v3", "v4", "v5"])
@pytest.mark.parametrize("step", ["rating", "deeper_read"])
async def test_a_check_sends_the_pipelines_prompt_bytes_for_the_active_version(
    sm, tmp_path, digests, version, step
):
    settings = _settings(version)
    _write_goldset(tmp_path, "employment", _employment_rows())
    _write_goldset(tmp_path, "consulting", _consulting_rows())
    sent: list[list[dict]] = []

    class Client(FakeBenchClient):
        async def complete(self, *, tier, messages, **kw):
            if not any(m.get("role") == "assistant" for m in messages):  # first attempts only
                sent.append([dict(m) for m in messages])
            return await super().complete(tier=tier, messages=messages, **kw)

    token = check._SEND_SM.set(sm)
    try:
        res = await check.default_runner(lambda s: Client(s), gold_dir=tmp_path)(
            step, GOOD_MODEL, settings
        )
    finally:
        check._SEND_SM.reset(token)
    expected = []
    for track in ("employment", "consulting"):
        digest = f"{DIGEST} ({track})"
        for entry in harness.load_goldset(track, gold_dir=tmp_path):
            expected.append(_pipeline_messages(settings, track, entry, digest))
    key = lambda ms: (ms[0]["content"], ms[1]["content"])  # noqa: E731
    assert sorted(map(key, sent)) == sorted(map(key, expected))
    assert res.n == len(expected)
    placed = [DIGEST in ms[1]["content"] for ms in sent]
    assert all(placed) if version in ("v4", "v5") else not any(placed)


async def test_a_check_post_processes_as_the_app_and_kestrel_bench_keeps_its_baseline(
    sm, tmp_path, monkeypatch
):
    """The app always checks blockers; only `kestrel bench`'s v3 comparison does not
    (D-SCORE-29). A check run while the app scores with v3 is the app's v3."""
    settings = _settings("v3")
    _write_goldset(tmp_path, "employment", _employment_rows())
    _write_goldset(tmp_path, "consulting", _consulting_rows())
    seen: list[bool] = []
    real = scoring.post_process

    def spy(**kw):
        seen.append(kw["check"])
        return real(**kw)

    monkeypatch.setattr(scoring, "post_process", spy)
    token = check._SEND_SM.set(sm)
    try:
        await check.default_runner(lambda s: FakeBenchClient(s), gold_dir=tmp_path)(
            "rating", GOOD_MODEL, settings
        )
    finally:
        check._SEND_SM.reset(token)
    assert seen and all(seen)
    seen.clear()
    report = await harness.run_bench(
        settings=settings, models=[GOOD_MODEL], make_client=FakeBenchClient, gold_dir=tmp_path
    )
    baseline = set(harness.DEFAULT_PROMPT_VERSION.values())
    assert {v.prompt_version for v in report.variants} == baseline
    assert seen and not any(seen)


# ------------------------------------------------------------------ consent: what goes online
ONLINE = {
    "rating": [{"model": "web-model", "backend": "hosted"}],
    "deeper_read": [{"model": "web-model", "backend": "hosted"}],
}


def _online(settings):
    s = settings.model_copy(deep=True)
    s.llm.backends["hosted"] = s.llm.backends["local"].model_copy(update={"external": True})
    s.confidential_mode = False
    hmode = s.llm.hosted_mode
    hmode.enabled = True
    hmode.acknowledged_at = "2026-01-01T00:00:00+00:00"
    hmode.acknowledged_terms = hmode.disclosure_terms()
    return s


async def _queued_task(sm, settings, monkeypatch) -> Task:
    monkeypatch.setattr(check, "online_refusal", lambda *a, **k: None)  # gates have own tests
    async with sm() as s:
        for i in range(check.MIN_RATINGS):
            o = Opportunity(track="employment", opp_type="posting", title=f"t{i}")
            s.add(o)
            await s.flush()
            s.add(Label(opportunity_id=o.id, track="employment", verdict="apply", score=4.0))
        await s.commit()
    steps = ["rating", "deeper_read"]
    async with sm() as s:
        got = await check.queue_check(
            s,
            settings=settings,
            steps=steps,
            online=ONLINE,
            online_approval=check.approval_for_candidates(settings, steps, None, ONLINE),
            # What the card shows for Deeper read, posted with the tick (D-PRIV-36803 addendum).
            deeper_read_shown=check.deeper_read_sends(settings),
            # And for Rating (D-PRIV-36804).
            rating_shown=check.rating_sends(settings),
        )
    assert got.queued, got.message
    async with sm() as s:
        return (await s.execute(select(Task).where(Task.type == "bench"))).scalar_one()


class Runner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    async def __call__(self, step, model, settings, backend=None):
        self.calls.append((step, model, backend))
        return check.StepResult(
            step, model, backend == "hosted", 20, 0.8, 10.0, 1.0, backend=backend or "local"
        )


def _held(out) -> dict[tuple[str, str], str]:
    return {(h["step"], h["model"]): h["reason"] for h in out.check["held"]}


async def test_resume_lines_go_online_only_for_a_confirmed_rating(sm, monkeypatch):
    """Active v5, confirmed under v5: online Rating sends (its line names the resume lines); an
    online Deeper read is held, because its line does not name them yet. Local models run."""
    settings = _online(_settings("v5"))
    task = await _queued_task(sm, settings, monkeypatch)
    assert task.payload["rating_lines_confirmed"] is True
    run = Runner()
    out = await check.run_check(sm, task, settings, run, [])
    assert out.status == "done"
    assert ("rating", "web-model", "hosted") in run.calls
    assert ("deeper_read", "web-model", "hosted") not in run.calls
    assert ("deeper_read", "cur-deep", None) in run.calls
    assert _held(out) == {("Deeper read", "web-model"): check.DEEPER_READ_RESUME_HELD}


async def test_a_switch_to_resume_lines_after_confirming_sends_nothing_online_even_on_retry(
    sm, monkeypatch
):
    """Confirmed while the app scored with v3 (the Rating line named no resume lines), run after
    the switch to v5: no online send, on the first lease or on a retry of the same task."""
    task = await _queued_task(sm, _online(_settings("v3")), monkeypatch)
    assert task.payload["rating_lines_confirmed"] is False
    now = _online(_settings("v5"))
    for _ in range(2):  # the first lease, then a retry of the same row with nothing kept
        async with sm() as s:  # leased again, as the queue hands a retried task back
            row = await s.get(Task, task.id)
            row.status = "leased"
            row.payload = {**row.payload, "results": [], "held": []}
            await s.commit()
        run = Runner()
        out = await check.run_check(sm, task, now, run, [])
        assert out.status == "done"
        assert not [c for c in run.calls if c[2] == "hosted"]
        assert {("rating", "cur-rate", None), ("deeper_read", "cur-deep", None)} <= set(run.calls)
        assert _held(out) == {
            ("Rating", "web-model"): check.RESUME_LINES_UNCONFIRMED,
            ("Deeper read", "web-model"): check.DEEPER_READ_RESUME_HELD,
        }


async def test_without_resume_lines_online_candidates_send_as_before(sm, monkeypatch):
    settings = _online(_settings("v3"))
    task = await _queued_task(sm, settings, monkeypatch)
    run = Runner()
    out = await check.run_check(sm, task, settings, run, [])
    assert {("rating", "web-model", "hosted"), ("deeper_read", "web-model", "hosted")} <= set(
        run.calls
    )
    assert not out.check["held"]
