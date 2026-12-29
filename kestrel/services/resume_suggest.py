"""The suggested tailored resume as a queued task (issue #242, SPEC-MODULES 1.7, D-DOC-961 to
D-DOC-967; hard rule 5). kestrel.docs.resume_suggest_task names it for the spec.

Every Shortlist (one owning function, `opportunity_actions.add_to_list`) and Generate tailored
resume queue one `resume_suggest` task for the role; a live task is joined, never doubled. Taking
the role off the shortlist cancels a task that has not started. The serve worker drains the type
after the scoring tiers, like a letter draft. The task (1) picks the resume master, (2) runs the
selection of existing lines exactly as the Tailor page does (P3, `docsel`) and stores the render,
(3) asks P18 (`tier3`) for at most one line from each of up to five accepted stories, (4) checks
every draft by script (kestrel.docs.story_lines) and (5) stores what is left as pending
`story_line_draft` rows. Nothing reaches the resume until the person presses Use this line.

INVARIANT (consent, the same as #240): nothing is sent to an online model unless, at that moment,
online models are in use (consent.online_send_held) AND the person confirmed THIS send in the
ask-first dialog, the confirmation covering the configured model and destination of both steps,
including retries, repairs and resume after a restart. On this computer the task runs by itself.
On an online model it is queued HELD and never leased until confirmed. A confirmed task whose send
is no longer allowed when it runs (online switched off, On this computer chosen, another model) is
held again, never sent and never moved to this computer by itself. An online task that may
already have sent (found leased after a quit or crash) is never run again by itself. Each task is
judged on the setting rows as they are when it runs, never on settings handed in."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, cast

import structlog
from sqlalchemy import JSON, CursorResult, and_, func, insert, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kestrel.config import Settings
from kestrel.db import send_mark
from kestrel.db.base import utcnow_iso
from kestrel.db.models import (
    DocMaster,
    DocRender,
    DocSection,
    Evaluation,
    Opportunity,
    Story,
    StoryLineDraft,
    Task,
)
from kestrel.llm.consent import APPROVAL_KEY, approval_covers, approval_for
from kestrel.queue.queue import TaskQueue
from kestrel.services.online_consent import APPROVAL_HOLD, SENDING_KEY, close_stopped_send

log = structlog.get_logger()

TASK_TYPE = "resume_suggest"
TIERS = ("docsel", "tier3")
LIVE = ("pending", "leased")
MAX_ATTEMPTS = 3
CANCELLED = "cancelled"
WORKER_ID = "pipeline-resume"
DIGEST_KEY = "inputs_digest"
STOPPED = "Drafting stopped before it finished. Try again."
STOPPED_ONLINE = "Drafting stopped partway. Generate it again to try once more."
NO_MASTER = "Kestrel needs a resume to tailor. Add one under Documents first."
_OPP = func.json_extract(Task.payload, "$.opportunity_id")


# ======================================================================== the task's state
def is_online(task: Task | None) -> bool:
    """A task the person confirmed for an online model (its payload carries the approval)."""
    return bool(task is not None and (task.payload or {}).get(APPROVAL_KEY))


def is_held(task: Task | None) -> bool:
    return bool(task is not None and task.status == "pending" and task.last_error == APPROVAL_HOLD)


async def live_task(s: AsyncSession, opp_id: int) -> Task | None:
    """The role's task that is queued, running or held, or None. There is at most one. One
    whose send was cut off is closed here as stopped partway and is not live (D-UI-39208)."""
    task = (await s.execute(
        select(Task).where(Task.type == TASK_TYPE, Task.status.in_(LIVE), _OPP == opp_id)
        .order_by(Task.id.desc()).limit(1)
    )).scalars().first()
    return None if await close_stopped_send(s, task, STOPPED_ONLINE) else task


async def latest_task(s: AsyncSession, opp_id: int) -> Task | None:
    return (await s.execute(
        select(Task).where(Task.type == TASK_TYPE, _OPP == opp_id)
        .order_by(Task.id.desc()).limit(1)
    )).scalars().first()


def hold_reason(settings: Settings, payload: dict[str, Any] | None) -> str | None:
    """Why this task may not send now (None: it may run), judged on `settings`.

    Confirmed (stamped) task: it may run only while online models are in use and its approval
    covers every destination the steps would reach now. When the steps are local now, it is held,
    never moved to this computer by itself. Unconfirmed task: it runs only when no step would
    leave this computer."""
    from kestrel.llm.consent import online_send_held

    expected = approval_for(settings, TIERS)
    stamped = (payload or {}).get(APPROVAL_KEY)
    if stamped:
        if not expected:
            return "confirmed for an online model, and the steps are on this computer now"
        why_not = online_send_held(settings)
        if why_not is not None:
            return f"online models are not in use: {why_not}"
        from kestrel.llm.consent import step_held

        why = step_held(settings, TIERS)
        if why is not None:
            return f"nothing was sent: {why}"
        if not approval_covers(expected, stamped):
            return "the model or online service changed since it was confirmed"
        return None
    if expected:
        return "an online send that is not confirmed"
    return None


# =================================================================================== queueing
def _base_payload(opp_id: int, **extra: Any) -> dict[str, Any]:
    return {"opportunity_id": opp_id, **extra}


async def _insert_unless_live(
    s: AsyncSession, opp_id: int, payload: dict[str, Any], *, held: bool
) -> bool:
    """One statement inserts only when the role has no live task, so two requests at once
    cannot both queue. True when a row was inserted. The caller commits."""
    now = utcnow_iso()
    live = and_(Task.type == TASK_TYPE, Task.status.in_(LIVE), _OPP == opp_id)
    res = await s.execute(insert(Task).from_select(
        ["type", "payload", "status", "priority", "attempts", "max_attempts", "last_error",
         "opportunity_id", "created_at", "updated_at"],
        select(
            literal(TASK_TYPE), literal(payload, type_=JSON), literal("pending"), literal(0),
            literal(0), literal(MAX_ATTEMPTS), literal(APPROVAL_HOLD if held else None),
            literal(opp_id), literal(now), literal(now),
        ).where(~select(Task.id).where(live).exists()),
    ))
    return cast(CursorResult, res).rowcount == 1


async def queue_on_shortlist(s: AsyncSession, opp: Opportunity) -> bool:
    """The Shortlist trigger (D-DOC-961): queue the role's task unless one is live. On an online
    model it is queued held, waiting for the person's confirmation; nothing is sent from here.
    Runs inside the shortlist's own transaction (the caller commits). True when queued."""
    from kestrel.services.setting_overrides import load_settings_with_db

    settings = await load_settings_with_db(s)
    held = hold_reason(settings, None) is not None
    created = await _insert_unless_live(s, opp.id, _base_payload(opp.id), held=held)
    if created:
        log.info("resume_suggest_queued", opportunity_id=opp.id, held=held)
    return created


async def cancel_unstarted(s: AsyncSession, opp_id: int) -> int:
    """Off the shortlist: a task that has not started (queued or held) is cancelled. A running
    one finishes; approved lines are never removed. The caller commits."""
    res = await s.execute(
        update(Task).where(Task.type == TASK_TYPE, Task.status == "pending", _OPP == opp_id)
        .values(status=CANCELLED, updated_at=utcnow_iso())
        .execution_options(synchronize_session=False)
    )
    return cast(CursorResult, res).rowcount or 0


async def ask_for(
    s: AsyncSession, opp_id: int, *, approval: dict[str, list[str]] | None,
    master_id: int | None = None, digest: str | None = None,
) -> tuple[Task, bool]:
    """Generate tailored resume. `approval` is the confirmation the route checked (None on this
    computer). A held task takes the new confirmation; a task confirmed for an online model that
    is waiting while the steps are local now is replaced by a local one that runs at once.
    Returns (task, created_or_released). Commits."""
    task = await live_task(s, opp_id)
    extra: dict[str, Any] = {"requested": True}
    if master_id is not None:
        extra["master_id"] = master_id
    if approval:
        extra[APPROVAL_KEY] = approval
        if digest:
            extra[DIGEST_KEY] = digest
    if task is not None and task.status == "pending":
        if approval or is_held(task) or is_online(task):
            # Replace the waiting task's confirmation (or its lack of one) with this request.
            base = {k: v for k, v in (task.payload or {}).items()
                    if k not in (APPROVAL_KEY, DIGEST_KEY, "master_id", "deferred")}
            res = await s.execute(
                update(Task).where(Task.id == task.id, Task.status == "pending")
                .values(payload={**base, **extra}, last_error=None, retry_at=None,
                        updated_at=utcnow_iso())
                .execution_options(synchronize_session=False)
            )
            await s.commit()
            await s.refresh(task)
            return task, cast(CursorResult, res).rowcount == 1
    if task is not None:
        return task, False
    created = await _insert_unless_live(s, opp_id, _base_payload(opp_id, **extra), held=False)
    await s.commit()
    task = await live_task(s, opp_id) or await latest_task(s, opp_id)
    assert task is not None  # noqa: S101  type narrowing, not input validation
    return task, created


def summary(task: Task | None) -> dict[str, Any]:
    """What the role page says: {"state": "drafting" | "held" | "done" | "failed" | None}."""
    if task is None:
        return {"state": None}
    payload = task.payload or {}
    if task.status == "pending" and payload.get(SENDING_KEY):  # cut off, not closed yet
        return {"state": "failed", "reason": STOPPED_ONLINE}
    if is_held(task):
        return {"state": "held", "online": is_online(task)}
    if task.status in LIVE:
        return {"state": "drafting"}
    if task.status == "done" and payload.get("render_id"):
        return {"state": "done", "render_id": payload.get("render_id")}
    if task.status in ("dead", "done"):
        return {"state": "failed", "reason": str(payload.get("error") or task.last_error
                                                 or STOPPED)}
    return {"state": None}


async def render_has_drafts(s: AsyncSession, render_id: int) -> bool:
    """True when this render came from a suggested tailored resume: a task names it, or a
    story-drafted line (in any state) belongs to it. The Tailor page then shows its panel."""
    if (await s.execute(select(StoryLineDraft.id).where(
            StoryLineDraft.doc_render_id == render_id).limit(1))).first() is not None:
        return True
    return (await s.execute(select(Task.id).where(
        Task.type == TASK_TYPE,
        func.json_extract(Task.payload, "$.render_id") == render_id).limit(1))).first() is not None


# ====================================================================== what a call is given
@dataclass
class Inputs:
    """Everything the two steps send for one role, built once for the dialog and the run."""

    master: DocMaster
    catalog: Any
    posting: str = ""
    resume_lines: list[str] = field(default_factory=list)
    sections: dict[str, DocSection] = field(default_factory=dict)
    section_labels: dict[str, str] = field(default_factory=dict)
    section_lines: dict[str, list[str]] = field(default_factory=dict)
    stories: dict[str, Story] = field(default_factory=dict)
    numbered: dict[str, dict[int, str]] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    # The selection step's prompt exactly as select_config builds it (P3, its own code).
    p3_system: str = ""
    p3_user: str = ""

    def digest(self) -> str:
        """One fingerprint of every message both steps would send (the selection prompt and,
        with a story, the drafting prompt, system text included). The dialog carries it, the
        post must return it unchanged, and the task holds when what it would send differs."""
        parts = [self.p3_system, self.p3_user]
        if self.numbered and self.sections:
            parts += [m["content"] for m in p18_messages(self)]
        return hashlib.sha256("\n\x1e".join(parts).encode("utf-8")).hexdigest()

    def story_numbers(self) -> dict[str, list[int]]:
        return {k: list(v) for k, v in self.numbered.items()}


async def resume_masters(s: AsyncSession, track: str) -> list[DocMaster]:
    """The track's active resume masters, newest first (step 1)."""
    rows = (await s.execute(
        select(DocMaster).where(DocMaster.track == track, DocMaster.is_active.is_(True))
        .order_by(DocMaster.id.desc())
    )).scalars().all()
    resumes = [m for m in rows if m.doc_kind == "resume"]
    return resumes or list(rows)


def _posting_excerpt(settings: Settings, opp: Opportunity, ev: Evaluation | None) -> str:
    from kestrel.ingest.tokens import truncate_middle
    from kestrel.pipeline._shared import jd_budget
    from kestrel.pipeline.context import normalize_description

    blocks = (ev.blocks if ev is not None and isinstance(ev.blocks, dict) else None) or {}
    b = blocks.get("b_fit") or {}
    reqs = [str(m.get("requirement") or "") for m in (b.get("matches") or [])
            if isinstance(m, dict)]
    reqs += [str(g.get("requirement") or "") for g in (b.get("gaps") or [])
             if isinstance(g, dict)]
    reqs = [r for r in dict.fromkeys(reqs) if r.strip()]
    budget = min(jd_budget(settings, "tier3", settings.pipeline.max_jd_tokens), 600)
    desc = truncate_middle(normalize_description(opp.description_md or ""), budget)
    lines = [f"Title: {opp.title or ''}"]
    if reqs:
        lines.append("Key requirements: " + "; ".join(reqs))
    if desc.strip():
        lines.append("Description: " + desc.strip())
    return "\n".join(lines)


async def build_inputs(
    s: AsyncSession, settings: Settings, opp: Opportunity, *, master_id: int | None = None,
) -> Inputs | None:
    """The master, the posting excerpt, the role sections and the stories for one role; None when
    the track has no resume. Only accepted stories, at most five, never one that already gave
    an approved line, each without its marked sentences (step 3)."""
    from kestrel.docs import story_lines as sl
    from kestrel.docs.catalog import load_catalog
    from kestrel.docs.letters import is_accepted_story

    masters = await resume_masters(s, opp.track)
    master = next((m for m in masters if m.id == master_id), None) if master_id else None
    master = master or (masters[0] if masters else None)
    if master is None:
        return None
    catalog = await load_catalog(s, master.id)
    if catalog is None:
        return None
    ev = (await s.execute(
        select(Evaluation).where(Evaluation.opportunity_id == opp.id, Evaluation.tier == 2)
        .order_by(Evaluation.id.desc()).limit(1)
    )).scalars().first()
    out = Inputs(master=master, catalog=catalog, posting=_posting_excerpt(settings, opp, ev))
    from kestrel.docs.select import _render_user
    from kestrel.llm.prompts import load_prompt

    p3 = load_prompt("doc_select/v1")
    out.p3_system = p3.system
    out.p3_user = _render_user(p3, opp=opp, ev=ev, catalog=catalog)
    for view in catalog.sections:
        sec = view.section
        texts = [v.text for slot in view.slots for v in slot.variants if v.text]
        out.resume_lines += texts
        if sec.section_kind != "role" or not view.slots:
            continue
        key = f"sec{sec.id}"
        out.sections[key] = sec
        out.section_labels[key] = ", ".join(t for t in (sec.title, sec.org_label) if t)
        out.section_lines[key] = texts
    done = await sl.stories_with_a_line(s)
    accepted = [st for st in (await s.execute(select(Story).order_by(Story.id))).scalars()
                if is_accepted_story(st) and st.id not in done and sl.story_sentences(st)]
    picked = sl.rank_stories(accepted, out.posting)
    per_story = [(f"story{st.id}", sl.story_sentences(st)) for st in picked]
    out.numbered = sl.number_sentences(per_story)
    out.stories = {f"story{st.id}": st for st in picked}
    out.titles = {f"story{st.id}": str(st.title or "") for st in picked}
    return out


def p18_messages(inputs: Inputs) -> list[dict[str, str]]:
    from kestrel.docs import story_lines as sl
    from kestrel.llm.prompts import load_prompt
    from kestrel.llm.storyline import PROMPT

    spec = load_prompt(PROMPT)
    sections = "\n".join(f"{k}: {v}" for k, v in inputs.section_labels.items())
    user = (spec.user.replace("{POSTING_EXCERPT}", inputs.posting)
            .replace("{SECTIONS}", sections)
            .replace("{STORIES}", sl.stories_block(inputs.titles, inputs.numbered)))
    return [{"role": "system", "content": spec.system}, {"role": "user", "content": user}]


# ======================================================================================= run
async def _person_texts(s: AsyncSession, inputs: Inputs) -> tuple[list[str], list[str]]:
    """(resume_texts, person_texts): the person's resume text, which grounds a name, and their
    own text for the wording check (resume lines, proof points, notes). Local only."""
    from kestrel.docs.current_employer import grounding_texts

    resume = await grounding_texts(s)
    person = list(inputs.resume_lines)
    try:
        from kestrel.pipeline.profile import load_profile

        profile = await asyncio.to_thread(load_profile, inputs.master.track)
        for p in getattr(profile, "proof_points", None) or []:
            get = p.get if isinstance(p, dict) else (lambda a, p=p: getattr(p, a, None))
            person.append(" ".join(str(get(a) or "") for a in ("claim", "evidence", "metric")))
    except Exception as exc:  # noqa: BLE001 - no profile file: the resume lines still count
        log.info("resume_suggest_no_profile", error_type=type(exc).__name__)
    try:
        from kestrel.interview.notes import all_notes

        person += [str(text) for _opp, text, _at in await all_notes(s) if text]
    except Exception as exc:  # noqa: BLE001 - notes are optional context for the mark
        log.info("resume_suggest_no_notes", error_type=type(exc).__name__)
    return resume, person


async def _select(s: AsyncSession, client: Any, inputs: Inputs, opp: Opportunity, settings):
    """Step 2: today's selection (P3, the per-slot enum schema), stored as a render. The PDF is
    made when the person opens or downloads it (a stale render is remade there, as after a
    swap)."""
    from kestrel.docs.select import select_config
    from kestrel.pipeline._shared import make_quarantine_hook

    hook = make_quarantine_hook(s, tier=4, opportunity_id=opp.id)
    sel = await select_config(s, client, inputs.catalog, opportunity_id=opp.id,
                              on_quarantine=hook)
    config = dict(sel.config)
    config["redact_orgs"] = bool(config.get("redact_orgs") or settings.confidential_mode)
    model_picks = dict(config.get("slots") or {})
    model_picks["summary"] = config.get("summary")
    for bad_slot, bad_key in (sel.needs_pick or {}).items():
        model_picks[bad_slot] = bad_key
    config["model_picks"] = model_picks
    tcfg = settings.llm.tiers.get("docsel")
    config["pick_meta"] = {"model": tcfg.model if tcfg else "", "online": bool(
        approval_for(settings, ("docsel",))), "seconds": 0, "at": utcnow_iso()}
    if sel.needs_pick:
        config["needs_pick"] = dict(sel.needs_pick)
    config["stale"] = True
    from kestrel.docs.catalog import document_header
    from kestrel.docs.render import filename_for
    from kestrel.docs.service import _target_org_role

    org, role = await _target_org_role(s, inputs.catalog, opp.id)
    render = DocRender(
        opportunity_id=opp.id, doc_master_id=inputs.master.id, config=config,
        rationale=dict(sel.rationale or {}), template=config.get("layout"),
        filename=filename_for(document_header(inputs.master), org, role),
        defaults_used=bool(sel.defaults_used),
    )
    s.add(render)
    return render


async def _draft_lines(
    s: AsyncSession, client: Any, inputs: Inputs, opp: Opportunity, render: DocRender,
) -> dict[str, int]:
    """Steps 3 to 5: P18 for the picked stories, every draft checked by script, the rest stored
    pending. Returns counts: kept, and dropped by reason (a fact drop is only counted, never
    shown, owner item 81 Q1)."""
    from kestrel.docs import story_lines as sl
    from kestrel.llm.prompts import load_prompt
    from kestrel.llm.storyline import PROMPT, StoryLineInvalid, line_schema, model_for, parse_lines
    from kestrel.pipeline._shared import make_quarantine_hook, run_prompt_hosted

    counts = {"kept": 0, "length": 0, "fact": 0, "repeat": 0}
    if not inputs.numbered or not inputs.sections:
        return counts
    stories = inputs.story_numbers()
    sections = list(inputs.sections)
    spec = replace(load_prompt(PROMPT), model_cls=model_for(stories, sections))
    hook = make_quarantine_hook(s, tier=4, opportunity_id=opp.id)
    result = await run_prompt_hosted(
        s, client, spec, p18_messages(inputs), quarantine_tier=4, opportunity_id=opp.id,
        on_quarantine=hook, schema=line_schema(stories, sections),
        master_id=inputs.master.id,
    )
    if not result.ok or result.value is None:
        counts["failed"] = 1
        return counts
    try:
        lines = parse_lines(result.value, stories=stories, sections=sections)
    except StoryLineInvalid as exc:  # the guard's model checks the same; never defaulted
        log.warning("story_line_invalid", opportunity_id=opp.id, error=str(exc)[:200])
        counts["failed"] = 1
        return counts
    resume, person = await _person_texts(s, inputs)
    await s.flush()  # the last model call is over: the render gets the id its lines name
    every_line = list(inputs.resume_lines)
    for line in lines:
        story = inputs.stories[line.story]
        cited = [inputs.numbered[line.story][n] for n in line.sentences]
        verdict = sl.check_draft(
            line.text, cited, section_lines=inputs.section_lines.get(line.section, []),
            resume_texts=resume, person_texts=person,
            refused=await sl.refused_texts(s, story.id), existing=every_line,
        )
        if not verdict.keep:
            counts[verdict.reason or "fact"] = counts.get(verdict.reason or "fact", 0) + 1
            continue
        s.add(StoryLineDraft(
            opportunity_id=opp.id, doc_render_id=render.id, story_id=story.id,
            story_title=str(story.title or ""), doc_section_id=inputs.sections[line.section].id,
            text=line.text, cited=cited, marks=verdict.marks, status=sl.PENDING,
            prompt_version=PROMPT,
        ))
        every_line.append(line.text)
        counts["kept"] += 1
    await s.flush()
    return counts


async def run(
    sm: async_sessionmaker[AsyncSession], task: Task, settings: Settings, client: Any,
) -> dict[str, Any]:
    """One task, on `settings` (read when the task was leased) through `client` (built from
    them). Returns {"ok": True, "render_id", counts} or {"ok": False, "reason"} or
    {"held": True}."""
    payload = task.payload or {}
    opp_id = int(payload["opportunity_id"])
    async with sm() as s:
        opp = await s.get(Opportunity, opp_id)
        if opp is None:
            return {"ok": False, "reason": "That role is gone."}
        inputs = await build_inputs(s, settings, opp, master_id=payload.get("master_id"))
        if inputs is None:
            return {"ok": False, "reason": NO_MASTER}
        if is_online(task) and payload.get(DIGEST_KEY) != inputs.digest():
            # What would be sent is not what the dialog showed: ask again, send nothing.
            return {"held": True}
        # Nothing is written before the last model call has answered, so a page can still save
        # while one is thinking (D-DB-1); everything lands in the one commit below.
        with s.no_autoflush:
            render = await _select(s, client, inputs, opp, settings)
            counts = await _draft_lines(s, client, inputs, opp, render)
        await s.commit()
        await make_pdf(s, settings, render)
        dropped = {k: v for k, v in counts.items() if k in ("length", "fact", "repeat") and v}
        log.info("resume_suggest_done", opportunity_id=opp_id, render_id=render.id,
                 kept=counts.get("kept", 0), dropped=dropped)
        return {"ok": True, "render_id": render.id, "kept": counts.get("kept", 0)}


async def make_pdf(s: AsyncSession, settings: Settings, render: DocRender) -> bool:
    """The render's PDF from its current picks, as SPEC-MODULES 1.3 step 6 stores it, after the
    commit that wrote the rows (the task, and Use this line, as a swap does). A PDF that cannot
    be made (no browser on this computer) leaves the render marked stale, so Download makes it
    later; the drafts and an approval are never lost to it. True when the PDF was written."""
    from kestrel.docs.service import refresh_pdf

    try:
        made = await refresh_pdf(s, settings, render)
        return made is not None and made.data is not None
    except Exception as exc:  # noqa: BLE001 - no browser: the file is made on Download instead
        await s.rollback()
        await s.refresh(render)  # the caller keeps using it; nothing was written
        log.warning("resume_suggest_pdf_failed", render_id=render.id,
                    error_type=type(exc).__name__)
        return False


# ===================================================================================== drain
async def _fresh_settings(sm: async_sessionmaker[AsyncSession]) -> Settings:
    from kestrel.services.setting_overrides import load_settings_with_db

    async with sm() as s:
        return await load_settings_with_db(s)


async def _fail_abandoned_online(sm: async_sessionmaker[AsyncSession]) -> int:
    """An online task found leased with its lease run out (a quit or crash mid-send) may already
    have sent: it is failed, never leased again by itself."""
    now = utcnow_iso()
    async with sm() as s:
        rows = (await s.execute(select(Task).where(
            Task.type == TASK_TYPE, Task.status == "leased",
            or_(Task.lease_until.is_(None), Task.lease_until < now),
        ))).scalars().all()
        n = 0
        for task in rows:
            if not is_online(task):
                continue
            res = await s.execute(update(Task).where(
                Task.id == task.id, Task.status == "leased",
            ).values(status="dead", last_error=STOPPED_ONLINE, worker_id=None,
                     lease_until=None, updated_at=now))
            n += cast(CursorResult, res).rowcount or 0
            log.warning("resume_suggest_not_resent", task_id=task.id)
        await s.commit()
    return n


async def release_holds(sm: async_sessionmaker[AsyncSession]) -> int:
    """Let held tasks run when the settings now allow them (judged on the setting rows now).
    Nothing is sent from here: the run checks again."""
    settings = await _fresh_settings(sm)
    async with sm() as s:
        held = (await s.execute(select(Task).where(
            Task.type == TASK_TYPE, Task.status == "pending", Task.last_error == APPROVAL_HOLD,
        ))).scalars().all()
        freed = 0
        for task in held:
            if hold_reason(settings, task.payload) is None:
                res = await s.execute(update(Task).where(
                    Task.id == task.id, Task.status == "pending",
                    Task.last_error == APPROVAL_HOLD,
                ).values(last_error=None, payload=func.json_remove(Task.payload, "$.deferred"),
                         updated_at=utcnow_iso()))
                freed += cast(CursorResult, res).rowcount or 0
        await s.commit()
    return freed


async def _mark_sending(
    sm: async_sessionmaker[AsyncSession], task_id: int, worker_id: str, on: bool
) -> bool:
    async with sm() as s:
        task = await s.get(Task, task_id)
        if task is None or task.worker_id != worker_id or task.status != "leased":
            return False
        base = {k: v for k, v in (task.payload or {}).items() if k != SENDING_KEY}
        task.payload = {**base, SENDING_KEY: True} if on else base
        await s.commit()
        return True


async def _hold(queue: TaskQueue, task_id: int, worker_id: str) -> None:
    await queue.defer(task_id, APPROVAL_HOLD, worker_id=worker_id)
    log.info("resume_suggest_held", task_id=task_id)


def _stopped(stop: Any) -> bool:
    if stop is None:
        return False
    is_set = getattr(stop, "is_set", None)
    return bool(is_set()) if callable(is_set) else bool(stop())


async def drain(
    sm: async_sessionmaker[AsyncSession], settings: Settings | None = None, *,
    make_client: Callable[[Settings], Any] | None = None, stop: Any = None,
    task_id: int | None = None, worker_id: str = WORKER_ID,
    paused: Callable[[], bool] | None = None,
) -> int:
    """Run queued tasks one at a time until none can be leased (held tasks are left alone) and
    return how many ran. `stop` (an asyncio.Event) is checked before each lease. Each task is
    judged on the setting rows as they are when it runs; `settings` is only the caller's copy
    and never decides a send. `make_client(settings)` builds the model client (tests hand in a
    fake); without it a real client is made for the task's own settings."""
    import httpx

    from kestrel.llm.client import LLMClient
    from kestrel.llm.engine_cycle import engine_unreachable
    from kestrel.pipeline.worker import _TASK_LEASE_S, _renew_lease

    del settings  # never trusted for a send: the rows are read again per task
    queue = TaskQueue(sm)
    await release_holds(sm)
    done = 0
    crashed: list[int] = []
    while not _stopped(stop) and not (paused is not None and paused()):
        await _fail_abandoned_online(sm)
        where = func.coalesce(Task.last_error, "") != APPROVAL_HOLD
        if task_id is not None:
            where = and_(where, Task.id == task_id)
        if crashed:
            where = and_(where, Task.id.not_in(crashed))
        task = await queue.lease(worker_id, types=[TASK_TYPE], lease_seconds=_TASK_LEASE_S,
                                 where=where)
        if task is None:
            break
        if is_online(task) and (task.payload or {}).get(SENDING_KEY):
            await queue.fail(task.id, STOPPED_ONLINE, worker_id=worker_id, retry=False)
            continue
        fresh = await _fresh_settings(sm)
        if hold_reason(fresh, task.payload) is not None:
            await _hold(queue, task.id, worker_id)
            continue
        if is_online(task) and not await _mark_sending(sm, task.id, worker_id, True):
            log.warning("resume_suggest_lease_lost", task_id=task.id)
            continue
        beat = asyncio.create_task(_renew_lease(queue, task.id, worker_id))
        try:
            if make_client is not None:
                outcome = await run(sm, task, fresh, make_client(fresh))
            else:
                async with httpx.AsyncClient() as http:
                    outcome = await run(sm, task, fresh, LLMClient(fresh, http=http))
        except Exception as exc:  # noqa: BLE001 - one role's failure never takes the worker
            log.warning("resume_suggest_failed", task_id=task.id, error_type=type(exc).__name__)
            if is_online(task):  # the send may have happened: no automatic second one
                await queue.fail(task.id, STOPPED_ONLINE, worker_id=worker_id, retry=False)
            else:
                await queue.fail(task.id, STOPPED, worker_id=worker_id, retry=True,
                                 engine_wait=engine_unreachable(exc))
                crashed.append(task.id)
            continue
        finally:
            send_mark.ended(task.id)  # it can write its own last status, with no queue call
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
        if outcome.get("held"):
            if is_online(task):
                await _mark_sending(sm, task.id, worker_id, False)  # nothing went out
            await _hold(queue, task.id, worker_id)
            continue
        result = ({"render_id": outcome.get("render_id"), "kept": outcome.get("kept", 0)}
                  if outcome.get("ok") else {"error": str(outcome.get("reason") or STOPPED)})
        async with sm() as s:
            base = {k: v for k, v in (task.payload or {}).items() if k != SENDING_KEY}
            res = await s.execute(update(Task).where(
                Task.id == task.id, Task.status == "leased", Task.worker_id == worker_id,
            ).values(payload={**base, **result}, status="done", last_error=None,
                     updated_at=utcnow_iso()))
            await s.commit()
        done += cast(CursorResult, res).rowcount or 0
    return done
