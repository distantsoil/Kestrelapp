"""Read/write helpers behind the review UI and the REST API (both consume these, so the UI is not a
privileged path). Server-side filtering, sorting, and pagination over the pipeline, plus the
override write that is this phase's primary label-capture surface."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, and_, case, cast, func, literal, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer

from kestrel.db.base import iso, utcnow_iso
from kestrel.db.enums import APPLIED_OR_LATER
from kestrel.db.models import (
    Contact,
    DocMaster,
    DocRender,
    Evaluation,
    FrontierTransmission,
    Label,
    Opportunity,
    Org,
    OrgResearch,
    Pursuit,
    Quarantine,
    Run,
    ScrapeRun,
    Setting,
    Source,
    StatusEvent,
    Task,
    VerdictOverride,
)
from kestrel.errors import (
    DETAIL_MARK,
    DURING_SEND_FIELD,
    MODEL_REFUSED,
    PROVIDER_DECLINED_PREFIX,
    refusal_shown,
    refused_send_words,
    shown_failure,
)
from kestrel.research.connections import not_imported_connection
from kestrel.services import run_model
from kestrel.services.hidden_orgs import not_hidden_org_clause, opp_visible_clause
from kestrel.services.role_id_query import parse_role_id, role_id_clause, role_id_found
from kestrel.urls import safe_web_url
from kestrel.web.fit import (
    EMPTY_POSTING_STAGE_REASON,
    EMPTY_POSTING_WHY,
    GROUP_APPLIED,
    GROUP_FAILED,
    GROUP_MAYBE,
    GROUP_NEW,
    GROUP_NOT_FIT,
    GROUP_UNSCORED,
    GROUP_WORTH,
    Fit,
    failure_sentence,
    fit_for,
    fit_word_for_verdict,
    hidden_unscored_why,
    operator_group,
)

_SORTS = {
    "score": (Evaluation.score, True),
    "date": (Opportunity.date_posted, True),
    "first_seen": (Opportunity.first_seen_at, True),
    "pre_score": (Opportunity.pre_score, True),
    "ghost": (Opportunity.ghost_score, True),
    # The Pipeline's sort menu (D-UI-96): oldest first and the company's name.
    "oldest": (Opportunity.first_seen_at, False),
    "company": (func.lower(func.coalesce(Org.name, Opportunity.org_name, "")), False),
}


@dataclass
class OppFilters:
    track: str | None = None  # employment | consulting | None(both)
    stage: str | None = None
    verdict: str | None = None
    score_min: float | None = None
    score_max: float | None = None
    org: str | None = None
    source: str | None = None
    needs_review: bool = False
    ghost_min: float | None = None
    q: str | None = None
    sort: str = "score"
    page: int = 1
    page_size: int = 50
    # Hidden (archived_at set) opportunities are out of the list by default, which is what the Hide
    # action promises. The escape hatch matters: hiding must hide, never destroy. `?archived=1`
    # (the REST API's parameter, unchanged since the API shipped) INCLUDES hidden rows beside the
    # active ones; `?hidden=1` (the Hidden chip) lists ONLY the hidden ones, with their reason,
    # and Unhide puts one back. Nothing here deletes a row.
    include_archived: bool = False
    hidden_only: bool = False
    # Share surfaces (the read API, the MCP tools) leave out postings whose source terms forbid
    # passing them on (D-SRC-19, kestrel.services.export_terms).
    shareable: bool = False
    # A hidden company's roles are out of Pipeline (D-UI-123 amended); only the Settings list of
    # hidden companies and a role page reached by its link ever need them.
    include_hidden_orgs: bool = False
    # One role seen on several boards is one row (SPEC.md 5.5): ingestion groups the copies and
    # marks one canonical; the others show on the role page as "also seen on". A copy the operator
    # already acted on (shortlisted or saved) stays listed so nothing they chose disappears.
    include_duplicates: bool = False
    # An ID query (`#434`) is a lookup only for the Pipeline page (D-UI-771); the JSON API, MCP and
    # every other caller keep their exclusions, so only the page's filters set this.
    id_lookup: bool = False
    # The triage chips (docs/UI_PROPOSAL.html Screen 2). Shortlisted is "has a pursuit row"; new
    # today is "first seen since 00:00 UTC". Both are additive to the older filters above.
    shortlisted: bool = False
    new_today: bool = False
    # The Pipeline page's fit groups (D-UI-45, D-UI-51): rows ordered Worth a look, Maybe, Being
    # scored, Not a fit, then by `sort` inside each group, with a count per group. The JSON API
    # keeps the flat list (grouped stays False there).
    grouped: bool = False
    # Grouped list only (D-UI-62): "main" pages the visible groups and leaves Not a fit out;
    # "not_fit" pages Not a fit alone, for its own section below the others.
    section: str = "main"
    # More filters (D-UI-96). `saved` is the Saved chip. `pay_min` is the operator's pay floor or
    # target for the pay filter (roles with no posted pay stay, hard rule 4). `work_type` is the
    # remote type, `posted_days` the age of the posting, `warnings` "no_ghost" or "review",
    # `liveness` and `legitimacy` the posting checks.
    saved: bool = False
    # "floor" or "target": the page route turns it into `pay_min` from the operator's profile.
    pay: str | None = None
    pay_min: float | None = None
    work_type: str | None = None
    posted_days: int | None = None
    warnings: str | None = None
    liveness: str | None = None
    legitimacy: str | None = None
    # Consulting's two tabs (D-UI-96): "opportunities" leaves trigger events out, "signals" lists
    # only them. None (the Employment track, and the JSON API) filters nothing.
    kind: str | None = None
    # Rows shown per fit group on the grouped list (Show 25 more raises one group's number).
    limits: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ScoredTwin:
    opp_id: int
    score: float

    @property
    def sentence(self) -> str:
        return f"The same role from another board is scored {self.score:.1f}."


@dataclass
class OppRow:
    opp: Opportunity
    ev: Evaluation | None
    org_name: str | None
    source_name: str | None
    # The one line of the model's own summary (Tier 2 block A), already cut to its first
    # sentence; None when the opportunity has no evaluation. Derived from the Evaluation row the
    # list query already joins, so it costs no extra statement.
    summary: str | None = None
    pursuit_id: int | None = None
    # The pursuit's status (grouped list only), so a row can say "applied" instead of "on my
    # shortlist" (D-UI-51 amended).
    pursuit_status: str | None = None
    # The operator's word for this row (kestrel.web.fit), from fit_for over the latest
    # evaluation; `mine` is the fit word of the operator's latest label, if any.
    fit: Fit | None = None
    mine: str | None = None
    # Grouped list, unscored rows only: where the role is in the scoring queue (D-UI-51, D-UI-81):
    # "running" (a task is leased), "queued" (a task is pending), "background" (its task waits in
    # the background lane), "held" (its track is switched off), "not_queued" (no task yet),
    # "failed" (parked in Scoring failed) or "stuck" (re-queued once at startup and still
    # unscored with nothing queued, D-UI-56). None for a scored row.
    scoring: str | None = None
    # Scoring failed rows only: the latest quarantine error as a sentence (fit.failure_sentence).
    failed_reason: str | None = None
    # The operator took this role off Needs another try (D-UI-133). It is not scored and not
    # failed: the row says so and links back there to undo.
    removed: bool = False
    # Hidden as applied before any model read it (issue #59): why it has no score, else None.
    hidden_why: str | None = None
    # A live scoring task for this role (kestrel.web.rescoring, issue #74): queued or running,
    # with its place in line. On a scored row it is Being scored again; the earlier score stays.
    rescoring: Any = None
    # Kept with Save for later (kestrel.services.saved_roles).
    saved: bool = False
    # Whether the score reads as older than what scoring would send now (kestrel.learning.
    # score_age, issue 179), set by the page for the whole list in one query; None until then.
    older: bool | None = None
    # Whether its waiting scoring task may have been sent before (kestrel/db/send_mark.py), so no
    # chip or line says nothing was sent. Set by unscored.apply_holds and attach_rescoring.
    maybe_sent: bool = False
    # What the Pipeline template prints for the row (kestrel.web.pipeline_view.row_view), set
    # by the page after confidential-mode redaction.
    view: dict | None = None
    # An unscored row whose duplicate group has a scored copy from another board (issue #144):
    # the copy's id and score. Display and link only; the row is never folded or hidden.
    twin: ScoredTwin | None = None
    # Where Kestrel found the role (pipeline_view.source_word): the source's kind and, for a
    # JobSpy search, its board. Set by pipeline_view.attach_sources or unscored.unscored_rows.
    source_kind: str | None = None
    source_site: str | None = None
    # An ID query's words for this row (kestrel.services.role_id_query.role_id_hits): Hidden
    # company, and the note a duplicate's main copy carries. Empty on an ordinary search.
    id_label: str = ""
    id_note: str = ""
    # The track an ID query found the role on, set only when it is not the tab being shown.
    id_track: str = ""


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")


def first_sentence(text: str | None, *, limit: int = 220) -> str | None:
    """The first sentence of a block of prose, for the one summary line a triage row carries.
    Splits on sentence punctuation followed by a capital, so "acquired carrier mid-integration;
    reports to the CFO." stays whole and "Inc. is" does not cut mid-name. Clipped at `limit`."""
    if not text:
        return None
    flat = " ".join(str(text).split())
    if not flat:
        return None
    head = _SENTENCE_END.split(flat, maxsplit=1)[0]
    if len(head) > limit:
        head = head[: limit - 1].rstrip() + "…"
    return head


def row_summary(ev: Evaluation | None) -> str | None:
    """The summary line for a pipeline row: the first sentence of the Tier 2 "what this actually
    is" block, or the consulting situation block. None when there is no evaluation or the
    evaluation carries neither block (a Tier 1 row, a quarantined one)."""
    if ev is None:
        return None
    from kestrel.analytics.today import summary_line

    return first_sentence(summary_line(ev.blocks))


@dataclass
class OppPage:
    rows: list[OppRow] = field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 50
    # Grouped list only: rows per fit group over the whole filter set (not just this page), and
    # how many of the Not a fit rows a Tier 0 rule rejected before any model ran.
    group_counts: dict[str, int] = field(default_factory=dict)
    rule_rejects: int = 0
    # Grouped list only: the Not a fit rows a rule set aside, by rule word over the WHOLE filter
    # set ([("location", 31), ("title", 18)]), for the section's note (D-UI-62).
    not_fit_rules: list[tuple[str, int]] = field(default_factory=list)
    # Grouped list only: every Scoring failed role under the filters (all pages, capped), for
    # the group's own Score again (D-UI-56).
    failed_ids: list[int] = field(default_factory=list)

    @property
    def pages(self) -> int:
        return max(1, (self.total + self.page_size - 1) // self.page_size)


def _latest_eval_subq():
    """The evaluation that speaks for each opportunity: the HIGHEST TIER, then the newest id
    (SPEC.md 4.4). Highest id alone let a Tier 1 forced-keep row written after the Tier 2 read
    (a re-screen of a changed posting) stand in for it, so the row showed no score at all."""
    ranked = select(
        Evaluation.opportunity_id,
        Evaluation.id.label("eid"),
        func.row_number()
        .over(
            partition_by=Evaluation.opportunity_id,
            order_by=(Evaluation.tier.desc(), Evaluation.id.desc()),
        )
        .label("rn"),
    ).subquery()
    return (
        select(ranked.c.opportunity_id, ranked.c.eid).where(ranked.c.rn == 1).subquery()
    )


async def latest_evaluation(session: AsyncSession, opp_id: int) -> Evaluation | None:
    """The one evaluation the pages, the API and the override label use for an opportunity:
    highest tier, then newest, the same rule as _latest_eval_subq."""
    return (
        await session.execute(
            select(Evaluation)
            .where(Evaluation.opportunity_id == opp_id)
            .order_by(Evaluation.tier.desc(), Evaluation.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _latest_override_subq():
    return (
        select(VerdictOverride.opportunity_id, func.max(VerdictOverride.id).label("vid"))
        .group_by(VerdictOverride.opportunity_id)
        .subquery()
    )


_T2_VERDICTS = ("apply", "pursue", "consider", "pass")
# Stages where scoring stopped without a score: Scoring failed, or Being scored again while a
# scoring task is live; never a model verdict.
_PARKED_STAGES = ("quarantined", "error")
# Group order on the Pipeline page, as kestrel.web.fit names them (D-UI-198): scored roles first,
# then Not a fit (its own section, paged apart so it never buries the groups below it), then Being
# scored and Scoring failed. Applied follows Worth a look and
# Maybe: roles the operator already acted on, off the review queue (D-UI-51 amended). The index is
# the CASE value _group_expr returns.
GROUP_ORDER = (
    GROUP_WORTH, GROUP_MAYBE, GROUP_APPLIED, GROUP_NOT_FIT, GROUP_NEW, GROUP_UNSCORED, GROUP_FAILED,
)
_G = {key: i for i, key in enumerate(GROUP_ORDER)}
# Task types that score a role, and the stages a task can be in while it is live.
_SCORING_TASKS = ("embed", "t1", "t2", "t3", "rescore")
# The ones that can move a parked role out of Scoring failed (an embed only refreshes a vector).
_RESCORING_TASKS = ("t1", "t2", "t3", "rescore")
_FAILED_IDS_CAP = 500
# Rows a fit group shows before Show 25 more (D-UI-96).
GROUP_ROWS = 25


def _in_flight_now():
    """queue.in_flight at this moment: claimable now (never a task the track switch holds) or
    under a live lease. The one "is something running" predicate (D-UI-68)."""
    from kestrel.queue.queue import in_flight

    return in_flight(utcnow_iso())


def live_scoring_exists():
    """EXISTS an in-flight task that would score this Opportunity again (correlated to the
    enclosing statement's Opportunity). The line between Being scored and Scoring failed
    (D-UI-56), shared by _group_expr, the grouped list and scoring_failed_count. A task the
    track switch holds is not in flight, so it never hides a failure (D-UI-70). One that waits
    for a service of the person's own is not running either, but it will score the role once the
    service is connected, so the role is not shown as failed."""
    from kestrel.queue.queue import waits_for_service

    oid = Task.opportunity_id  # the indexed copy of payload.opportunity_id (0030)
    return (
        select(Task.id)
        .where(Task.type.in_(_RESCORING_TASKS), or_(_in_flight_now(), waits_for_service()),
               oid == Opportunity.id)
        .correlate(Opportunity)
        .exists()
    )


def scoring_task_exists():
    """EXISTS any pending or leased task that would score this Opportunity, held or not (correlated
    to the enclosing statement's Opportunity). The one "a task is queued" test for the unscored
    group (issue #90): _group_expr, the grouped list, the panel and queries.hidden_unscored all
    use it, so a Score anyway task a switched-off track holds keeps the role in Being scored,
    reading Paused, instead of leaving it among the roles nothing will score."""
    oid = Task.opportunity_id  # the indexed copy of payload.opportunity_id (0030)
    return (
        select(Task.id)
        .where(Task.type.in_(_RESCORING_TASKS), Task.status.in_(("pending", "leased")),
               oid == Opportunity.id)
        .correlate(Opportunity)
        .exists()
    )


def failed_scoring_clause():
    """An active role in Scoring failed: parked (quarantined or error) with no live scoring task
    (D-UI-56). _group_expr puts these first, ahead of every operator label. A role the operator
    removed from Needs another try is not counted (D-UI-133): it waits in Being scored, not
    scored, so the chip, the group and that page agree. A newer failure brings it back."""
    return and_(
        func.coalesce(Opportunity.stage, "").in_(_PARKED_STAGES),
        ~live_scoring_exists(),
        ~_retry_removed(Opportunity.id),
    )


# Quarantine tiers that score a role (Tier 1 screen, Tier 2 review, Tier 3 read). Every other
# quarantine (research, interview, negotiation, the summary, SEC triggers) is never superseded by
# an evaluation, so it stays open until the operator deals with it.
SCORING_QUARANTINE_TIERS = (1, 2, 3)
# Evaluations a quarantine itself writes (Tier 1 promotes instead of dropping, hard rule 4): they
# record the failure and never resolve it.
_FORCED_BY_FAILURE = ("t1_quarantine_promoted", "t1_hosted_refused")
# The task types whose evaluation would resolve a Tier 1 or a Tier 2 failure (a `rescore` and a
# score-again `t2` both write Tier 2). Only these rows can read "Queued to score again".
_RESOLVING_TASKS = {1: ("t1", "t2", "t3", "rescore"), 2: ("t2", "t3", "rescore")}


def quarantine_superseded():
    """EXISTS a later successful evaluation of the same role at the same or a higher tier,
    correlated to the enclosing statement's Quarantine row (D-UI-70). Such a row is resolved:
    it stays as history (hard rule 3 keeps the raw reply) but no count or list calls it failed.
    "Later" is created_at on or after the quarantine row's, the run summary's own rule (R6)."""
    ev = aliased(Evaluation)
    return and_(
        Quarantine.opportunity_id.is_not(None),
        Quarantine.tier.in_(SCORING_QUARANTINE_TIERS),
        select(ev.id)
        .where(
            ev.opportunity_id == Quarantine.opportunity_id,
            ev.tier >= Quarantine.tier,
            ev.created_at >= Quarantine.created_at,
            or_(ev.forced_by.is_(None), ev.forced_by.not_in(_FORCED_BY_FAILURE)),
        )
        .correlate(Quarantine)
        .exists(),
    )


def _retry_removed(opportunity_id):
    """EXISTS the operator's Remove for this role (Needs another try, D-UI-104) with no failure
    newer than it. `opportunity_id` is a column of the enclosing statement. A role that fails
    again after a Remove comes back to the list; nothing is ever deleted."""
    from kestrel.services.retry_removal import PREFIX

    newer = aliased(Quarantine)
    return (
        select(Setting.key)
        .where(
            Setting.key == literal(PREFIX).concat(cast(opportunity_id, String)),
            # correlate_except: auto-correlation only reaches the nearest enclosing select, and
            # the role's own table sits one level further out.
            ~select(newer.id)
            .where(
                newer.opportunity_id == opportunity_id,
                newer.created_at > func.json_extract(Setting.value, "$.at"),
            )
            .correlate_except(newer)
            .exists(),
        )
        .exists()
    )


def _row_removed():
    """EXISTS the operator's Remove of this one failure with no role (D-UI-224), correlated to the
    enclosing statement's Quarantine row. A later failure is a new row, so it still shows."""
    from kestrel.services.retry_removal import ROW_PREFIX

    return and_(
        Quarantine.opportunity_id.is_(None),
        select(Setting.key)
        .where(Setting.key == literal(ROW_PREFIX).concat(cast(Quarantine.id, String)))
        .correlate(Quarantine)
        .exists(),
    )


def open_quarantine_clause():
    """A quarantine row nothing has resolved yet (D-UI-70) and the operator has not removed from
    the list (D-UI-104, D-UI-224): every row the Needs another try page lists."""
    return and_(
        ~quarantine_superseded(), ~_retry_removed(Quarantine.opportunity_id), ~_row_removed()
    )


def quarantine_queued_clause():
    """A Tier 1 or Tier 2 failure whose role has an in-flight task of a tier that would resolve
    it (D-UI-70): Being scored again, not failed. A held task, a Tier 3 or research row, or an
    unrelated task never makes a row queued."""
    oid = Task.opportunity_id  # the indexed copy of payload.opportunity_id (0030)
    resolving = or_(
        *(and_(Quarantine.tier == tier, Task.type.in_(types))
          for tier, types in _RESOLVING_TASKS.items())
    )
    return and_(
        Quarantine.tier.in_(tuple(_RESOLVING_TASKS)),
        select(Task.id)
        .where(resolving, _in_flight_now(), oid == Quarantine.opportunity_id)
        .correlate(Quarantine)
        .exists(),
    )


def _quarantine_role_hidden():
    return (
        select(Opportunity.id)
        .where(
            Opportunity.id == Quarantine.opportunity_id,
            or_(Opportunity.archived_at.is_not(None), ~opp_visible_clause()),
        )
        .correlate(Quarantine)
        .exists()
    )


def quarantine_needs_you_clause():
    """An open quarantine row the operator still has to act on (D-UI-70): open, its role not
    hidden, and not queued to score again (quarantine_queued_clause)."""
    return and_(open_quarantine_clause(), ~_quarantine_role_hidden(), ~quarantine_queued_clause())


@dataclass
class FailureSummary:
    """What needs the operator, counted once per role (plus each row with no role): `scoring`
    (parked in Scoring failed, or a failed screen or read), `rescore` (a failed score-again of a
    role already scored, whose earlier score stands), `other` (research, interview and the like,
    or a row with no role). `total` is the one number every surface shows (D-UI-70)."""

    scoring: int = 0
    rescore: int = 0
    other: int = 0

    @property
    def total(self) -> int:
        return self.scoring + self.rescore + self.other


async def failure_summary(session: AsyncSession, track: str | None = None) -> FailureSummary:
    """The one definition of "failed and needs you" (D-UI-70): each role with an open,
    unqueued failure on a role not hidden, plus every role parked in Scoring failed
    (failed_scoring_clause, so the Pipeline group always agrees), plus each orphan row. Today's
    Fix now and its line, the rail, the Now line, the Runs pages, the tray and the Failed scoring
    banner all read this."""
    from kestrel.pipeline._shared import parse_rescore_failure

    rank = {"scoring": 3, "rescore": 2, "other": 1}
    kinds: dict[tuple[str, int], str] = {}

    def put(key: tuple[str, int], kind: str) -> None:
        if rank[kind] > rank.get(kinds.get(key, ""), 0):
            kinds[key] = kind

    stmt = select(Quarantine.id, Quarantine.opportunity_id, Quarantine.tier, Quarantine.error)
    stmt = stmt.join(Opportunity, Opportunity.id == Quarantine.opportunity_id, isouter=True)
    # A duplicate copy's failure is not counted twice: it matches what the lists show.
    stmt = stmt.where(quarantine_needs_you_clause(),
                      or_(Quarantine.opportunity_id.is_(None), listed_clause()))
    if track in ("employment", "consulting"):
        # A story failure is an orphan row: no role, hence no track. It is not a member of one
        # track or the other, so the track filter must not hide it on the track the operator is on.
        stmt = stmt.where(or_(Quarantine.opportunity_id.is_(None), Opportunity.track == track))
    for qid, oid, tier, error in (await session.execute(stmt)).all():
        if oid is None:
            put(("q", int(qid)), "other")
        elif parse_rescore_failure(error)[0]:
            put(("o", int(oid)), "rescore")
        elif tier in SCORING_QUARANTINE_TIERS:
            put(("o", int(oid)), "scoring")
        else:
            put(("o", int(oid)), "other")
    parked = select(Opportunity.id).where(
        failed_scoring_clause(), Opportunity.archived_at.is_(None), opp_visible_clause(),
        ~_retry_removed(Opportunity.id),
    )
    if track in ("employment", "consulting"):
        parked = parked.where(Opportunity.track == track)
    for (oid,) in (await session.execute(parked)).all():
        put(("o", int(oid)), "scoring")
    out = FailureSummary()
    for kind in kinds.values():
        setattr(out, kind, getattr(out, kind) + 1)
    return out


async def open_quarantine_count(session: AsyncSession, track: str | None = None) -> int:
    """failure_summary's total: the one "N need you" number (D-UI-70)."""
    return (await failure_summary(session, track)).total


async def open_quarantine_errors(session: AsyncSession) -> list[str | None]:
    """The stored error of each open failure that needs the operator, for Today's "why" line."""
    return list(
        (
            await session.execute(select(Quarantine.error).where(quarantine_needs_you_clause()))
        ).scalars()
    )


def _scores():
    model = func.coalesce(Evaluation.score, Evaluation.weighted_score)
    weighted = func.coalesce(Evaluation.weighted_score, Evaluation.score)
    return model, weighted


def _both_below():
    """Both scores under the consider line: a disagreement that is not the operator's call
    (kestrel.web.fit, owner round 14). NULL scores are never below."""
    from kestrel.web.fit import LINES

    model, weighted = _scores()
    return and_(model.is_not(None), model < LINES["consider"], weighted < LINES["consider"])


def your_call_clause():
    """Your call (needs_review) only where the two scores land on different sides of a line
    that matters, as the role's own fit word does (kestrel.web.fit.fit_for): not both under the
    consider line, and not both at the apply line with an apply verdict. No score at all stays
    Your call."""
    from kestrel.web.fit import LINES

    model, weighted = _scores()
    both_high = and_(model.is_not(None), model >= LINES["apply"], weighted >= LINES["apply"],
                     Evaluation.verdict.in_(("apply", "pursue")))
    return and_(Evaluation.needs_review.is_(True), not_(_both_below()), not_(both_high))


def needs_decision_clause(track: str | None):
    """THE definition of "needs a decision" (issue #113): a role in Worth a look or Maybe (Your
    call is part of Worth a look) that the operator has not acted on. Either it has no
    shortlist entry, is not saved and carries no label of theirs and was not first seen today
    (today's roles wait in Top matches, so a role is never in both), or it is shortlisted and not
    yet applied to (Consulting: still in leads). Today's Decisions waiting, the Pipeline "Your
    call" chip and `needs_decision_count` all read this one clause. The statement must outer-join
    Pursuit and the latest VerdictOverride (`_with_operator`)."""
    first = ("researching",) if track == "consulting" else ("shortlisted", "preparing")
    undecided = and_(
        Pursuit.id.is_(None), not_(saved_clause()), VerdictOverride.operator_verdict.is_(None),
        or_(Opportunity.first_seen_at.is_(None),
            Opportunity.first_seen_at < local_day_start_iso()),
    )
    listed = and_(
        Pursuit.id.is_not(None), Pursuit.closed_at.is_(None), Pursuit.applied_at.is_(None),
        Pursuit.status.in_(first),
    )
    return and_(
        _group_expr().in_([_G[GROUP_WORTH], _G[GROUP_MAYBE]]),
        Opportunity.opp_type != "trigger_event",
        or_(undecided, listed),
    )


def listed_clause():
    """The role is listed on its own: the canonical copy of its duplicate group, or a copy the
    operator shortlisted or saved. Lists use it (OppFilters.include_duplicates), and every count
    that sits beside a list must too, or a header reads 4 failed over a group of 2."""
    pursued = (
        select(Pursuit.id).where(Pursuit.opportunity_id == Opportunity.id)
        .correlate_except(Pursuit).exists()
    )
    return or_(Opportunity.is_canonical.is_(True), pursued, saved_clause())


async def scoring_failed_count(session: AsyncSession, track: str | None = None) -> int:
    """How many active (not hidden) roles sit in the Pipeline's Scoring failed group right now
    (its header count). Every "N need you" count is failure_summary, which includes these."""
    stmt = (
        select(func.count())
        .select_from(Opportunity)
        .where(failed_scoring_clause(), Opportunity.archived_at.is_(None), opp_visible_clause(),
               listed_clause())
    )
    if track in ("employment", "consulting"):
        stmt = stmt.where(Opportunity.track == track)
    return int((await session.execute(stmt)).scalar_one() or 0)


def _group_expr():
    """fit_for's grouping plus the operator's decision (fit.operator_group) as SQL, so the page
    can order and count by group before paging. In this order: a parked role (quarantined or
    errored) with no live scoring task is Scoring failed (D-UI-56); a role not scored yet
    (parked but queued again, new, or waiting on a tier) is Being scored whatever anyone said, so a
    role passed and then re-scored into quarantine is never hidden in Not a fit (hard rule 4);
    then a role with an open pursuit (on the shortlist, not closed) is Applied once its status
    is applied or later and Worth a look before that; then the
    operator's latest label (apply/pursue, consider, pass); then the model (D-UI-51). The
    statement must outer-join Pursuit and the latest VerdictOverride (`_with_operator`). Must
    agree with row_fit row for row (tests/test_pipeline_view.py checks)."""
    verdict = func.coalesce(Evaluation.verdict, "")
    scored = and_(verdict.in_(_T2_VERDICTS), func.coalesce(Evaluation.tier, 0) != 1)
    stage = func.coalesce(Opportunity.stage, "")
    being_scored = or_(
        stage.in_(_PARKED_STAGES),
        and_(stage.not_in(("t0_reject", "t1_reject")), verdict != "kill", ~scored),
    )
    mine = VerdictOverride.operator_verdict
    return case(
        (failed_scoring_clause(), _G[GROUP_FAILED]),
        # Nothing will score these unless the operator acts (issue #90, D-UI-236): a posting with
        # no body (D-SRC-18), a role hidden as applied that no model reads (D-UI-225), and a
        # parked role taken off Needs another try (D-UI-133), each with nothing scoring it.
        # fit_for is the Python twin.
        (
            and_(
                or_(
                    and_(
                        Opportunity.stage == "t1_pass",
                        Opportunity.stage_reason == EMPTY_POSTING_STAGE_REASON,
                    ),
                    and_(Opportunity.stage == "new", Opportunity.archive_reason == "applied"),
                    and_(stage.in_(_PARKED_STAGES), _retry_removed(Opportunity.id)),
                ),
                ~live_scoring_exists(),
                ~scoring_task_exists(),
            ),
            _G[GROUP_UNSCORED],
        ),
        (being_scored, _G[GROUP_NEW]),
        (
            and_(
                Pursuit.id.is_not(None),
                Pursuit.closed_at.is_(None),
                Pursuit.status.in_(sorted(APPLIED_OR_LATER)),
            ),
            _G[GROUP_APPLIED],
        ),
        (and_(Pursuit.id.is_not(None), Pursuit.closed_at.is_(None)), _G[GROUP_WORTH]),
        (mine.in_(("apply", "pursue")), _G[GROUP_WORTH]),
        (mine == "consider", _G[GROUP_MAYBE]),
        (mine == "pass", _G[GROUP_NOT_FIT]),
        (Opportunity.stage == "t0_reject", _G[GROUP_NOT_FIT]),
        (or_(Evaluation.verdict == "kill", Opportunity.stage == "t1_reject"), _G[GROUP_NOT_FIT]),
        (and_(scored, Evaluation.needs_review.is_(True), _both_below()), _G[GROUP_NOT_FIT]),
        (and_(scored, Evaluation.needs_review.is_(True)), _G[GROUP_WORTH]),
        (and_(scored, Evaluation.verdict.in_(("apply", "pursue"))), _G[GROUP_WORTH]),
        (and_(scored, Evaluation.verdict == "consider"), _G[GROUP_MAYBE]),
        (and_(scored, Evaluation.verdict == "pass"), _G[GROUP_NOT_FIT]),
        else_=_G[GROUP_NEW],
    )


def _with_operator(stmt):
    """Outer-join the operator's latest label, which _group_expr reads (one row per
    opportunity: the newest verdict_override id)."""
    lov = _latest_override_subq()
    return stmt.join(lov, lov.c.opportunity_id == Opportunity.id, isouter=True).join(
        VerdictOverride, VerdictOverride.id == lov.c.vid, isouter=True
    )


def t0_rules(opp: Opportunity) -> str | None:
    """The Tier 0 rule text fit_for names, without tier0's "blocker:" prefix (the stored
    stage_reason is "blocker:<rule id>: <reason>")."""
    if opp.stage != "t0_reject" or not opp.stage_reason:
        return None
    return opp.stage_reason.removeprefix("blocker:")


def row_fit(
    opp: Opportunity,
    ev: Evaluation | None,
    *,
    pursued: bool = False,
    pursuit_status: str | None = None,
    operator_verdict: str | None = None,
    live: bool = False,
    removed: bool = False,
    queued: bool = False,
) -> Fit:
    """The row's fit word from the model (fit_for), in the group the operator's own decision
    puts it in when there is one (fit.operator_group, D-UI-51), except that a role not scored
    yet stays in Being scored or Scoring failed, and a role nothing will score unless the
    operator acts (no description, hidden as applied, `removed` from Needs another try) is in
    the unscored group. `live` is live_scoring_exists for the row. _group_expr is the SQL twin."""
    fit = fit_for(ev, opp.stage, t0_rules=t0_rules(opp), live=live,
                  stage_reason=opp.stage_reason, removed=removed,
                  hidden_applied=opp.archive_reason == "applied", queued=queued)
    # These outrank the operator's label (_group_expr).
    if fit.group in (GROUP_NEW, GROUP_UNSCORED, GROUP_FAILED):
        return fit
    group = operator_group(operator_verdict, pursued=pursued, pursuit_status=pursuit_status)
    return replace(fit, group=group) if group and group != fit.group else fit


async def scoring_states(session: AsyncSession, rows: list[OppRow]) -> None:
    """Fill `scoring` on the unscored rows in a few statements. Hard rule 4: an unscored row
    always says where it is and why, never a blank or a dash.

    - "failed" (with `failed_reason`): parked in Scoring failed.
    - "running": one of its scoring tasks is leased.
    - "held": its track is switched off, so its task waits unclaimed (D-UI-68).
    - "background": its task sits in the background lane (a company-board role the smart filter
      did not keep, D-SRC-8) and is not claimed until the lane releases it; on an online model it
      waits for local scoring settings (D-SRC-13).
    - "queued": a task is pending and the worker will claim it.
    - "stuck": the startup orphan sweep already re-queued it once and nothing is queued
      (pipeline.orphans, D-UI-56).
    - "not_queued": no task yet (it awaits its first pass through the pipeline).

    A row in the unscored group (nothing scores it unless the operator acts) reads "empty" (no
    description), "hidden" (hidden as applied) or "removed" (off Needs another try)."""
    failed = [r for r in rows if r.fit and r.fit.group == GROUP_FAILED]
    if failed:
        reasons = await failure_reasons(session, [r.opp.id for r in failed])
        for r in failed:
            r.scoring = "failed"
            r.failed_reason = reasons.get(r.opp.id) or failure_sentence(None)
    todo = [r for r in rows if r.fit and r.fit.word == "new" and r.fit.group != GROUP_FAILED]
    if not todo:
        return
    from kestrel.pipeline.orphans import stuck_ids
    from kestrel.queue.queue import requested_by_operator
    from kestrel.services.tracks import switched_off_tracks

    stuck = await stuck_ids(session)
    hidden = await hidden_unscored(session, [r.opp for r in todo])
    off = set(switched_off_tracks())
    track_of = {r.opp.id: r.opp.track for r in todo}
    oid = Task.opportunity_id  # the indexed copy of payload.opportunity_id (0030)
    lane_flag = func.coalesce(func.json_extract(Task.payload, "$.lane"), 0)
    live = (
        await session.execute(
            select(oid, Task.status, lane_flag, requested_by_operator()).where(
                Task.type.in_(_SCORING_TASKS),
                Task.status.in_(("pending", "leased")),
                oid.in_([r.opp.id for r in todo]),
            )
        )
    ).all()
    # Per role, the most explanatory state among its live tasks.
    rank = {"running": 0, "held": 1, "background": 2, "queued": 3}
    state: dict[int, str] = {}
    for o, status, lane_on, asked in live:
        if o is None:
            continue
        o = int(o)
        if status == "leased":
            this = "running"
        elif track_of.get(o) in off and not asked:
            this = "held"
        elif int(lane_on or 0) == 1 and not asked:
            this = "background"
        else:
            this = "queued"
        if o not in state or rank[this] < rank[state[o]]:
            state[o] = this
    for r in todo:
        if r.fit.group == GROUP_UNSCORED:
            # Nothing will score it unless the operator acts (issue #90): the reason leads, and
            # a task that only refreshes a vector (a re-post's embed) never changes it.
            r.scoring, r.hidden_why = _unscored_reason(r)
            if r.scoring == "empty" and r.opp.id in hidden:
                r.hidden_why = hidden[r.opp.id]  # says so plainly after a requested score
            continue
        if r.opp.id in hidden:
            # Hidden as applied and nothing queued to score it (D-UI-225); checked first because
            # a re-post's embed task is live but never leads to a score.
            r.scoring = "hidden"
            r.hidden_why = hidden[r.opp.id]
            continue
        # A live task wins over a parked stage: a quarantined role queued to score again stays
        # quarantined until its task runs (queue.rescore), and is queued, not failed.
        if r.opp.id in state:
            r.scoring = state[r.opp.id]
        elif r.removed:
            # Taken off Needs another try (D-UI-133): not scored, and not failed either.
            r.scoring = "removed"
        elif r.opp.id in stuck:
            r.scoring = "stuck"
        else:
            r.scoring = "not_queued"
    # A waiting role that nothing will score (a dead task, a pause, an out-of-credit hold, the
    # background lane under online scoring) says so instead of Waiting.
    from kestrel.web.unscored import apply_holds

    await apply_holds(session, todo)


def _unscored_reason(r: OppRow) -> tuple[str, str | None]:
    """(scoring state, why) for a row in the unscored group (fit.GROUP_UNSCORED): "empty" (no
    description), "hidden" (hidden as applied) or "removed" (off Needs another try). The same
    three tests as _group_expr, so a row there always has one."""
    opp = r.opp
    if opp.stage == "t1_pass" and opp.stage_reason == EMPTY_POSTING_STAGE_REASON:
        return "empty", EMPTY_POSTING_WHY
    if opp.stage == "new" and opp.archive_reason == "applied":
        return "hidden", hidden_unscored_why(opp) or "Hidden as applied before it was scored."
    return "removed", None


async def scored_twins(session: AsyncSession, opps: list[Opportunity]) -> dict[int, ScoredTwin]:
    """For each role in `opps` whose duplicate group has ANOTHER visible copy with a Tier 2 or
    Tier 3 score, that copy's id and latest score (the newest scored copy when several). Issue
    #144: a thin copy of a role scored from another board says so and links to it. Read only: it
    never folds, hides or rejects anything."""
    group_of = {o.id: o.dedup_group_id for o in opps if o.dedup_group_id}
    if not group_of:
        return {}
    rows = (
        await session.execute(
            select(Opportunity.id, Opportunity.dedup_group_id, Evaluation.id, Evaluation.score)
            .join(Evaluation, Evaluation.opportunity_id == Opportunity.id)
            .where(
                Opportunity.dedup_group_id.in_(set(group_of.values())),
                Opportunity.archived_at.is_(None),
                Evaluation.tier >= 2,
                Evaluation.score.is_not(None),
            )
            .order_by(Evaluation.id)
        )
    ).all()
    newest: dict[int, tuple[int, str, float]] = {}  # opp id -> (evaluation id, group, score)
    for oid, group, eid, score in rows:
        newest[int(oid)] = (int(eid), str(group), float(score))
    out: dict[int, ScoredTwin] = {}
    for mine, group in group_of.items():
        best = max(
            ((eid, oid, sc) for oid, (eid, g, sc) in newest.items() if g == group and oid != mine),
            default=None,
        )
        if best is not None:
            out[mine] = ScoredTwin(best[1], best[2])
    return out


async def attach_twins(session: AsyncSession, rows: list[OppRow]) -> None:
    """Fill `twin` on the unscored rows (fit word new) that have a scored copy."""
    cand = [r for r in rows if r.fit and r.fit.word == "new" and r.fit.group != GROUP_FAILED]
    found = await scored_twins(session, [r.opp for r in cand])
    for r in cand:
        r.twin = found.get(r.opp.id)


async def attach_rescoring(session: AsyncSession, rows: list[OppRow]) -> None:
    """Fill `rescoring` on the rows that have a live scoring task (issue #74). Scored rows read
    Being scored again; an unscored one uses it for the place in line. One more statement per
    page, and only when a row can have one."""
    from kestrel.web.rescoring import rescoring_states

    cand = [r for r in rows if r.fit and r.fit.group != GROUP_FAILED
            and (r.fit.word != "new" or r.scoring in ("queued", "running"))]
    found = await rescoring_states(session, [r.opp.id for r in cand])
    for r in cand:
        r.rescoring = found.get(r.opp.id)
        if r.rescoring is not None and r.rescoring.awaiting_ok and r.fit and r.fit.word == "new":
            r.scoring = "approval"  # held for the person's OK: never a blank Waiting
            r.maybe_sent = r.rescoring.maybe_sent


async def hidden_unscored(session: AsyncSession, opps: list[Opportunity]) -> dict[int, str]:
    """Roles hidden as applied that nothing will score, with why (issue #59, D-UI-225): Tier 0
    skips hidden roles, so with no queued or running t1/t2/t3/rescore task they are Not scored,
    never Being scored. A re-post's own embed task does not count: it never leads to a score.
    The one rule for the role page, the Pipeline row and panel, and Applications."""
    cand = {o.id: why for o in opps if (why := hidden_unscored_why(o)) is not None}
    if not cand:
        return {}
    queued = await session.execute(
        select(Opportunity.id).where(Opportunity.id.in_(list(cand)), scoring_task_exists())
    )
    for (o,) in queued.all():
        cand.pop(int(o), None)
    # A role the operator asked to score whose posting is empty says so plainly (issue #144).
    from kestrel.services.score_again_notice import NOT_SCORED_WHY, asked_not_scored

    asked = await asked_not_scored(session, [i for i, w in cand.items() if w == EMPTY_POSTING_WHY])
    for i in asked:
        cand[i] = NOT_SCORED_WHY
    return cand


async def failure_reasons(session: AsyncSession, opp_ids: list[int]) -> dict[int, str]:
    """The newest quarantine error per role, as a plain sentence (fit.failure_sentence)."""
    if not opp_ids:
        return {}
    newest = (
        select(func.max(Quarantine.id))
        .where(Quarantine.opportunity_id.in_(opp_ids))
        .group_by(Quarantine.opportunity_id)
    )
    rows = (
        await session.execute(
            select(Quarantine.opportunity_id, Quarantine.error).where(Quarantine.id.in_(newest))
        )
    ).all()
    return {int(o): failure_sentence(err) for o, err in rows if o is not None}


def _apply_filters(stmt, f: OppFilters):
    if f.shareable:
        from kestrel.services.export_terms import shareable_clause

        stmt = stmt.where(shareable_clause())
    # An exact ID query that finds a role shows that role whatever its state (D-UI-770): the
    # three default exclusions below let it through and the row carries its own labels. An ID that
    # finds nothing is ordinary title text (D-UI-772), so `found` is None or one shared test.
    role_id = parse_role_id(f.q) if f.id_lookup else None
    found = role_id_found(role_id) if role_id is not None else None

    def _unless_found(cond):
        return cond if found is None else or_(found, cond)

    if f.hidden_only:
        stmt = stmt.where(Opportunity.archived_at.is_not(None))
    elif not f.include_archived:
        stmt = stmt.where(_unless_found(Opportunity.archived_at.is_(None)))
    if not f.include_hidden_orgs:
        stmt = stmt.where(_unless_found(not_hidden_org_clause()))
    if not f.include_duplicates:
        stmt = stmt.where(_unless_found(listed_clause()))
    if f.track in ("employment", "consulting"):
        # An ID that finds a role finds it on either tab; the row says which tab it is on.
        stmt = stmt.where(_unless_found(Opportunity.track == f.track))
    if f.stage:
        stmt = stmt.where(Opportunity.stage == f.stage)
    if f.verdict:
        stmt = stmt.where(Evaluation.verdict == f.verdict)
    if f.score_min is not None:
        stmt = stmt.where(Evaluation.score >= f.score_min)
    if f.score_max is not None:
        stmt = stmt.where(Evaluation.score <= f.score_max)
    if f.needs_review:
        if f.grouped:
            # Your call is a role the operator has not decided (D-UI-96, issue #113): the one
            # shared definition, the same set Today's Decisions waiting lists.
            stmt = stmt.where(needs_decision_clause(f.track))
        else:
            stmt = stmt.where(your_call_clause())
    if f.ghost_min is not None:
        stmt = stmt.where(Opportunity.ghost_score >= f.ghost_min)
    if f.org:
        stmt = stmt.where(Org.name.ilike(f"%{f.org}%"))
    if f.source:
        like = f"%{f.source}%"
        stmt = stmt.where(Source.name.ilike(like) | Source.kind.ilike(like))
    if f.q:
        # Titles and org names, as the search box promises ("Search titles and orgs").
        like = f"%{f.q}%"
        text = (
            Opportunity.title.ilike(like) | Org.name.ilike(like) | Opportunity.org_name.ilike(like)
        )
        if found is None or role_id is None:
            stmt = stmt.where(text)
        else:
            stmt = stmt.where(or_(and_(found, role_id_clause(role_id)), and_(~found, text)))
    if f.shortlisted:
        stmt = stmt.where(Pursuit.id.is_not(None))
    if f.new_today:
        stmt = stmt.where(Opportunity.first_seen_at >= local_day_start_iso())
    if f.saved:
        stmt = stmt.where(saved_clause())
    if f.pay_min is not None:
        # A role with no posted pay is kept: a missing number is not a low one (hard rule 4).
        # Only pay quoted in the track's own unit (a year; a day for Consulting) is compared: an
        # hourly rate is not under an annual floor.
        native = (
            Opportunity.comp_interval == "day"
            if f.track == "consulting"
            else func.coalesce(Opportunity.comp_interval, "year") == "year"
        )
        # An estimate is not posted pay, and pay with no read is never set against the floor or
        # target: margin.floor_comparable's rule, written null-safe in SQL (stated US dollars,
        # and for a lead a stated day). Pay in another currency, an assumed or unrecorded one,
        # or a lead's assumed day is kept (owner, 2026-12-07, D-SCORE-920).
        comparable = and_(
            Opportunity.comp_currency_known.is_(True),
            func.upper(func.coalesce(Opportunity.comp_currency, "")) == "USD",
            or_(
                func.coalesce(Opportunity.track, "") != "consulting",
                and_(
                    func.coalesce(Opportunity.comp_interval, "") == "day",
                    Opportunity.comp_interval_known.is_(True),
                ),
            ),
        )
        stmt = stmt.where(
            or_(
                Opportunity.comp_max.is_(None),
                # One figure is not a top (margin.posted_comp_max, D-SCORE-39662).
                and_(Opportunity.comp_min.is_not(None),
                     Opportunity.comp_min == Opportunity.comp_max),
                Opportunity.comp_source == "inferred",
                ~native,
                ~comparable,
                Opportunity.comp_max >= f.pay_min,
            )
        )
    if f.work_type in ("remote", "hybrid", "onsite"):
        stmt = stmt.where(Opportunity.remote_type == f.work_type)
    if f.posted_days:
        cutoff = iso(datetime.now(UTC) - timedelta(days=f.posted_days))
        posted = func.coalesce(Opportunity.date_posted, Opportunity.first_seen_at)
        stmt = stmt.where(posted >= cutoff)
    if f.warnings == "no_ghost":
        stmt = stmt.where(Opportunity.ghost_score < GHOST_WARN)
    elif f.warnings == "review":
        if f.grouped:  # the same meaning as the Your call chip: roles you have not decided
            stmt = stmt.where(needs_decision_clause(f.track))
        else:
            stmt = stmt.where(your_call_clause())
    if f.kind == "signals":
        stmt = stmt.where(Opportunity.opp_type == "trigger_event")
    elif f.kind == "opportunities":
        stmt = stmt.where(Opportunity.opp_type != "trigger_event")
    if f.liveness:
        stmt = stmt.where(Opportunity.liveness == f.liveness)
    if f.legitimacy:
        stmt = stmt.where(func.json_extract(Evaluation.legitimacy, "$.status") == f.legitimacy)
    return stmt


# The ghost score at or above which a row carries the warning icon (kestrel.web.routes_pages
# already treated 0.6 as "may be a ghost posting").
GHOST_WARN = 0.6


def saved_clause():
    """EXISTS the operator's Save for later for this role (kestrel.services.saved_roles)."""
    from kestrel.services.saved_roles import PREFIX

    return (
        select(Setting.key)
        .where(Setting.key == literal(PREFIX).concat(cast(Opportunity.id, String)))
        .correlate(Opportunity)
        .exists()
    )


def local_day_start_iso(now: datetime | None = None) -> str:
    """Midnight today on the operator's clock, as the UTC ISO text `first_seen_at` is stored in.
    "New today" follows the local day like every other "today" in the app (D-UI-9); a UTC cut
    reset the chip at 7pm in a US time zone and emptied it of everything seen earlier that day."""
    local = (now or datetime.now(UTC)).astimezone()
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return iso(start.astimezone(UTC))


def _base_stmt(f: OppFilters, *cols):
    latest = _latest_eval_subq()
    stmt = (
        select(*(cols or (Opportunity, Evaluation, Org.name, Source.name, Pursuit.id)))
        .select_from(Opportunity)
        .join(latest, latest.c.opportunity_id == Opportunity.id, isouter=True)
        .join(Evaluation, Evaluation.id == latest.c.eid, isouter=True)
        .join(Org, Org.id == Opportunity.org_id, isouter=True)
        .join(Source, Source.id == Opportunity.source_id, isouter=True)
        # pursuit.opportunity_id is unique, so this join never multiplies rows.
        .join(Pursuit, Pursuit.opportunity_id == Opportunity.id, isouter=True)
    )
    return _apply_filters(stmt, f)


async def quarantined_count(session: AsyncSession, track: str | None = None) -> int:
    """How many active opportunities sit in the quarantined stage, for the chip's count."""
    stmt = (
        select(func.count())
        .select_from(Opportunity)
        .where(
            Opportunity.stage == "quarantined", Opportunity.archived_at.is_(None),
            opp_visible_clause(),
        )
    )
    if track in ("employment", "consulting"):
        stmt = stmt.where(Opportunity.track == track)
    return (await session.execute(stmt)).scalar_one()


async def any_opportunities(session: AsyncSession, track: str | None = None) -> bool:
    """Whether the pipeline has ever ingested anything (archived included), so an empty list can
    say "nothing ingested yet" rather than "nothing matches" when that is the truth."""
    stmt = select(func.count()).select_from(Opportunity)
    if track in ("employment", "consulting"):
        stmt = stmt.where(Opportunity.track == track)
    return (await session.execute(stmt)).scalar_one() > 0


# Consulting's Signals tab (D-UI-96): the stored trigger event types, grouped into the four chips
# the operator reads. Anything else (a security incident, a compliance duty) is "Other".
SIGNAL_TYPES: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("leadership", "Leadership change", frozenset({"cio_departure", "cto_departure"})),
    ("acquisition", "Acquisition", frozenset({"acquisition", "divestiture", "pe_investment"})),
    ("expansion", "Expansion", frozenset({"expansion", "rapid_it_hiring"})),
    ("funding", "Funding", frozenset({"funding_round"})),
)


def signal_type(opp: Opportunity) -> tuple[str, str]:
    """(chip key, chip label) for a trigger event."""
    event = str((opp.trigger_data or {}).get("event_type") or "")
    for key, label, kinds in SIGNAL_TYPES:
        if event in kinds:
            return key, label
    return "other", "Other"


@dataclass
class SignalRow:
    opp: Opportunity
    ev: Evaluation | None
    org_name: str | None
    pursuit_id: int | None
    type_key: str
    type_label: str
    view: dict | None = None

    @property
    def score(self) -> float | None:
        if self.ev is None:
            return None
        return self.ev.score if self.ev.score is not None else self.ev.weighted_score


async def list_signals(
    session: AsyncSession, f: OppFilters, *, limit: int = 200
) -> list[SignalRow]:
    """Every trigger event on the track (newest first, capped), with its evaluation if one ran.
    `f.hidden_only` lists the Not relevant ones. Chips and the week split are the caller's."""
    flt = replace(f, kind="signals", grouped=False)
    stmt = _base_stmt(flt, Opportunity, Evaluation, Org.name, Pursuit.id).order_by(
        Opportunity.first_seen_at.desc(), Opportunity.id.desc()
    )
    rows = (await session.execute(stmt.limit(limit))).all()
    out = []
    for o, e, on, pid in rows:
        key, label = signal_type(o)
        out.append(SignalRow(opp=o, ev=e, org_name=on or o.org_name, pursuit_id=pid,
                             type_key=key, type_label=label))
    return out


async def needs_decision_count(session: AsyncSession, track: str | None) -> int:
    """How many roles need a decision (needs_decision_clause). The one number behind Today's
    Decisions waiting, the Pipeline Your call chip and any alert that counts decisions."""
    stmt = _with_operator(
        _base_stmt(OppFilters(track=track, grouped=True), func.count(Opportunity.id))
    ).where(needs_decision_clause(track))
    return int((await session.execute(stmt)).scalar_one() or 0)


async def chip_counts(session: AsyncSession, f: OppFilters) -> dict[str, int]:
    """The numbers on Pipeline's chips (D-UI-96): over the track's visible roles, not over the
    search or the other chips, so a chip says what it would show on its own. `failed` is the
    Needs another try count (failure_summary, removed roles excluded), the one number every
    surface shows for what needs the operator (D-UI-70)."""
    base = OppFilters(track=f.track, grouped=True)

    async def count(flt: OppFilters, *where) -> int:
        stmt = _with_operator(_base_stmt(flt, func.count(Opportunity.id)))
        for w in where:
            stmt = stmt.where(w)
        return int((await session.execute(stmt)).scalar_one() or 0)

    out = {
        "all": await count(base, _group_expr() != _G[GROUP_NOT_FIT]),
        "shortlist": await count(replace(base, shortlisted=True)),
        "your_call": await count(replace(base, needs_review=True)),
        "scored": await count(replace(base, stage="t2_done")),
        "new_today": await count(replace(base, new_today=True)),
        "saved": await count(replace(base, saved=True)),
    }
    out["failed"] = await open_quarantine_count(session, f.track)
    return out


# What a list row never reads (D-PERF-3): the posting body and raw payload, and the model's raw
# reply and per-dimension prose. Deferred, so a page of 25 rows per group does not pull the
# megabytes the detail page alone needs. A page that did touch one would fail loudly in async
# (MissingGreenlet), and the list tests read every column the templates print.
_LIST_DEFERS = (
    defer(Opportunity.description_md), defer(Opportunity.previous_description_md),
    defer(Opportunity.raw), defer(Evaluation.raw_response), defer(Evaluation.dimensions),
)


async def list_opportunities(session: AsyncSession, f: OppFilters) -> OppPage:
    col, desc = _SORTS.get(f.sort, _SORTS["score"])
    if f.grouped and f.sort == "score":
        # "Best fit" sorts by the one fit number a row shows (fit.Fit.score), which falls back
        # to the weighted score when the holistic one is missing.
        col = func.coalesce(Evaluation.score, Evaluation.weighted_score)
    order = col.desc() if desc else col.asc()
    page_size = max(1, min(f.page_size, 200))
    page = max(1, f.page)
    if not f.grouped:
        stmt = _base_stmt(f).options(*_LIST_DEFERS).order_by(order, Opportunity.id.desc())
        rows = (
            await session.execute(stmt.limit(page_size).offset((page - 1) * page_size))
        ).all()
        # total over the same filter set (count of the filtered rows)
        count_stmt = select(func.count()).select_from(_base_stmt(f).subquery())
        total = (await session.execute(count_stmt)).scalar_one()
        return OppPage(
            rows=[
                OppRow(opp=o, ev=e, org_name=on, source_name=sn, summary=row_summary(e),
                       pursuit_id=pid, fit=row_fit(o, e))
                for (o, e, on, sn, pid) in rows
            ],
            total=total,
            page=page,
            page_size=page_size,
        )

    # Grouped: the same joins plus the operator's latest label. The visible groups each give
    # their first `limits[group]` rows (25 by default, Show 25 more raises one group's number),
    # in `order` inside the group; Not a fit is its own section, paged alone (D-UI-62). The
    # per-group counts below are over the whole filter set.
    grp = _group_expr()
    not_fit = _G[GROUP_NOT_FIT]
    cols = (
        Opportunity, Evaluation, Org.name, Source.name, Pursuit.id, Pursuit.closed_at,
        Pursuit.status, VerdictOverride.operator_verdict, VerdictOverride.operator_score,
        # A removed role is neither scored nor failed: it sits in the unscored group unless a
        # task is scoring it, as _group_expr does (D-UI-133, issue #90).
        live_scoring_exists().label("live"),
        scoring_task_exists().label("queued"),
        _retry_removed(Opportunity.id).label("removed"),
        saved_clause().label("saved"),
    )

    def _group_stmt(key: str):
        return (
            _with_operator(_base_stmt(f, *cols))
            .options(*_LIST_DEFERS)
            .where(grp == _G[key])
            .order_by(order, Opportunity.id.desc())
        )

    rows: list = []
    if f.section == "not_fit":
        stmt = _group_stmt(GROUP_NOT_FIT)
        rows = (await session.execute(stmt.limit(page_size).offset((page - 1) * page_size))).all()
    else:
        # The group is computed once per role, not once per group: one statement ranks every
        # role inside its group (the list's own order, newest id last), keeps each visible
        # group's first `take`, and the rows themselves are then read by id.
        takes = {
            key: max(1, int(f.limits.get(key) or GROUP_ROWS))
            for key in GROUP_ORDER if key != GROUP_NOT_FIT
        }
        ranked = (
            _with_operator(
                _base_stmt(
                    f, Opportunity.id.label("oid"), grp.label("g"),
                    func.row_number().over(
                        partition_by=grp, order_by=(order, Opportunity.id.desc())
                    ).label("rn"),
                )
            )
        ).subquery()
        kept = (
            await session.execute(
                select(ranked.c.oid, ranked.c.g, ranked.c.rn).where(
                    or_(*(and_(ranked.c.g == _G[k], ranked.c.rn <= n) for k, n in takes.items()))
                )
            )
        ).all()
        place = {int(oid): (int(g), int(rn)) for oid, g, rn in kept}
        if place:
            got = (
                await session.execute(
                    _with_operator(_base_stmt(f, *cols))
                    .options(*_LIST_DEFERS)
                    .where(Opportunity.id.in_(list(place)))
                )
            ).all()
            rows = sorted(got, key=lambda r: place[r[0].id])
    counts_stmt = _with_operator(
        _base_stmt(
            f, grp.label("g"), (Opportunity.stage == "t0_reject").label("rule"), func.count()
        )
    ).group_by("g", "rule")
    group_counts = dict.fromkeys(GROUP_ORDER, 0)
    rule_rejects = 0
    for g, rule, n in (await session.execute(counts_stmt)).all():
        key = GROUP_ORDER[int(g)]
        group_counts[key] += n
        if key == GROUP_NOT_FIT and rule:
            rule_rejects += n
    out = [
        OppRow(
            opp=o, ev=e, org_name=on, source_name=sn, summary=row_summary(e),
            pursuit_id=pid,
            pursuit_status=pstatus if pid is not None and closed is None else None,
            fit=row_fit(o, e, pursued=pid is not None and closed is None,
                        pursuit_status=pstatus, operator_verdict=ov, live=bool(lv),
                        removed=bool(rm), queued=bool(qd)),
            mine=fit_word_for_verdict(ov, os_),
            removed=bool(rm), saved=bool(sv),
        )
        for (o, e, on, sn, pid, closed, pstatus, ov, os_, lv, qd, rm, sv) in rows
    ]
    await scoring_states(session, out)
    await attach_rescoring(session, out)
    await attach_twins(session, out)
    failed_ids: list[int] = []
    if group_counts.get(GROUP_FAILED):
        failed_ids = [
            int(i)
            for i in (
                await session.execute(
                    _with_operator(_base_stmt(f, Opportunity.id))
                    .where(failed_scoring_clause())
                    .order_by(Opportunity.id.desc())
                    .limit(_FAILED_IDS_CAP)
                )
            ).scalars()
        ]
    from kestrel.web.fit import rule_word

    by_rule: dict[str, int] = {}
    if rule_rejects:
        reasons = (
            await session.execute(
                _with_operator(
                    _base_stmt(f, Opportunity.stage_reason, func.count())
                ).where(grp == not_fit, Opportunity.stage == "t0_reject")
                .group_by(Opportunity.stage_reason)
            )
        ).all()
        for reason, n in reasons:
            word = rule_word([reason] if reason else [])
            by_rule[word] = by_rule.get(word, 0) + int(n)
    paged = (
        group_counts[GROUP_NOT_FIT] if f.section == "not_fit"
        else sum(n for k, n in group_counts.items() if k != GROUP_NOT_FIT)
    )
    return OppPage(
        rows=out,
        total=paged,
        page=page,
        page_size=page_size,
        group_counts=group_counts,
        rule_rejects=rule_rejects,
        not_fit_rules=sorted(by_rule.items(), key=lambda kv: (-kv[1], kv[0])),
        failed_ids=failed_ids,
    )


async def group_role_ids(session: AsyncSession, f: OppFilters, group: str) -> list[int]:
    """Every role in one Pipeline fit group over the WHOLE filter set, in the order the list
    shows them (the sort inside the group, then newest id), never only the rows drawn. A bulk
    action that names a group resolves it here at action time (issue #116, D-PIPE-116), so the
    roles it changes are the roles the group holds now."""
    if group not in GROUP_ORDER or group == GROUP_NOT_FIT:
        return []
    col, desc = _SORTS.get(f.sort, _SORTS["score"])
    if f.sort == "score":
        col = func.coalesce(Evaluation.score, Evaluation.weighted_score)
    order = col.desc() if desc else col.asc()
    stmt = (
        _with_operator(_base_stmt(f, Opportunity.id))
        .where(_group_expr() == _G[group])
        .order_by(order, Opportunity.id.desc())
    )
    return [int(i) for i in (await session.execute(stmt)).scalars()]


async def group_counts_by_track(session: AsyncSession) -> dict[str, dict[str, int]]:
    """{track: {group: roles}} for every Pipeline fit group, in ONE statement: the Pipeline's own
    base statement and `_group_expr`, grouped, so the nav badge, the status rail, the tray and
    Today's Review count read the same numbers the Pipeline's group headers do and load no row
    (D-PERF-2). A track with no role is absent."""
    stmt = _with_operator(
        _base_stmt(
            OppFilters(track=None), Opportunity.track, _group_expr().label("g"), func.count()
        )
    ).group_by(Opportunity.track, "g")
    out: dict[str, dict[str, int]] = {}
    for track, g, n in (await session.execute(stmt)).all():
        out.setdefault(track, dict.fromkeys(GROUP_ORDER, 0))[GROUP_ORDER[int(g)]] += int(n)
    return out


def group_total(counts: dict[str, dict[str, int]], group: str, track: str | None) -> int:
    """One group's count over `track`, or over every track when it is None."""
    return sum(c.get(group, 0) for t, c in counts.items() if track is None or t == track)


async def sequence_ids(session: AsyncSession, f: OppFilters, per_group: int = 200) -> list[int]:
    """The ids list_opportunities(grouped) would draw, in its order: each visible group in
    GROUP_ORDER (Not a fit is its own section and never part of it), the first `per_group` of
    each in the list's sort, then newest id. One statement over (id, group) only, so Previous
    and Next on a role page never hydrate a description or a model reply (D-PERF-2)."""
    col, desc = _SORTS.get(f.sort, _SORTS["score"])
    if f.grouped and f.sort == "score":
        col = func.coalesce(Evaluation.score, Evaluation.weighted_score)
    order = col.desc() if desc else col.asc()
    grp = _group_expr()
    if f.section == "not_fit":  # that section alone, paged, as list_opportunities draws it
        size = max(1, min(per_group, 200))
        stmt = (
            _with_operator(_base_stmt(f, Opportunity.id))
            .where(grp == _G[GROUP_NOT_FIT])
            .order_by(order, Opportunity.id.desc())
            .limit(size).offset((max(1, f.page) - 1) * size)
        )
        return [int(i) for i in (await session.execute(stmt)).scalars()]
    stmt = (
        _with_operator(_base_stmt(f, Opportunity.id, grp.label("g")))
        .where(grp != _G[GROUP_NOT_FIT])
        .order_by(grp, order, Opportunity.id.desc())
    )
    taken: dict[int, int] = {}
    ids: list[int] = []
    for oid, g in (await session.execute(stmt)).all():
        n = taken.get(g, 0)
        if n < per_group:
            taken[g] = n + 1
            ids.append(int(oid))
    return ids


async def get_detail(session: AsyncSession, opp_id: int) -> dict[str, Any] | None:
    opp = await session.get(Opportunity, opp_id)
    if opp is None:
        return None
    ev = await latest_evaluation(session, opp_id)
    org = await session.get(Org, opp.org_id) if opp.org_id else None
    source = await session.get(Source, opp.source_id) if opp.source_id else None
    dedup_members: list[Opportunity] = []
    if opp.dedup_group_id:
        dedup_members = list(
            (
                await session.execute(
                    select(Opportunity).where(
                        Opportunity.dedup_group_id == opp.dedup_group_id,
                        Opportunity.id != opp.id,
                    )
                )
            ).scalars()
        )
    override = (
        await session.execute(
            select(VerdictOverride)
            .where(VerdictOverride.opportunity_id == opp_id)
            .order_by(VerdictOverride.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    from kestrel.pipeline.context import comp_intel_summary
    from kestrel.web.redact import confidential, redact_json

    comp_intel = await comp_intel_summary(session, opp)  # None -> "insufficient data (n<5)"
    # A display copy of the evaluation's JSON fields with confidential-mode redaction applied.
    # The Tier 2 prose (blocks, dimension rationale, blocker detail, legitimacy) names the
    # employer routinely, and every reader of this dict (row expansion, detail, the JSON API) was
    # rendering it raw while redacting only `org`. A separate copy rather than an in-place edit,
    # so the ORM row is never mutated inside a session that might later commit.
    conf, mapping = await confidential(session)
    ev_json = {
        "blocks": redact_json(ev.blocks, mapping, enabled=conf) if ev else None,
        "dimensions": redact_json(ev.dimensions, mapping, enabled=conf) if ev else None,
        "blockers": redact_json(ev.blockers, mapping, enabled=conf) if ev else None,
        "legitimacy": redact_json(ev.legitimacy, mapping, enabled=conf) if ev else None,
    }
    return {
        "opp": opp,
        "ev": ev,
        "ev_json": ev_json,
        "org": org,
        "source": source,
        "dedup_members": dedup_members,
        "override": override,
        "comp_intel": comp_intel,
    }


def shown_transmission_error(stored: str) -> str:
    """What a person may read from a deeper-read failure stored on the transmission.

    A formatted record shows its sentence (`shown_failure`). A refusal is decided only from
    Kestrel's own refusal marker: the sentence of a formatted record, or a stored line that is
    itself that marker. A provider decline is the provider's text after Kestrel's prefix, so it
    shows the provider-refusal sentence and is never read as a refusal Kestrel made. A raw
    exception line (`send failed: RuntimeError: ...`, `RuntimeError: ...`, or a class that is
    not a builtin) is `plain_error`'s sentence. The during-send audit field is not shown."""
    from kestrel.web.errors import plain_error

    record = stored[:-len(DURING_SEND_FIELD)] if stored.endswith(DURING_SEND_FIELD) else stored
    if DETAIL_MARK in record:
        return shown_failure(record)
    body = record[len("send failed: "):] if record.startswith("send failed: ") else record
    head, sep, _rest = body.partition(": ")
    if sep and head.isidentifier():
        import builtins

        cls = getattr(builtins, head, None)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            try:
                exc: BaseException = cls()
            except TypeError:
                exc = RuntimeError()
            return plain_error(exc)
        return plain_error(RuntimeError())
    if record.startswith(PROVIDER_DECLINED_PREFIX):
        return MODEL_REFUSED
    words = refused_send_words(record)
    if words is not None:
        return words
    return shown_failure(record)


def _said(verdict: str | None, score: float | None) -> str:
    """A stored verdict as the operator's word (kestrel.web.fit) for the History tab."""
    if verdict == "keep":
        return "kept for a full read"
    if verdict == "kill":
        return "screened out"
    return fit_word_for_verdict(verdict, score) or verdict or "no verdict"


async def opportunity_history(session: AsyncSession, opp_id: int) -> list[dict[str, Any]]:
    """The History tab of the opportunity detail: every evaluation by tier, every label the
    operator gave (verdict overrides and label rows), the pursuit's status changes, and every Tier
    3 transmission with what it cost. Newest first. Plain dicts, so the route can redact the free
    text (reasons and notes name the employer) with redact_json before rendering.

    Each item: {"at": iso, "kind": evaluation|label|status|transmission, "label": short heading,
    "detail": one line, "cost_usd": float|None}."""
    items: list[dict[str, Any]] = []

    evals = (
        await session.execute(
            select(Evaluation)
            .where(Evaluation.opportunity_id == opp_id)
            .order_by(Evaluation.id.desc())
        )
    ).scalars()
    for ev in evals:
        score = f" {ev.score:.2f}" if ev.score is not None else ""
        model = ev.model or "unknown model"
        prompt = f", prompt {ev.prompt_version}" if ev.prompt_version else ""
        detail = f"{_said(ev.verdict, ev.score)}{score} by {model}{prompt}"
        if ev.verdict_model and ev.verdict_model != ev.verdict:
            detail += f"; the model said {_said(ev.verdict_model, ev.score)}"
        if ev.forced_by:
            detail += f"; forced by {ev.forced_by}"
        items.append(
            {
                "at": ev.created_at or "", "kind": "evaluation",
                "label": f"Tier {ev.tier} evaluation", "detail": detail, "cost_usd": None,
                # What the Role page's History tab words differently (role_view.history_timeline).
                "tier": ev.tier, "model": ev.model, "prompt": ev.prompt_version,
                "score": ev.score, "verdict": ev.verdict,
            }
        )

    overrides = (
        await session.execute(
            select(VerdictOverride)
            .where(VerdictOverride.opportunity_id == opp_id)
            .order_by(VerdictOverride.id.desc())
        )
    ).scalars()
    for ov in overrides:
        agreed = ov.operator_verdict == ov.system_verdict and ov.operator_score == ov.system_score
        head = "Agreed with the system" if agreed else "Your call"
        score = f" ({ov.operator_score:.1f})" if ov.operator_score is not None else ""
        detail = f"{_said(ov.operator_verdict, ov.operator_score)}{score}"
        if ov.system_verdict and not agreed:
            sys_score = f" {ov.system_score:.2f}" if ov.system_score is not None else ""
            detail += f"; the system said {_said(ov.system_verdict, ov.system_score)}{sys_score}"
        if ov.reason:
            detail += f". {ov.reason}"
        items.append(
            {"at": ov.created_at or "", "kind": "label", "label": head, "detail": detail,
             "cost_usd": None}
        )

    labels = (
        await session.execute(
            select(Label).where(Label.opportunity_id == opp_id).order_by(Label.id.desc())
        )
    ).scalars()
    for lb in labels:
        score = f" ({lb.score:.1f})" if lb.score is not None else ""
        detail = f"{lb.verdict or 'no verdict'}{score}"
        if lb.rationale:
            detail += f". {lb.rationale}"
        items.append(
            {"at": lb.created_at or "", "kind": "label", "label": f"Label ({lb.source})",
             "detail": detail, "cost_usd": None}
        )

    pursuit = (
        await session.execute(select(Pursuit).where(Pursuit.opportunity_id == opp_id))
    ).scalar_one_or_none()
    if pursuit is not None:
        events = (
            await session.execute(
                select(StatusEvent)
                .where(StatusEvent.pursuit_id == pursuit.id)
                .order_by(StatusEvent.id.desc())
            )
        ).scalars()
        n_events = 0
        for e in events:
            n_events += 1
            detail = f"{e.from_status or 'start'} to {e.to_status}"
            if e.note:
                detail += f". {e.note}"
            items.append(
                {"at": e.occurred_at or "", "kind": "status", "label": "Pursuit status",
                 "detail": detail, "cost_usd": None}
            )
        if n_events == 0:
            # A pursuit created by Start pursuit has no status event yet; still show it exists.
            items.append(
                {"at": pursuit.last_activity_at or pursuit.applied_at or "", "kind": "status",
                 "label": "Pursuit started", "detail": f"status {pursuit.status}",
                 "cost_usd": None}
            )
        if pursuit.outcome:
            detail = pursuit.outcome
            if pursuit.outcome_reason:
                detail += f". {pursuit.outcome_reason}"
            items.append(
                {"at": pursuit.closed_at or "", "kind": "status", "label": "Outcome",
                 "detail": detail, "cost_usd": None}
            )

    sends = (
        await session.execute(
            select(FrontierTransmission)
            .where(FrontierTransmission.opportunity_id == opp_id)
            .order_by(FrontierTransmission.id.desc())
        )
    ).scalars()
    for t in sends:
        detail = f"{t.status} to {t.provider} ({t.model}), about {t.prompt_tokens_estimate} tokens"
        if t.prompt_tokens is not None:
            detail += f"; billed {t.prompt_tokens} in"
            if t.completion_tokens is not None:
                detail += f", {t.completion_tokens} out"
        detail += "; employer redacted" if t.confidential else "; employer not redacted"
        if t.error:
            detail += f". {shown_transmission_error(t.error)}"
        items.append(
            {"at": t.created_at or "", "kind": "transmission",
             "label": f"Deeper read sent to {provider_display(t.base_url, t.provider)}",
             "detail": detail, "cost_usd": t.cost_usd}
        )

    items.sort(key=lambda i: i["at"], reverse=True)
    return items


_PROVIDER_HOSTS = (
    ("openrouter", "OpenRouter"), ("anthropic", "Anthropic"), ("openai", "OpenAI"),
    ("openmodel", "OpenModel"),
)


def provider_display(base_url: str | None, backend: str | None) -> str:
    """The provider as the operator knows it (OpenRouter, Anthropic...), read from where the
    send went; a service of the person's own by its name and the address it went to; the host
    itself for any other OpenAI-compatible service. Never the internal backend name
    ("frontier") unless nothing else is known."""
    from urllib.parse import urlsplit

    from kestrel.services.other_service import label as own_label

    own = own_label(backend)
    if own:
        return f"{own} ({base_url})" if base_url else own

    host = (urlsplit(base_url or "").hostname or "").lower()
    if host == "opencode.ai" and urlsplit(base_url or "").path.startswith("/inference/go/"):
        return "OpenCode Go"
    for needle, label in _PROVIDER_HOSTS:
        if needle in host:
            return label
    return host or (backend or "the online model")


def not_a_letter():
    """A DocRender row that is a tailored document. A saved cover letter or engagement outline
    (template "cover_letter" / "engagement_outline") is the same table but is opened from its own
    row, never as a resume version."""
    from kestrel.docs.letters import LETTER_TEMPLATES

    return or_(DocRender.template.is_(None), DocRender.template.notin_(LETTER_TEMPLATES))


async def opportunity_renders(session: AsyncSession, opp_id: int) -> list[dict[str, Any]]:
    """Documents rendered for this opportunity (the Documents tab and card), newest first, each
    with its master so the row can say "Executive resume" rather than a master id."""
    rows = (
        await session.execute(
            select(DocRender, DocMaster)
            .join(DocMaster, DocMaster.id == DocRender.doc_master_id, isouter=True)
            .where(DocRender.opportunity_id == opp_id, not_a_letter())
            .order_by(DocRender.id.desc())
        )
    ).all()
    return [{"render": r, "master": m} for (r, m) in rows]


async def org_context(session: AsyncSession, org_id: int | None) -> dict[str, Any]:
    """The Organization tab: the latest research pass and the contacts on file for the org. Both
    are returned as plain JSON-shaped values so the route can redact them (the research summary
    and contact notes name the employer in free text)."""
    if org_id is None:
        return {"research": None, "contacts": []}
    research = (
        await session.execute(
            select(OrgResearch)
            .where(OrgResearch.org_id == org_id)
            .order_by(OrgResearch.researched_at.desc(), OrgResearch.id.desc())
            .limit(1)
        )
    ).scalars().first()
    contacts = (
        await session.execute(
            select(Contact)
            .where(Contact.org_id == org_id, not_imported_connection())
            .order_by(Contact.name)
        )
    ).scalars().all()
    research_json = None
    if research is not None:
        research_json = {
            "summary_md": (refusal_shown(research.summary_md,
                                         failed=bool(research.insufficient_sources))
                           if research.summary_md else research.summary_md),
            "signals": research.signals or [],
            "unknowns": research.unknowns or [],
            "angle": research.angle,
            "researched_at": research.researched_at,
            "ttl_days": research.ttl_days,
            "insufficient_sources": bool(research.insufficient_sources),
        }
    contacts_json = [
        {
            "id": c.id, "name": c.name, "title": c.title, "contact_type": c.contact_type,
            "linkedin_url": safe_web_url(c.linkedin_url),
            "email": c.email, "confidence": c.confidence,
            "relationship": c.relationship,
        }
        for c in contacts
    ]
    return {"research": research_json, "contacts": contacts_json}


async def record_override(
    session: AsyncSession,
    *,
    opp_id: int,
    mode: str,  # agree | adjust | override
    operator_verdict: str | None = None,
    operator_score: float | None = None,
    reason: str | None = None,
    dimension_corrections: dict | None = None,
    commit: bool = True,
) -> VerdictOverride | None:
    """Write a verdict_override row (SPEC-INTERFACES 2.1). This is the label the learning loop
    consumes. 'agree' records the system verdict/score as the operator's; 'adjust' keeps the verdict
    but sets the operator's score; 'override' sets the operator's verdict and requires a reason.

    `commit=False` only flushes, so a caller can write the label in the same transaction as the
    change it describes (Add to my shortlist: the pursuit and its label land together or not at
    all)."""
    opp = await session.get(Opportunity, opp_id)
    if opp is None:
        return None
    ev = await latest_evaluation(session, opp_id)
    sys_verdict = ev.verdict if ev else None
    sys_score = ev.score if ev else None

    if mode == "agree":
        op_verdict, op_score = sys_verdict, sys_score
    elif mode == "adjust":
        op_verdict, op_score = sys_verdict, operator_score
    else:  # override
        op_verdict, op_score = operator_verdict, operator_score

    row = VerdictOverride(
        opportunity_id=opp_id,
        evaluation_id=ev.id if ev else None,
        system_verdict=sys_verdict,
        system_score=sys_score,
        operator_verdict=op_verdict,
        operator_score=op_score,
        reason=reason,
        dimension_corrections=dimension_corrections,
        created_at=utcnow_iso(),
    )
    session.add(row)
    if not commit:
        await session.flush()
        return row
    await session.commit()
    await session.refresh(row)
    return row


async def latest_override(session: AsyncSession, opp_id: int) -> VerdictOverride | None:
    return (
        await session.execute(
            select(VerdictOverride)
            .where(VerdictOverride.opportunity_id == opp_id)
            .order_by(VerdictOverride.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def live_activity(session: AsyncSession) -> dict[str, Any]:
    """A live picture of pipeline work from the task queue and the latest run (SPEC-INTERFACES 2.1
    /runs). Task counts are live even mid-run, before a Run row's summary counts are written."""
    from kestrel.db.base import utcnow_iso
    from kestrel.queue.queue import in_flight

    # Pending and leased counts are only work the worker can run: the queue's in-flight predicate
    # (review finding 1), so a switched-off track's held tasks never make the scan look running.
    # Finished counts (done, dead, cancelled) are kept for the Runs page table.
    task_rows = (
        await session.execute(
            select(Task.type, Task.status, func.count())
            .where(
                Task.type.in_(("t1", "t2", "embed", "scrape")),
                or_(Task.status.not_in(("pending", "leased")), in_flight(utcnow_iso())),
            )
            .group_by(Task.type, Task.status)
        )
    ).all()
    tasks: dict[str, dict[str, int]] = {}
    for ttype, status, count in task_rows:
        tasks.setdefault(ttype, {})[status] = count
    latest = (
        await session.execute(select(Run).order_by(Run.id.desc()).limit(1))
    ).scalar_one_or_none()
    # Failures that still need the operator, never every row ever written (D-UI-70).
    quarantined = await open_quarantine_count(session)
    return {"tasks": tasks, "latest_run": latest, "quarantined": quarantined}


async def recent_scans(session: AsyncSession, limit: int = 10) -> list[dict[str, Any]]:
    """The latest scrape runs with their search's name, for the Runs page (D-UI-38): a scan is
    pipeline work too, and it used to be visible only on Sources."""
    rows = (
        await session.execute(
            select(ScrapeRun, Source.name)
            .join(Source, Source.id == ScrapeRun.source_id, isouter=True)
            .order_by(ScrapeRun.id.desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": r.id,
            "source": name or f"source {r.source_id}",
            "status": r.status,
            "started_at": r.started_at,
            "finished_at": r.finished_at,
            "new": int((r.counts or {}).get("new", 0) or 0),
            "error": (r.error or "")[:160] or None,
            "model": run_model.label_of(r.counts),  # D-UI-72: "<model> (this run only)"
        }
        for r, name in rows
    ]


async def list_runs(session: AsyncSession, limit: int = 25) -> list[Run]:
    return list(
        (
            await session.execute(select(Run).order_by(Run.id.desc()).limit(limit))
        ).scalars()
    )


def _badge_tone(word: str | None) -> str:
    """good, warn or muted for a board badge, from the same fit word it prints."""
    if word in ("strong fit", "good fit"):
        return "good"
    return "warn" if word == "maybe" else "muted"


async def lookup_by_urls(session: AsyncSession, urls: list[str]) -> dict[str, dict]:
    """POST /api/opportunities/lookup: per known URL its id/score/verdict/ghost. Powers the
    extension's seen-badge (SPEC-INTERFACES 3)."""
    out: dict[str, dict] = {}
    if not urls:
        return out
    # One query, not one per matched opportunity: the extension calls this on every DOM mutation
    # batch (about every 800ms on a busy board), so an N+1 here was a steady load on the loop.
    latest = _latest_eval_subq()
    rows = (
        await session.execute(
            select(Opportunity, Evaluation, Pursuit.applied_at)
            .join(latest, latest.c.opportunity_id == Opportunity.id, isouter=True)
            .join(Evaluation, Evaluation.id == latest.c.eid, isouter=True)
            .join(Pursuit, Pursuit.opportunity_id == Opportunity.id, isouter=True)
            .where(Opportunity.url.in_(urls))
        )
    ).all()
    from kestrel.services.extension import is_waiting

    for opp, ev, applied_at in rows:
        out[opp.url] = {
            "id": opp.id,
            "score": ev.score if ev else None,
            "verdict": ev.verdict if ev else None,
            "stage": opp.stage,
            "ghost_score": opp.ghost_score,
            # The badge's Closed look reads this (issue #186: it was read but never sent).
            "liveness": opp.liveness,
            "needs_description": is_waiting(opp),
            # The app's own fit words and their tone, so the badge never maps verdicts itself.
            "fit_word": fit_word_for_verdict(ev.verdict, ev.score) if ev else None,
            "tone": _badge_tone(fit_word_for_verdict(ev.verdict, ev.score) if ev else None),
            "applied_at": applied_at,
        }
    return out


# ----------------------------------------------------- Details for support (#214, D-PRIV-953)
# Plain sqlite3 on the private connection kestrel.web.support_view opens in a thread (as the
# diagnostics zip reads), never the app's engine.
SUPPORT_NARROWED = (("opportunity", "id"), ("evaluation", "opportunity_id"),
                    ("task", "opportunity_id"), ("quarantine", "opportunity_id"))


def support_role_exists(conn: sqlite3.Connection, opp_id: int) -> bool:
    return conn.execute("SELECT 1 FROM opportunity WHERE id = ?", (opp_id,)).fetchone() is not None


# What a narrowing view lets through for a stored value of the wrong type or size: a text the
# support view's own field checks never accept, so the field prints "hidden". The builders read
# it as ordinary text, so they never stop on it.
SUPPORT_BAD = "'(hidden)'"
_FLAG_NAMES = ("rescore", "requested", "score_stub", "tier0_override", "changed", "lane",
               "deferred")


def _whole(column: str) -> str:
    return (f"CASE WHEN {column} IS NULL THEN NULL WHEN typeof({column}) = 'integer' "
            f"THEN {column} ELSE {SUPPORT_BAD} END AS {column}")


def _number(column: str) -> str:
    return (f"CASE WHEN {column} IS NULL THEN NULL WHEN typeof({column}) IN ('integer', 'real') "
            f"THEN {column} ELSE {SUPPORT_BAD} END AS {column}")


def _text(column: str, limit: int) -> str:
    return (f"CASE WHEN {column} IS NULL THEN NULL WHEN typeof({column}) <> 'text' "
            f"THEN {SUPPORT_BAD} WHEN length({column}) > {limit} THEN {SUPPORT_BAD} "
            f"ELSE {column} END AS {column}")


def _left_out(column: str) -> str:
    return f"NULL AS {column}"


def _flag(name: str) -> str:
    path = f"'$.{name}'"
    return (f"'{name}', CASE WHEN json_type(payload, {path}) = 'true' THEN 1 "
            f"WHEN json_type(payload, {path}) IN ('integer', 'real') "
            f"AND json_extract(payload, {path}) <> 0 THEN 1 ELSE NULL END")


# Each narrowing view lists the columns the zip's builders read, by name. A column the support
# view shows passes only with its own type and size (else SUPPORT_BAD); a column it never shows
# (titles, addresses, raw replies, prose) is NULL, so no builder ever parses it. A column a
# later builder reads that is not listed here makes that builder's query fail, and the view
# then shows nothing (support_view.builder_rows): it fails closed.
def _payload(role: str) -> str:
    return (
        f"CASE WHEN typeof(payload) <> 'text' THEN json_object('opportunity_id', {role}) "
        f"WHEN NOT json_valid(payload) THEN json_object('opportunity_id', {role}) "
        f"ELSE json_object('opportunity_id', {role}, "
        + ", ".join(_flag(n) for n in _FLAG_NAMES) + ") END AS payload"
    )


_PAYLOAD = _payload("opportunity_id")
SUPPORT_COLUMNS: dict[str, tuple[str, ...]] = {
    "opportunity": (
        "id", _left_out("title"), _left_out("org_name"), _left_out("location_raw"),
        _left_out("country"), _left_out("state"), _left_out("city"), _left_out("remote_type"),
        _text("stage", 40), _text("stage_reason", 2000), _left_out("url"),
        _left_out("first_seen_at"), _left_out("date_posted"),
        "CASE WHEN typeof(source_id) = 'integer' THEN source_id ELSE NULL END AS source_id",
    ),
    "evaluation": (
        "id", "opportunity_id", _whole("tier"), _text("model", 200),
        _text("prompt_version", 100), _text("verdict", 40), _number("score"),
        _number("weighted_score"),
        # needs_review is read by the builder as bool(value): only a stored 0 or 1 reaches it,
        # and support_review_ok tells the view which ones were something else.
        "CASE WHEN typeof(needs_review) <> 'integer' THEN NULL "
        "WHEN needs_review IN (0, 1) THEN needs_review ELSE NULL END AS needs_review",
        "CASE WHEN typeof(needs_review) <> 'integer' THEN 0 "
        "WHEN needs_review IN (0, 1) THEN 1 ELSE 0 END AS support_review_ok",
        _left_out("dimensions"), _left_out("legitimacy"), _text("created_at", 40),
        _text("blockers", 200_000),  # parsed only; the view shows fixed words from it
    ),
    "task": (
        "id", "opportunity_id", _text("type", 40), _text("status", 20), _whole("priority"),
        _whole("attempts"), _text("last_error", 20000), _text("created_at", 40),
        _text("updated_at", 40), _PAYLOAD,
    ),
    "quarantine": (
        "id", "opportunity_id", _whole("tier"), _text("model", 200), _text("error", 20000),
        _whole("attempts"), _text("created_at", 40), _left_out("raw_response"),
    ),
}


def support_narrow(conn: sqlite3.Connection, opp_id: int) -> None:
    """TEMP views that hide every other role's rows on this connection, and pass each column
    the builders read only with its own type and size (SUPPORT_COLUMNS). SQLite resolves an
    unqualified table name in the temp schema first, and the views end with the connection."""
    oid = int(opp_id)
    for table, column in SUPPORT_NARROWED:
        shown = ", ".join(SUPPORT_COLUMNS[table])
        conn.execute(
            f"CREATE TEMP VIEW {table} AS SELECT {shown} FROM main.{table} WHERE {column} = {oid}"  # noqa: S608  identifiers and expressions are code constants, the id is an int
        )


def support_review_ok(conn: sqlite3.Connection) -> list[bool]:
    """For each evaluation, oldest first, whether its stored needs_review was a 0 or a 1. Call
    after support_narrow."""
    return [bool(ok) for (ok,) in conn.execute(
        "SELECT support_review_ok FROM evaluation ORDER BY id").fetchall()]


def support_blockers(conn: sqlite3.Connection, opp_id: int) -> list[Any]:
    """Each evaluation's stored blockers for one role, oldest first (the order role_rows lists
    the passes in). Raw values: the caller keeps only allowlisted words. Call after
    support_narrow."""
    # Through the narrowing view (support_narrow), so the read guard admits it.
    return [raw for (raw,) in conn.execute(
        "SELECT blockers FROM evaluation WHERE opportunity_id = ? ORDER BY id", (opp_id,)
    ).fetchall()]


# ------------------------------------------- Details for support on a run (#214 s2, D-PRIV-957)
# The run view narrows the tables the zip's run, task and quarantine builders read to one run:
# the run row by id, and tasks and quarantine rows by time, because nothing stores which run a
# task or quarantine row belongs to. A task is matched by its last change (updated_at) and a
# quarantine row by when it was made, each inside the run's window. The times are compared as
# instants (whole microseconds since 1970 UTC) by support_instant_us, the strict parser
# support_view registers on the connection (D-PRIV-959), never as text, inside the views.
SUPPORT_RUN_NARROWED = (("run", "id"), ("task", "updated_at"), ("quarantine", "created_at"))


def _count(path: str) -> str:
    """One whole-number count from the stored run counts, else NULL."""
    return (f"CASE WHEN json_type(counts, '{path}') = 'integer' "
            f"THEN json_extract(counts, '{path}') ELSE NULL END")


# The run counts the view shows: completed and errors for each tier the run row records. The rest
# of the stored counts (a sample, a per-board breakdown, anything added later) never reaches the
# builder. A stored value that is not JSON text becomes NULL.
_RUN_COUNTS = (
    "CASE WHEN typeof(counts) <> 'text' THEN NULL WHEN NOT json_valid(counts) THEN NULL "
    "ELSE json_object("
    + ", ".join(
        f"'{tier}', json_object('completed', {_count(f'$.{tier}.completed')}, "
        f"'errors', {_count(f'$.{tier}.errors')})"
        for tier in ("embed", "tier1", "tier2"))
    + ") END AS counts"
)
_RUN_ROLE = "CASE WHEN typeof(opportunity_id) = 'integer' THEN opportunity_id ELSE NULL END"
SUPPORT_RUN_COLUMNS: dict[str, tuple[str, ...]] = {
    "run": (
        "id", _text("name", 40), _left_out("track"), _text("status", 20), _text("mode", 20),
        _RUN_COUNTS, _text("started_at", 40), _text("finished_at", 40), _left_out("notes"),
    ),
    # The run view matches tasks by time, so a task's role column can hold anything stored
    # (the role view selects it by value): only a whole number passes, else NULL, and the
    # rebuilt payload names that same checked id (json_object refuses a BLOB).
    "task": tuple(
        _payload(_RUN_ROLE) if c == _PAYLOAD
        else f"{_RUN_ROLE} AS opportunity_id" if c == "opportunity_id" else c
        for c in SUPPORT_COLUMNS["task"]),
    "quarantine": tuple(
        f"{_RUN_ROLE} AS opportunity_id" if c == "opportunity_id" else c
        for c in SUPPORT_COLUMNS["quarantine"]),
}


def support_begin_read(conn: sqlite3.Connection) -> None:
    """Start one read transaction, so every read after it until the connection closes sees one
    snapshot (D-PRIV-959)."""
    conn.execute("BEGIN")


def support_run_exists(conn: sqlite3.Connection, run_id: int) -> bool:
    return conn.execute("SELECT 1 FROM main.run WHERE id = ?", (run_id,)).fetchone() is not None


def support_run_window(
    conn: sqlite3.Connection, run_id: int,
) -> tuple[Any, Any, tuple[Any] | None, tuple[Any] | None] | None:
    """The run's stored start and finish, raw (the caller checks them), and the stored start of
    the run before it and the run after it by id, each as a one-item tuple, or None when there is
    no such run on that side; None for the whole when there is no such run (D-PRIV-959)."""
    row = conn.execute(
        "SELECT started_at, finished_at FROM main.run WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    before = conn.execute("SELECT started_at FROM main.run WHERE id < ? ORDER BY id DESC LIMIT 1",
                          (int(run_id),)).fetchone()
    after = conn.execute("SELECT started_at FROM main.run WHERE id > ? ORDER BY id LIMIT 1",
                         (int(run_id),)).fetchone()
    return (row[0], row[1], None if before is None else (before[0],),
            None if after is None else (after[0],))


def support_run_starts(conn: sqlite3.Connection) -> list[tuple[int, Any]]:
    """Every run's id and stored start, raw (the caller parses them)."""
    return [(int(rid), started) for rid, started in conn.execute(
        "SELECT id, started_at FROM main.run")]


def support_register_instant(
    conn: sqlite3.Connection, instant_us: Callable[[object], int | None],
) -> None:
    """Register the strict time parser on this connection as support_instant_us(value): whole
    microseconds since 1970 UTC, or NULL when the value is not a time."""
    conn.create_function("support_instant_us", 1, instant_us, deterministic=True)


def _in_window(column: str, window: tuple[int, int, int | None] | None) -> str:
    """start <= the row's instant <= last, and < next when there is one, in microseconds
    (written into the view: a view takes no bound parameters, so each bound must be an int)."""
    if window is None:
        return "0"
    start, last, nxt = window
    for bound in (start, last, nxt):
        if bound is not None and (not isinstance(bound, int) or isinstance(bound, bool)):
            raise ValueError("a window bound is not a whole number")
    at = f"support_instant_us({column})"
    clause = f"{at} >= {start} AND {at} <= {last}"
    return clause + (f" AND {at} < {nxt}" if nxt is not None else "")


def support_narrow_run(
    conn: sqlite3.Connection, run_id: int, window: tuple[int, int, int | None] | None,
) -> None:
    """TEMP views that hide every other run, and every task and quarantine row whose time is
    not inside the window, on this connection; each column passes only with its own type and size
    (SUPPORT_RUN_COLUMNS). The window is in whole microseconds since 1970 UTC and the row's time
    is read by support_instant_us (support_register_instant first); None matches no row."""
    rid = int(run_id)
    where = {"run": f"id = {rid}", "task": _in_window("updated_at", window),
             "quarantine": _in_window("created_at", window)}
    for table, _column in SUPPORT_RUN_NARROWED:
        shown = ", ".join(SUPPORT_RUN_COLUMNS[table])
        conn.execute(
            f"CREATE TEMP VIEW {table} AS SELECT {shown} FROM main.{table} WHERE {where[table]}"  # noqa: S608  identifiers and expressions are code constants; the run id and every bound are ints
        )
