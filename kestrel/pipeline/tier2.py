"""Tier 2 — deep evaluation (SPEC.md 6.3, 7). P2 for employment, P2C for consulting. Workhorse
model, few-shot from the operator's own confirmed labels, full description truncated to
max_jd_tokens, and the comp corpus and ghost history passed as explicit input.

After the model responds, the SYSTEM (never the model) post-processes: weighted score, needs_review
divergence flag, blocker and legitimacy overrides, threshold-derived verdict stored beside the
model's own (SPEC.md 7.3). For consulting, the top-level `legitimacy` is authoritative and
`blocks.g_risk` is narrative detail, and every situation fact and identified buyer is written back
to the org as accumulated signals so the next opportunity there starts warmer (PROMPTS.md P2C)."""

from __future__ import annotations

import re

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kestrel.config import Settings
from kestrel.db.base import utcnow_iso
from kestrel.db.models import (
    Evaluation,
    Label,
    Opportunity,
    OpportunityEmbedding,
    Org,
    Source,
)
from kestrel.llm.client import LLMClient
from kestrel.llm.embeddings import current_model, from_bytes
from kestrel.llm.fewshot import FewShotExample, select_few_shot
from kestrel.llm.guard import run_prompt
from kestrel.pipeline import scoring
from kestrel.pipeline._shared import (
    HandlerOutcome,
    jd_budget,
    make_quarantine_hook,
    plan_hosted_send,
    prompt_spec,
    record_refusal,
    rescore_failure_prefix,
)
from kestrel.pipeline.context import (
    build_tier2_values,
    comp_intel_summary,
    normalize_description,
    org_signals_lines,
    render_user,
)
from kestrel.queue.rescore import past_tier1
from kestrel.web.fit import EMPTY_POSTING_STAGE_REASON

log = structlog.get_logger()

# A posting body under this many words (after normalize_description) is a stub, not a posting: a
# real one runs to hundreds, and even a terse one lists duties and requirements in 40+ words.
# Scoring a stub made the model report an "empty posting" blocker (issue #66).
MIN_DESCRIPTION_WORDS = 40
# Scripts written without spaces between words: counted by characters, not words.
MIN_DESCRIPTION_CHARS = 120
_UNSPACED = re.compile(
    "[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff"
    "\uf900-\ufaff]"
)
# Only a scraped job or contract posting is judged by its body. A pasted page, an RFP, a referral
# or a trigger event carries its evidence elsewhere (or the operator chose to score it).
_POSTING_TYPES = ("job_posting", "contract_posting")


def is_stub_posting(opp, source=None) -> bool:
    """True for a scraped posting with next to no body (issue #66). Exempt: a manual paste, any
    non-posting type, and a role with trigger_data or an event date."""
    if opp.trigger_data or opp.event_date or opp.opp_type not in _POSTING_TYPES:
        return False
    if source is not None and source.kind == "manual":
        return False
    text = normalize_description(opp.description_md)
    flat = "".join(text.split())
    if len(_UNSPACED.findall(flat)) * 2 > len(flat):
        return len(flat) < MIN_DESCRIPTION_CHARS
    return len(text.split()) < MIN_DESCRIPTION_WORDS

# v3 adds the operator's stated facts (OPERATOR_CORRECTIONS, D-LEARN-3, D-SCORE-1); v4 the plain
# floor/target and location lines, the resume digest, the blocker rule and worth_checking (issue
# #208, D-SCORE-24). Every score stored under an older version then shows "Scored with older
# scoring instructions" (pipeline_view.warning_text).
_VERSION = {"employment": "evaluate/v3", "consulting": "evaluate_consulting/v3"}
_VERSION_V4 = {"employment": "evaluate/v4", "consulting": "evaluate_consulting/v4"}
_VERSION_V5 = {"employment": "evaluate/v5", "consulting": "evaluate_consulting/v5"}


def evaluate_versions(settings: Settings) -> dict[str, str]:
    """The Tier 2 and Tier 3 prompt per track: v4 unless the internal setting
    `scoring.evaluate_version` is v3 (D-SCORE-29, D-SCORE-32). One place, so Tier 2, the deeper
    read and the staleness check agree."""
    scoring_cfg = getattr(settings, "scoring", None)
    version = getattr(scoring_cfg, "evaluate_version", "v5")
    return {"v3": _VERSION, "v4": _VERSION_V4}.get(version, _VERSION_V5)


async def _gather_few_shot(
    session: AsyncSession, opp: Opportunity, settings: Settings
) -> tuple[list[FewShotExample], list[int]]:
    """Build few-shot candidates from the operator's own labels for this track, ranked+diversified
    by select_few_shot and gated at settings.learning.min_labels_for_few_shot (zero-shot below).
    Returns ([], []) when the query opportunity has no embedding to rank against. Only vectors
    from the current embed model are compared (D-EMBED-4): another model's are another space."""
    model = current_model(settings)
    query = await session.get(OpportunityEmbedding, opp.id)
    if query is None or query.model != model:
        return [], []
    rows = (
        await session.execute(
            select(Label, OpportunityEmbedding, Opportunity.title, Opportunity.org_name)
            .join(OpportunityEmbedding, OpportunityEmbedding.opportunity_id == Label.opportunity_id)
            .join(Opportunity, Opportunity.id == Label.opportunity_id)
            .where(
                Label.track == opp.track,
                Label.opportunity_id != opp.id,
                OpportunityEmbedding.model == model,
            )
            .order_by(Label.id.desc())
        )
    ).all()
    examples: list[FewShotExample] = []
    seen: set[int] = set()
    for label, emb, title, org_name in rows:
        # The operator's newest answer per role only: a Quick answer later changed under
        # Detailed must not be shown beside its correction (`labeled_examples` does the same).
        if label.opportunity_id in seen:
            continue
        seen.add(label.opportunity_id)
        # PROMPTS.md FEW_SHOT_EXAMPLES: a one-line summary OF THAT OPPORTUNITY, so an example
        # without reasons (every Quick answer) still says what was rated, never only a score.
        what = " at ".join(x for x in (" ".join((title or "").split()),
                                        " ".join((org_name or "").split())) if x)
        examples.append(FewShotExample(
            id=label.opportunity_id,
            embedding=from_bytes(emb.vector),
            verdict=label.verdict or "unknown",
            holistic=label.score if label.score is not None else 0.0,
            summary=(what or label.rationale or "")[:400],
            rationale=(label.rationale or "")[:200],
        ))
    chosen = select_few_shot(
        from_bytes(query.vector),
        examples,
        k=settings.learning.few_shot_k,
        # Switched off in Settings > Scoring and learning: no floor is ever reached.
        min_labels=(
            settings.learning.min_labels_for_few_shot
            if settings.learning.use_examples else 10**9
        ),
    )
    return chosen, [ex.id for ex in chosen]


def _dimension_scores(dimensions) -> dict[str, float]:
    return {name: getattr(dimensions, name).score for name in type(dimensions).model_fields}


def _writeback_org_signals(org: Org | None, value, opp: Opportunity) -> None:
    """P2C: append each stated situation fact and identified buyer to org.signals, DEDUPED against
    what is already there so re-evaluating the same organization does not inflate the signal count
    (which feeds the consulting Tier 0 `multi_signal` bonus). Reassigns the list so the JSON column
    is marked dirty (the mapping is not a MutableList)."""
    if org is None:
        return
    now = utcnow_iso()
    existing = org.signals or []
    seen = {
        (s.get("category"), s.get("statement"))
        for s in existing
        if isinstance(s, dict)
    }
    candidates: list[tuple[str, str]] = []
    stated = (value.blocks.a_situation.stated or "").strip()
    if stated:
        candidates.append(("situation", stated))
    buyers = value.blocks.c_buyers
    for name in filter(None, [buyers.economic_buyer, *buyers.influencers]):
        candidates.append(("buyer", name))

    new = [
        {"category": cat, "statement": stmt, "observed_at": now,
         "source": "p2c_eval", "opportunity_id": opp.id}
        for cat, stmt in candidates
        if (cat, stmt) not in seen
    ]
    if new:
        org.signals = existing + new


# The share of a local tier's window kept free for the gap between cl100k (what every allowance
# is counted in) and the local model's own tokenizer (D-LLM-63).
TOKENIZER_MARGIN = 0.03


# D-SCORE-20: why a role was not scored when its prompt cannot fit the local model's window.
PROMPT_OVER_BUDGET = (
    "Not scored: your profile and notes leave no room for this posting in the local model's "
    "context window. Shorten your profile, or choose a model with a larger window, then retry."
)


def _local_overflow(settings: Settings, tier: str, messages: list[dict]) -> int:
    """How many cl100k tokens the prompt is over what the local window holds with the tokenizer
    margin kept free: the window preflight requires for the tier (`doctor.required_num_ctx`),
    less the reply budget, the template overhead and TOKENIZER_MARGIN of it. 0 when it fits."""
    from kestrel.doctor import required_num_ctx
    from kestrel.ingest.tokens import count_tokens

    window = required_num_ctx(tier, settings)
    reply = settings.llm.tiers[tier].max_tokens or 512
    room = window - reply - 200 - int(window * TOKENIZER_MARGIN)
    used = sum(count_tokens(m["content"]) for m in messages)
    return max(0, used - room)


def _corrections_changed(
    settings: Settings, client: LLMClient, tier: str, corrections: list, confirmed: str,
    hidden: bool,
) -> bool:
    """True when this call goes online (under the task's settings or the client's) and the lines
    it would send differ from the confirmed ones (D-SCORE-3), counting whether the current
    employer is hidden in them (`hidden`: the send's own map, D-PRIV-673)."""
    from kestrel.learning.correction_lines import bound_digest
    from kestrel.llm.consent import tier_goes_online
    from kestrel.pipeline.context import operator_correction_lines

    client_settings = getattr(client, "settings", settings)
    online = tier_goes_online(settings, tier) or (
        isinstance(client_settings, Settings) and tier_goes_online(client_settings, tier)
    )
    lines = operator_correction_lines(corrections)
    return online and bound_digest(lines, hidden and bool(lines)) != confirmed


async def handle_t2(
    sessionmaker: async_sessionmaker[AsyncSession],
    client: LLMClient,
    settings: Settings,
    *,
    opportunity_id: int,
    profiles: dict,
    changed: bool = False,
    rescore: bool = False,
    requested_at: str | None = None,
    task_id: int | None = None,
    score_stub: bool = False,
    requested: bool = False,
    corrections_digest: str | None = None,
) -> HandlerOutcome:
    """`corrections_digest` is the digest of the correction lines the operator confirmed for an
    online send (D-SCORE-3). When the call goes online and the lines it would carry now differ,
    nothing is sent: the outcome is "held" and the worker holds the task for a new confirmation.

    `requested` marks a task the operator asked for: when it ends without a score because
    the posting is empty, a note says so (kestrel.services.score_again_notice), never silence.

    `score_stub` is the operator's explicit Score again: a posting with next to no
    description is scored anyway (D-SRC-18); an automatic path never sets it.

    `rescore` marks a score-again task (D-UI-50): the role is evaluated again whatever its
    stage, a NEW Evaluation row is written beside the old ones, and a role already scored keeps
    its stage (and its earlier evaluation) when the new attempt quarantines. `requested_at` is
    when it was asked for: an evaluation made since then means a re-leased task already did the
    work (hard rule 5), so it skips. `task_id` is the score-again task's id: a failure that keeps
    the stage marks its quarantine row with it (_shared.rescore_failure_prefix), so Failed scoring
    shows it as "Score again failed" and Try again re-queues that same task's payload."""
    async with sessionmaker() as session:
        opp = await session.get(Opportunity, opportunity_id)
        if opp is None:
            return HandlerOutcome("skip", 2, error="opportunity missing")
        already_scored = opp.stage in ("t2_done", "t3_done")
        # t1_pass is the normal entry. A material re-scrape enqueues a `changed` task to re-evaluate
        # the new content. Both are idempotent (hard rule 5): the normal entry is guarded by stage,
        # the re-eval by content_version, so a re-leased task after a crash (or a duplicate task)
        # that finds a Tier 2 evaluation already made against this exact version skips instead of
        # writing a second evaluation.
        if opp.stage == "t1_pass":
            pass
        elif rescore:
            if requested_at:
                done_since = (
                    await session.execute(
                        select(func.count())
                        .select_from(Evaluation)
                        .where(
                            Evaluation.opportunity_id == opp.id,
                            Evaluation.tier == 2,
                            Evaluation.created_at >= requested_at,
                        )
                    )
                ).scalar_one()
                if done_since:
                    return HandlerOutcome("skip", 2)
        elif changed:
            # A changed posting is scored again only for a role already past Quick sort. One
            # the rules or Quick sort set aside, one not screened yet or one whose scoring
            # failed is never sent to the model from here (issue #250, D-SCORE-910).
            if not past_tier1(opp.stage):
                return HandlerOutcome("skip", 2)
            already = (
                await session.execute(
                    select(func.count())
                    .select_from(Evaluation)
                    .where(
                        Evaluation.opportunity_id == opp.id,
                        Evaluation.tier == 2,
                        Evaluation.content_version == opp.version,
                    )
                )
            ).scalar_one()
            if already:
                return HandlerOutcome("skip", 2)
        else:
            return HandlerOutcome("skip", 2)

        org = await session.get(Org, opp.org_id) if opp.org_id else None
        source = await session.get(Source, opp.source_id) if opp.source_id else None

        # Hard rule 4: uncertainty escalates, never rejects. No JobSpy detail fetch exists and none
        # is built here, so a stub posting is not sent to the model. It is not a failure either: no
        # quarantine row, no Retry. It stays at its stage, visible in Pipeline and on the role page
        # as "Not scored" with the reason (D-UI-225 pattern, fit.hidden_unscored_why). A later
        # re-scrape with a body re-queues Tier 2 (the `changed` task). A role already scored keeps
        # its score and stage. The operator's own Score again (`score_stub`) skips this check.
        if is_stub_posting(opp, source) and not (rescore and score_stub):
            if already_scored:
                log.info("t2_stub_rescrape_kept_score", opportunity_id=opp.id, stage=opp.stage)
                return HandlerOutcome("skip", 2)
            opp.stage = "t1_pass"
            opp.stage_reason = EMPTY_POSTING_STAGE_REASON
            if requested or rescore:
                from kestrel.services.score_again_notice import record_not_scored

                await record_not_scored(session, opp.id)
            await session.commit()
            log.info("t2_empty_posting_not_scored", opportunity_id=opp.id)
            return HandlerOutcome("skip", 2)

        profile = profiles.get(opp.track)
        spec = prompt_spec(evaluate_versions(settings)[opp.track])

        from kestrel.learning.corrections import scoring_corrections
        from kestrel.pipeline.context import few_shot_block, stated_correction_ids

        corrections = await scoring_corrections(session, opp)
        # Hosted mode (SPEC.md 6.4): smaller slice when metered, redact before send, refuse when
        # confidential mode has nothing to redact with. Read before the corrections check: the
        # check compares the hiding this very send applies (`plan.mapping`, decided by
        # `employer_hiding`, the rule the panel showed too, D-PRIV-673). When they differ, as
        # when only the client goes online, the panel promised a hiding this send would not
        # apply, so the task is held, never sent.
        plan = await plan_hosted_send(session, settings, spec.tier, sender=client)
        if corrections_digest is not None and _corrections_changed(
            settings, client, spec.tier, corrections, corrections_digest,
            hidden=bool(plan.mapping),
        ):
            from kestrel.services.online_consent import APPROVAL_HOLD

            log.info("t2_held_corrections_changed", opportunity_id=opp.id)
            return HandlerOutcome("held", 2, error=APPROVAL_HOLD)

        few_shot_examples, few_shot_ids = await _gather_few_shot(session, opp, settings)

        comp_intel = await comp_intel_summary(session, opp)
        # The operator's own resume lines (D-SCORE-25), capped inside the profile allowance so
        # the prompt stays within the tier's window. Redacted with the rest by encode_send.
        from kestrel.pipeline.context import profile_full_v4
        from kestrel.pipeline.resume_digest import resume_digest

        digest = await resume_digest(session, opp.track, profile_full_v4(profile))
        trigger_event = bool(opp.trigger_data or opp.event_date)
        posted = bool(opp.description_md)

        def _messages(max_jd: int) -> list[dict]:
            values = build_tier2_values(
                opp=opp,
                org=org,
                profile=profile,
                source_name=source.name if source else "",
                max_jd_tokens=max_jd,
                few_shot=few_shot_block(few_shot_examples),
                comp_intel=comp_intel,
                # The operator's stated facts (D-LEARN-3). Redacted with the rest of the message
                # by encode_send below when the call goes online.
                corrections=corrections,
                resume_digest=digest,
            )
            user = render_user(
                spec.user,
                values,
                trigger_event=trigger_event,
                posted=posted or not trigger_event,
                org_signals=org_signals_lines(org),
            )
            return [{"role": "system", "content": spec.system}, {"role": "user", "content": user}]

        # Sized by the plan, which counts the client that actually sends (#218, D-PRIV-679):
        # an online send carries the hosted slice the disclosure states, whatever the held
        # settings say.
        max_jd = jd_budget(settings, spec.tier, settings.pipeline.max_jd_tokens,
                           external=plan.external)
        messages = _messages(max_jd)
        over = 0
        if not plan.external:
            over = _local_overflow(settings, spec.tier, messages)
            if over > 0:
                # A prompt at every allowance's cap leaves little room in the local window, and
                # the local model's tokenizer is not cl100k: the description gives way so the
                # whole prompt keeps a tokenizer margin, never cut silently by Ollama (D-LLM-63).
                # The cut comes off what the description actually holds, not its cap: one
                # already under the cap would otherwise not be cut at all (Fable final review).
                # A marker and token boundaries can add a few tokens, so measure again.
                from kestrel.ingest.tokens import count_tokens
                from kestrel.pipeline.context import normalize_description

                log.info("t2_description_trimmed_to_fit", opportunity_id=opp.id, tokens=over)
                cap = min(max_jd, count_tokens(normalize_description(opp.description_md)))
                for _attempt in range(4):
                    cap = max(1, cap - over)
                    messages = _messages(cap)
                    over = _local_overflow(settings, spec.tier, messages)
                    if over <= 0 or cap <= 1:
                        break

        keeps_stage = rescore and already_scored
        mark = rescore_failure_prefix(task_id) if keeps_stage else ""
        if plan.refuse:
            # Hard rule 4: refused, not rejected. The item sits in quarantine with the reason
            # until the operator sets a redaction map or turns confidential mode off.
            record_refusal(
                session, tier=2, opportunity_id=opp.id, model=settings.llm.tiers[spec.tier].model,
                reason=plan.refuse, messages=messages, error_prefix=mark,
            )
            if not keeps_stage:
                opp.stage = "quarantined"
                opp.stage_reason = f"t2 {plan.refuse}"[:500]
            await session.commit()
            return HandlerOutcome("quarantined", 2, quarantined=True, error=plan.refuse)
        if over > 0:
            # D-SCORE-20: a local prompt still over the tier's window with the description cut as
            # far as it goes is never sent: Ollama would cut it silently and the read would be
            # quietly wrong. Hard rule 4: kept for the person, never dropped. The role sits in
            # quarantine with the reason, as a refused send does (attempts 0: nothing was sent),
            # and Retry scores it once the profile is shorter or the model's window is larger.
            log.warning("t2_prompt_over_budget", opportunity_id=opp.id, tokens=over)
            record_refusal(
                session, tier=2, opportunity_id=opp.id, model=settings.llm.tiers[spec.tier].model,
                reason=PROMPT_OVER_BUDGET, messages=messages, error_prefix=mark,
            )
            if not keeps_stage:
                opp.stage = "quarantined"
                opp.stage_reason = f"t2 {PROMPT_OVER_BUDGET}"[:500]
            await session.commit()
            return HandlerOutcome("quarantined", 2, quarantined=True, error=PROMPT_OVER_BUDGET)
        messages, seal = plan.seal(messages)

        hook = make_quarantine_hook(session, tier=2, opportunity_id=opp.id, error_prefix=mark)
        result = await run_prompt(client, spec, messages, on_quarantine=hook, seal=seal)

        if not result.ok and not result.quarantined:
            return HandlerOutcome(
                "error", 2, error=result.error, out_of_credit=result.out_of_credit,
                engine_unreachable=result.engine_unreachable,
            )

        if result.quarantined or result.value is None:
            # Tier 2 is the deepest evaluation: a structural failure quarantines (SPEC.md P2/P2C
            # failure handling). The quarantine row was added by the hook.
            # A score-again of a role already scored keeps its stage: the earlier evaluation
            # still stands and the failed attempt is in quarantine as history.
            if not keeps_stage:
                opp.stage = "quarantined"
                opp.stage_reason = f"t2 quarantine: {result.error}"
            await session.commit()
            return HandlerOutcome("quarantined", 2, quarantined=True, error=result.error)

        value = result.value
        dim_scores = _dimension_scores(value.dimensions)
        blockers = [{"kind": b.kind, "detail": b.detail} for b in value.blockers]
        legitimacy_status = value.legitimacy.status  # top-level is authoritative on both tracks
        work_auth = getattr(value, "work_auth_signal", None)
        requires_sponsorship = bool(getattr(profile, "requires_sponsorship", False))

        post = scoring.post_process(
            track=opp.track,
            dimension_scores=dim_scores,
            holistic=value.holistic,
            model_verdict=value.verdict,
            blockers=blockers,
            legitimacy_status=legitimacy_status,
            work_auth_signal=work_auth,
            requires_sponsorship=requires_sponsorship,
            settings=settings,
            opp=opp,
            profile=profile,
            legitimacy=value.legitimacy.model_dump(),
        )
        if post.verdict_disagreement:
            log.info(
                "verdict_disagreement",
                opportunity_id=opp.id,
                system=post.verdict,
                model=post.verdict_model,
            )

        session.add(
            Evaluation(
                opportunity_id=opp.id,
                tier=2,
                track=opp.track,
                content_version=opp.version,
                model=settings.llm.tiers[spec.tier].model,
                prompt_version=spec.version,
                verdict=post.verdict,
                verdict_model=post.verdict_model,
                score=post.displayed_score,
                weighted_score=post.weighted,
                needs_review=post.needs_review,
                forced_by=post.forced_by,
                dimensions={
                    k: {
                        "score": getattr(value.dimensions, k).score,
                        "why": getattr(value.dimensions, k).why,
                    }
                    for k in dim_scores
                },
                blocks=scoring.blocks_with_notes(value, post.legitimacy_notes),
                blockers=post.blockers,
                legitimacy=post.legitimacy,
                few_shot_ids=few_shot_ids,
                correction_ids=stated_correction_ids(corrections),
                raw_response=result.raw,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                latency_ms=result.latency_ms,
            )
        )
        if opp.track == "consulting":
            _writeback_org_signals(org, value, opp)

        if not (rescore and opp.stage == "t3_done"):  # a score-again keeps the Tier 3 stage
            opp.stage = "t2_done"
        opp.stage_reason = (
            f"t2 {post.verdict} (score {post.displayed_score:.2f}, model {post.verdict_model})"
        )
        from kestrel.learning.corrections import after_evaluation

        await after_evaluation(session, opp.id)  # agrees_now, archive a gone posting note
        await session.commit()
        return HandlerOutcome(
            "t2_done",
            2,
            verdict=post.verdict,
            needs_review=post.needs_review,
            forced=bool(post.forced_by),
        )
