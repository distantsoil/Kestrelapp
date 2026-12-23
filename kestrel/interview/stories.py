"""Story consolidation (P8, SPEC-MODULES 3.1). A `consolidate_stories` run embeds every Block F
sketch produced since the last consolidation, clusters them by cosine similarity above
`settings.stories.merge_threshold`, and proposes ONE merged canonical story per cluster, showing the
sketches it came from.

The absolute rule (constraint: the operator's own words about their own career outrank any model
synthesis): an `operator_edited` story is NEVER overwritten by a later merge. A new cluster that
matches an existing canonical story attaches its sketches to that story as usage instead of
re-synthesizing over it. This is enforced HERE, in code — a matched cluster never reaches P8.

Resumability (constraint 5): the run advances a watermark (`consolidation.stories_watermark`) only
after committing, so a kill-and-restart re-processes exactly the sketches not yet consolidated and
never double-counts. Story embeddings are recomputed from story text each run rather than persisted;
a consolidation is an on-demand batch over a dozen stories, so re-embedding them is negligible and
keeps the phase migration-free (see the private decision log)."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import structlog
from sqlalchemy import func, select, update
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.config import Settings
from kestrel.db.base import utcnow_iso
from kestrel.db.models import (
    Evaluation,
    Notification,
    Opportunity,
    RequirementCorrection,
    Setting,
    Story,
    StoryUsage,
)
from kestrel.interview.story_grounding import check_story
from kestrel.llm.embeddings import cosine
from kestrel.llm.guard import QuarantineHook
from kestrel.llm.plain_repair import enforce
from kestrel.llm.prompts import load_prompt
from kestrel.pipeline.profile import load_profile
from kestrel.writing_check import operator_spans, ungrounded_details

log = structlog.get_logger()

PROMPT = "story_consolidate/v4"
_WATERMARK_KEY = "consolidation.stories_watermark"
_PROOF_MARKER = '{for each: "- {claim} | evidence: {evidence} | metric: {metric}"}'
_SKETCH_MARKER = (
    '{for each sketch: "[{id}] S: {situation} | T: {task} | A: {action} '
    '| R: {result} | Reflection: {reflection}"}'
)
# A note sketch's id is this base plus its opportunity id, far above any evaluation-based id.
_NOTE_ID_BASE = 10**12
# sketch id = evaluation_id * this + index. Block F is capped at 4 sketches per evaluation
# (schema _cap(4)), so an index never approaches this multiplier and ids never collide across
# evaluations; the wide multiplier is defensive headroom, not a tight bound.
_SKETCHES_PER_EVAL = 1000
_CONSUMED_KEY = "consolidation.consumed_sketch_ids"
# Drafts the operator dismissed (D-UI-55): {sketch id (str): fingerprint of its text}. A build
# skips a sketch whose text is unchanged since it was dismissed, so a dismissed draft is never
# proposed again, while a note the operator later rewrites is a new thing and is read again.
DISMISSED_KEY = "stories.dismissed_sketches"
_GROUP_PREFIX = "stories.dismiss_undo.group."
# Sketches whose cluster the model refused to merge: {sketch id (str): fingerprint of its text}.
# A separate map from the dismissed one, so nothing is hidden from the operator and undo is
# unaffected. A later build skips a sketch only while its text is unchanged (a refused cluster is
# not asked again at full model cost); an operator note is never put here.
REFUSED_KEY = "stories.refused_sketches"
# Drafts saved by a build whose notice is not out yet (D-STORY-2). Each group's commit adds to
# it and the build's last pass turns it into one notice and clears it in the same commit, so a
# build cut short notifies on the next build's last pass: never twice and never not at all.
_UNNOTIFIED_KEY = "stories.drafts_not_yet_notified"
# The newest created_at among sketches consumed since the watermark last moved, recorded when they
# were consumed (D-STORY-2). The last pass moves the watermark to at least this, never to a time
# re-read later: a note's created_at is its last save, so an edit made after it was consumed stays
# above the watermark and is read again by the next build.
_CONSUMED_NEWEST_KEY = "consolidation.consumed_newest"
# The attribute a pass that raises uses to hand back the ids of the groups it had already failed
# before the raise, so the task's payload can record them for the retry of this build (D-STORY-2).
# A raise loses the pass's `result` to the caller, so this is how the partial progress survives.
FAILED_IDS_ATTR = "kestrel_story_failed_ids"


@dataclass
class Sketch:
    """One Block F STAR+Reflection sketch, lifted out of Evaluation.blocks with a stable id."""

    id: int
    evaluation_id: int
    opportunity_id: int
    created_at: str
    question: str
    situation: str
    task: str
    action: str
    result: str
    reflection: str
    proof_point_key: str | None
    # "sketch" (a Block F sketch from a scored role) or "note" (the operator's own notes for an
    # interview, kestrel.interview.notes). A note carries its whole text in `situation`.
    kind: str = "sketch"

    def text(self) -> str:
        return " ".join(
            p for p in (self.situation, self.task, self.action, self.result, self.reflection) if p
        )


# ------------------------------------------------------------------ placeholder / refusal checks
# Text a model writes when the profile had nothing to draw on. Matched against the whole field
# after normalizing (lowercase, punctuation to spaces), so a real sentence that merely contains
# one of these words is never treated as a placeholder.
_PLACEHOLDER_PHRASES = frozenset({
    "n a", "na", "none", "nil", "not applicable", "not available", "no content available",
    "no content", "your own example", "not provided", "not specified", "unknown",
    "no information available", "not available from your profile",
})
# Phrases a merge result uses, at the START of its title, to say it could not build a story.
_REFUSAL_TITLE_RE = re.compile(
    r"^\W*(unmergeable|unrecoverable|unresolved|no story\b|no source content|insufficient source"
    r"|canonical story could not|story could not be (produced|reconstructed|built))",
    re.IGNORECASE,
)
# Words a refusal body uses about itself; judged only on a short field and only together with a
# refusal title.
_REFUSAL_BODY_PHRASES = (
    "could not be", "unmergeable", "no story", "insufficient", "no source content",
    "unrecoverable", "unresolved", "no substantive", "not enough",
)
_REFUSAL_FIELD_MAX = 160
_STAR_FIELDS = ("situation", "task", "action", "result", "reflection")


def _normalize(text: object) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split())


def is_placeholder_text(text: object) -> bool:
    """True for an empty field or one that is only placeholder text ("Not available from your
    profile", "No content available.", "Your own example.", "n/a" ...). Conservative: only a
    short field that is exactly a known phrase, or says a profile item is not available."""
    n = _normalize(text)
    if not n or n in _PLACEHOLDER_PHRASES:
        return True
    return len(n.split()) <= 12 and "from your profile" in n and "not available" in n


def is_placeholder_sketch(sketch: Sketch) -> bool:
    """A sketch with nothing to build a story from: every STAR field empty or placeholder text.
    An operator note is their own text, so it only counts when it is completely empty."""
    fields = [getattr(sketch, f) for f in _STAR_FIELDS]
    if sketch.kind == "note":
        return not any(str(f or "").strip() for f in fields)
    return all(is_placeholder_text(f) for f in fields)


def _empty_or_self_referential(text: object) -> bool:
    if is_placeholder_text(text):
        return True
    t = str(text or "")
    return len(t) <= _REFUSAL_FIELD_MAX and any(p in t.lower() for p in _REFUSAL_BODY_PHRASES)


def is_unusable_story(title: object, **fields: object) -> bool:
    """A merge result that is not a story: no title, every STAR field empty or placeholder, or a
    title that LEADS with a refusal ("Unmergeable: ...", "No story available") while every STAR
    field is empty, placeholder or a short statement about the refusal itself. A real sentence
    that merely contains such a word ("Cleared the backlog of unresolved incidents") is never
    judged unusable. Works on already-validated strings only."""
    if not str(title or "").strip():
        return True
    bodies = [fields.get(f) for f in _STAR_FIELDS]
    if all(is_placeholder_text(b) for b in bodies):
        return True
    return bool(_REFUSAL_TITLE_RE.match(str(title))) and all(
        _empty_or_self_referential(b) for b in bodies
    )


@dataclass
class ConsolidationResult:
    sketches: int = 0
    skipped: int = 0  # placeholder sketches left out, and sketches whose merge was discarded
    clusters: int = 0
    created_story_ids: list[int] = field(default_factory=list)
    attached: list[dict] = field(default_factory=list)  # [{story_id, sketches, operator_edited}]
    # A pass that stopped at its deadline with groups still to write (D-STORY-2): the caller
    # gives the task back and the next pass carries on from what is already saved.
    more: bool = False
    failed_ids: list[int] = field(default_factory=list)  # sketches whose merge failed this pass
    refused: int = 0  # sketches whose cluster the model refused in this pass


# ---------------------------------------------------------------- sketch collection + watermark
async def _get_watermark(session: AsyncSession) -> str | None:
    row = await session.get(Setting, _WATERMARK_KEY)
    return row.value if row and isinstance(row.value, str) else None


async def _set_setting(session: AsyncSession, key: str, value: object) -> None:
    row = await session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = utcnow_iso()


async def _get_consumed(session: AsyncSession) -> set[int]:
    row = await session.get(Setting, _CONSUMED_KEY)
    return set(row.value) if row and isinstance(row.value, list) else set()


def sketch_fingerprint(sketch: Sketch) -> str:
    return hashlib.sha1(sketch.text().encode("utf-8")).hexdigest()[:16]  # noqa: S324 - not security


async def _get_dismissed(session: AsyncSession) -> dict[str, str]:
    row = await session.get(Setting, DISMISSED_KEY)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


async def _get_refused(session: AsyncSession, *, fresh: bool = False) -> dict[str, str]:
    row = await session.get(Setting, REFUSED_KEY, populate_existing=fresh)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


def question_text(question: str | None) -> str:
    """A likely question as stored on a usage row: stripped, inner whitespace collapsed."""
    return " ".join((question or "").split())


def question_key(question: str | None) -> str:
    """The comparison form of a likely question (release round review, finding 10): stripped,
    whitespace collapsed, casefolded. Dismiss and consolidate both go through it, so a usage
    row and the sketch it came from always match."""
    return question_text(question).casefold()


async def dismiss_draft(
    session: AsyncSession, story_id: int, *, undo_token: str | None = None
) -> bool:
    """Remove a proposed (not operator-edited) story and remember the sketches it came from, so
    Build stories never proposes it again. Commits. False when there is no such draft; a story
    the operator has saved is theirs and goes through `delete_story`, never this."""
    if undo_token:
        await session.execute(sql_text("BEGIN IMMEDIATE"))
        old_tokens = (await session.scalars(
            select(Setting).where(Setting.key.startswith("stories.dismiss_undo."))
        )).all()
        for old in old_tokens:
            if old.value["expires"] < time.time():
                await session.delete(old)
    story = await session.get(Story, story_id)
    if story is None or story.operator_edited:
        await session.rollback()  # end the write transaction opened above
        return False
    usages = (
        await session.execute(select(StoryUsage).where(StoryUsage.story_id == story_id))
    ).scalars().all()
    wanted = {(u.opportunity_id, question_key(u.question)) for u in usages}
    everything = await collect_sketches(session) + await collect_note_sketches(session)
    dismissed = await _get_dismissed(session)
    previous = dict(dismissed)
    for sk in everything:
        if (sk.opportunity_id, question_key(sk.question)) in wanted:
            dismissed[str(sk.id)] = sketch_fingerprint(sk)
    if undo_token:
        backed = (await session.scalars(
            select(RequirementCorrection.id).where(RequirementCorrection.story_id == story_id)
        )).all()
        snapshot = {
            "expires": time.time() + 600,
            # The corrections resting on this draft: deleting it unlinks them, and Undo links
            # them again (issue 170, D-LEARN-5).
            "corrections": [int(i) for i in backed],
            "story": {
                column.name: getattr(story, column.name) for column in Story.__table__.columns
            },
            "usages": [
                {
                    column.name: getattr(usage, column.name)
                    for column in StoryUsage.__table__.columns
                }
                for usage in usages
            ],
            "changes": {
                key: {"before": previous.get(key), "after": value}
                for key, value in dismissed.items() if previous.get(key) != value
            },
        }
        await _set_setting(session, "stories.dismiss_undo." + undo_token, snapshot)
    await _set_setting(session, DISMISSED_KEY, dismissed)
    for u in usages:
        await session.delete(u)
    await session.flush()  # usage rows first: they hold the foreign key
    await session.delete(story)
    await session.commit()
    return True


async def dismiss_all_drafts(session: AsyncSession) -> tuple[int, str | None]:
    """Dismiss every proposed story (never an operator-edited one) with `dismiss_draft`, so none
    comes back on the next build. Returns (count, group token). The token undoes the whole clear
    through `undo_dismissal_group` for ten minutes; None when there was nothing to clear."""
    ids = (
        await session.scalars(
            select(Story.id).where(Story.is_canonical.is_(True), Story.operator_edited.is_(False))
        )
    ).all()
    await session.rollback()  # end the read; dismiss_draft opens its own write transaction
    tokens: list[str] = []
    for story_id in ids:
        token = dismissal_token()
        try:
            if await dismiss_draft(session, story_id, undo_token=token):
                tokens.append(token)
        except Exception:  # noqa: BLE001 - one draft that cannot be cleared must not stop the rest
            await session.rollback()
            log.warning("story_dismiss_all_item_failed", story=story_id)
    if not tokens:
        return 0, None
    group = dismissal_token()
    await _set_setting(
        session, _GROUP_PREFIX + group, {"expires": time.time() + 600, "tokens": tokens}
    )
    await session.commit()
    return len(tokens), group


async def undo_dismissal_group(session: AsyncSession, group: str) -> bool:
    """Restore the drafts a clear-all removed. True when at least one came back."""
    row = await session.get(Setting, _GROUP_PREFIX + group)
    if row is None or row.value["expires"] < time.time():
        return False
    tokens = list(row.value["tokens"])
    await session.rollback()
    restored = False
    for token in reversed(tokens):  # last dismissed, first restored
        try:
            restored = await undo_dismissal(session, token) or restored
        except Exception:  # noqa: BLE001 - skip an item that cannot come back, finish the rest
            await session.rollback()
            log.warning("story_undo_group_item_failed")
    row = await session.get(Setting, _GROUP_PREFIX + group)
    if row is not None:
        await session.delete(row)
        await session.commit()
    return restored


def dismissal_token() -> str:
    return uuid.uuid4().hex


async def _relink_corrections(session: AsyncSession, snapshot: Any) -> None:
    """A draft that comes back is the story an `all` or `some` correction rested on: link those
    corrections to it again and clear their deleted mark, unless the answer moved on since."""
    ids = [int(i) for i in snapshot.get("corrections") or ()]
    if ids:
        await session.execute(
            update(RequirementCorrection)
            .where(
                RequirementCorrection.id.in_(ids),
                RequirementCorrection.story_id.is_(None),
                RequirementCorrection.story_deleted_at.is_not(None),
            )
            .values(story_id=snapshot["story"]["id"], story_deleted_at=None)
        )


async def undo_dismissal(session: AsyncSession, token: str) -> bool:
    """Restore the exact proposal once, without replacing later work."""
    await session.execute(sql_text("BEGIN IMMEDIATE"))
    row = await session.get(Setting, "stories.dismiss_undo." + token)
    if row is None:
        await session.rollback()
        return False
    snapshot = row.value
    if time.time() > snapshot["expires"]:
        await session.delete(row)
        await session.commit()
        return False
    if await session.get(Story, snapshot["story"]["id"]) is not None:
        await session.rollback()
        return False
    for usage in snapshot["usages"]:
        if await session.get(StoryUsage, usage["id"]) is not None:
            await session.rollback()
            return False
        if await session.get(Opportunity, usage["opportunity_id"]) is None:
            await session.rollback()
            return False
    dismissed = await _get_dismissed(session)
    if any(dismissed.get(key) != change["after"] for key, change in snapshot["changes"].items()):
        await session.rollback()
        return False
    for key, change in snapshot["changes"].items():
        if change["before"] is None:
            dismissed.pop(key, None)
        else:
            dismissed[key] = change["before"]
    await _set_setting(session, DISMISSED_KEY, dismissed)
    session.add(Story(**snapshot["story"]))
    await session.flush()
    session.add_all(StoryUsage(**usage) for usage in snapshot["usages"])
    await _relink_corrections(session, snapshot)
    await session.delete(row)
    await session.commit()
    return True


async def delete_story(session: AsyncSession, story_id: int) -> bool:
    """Delete a story and its usage rows. Commits. False when there is no such story."""
    story = await session.get(Story, story_id)
    if story is None:
        return False
    for u in (
        await session.execute(select(StoryUsage).where(StoryUsage.story_id == story_id))
    ).scalars().all():
        await session.delete(u)
    await session.flush()
    await session.delete(story)
    await session.commit()
    return True


async def collect_sketches(
    session: AsyncSession, *, since: str | None = None, consumed: set[int] | None = None
) -> list[Sketch]:
    """Every Block F sketch from Tier 2 employment evaluations created after `since`, minus any
    whose id is already `consumed` (a sketch turned into a story in an earlier run that could not
    advance the time watermark because a sibling cluster failed). Sketches live inside
    Evaluation.blocks['f_interview'] (there is no per-sketch row), so each gets a stable synthetic
    id = evaluation_id * 1000 + index, which decodes back to its source evaluation."""
    consumed = consumed or set()
    stmt = select(Evaluation).where(Evaluation.tier == 2, Evaluation.track == "employment")
    if since:
        stmt = stmt.where(Evaluation.created_at > since)
    stmt = stmt.order_by(Evaluation.created_at, Evaluation.id)
    evals = (await session.execute(stmt)).scalars().all()

    out: list[Sketch] = []
    for ev in evals:
        blocks = ev.blocks if isinstance(ev.blocks, dict) else {}
        for idx, item in enumerate(blocks.get("f_interview") or []):
            if not isinstance(item, dict):
                continue
            star = item.get("star_r") or {}
            if not isinstance(star, dict):
                continue
            sid = ev.id * _SKETCHES_PER_EVAL + idx
            if sid in consumed:
                continue
            out.append(
                Sketch(
                    id=sid,
                    evaluation_id=ev.id,
                    opportunity_id=ev.opportunity_id,
                    created_at=ev.created_at,
                    question=(item.get("likely_question") or "").strip(),
                    situation=(star.get("situation") or "").strip(),
                    task=(star.get("task") or "").strip(),
                    action=(star.get("action") or "").strip(),
                    result=(star.get("result") or "").strip(),
                    reflection=(star.get("reflection") or "").strip(),
                    proof_point_key=item.get("proof_point_key"),
                )
            )
    return out


async def collect_note_sketches(
    session: AsyncSession, *, since: str | None = None, consumed: set[int] | None = None
) -> list[Sketch]:
    """The operator's interview notes saved after `since`, as sketches. The text is theirs and
    goes to the merge step as written; the merged result is still only a proposal."""
    from kestrel.interview.notes import all_notes

    consumed = consumed or set()
    out: list[Sketch] = []
    for opportunity_id, text, saved_at in await all_notes(session):
        sid = _NOTE_ID_BASE + opportunity_id
        if (since and saved_at <= since) or sid in consumed:
            continue
        out.append(
            Sketch(
                id=sid, evaluation_id=0, opportunity_id=opportunity_id, created_at=saved_at,
                question="", situation=text.strip(), task="", action="", result="",
                reflection="", proof_point_key=None, kind="note",
            )
        )
    return out


# ------------------------------------------------------------------------------------ clustering
def cluster_sketches(vecs: list[np.ndarray], threshold: float) -> list[list[int]]:
    """Greedy single-linkage clustering by cosine. A sketch joins the first cluster holding a member
    within `threshold`; otherwise it starts its own. Single-linkage is deliberately forgiving: two
    tellings of the same event should merge even if their phrasings only partly overlap."""
    clusters: list[list[int]] = []
    for i in range(len(vecs)):
        for cl in clusters:
            if any(cosine(vecs[i], vecs[j]) >= threshold for j in cl):
                cl.append(i)
                break
        else:
            clusters.append([i])
    return clusters


def _centroid(vecs: list[np.ndarray], idxs: list[int]) -> np.ndarray:
    return np.mean([vecs[i] for i in idxs], axis=0)


def _story_text(s: Story) -> str:
    return " ".join(
        p for p in (s.title, s.situation, s.task, s.action, s.result, s.reflection) if p
    )


# ----------------------------------------------------------------------------------- P8 merging
def _render_user(template: str, *, proof_points: list, sketches: list[Sketch]) -> str:
    proof_lines = "\n".join(
        f"- {_pp(p, 'claim')} | evidence: {_pp(p, 'evidence')} "
        f"| metric: {_pp(p, 'metric') or 'n/a'}"
        for p in proof_points
    ) or "(none provided)"
    sketch_lines = "\n".join(
        f"[{s.id}] NOTE in the operator's own words: {s.situation}"
        if s.kind == "note"
        else f"[{s.id}] S: {s.situation} | T: {s.task} | A: {s.action} "
        f"| R: {s.result} | Reflection: {s.reflection}"
        for s in sketches
    )
    return template.replace(_PROOF_MARKER, proof_lines).replace(_SKETCH_MARKER, sketch_lines)


def _pp(p: Any, attr: str) -> Any:
    return p.get(attr) if isinstance(p, dict) else getattr(p, attr, None)


def _reask_is_a_story(original: Any, reasked: Any) -> bool:
    """A plain-writing re-ask must still be a story: not an unusable merge, and no field that was
    real turned into placeholder or refusal text (D-UI-236 amendment)."""
    if is_unusable_story(
        reasked.title, situation=reasked.situation, task=reasked.task, action=reasked.action,
        result=reasked.result, reflection=reasked.reflection,
    ):
        return False
    return not any(
        _empty_or_self_referential(getattr(reasked, f))
        and not _empty_or_self_referential(getattr(original, f))
        for f in _STAR_FIELDS
    )


def _grounding_sources(sketches: list[Sketch], proof_points: list) -> list[str]:
    """Everything a story may state: the sketches it merges and the proof points."""
    out = [s.text() for s in sketches]
    for p in proof_points:
        out.append(" ".join(str(_pp(p, a) or "") for a in ("claim", "evidence", "metric")))
    return out


def _person_texts(sketches: list[Sketch], proof_points: list, resume: list[str]) -> list[str]:
    """What the sentence check reads (D-STORY-216): the person's own text only, their resume, their
    proof points and their notes. The model-written sketches are never a source here: they were
    written with the job posting in front of the model, so a posting phrase in one would otherwise
    vouch for itself."""
    out = list(resume)
    for p in proof_points:
        out.append(" ".join(str(_pp(p, a) or "") for a in ("claim", "evidence", "metric")))
    out += [s.situation for s in sketches if s.kind == "note"]
    return out


def _operator_spans(sketches: list[Sketch]) -> list[str]:
    """The person's own words (notes): quoted back in a story they are copied bytes, not model
    prose, so the writing check skips them by span."""
    spans: list[str] = []
    for s in sketches:
        if s.kind == "note":
            spans += operator_spans(s.situation)
    return spans


def _quarantine_hook(session: AsyncSession) -> QuarantineHook:
    async def hook(messages: list[dict], raw_response: str, error: str, model: str) -> None:
        prompt_text = "\n\n".join(f"[{m.get('role')}]\n{m.get('content')}" for m in messages)
        from kestrel.db.models import Quarantine

        session.add(
            Quarantine(
                opportunity_id=None,
                tier=8,
                model=model,
                prompt=prompt_text[:20000],
                raw_response=(raw_response or "")[:20000],
                error=(error or "")[:4000],
                attempts=2,
            )
        )

    return hook


UNUSABLE: Any = object()  # _merge_cluster: the model answered, but not with a story


async def _merge_cluster(
    session: AsyncSession, client: Any, spec: Any, sketches: list[Sketch], proof_points: list,
    resume: list[str] | None = None,
) -> Story | None | Any:
    """Run P8 over a cluster and build a PROPOSED canonical story (operator_edited stays False
    until the operator rewrites it). The story is returned transient, NOT added to the session:
    the caller persists it after the model calls (D-DB-1). Returns None on a quarantined/failed
    call rather than fabricating a story from nothing (hard rule 3)."""
    user = _render_user(spec.user, proof_points=proof_points, sketches=sketches)
    messages = [{"role": "system", "content": spec.system}, {"role": "user", "content": user}]
    # Through the Hosted mode plan (D-PRIV-1): on an online tier the confidential employer is
    # redacted before the send, or the send is refused when nothing is marked.
    from kestrel.pipeline._shared import run_prompt_hosted

    hook = _quarantine_hook(session)

    async def run(msgs: list[dict], reask: bool = False) -> Any:
        return await run_prompt_hosted(
            session, client, spec, msgs, quarantine_tier=2,
            on_quarantine=hook, reask=reask,  # a failed or refused re-ask leaves no row
        )

    result = await run(messages)
    if not result.ok or result.value is None:
        log.warning("story_merge_failed", error=result.error, sketches=[s.id for s in sketches])
        return None

    v = result.value
    if is_unusable_story(
        v.title, situation=v.situation, task=v.task, action=v.action, result=v.result,
        reflection=v.reflection,
    ):
        # The model said it had nothing to build from. Never save that as a draft.
        log.info(
            "story_merge_discarded", title=(v.title or "")[:80], sketches=[s.id for s in sketches]
        )
        return UNUSABLE
    sources = _grounding_sources(sketches, proof_points)
    plain = await enforce(
        spec, v, messages=messages, run=run, exempt=_operator_spans(sketches),
        # Named details are grounded in the sketches, proof points AND the person's resume
        # (roles, companies, titles, bullets, "Show it as" text), which is matched locally and
        # never added to the prompt (#113).
        extra_check=lambda val: ungrounded_details(
            {f: getattr(val, f) for f in _STAR_FIELDS}, sources, name_sources=resume or []
        ),
        accept=lambda val, _fresh: _reask_is_a_story(v, val),
    )
    v = plain.value
    style_flags = list(plain.flags)
    style_flags += [
        {"kind": "unsupported", "field": "", "phrase": c.strip()}
        for c in v.unsupported_claims if c and c.strip()
    ]
    style_flags += [
        {"kind": "question", "field": "", "phrase": q.strip()}
        for q in v.uncertain_details if q and q.strip()
    ]
    # After the plain-writing re-ask, so these marks never ask the model again: a false one would
    # make it delete a real fact. Marks only; nothing is removed (D-STORY-216, D-STORY-217).
    style_flags += check_story(
        {f: getattr(v, f) for f in _STAR_FIELDS},
        [t.value if hasattr(t, "value") else t for t in v.themes],
        _person_texts(sketches, proof_points, resume or []),
    )
    keys = {s.proof_point_key for s in sketches if s.proof_point_key}
    story = Story(
        title=v.title,
        situation=v.situation,
        task=v.task,
        action=v.action,
        result=v.result,
        reflection=v.reflection,
        themes=[t.value if hasattr(t, "value") else t for t in v.themes],
        proof_point_key=next(iter(keys)) if len(keys) == 1 else None,
        is_canonical=True,
        operator_edited=False,
        use_count=len(sketches),
        style_flags=style_flags,
    )
    # Not added to the session here: the caller holds it in memory and writes it, with its usage
    # rows, after the last model call (D-DB-1), so no write lock is held across a model call.
    return story


# ------------------------------------------------------------------------------ orchestration
DRAFTS_NOTIFY_KIND = "stories_built"


def drafts_notice(n: int) -> str:
    return f"{n} new story draft{'s' if n != 1 else ''} to review"


async def consolidate_stories(
    session: AsyncSession, client: Any, settings: Settings, *,
    pass_seconds: float | None = None, skip_ids: frozenset[int] | set[int] = frozenset(),
    halted: Callable[[], bool] | None = None,
) -> ConsolidationResult:
    """Embed new sketches, cluster them, and for each cluster either attach it to an existing
    canonical story (NEVER overwriting, especially not an operator-edited one) or merge it into a
    new proposed story via P8.

    Each cluster is saved in its own short commit as soon as its model call returns (D-STORY-2):
    the drafts appear while the build runs, and a build cut short keeps what it wrote (its
    sketches are recorded as consumed, so they are never sent again). With `pass_seconds`, once
    that long has passed since the first model call the pass stops between clusters (after at
    least one) with `more=True`, so the worker can run other work before the next pass carries
    on. `skip_ids` are sketches whose merge already failed earlier in this same build; they are
    not sent again until the next build. The watermark moves only on the last pass, never past
    a sketch that is not done."""
    watermark = await _get_watermark(session)
    consumed = await _get_consumed(session)
    sketches = await collect_sketches(session, since=watermark, consumed=consumed)
    sketches += await collect_note_sketches(session, since=watermark, consumed=consumed)
    dismissed = await _get_dismissed(session)
    if dismissed:
        sketches = [s for s in sketches if dismissed.get(str(s.id)) != sketch_fingerprint(s)]
    # A cluster the model refused before is not asked again while its sketches' text is unchanged.
    # Never a note: the operator's own text is always read.
    refused = await _get_refused(session)
    refused_skipped = 0
    if refused:
        kept = [s for s in sketches
                if s.kind == "note" or refused.get(str(s.id)) != sketch_fingerprint(s)]
        refused_skipped, sketches = len(sketches) - len(kept), kept
    # Sketches with nothing in them (a profile without proof points makes the model write "Not
    # available") are never embedded or sent. This is a pure check of the text, repeated each
    # build, so a sketch whose text later gains real content is read like any other. They count
    # as handled for the watermark, so they never hold it back.
    blank_ids = {s.id for s in sketches if is_placeholder_sketch(s)}
    sketches = [s for s in sketches if s.id not in blank_ids]
    result = ConsolidationResult(
        sketches=len(sketches), skipped=len(blank_ids) + refused_skipped
    )
    if not sketches:
        # Nothing new: leave the watermark exactly where it is. Advancing it to a wall-clock "now"
        # here would risk stepping over an evaluation that committed after this query but with an
        # earlier timestamp, and there is nothing to gain from moving it. A notice an earlier,
        # cut-short build still owes goes out now.
        await _notify_unsent(session)
        await session.commit()
        return result
    work = [s for s in sketches if s.id not in skip_ids]
    done_ids: set[int] = set()  # sketches consolidated (created or attached) in this pass
    if work:
        try:
            await _write_clusters(session, client, settings, work, result, done_ids, pass_seconds,
                                  halted=halted)
        except (Exception, asyncio.CancelledError) as exc:
            # A cancel (Quit cutting a pass off, D-STORY-4) carries the ids the same way.
            # The pass died mid-way (a model call or a commit raised). It has already recorded the
            # groups that failed before the raise in result.failed_ids, but the caller never sees
            # result because this raises. Hand those ids to the caller on the exception so the
            # task's payload records them before the task is failed: the retry of this build must
            # not send a group that already failed in it (D-STORY-2 known limit, now closed).
            if result.failed_ids:
                try:
                    setattr(exc, FAILED_IDS_ATTR, sorted(result.failed_ids))
                except AttributeError:  # this exception type cannot carry the ids
                    pass
            raise
    if result.more:
        return result
    # The last pass of the build: move the durable progress once, over everything this pass
    # collected, so the watermark never steps over a failure (this pass's or an earlier one's).
    await _advance_progress(session, sketches, done_ids, watermark)
    await _notify_unsent(session)
    await session.commit()
    return result


async def _write_clusters(
    session: AsyncSession, client: Any, settings: Settings, sketches: list[Sketch],
    result: ConsolidationResult, done_ids: set[int], deadline: float | None,
    *, halted: Callable[[], bool] | None = None,
) -> None:
    """Cluster `sketches` and write each cluster in its own commit (D-STORY-2). No write is
    pending while a model call runs (D-DB-1): a cluster's rows are added after its call returns
    and committed before the next call starts, so the write lock is held for milliseconds."""

    raw = await client.embed([s.text() for s in sketches])
    vecs = [np.asarray(v, dtype=np.float32) for v in raw]
    clusters = cluster_sketches(vecs, settings.stories.merge_threshold)
    result.clusters = len(clusters)
    existing = list(
        (await session.execute(select(Story).where(Story.is_canonical.is_(True))))
        .scalars()
        .all()
    )
    existing_vecs: dict[int, np.ndarray] = {}
    if existing:
        emb = await client.embed([_story_text(s) for s in existing])
        existing_vecs = {
            s.id: np.asarray(v, dtype=np.float32) for s, v in zip(existing, emb, strict=False)
        }
    profile = load_profile("employment")
    proof_points = list(getattr(profile, "proof_points", None) or []) if profile else []
    spec = load_prompt(PROMPT)
    from kestrel.docs.current_employer import grounding_texts

    resume = await grounding_texts(session)
    await session.commit()  # end the read transaction before the first model call (D-DB-1)
    # The pass's time counts from here, after the embedding and clustering, so a slow setup
    # never shrinks a pass to one group.
    if deadline is not None:
        deadline = time.monotonic() + deadline

    for n, cl in enumerate(clusters):
        # A hold (stop, pause, a restore) ends the pass between groups as the deadline does,
        # after the group in flight (#163 A3).
        if n > 0 and ((deadline is not None and time.monotonic() >= deadline)
                      or (halted is not None and halted())):
            result.more = True
            return
        members = [sketches[i] for i in cl]
        match = _best_match(
            _centroid(vecs, cl), existing, existing_vecs, settings.stories.merge_threshold
        )
        if match is not None:
            # A cluster that matches an existing canonical story attaches as usage. This is the
            # never-overwrite guarantee: an operator-edited story is untouched (its text, themes,
            # and edits all preserved), and even a prior proposal is not re-synthesized over.
            if await _attach(session, match.id, members):
                result.attached.append({"story_id": match.id, "sketches": len(members),
                                        "operator_edited": bool(match.operator_edited)})
                done_ids.update(s.id for s in members)
                await _mark_consumed(session, members)
            await session.commit()
            continue
        story = await _merge_cluster(session, client, spec, members, proof_points, resume)
        if story is UNUSABLE:
            # Nothing is saved and NOTHING IS HIDDEN or dismissed: a refusal can be wrong, so the
            # sketches stay out of done_ids (like a failed merge). Each non-note one is
            # remembered in REFUSED_KEY by its text fingerprint, so a later build skips it while
            # the text is unchanged and reads it again once it changes; a note is always read
            # again. The dismissed map is never written here, so a dismissal made while the build
            # ran cannot be lost.
            refused_now = {str(m.id): sketch_fingerprint(m) for m in members if m.kind != "note"}
            if refused_now:
                merged = await _get_refused(session, fresh=True)
                merged.update(refused_now)
                await _set_setting(session, REFUSED_KEY, merged)
            result.skipped += len(members)
            result.refused += len(members)
            # A refused note is read again by the next build, never by this build's next pass.
            result.failed_ids.extend(m.id for m in members if m.kind == "note")
        elif story is not None:
            session.add(story)
            await session.flush()
            for m in members:
                session.add(StoryUsage(story_id=story.id, opportunity_id=m.opportunity_id,
                                       question=question_text(m.question)))
            result.created_story_ids.append(story.id)
            done_ids.update(s.id for s in members)
            await _mark_consumed(session, members)
            await _count_unnotified(session, 1)
        else:
            # A failed merge (quarantine/bad response) leaves its sketches OUT of done_ids, so
            # they are neither consumed nor stepped over by the watermark; the next build redoes
            # them, and this build's later passes skip them.
            result.failed_ids.extend(m.id for m in members)
        await session.commit()


async def _attach(session: AsyncSession, story_id: int, members: list[Sketch]) -> bool:
    """Record `members` as uses of a canonical story. A fresh SELECT by id: a target the operator
    removed while the build ran is skipped (False) and its sketches re-consolidate next build.
    The count is a column UPDATE, so a stale loaded object cannot raise."""
    alive = (
        await session.execute(
            select(Story.id).where(Story.id == story_id, Story.is_canonical.is_(True))
        )
    ).scalar_one_or_none()
    if alive is None:
        log.info("story_attach_target_gone", story_id=story_id, sketches=len(members))
        return False
    for m in members:
        session.add(StoryUsage(story_id=story_id, opportunity_id=m.opportunity_id,
                               question=question_text(m.question)))
    await session.execute(
        update(Story)
        .where(Story.id == story_id)
        .values(use_count=func.coalesce(Story.use_count, 0) + len(members))
    )
    return True


async def _mark_consumed(session: AsyncSession, members: list[Sketch]) -> None:
    """Record a written cluster's sketches as done, in the same commit as its rows, so a build
    cut short never sends them again (the watermark is untouched until the last pass)."""
    await _set_setting(session, _CONSUMED_KEY,
                       sorted(await _get_consumed(session) | {m.id for m in members}))
    row = await session.get(Setting, _CONSUMED_NEWEST_KEY)
    have = row.value if row is not None and isinstance(row.value, str) else ""
    await _set_setting(session, _CONSUMED_NEWEST_KEY,
                       max([have, *(m.created_at for m in members)]))


async def _count_unnotified(session: AsyncSession, n: int) -> None:
    row = await session.get(Setting, _UNNOTIFIED_KEY)
    have = row.value if row is not None and isinstance(row.value, int) else 0
    await _set_setting(session, _UNNOTIFIED_KEY, have + n)


async def _notify_unsent(session: AsyncSession) -> None:
    """Turn the drafts saved since the last notice into one notice, and clear the count, in the
    caller's commit. Attached-only builds create no drafts, so they say nothing."""
    row = await session.get(Setting, _UNNOTIFIED_KEY)
    n = row.value if row is not None and isinstance(row.value, int) else 0
    if n > 0:
        session.add(Notification(
            kind=DRAFTS_NOTIFY_KIND, severity="info", delivered_channels=[],
            title=drafts_notice(n),
        ))
        await _set_setting(session, _UNNOTIFIED_KEY, 0)


async def _advance_progress(
    session: AsyncSession, sketches: list[Sketch], done_ids: set[int], watermark: str | None
) -> None:
    """Move the durable progress forward without ever stepping over an unconsolidated sketch. If
    every collected sketch was consolidated, advance the time watermark to the newest one and clear
    the consumed set. If any failed, hold the watermark and record the succeeded sketch ids as
    consumed, so the next run retries exactly the failures and re-does nothing (constraint 5)."""
    undone = [s for s in sketches if s.id not in done_ids]
    if not undone:
        # Sketches consumed earlier (a build's earlier passes, D-STORY-2) were left out of
        # `sketches`; the watermark covers them too, by the created_at recorded when each was
        # consumed, before the consumed set is cleared.
        row = await session.get(Setting, _CONSUMED_NEWEST_KEY)
        recorded = row.value if row is not None and isinstance(row.value, str) else ""
        newest = max([s.created_at for s in sketches] + ([recorded] if recorded else []))
        await _set_setting(session, _WATERMARK_KEY, newest)
        await _set_setting(session, _CONSUMED_KEY, [])
        await _set_setting(session, _CONSUMED_NEWEST_KEY, "")
        return
    # Hold the watermark below the earliest failure; remember which sketches above it are already
    # done so they are skipped next time. Prune consumed ids at or below the (unchanged) watermark.
    prior = await _get_consumed(session)
    keep = {i for i in (prior | done_ids)}
    await _set_setting(session, _CONSUMED_KEY, sorted(keep))
    if watermark is not None:
        await _set_setting(session, _WATERMARK_KEY, watermark)


def _best_match(
    centroid: np.ndarray, existing: list[Story], vecs: dict[int, np.ndarray], threshold: float
) -> Story | None:
    best: Story | None = None
    best_sim = threshold
    for s in existing:
        v = vecs.get(s.id)
        if v is None:
            continue
        sim = cosine(centroid, v)
        if sim >= best_sim:
            best_sim = sim
            best = s
    return best
