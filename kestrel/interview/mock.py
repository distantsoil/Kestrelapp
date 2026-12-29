"""Mock interview (P9, SPEC-MODULES 3.3). A conversational loop, not a document: the model asks one
question at a time, the operator answers in text, and the critique scores the answer against an
explicit rubric AND performs the critical check — every substantive claim must appear in the
operator's own proof points or canonical stories. Any claim that does not is flagged, because a
claim that drifts in practice will drift in a real interview.

The system never speaks for the operator: it critiques and asks the next question, and every turn is
persisted before the next is posed (constraint 5), so a killed session resumes at exactly the
question awaiting an answer."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.base import utcnow_iso
from kestrel.db.models import MockSession, Story
from kestrel.llm.plain_repair import enforce
from kestrel.llm.prompts import load_prompt
from kestrel.pipeline.profile import load_profile
from kestrel.writing_check import operator_spans

MODES = ("behavioral", "technical_leadership", "executive_panel", "consulting_discovery")
_MODE_OPENERS = {
    "behavioral": "Tell me about a time you led a team through a difficult change.",
    "technical_leadership": "Walk me through a technical decision you owned and still defend.",
    "executive_panel": "Why this role, and why now, in your own words?",
    "consulting_discovery": "A prospective client asks what you would do in your first 30 days.",
}
_PROOF_MARKER = '{for each proof point: "- {claim} ({evidence})"}'
_STORY_MARKER = '{for each story: "- {title}: {one-line}"}'


def _pp(p: Any, attr: str) -> Any:
    return p.get(attr) if isinstance(p, dict) else getattr(p, attr, None)


def build_mock_context(proof_points: list, stories: list[Story]) -> tuple[str, str]:
    """The two substantiation blocks P9 checks answers against: proof points and canonical stories.
    These are the ONLY claims the operator can stand behind, so they are what the model is told."""
    proof_block = "\n".join(
        f"- {_pp(p, 'claim')} ({_pp(p, 'evidence')})" for p in proof_points
    ) or "(none provided)"
    story_block = "\n".join(
        f"- {s.title}: {(s.result or s.reflection or '').strip()}" for s in stories
    ) or "(none yet)"
    return proof_block, story_block


def _render_user(
    template: str, *, proof_block: str, story_block: str, question: str, answer: str
) -> str:
    text = template.replace(_PROOF_MARKER, proof_block).replace(_STORY_MARKER, story_block)
    text = text.replace("{question}", question).replace("{answer}", answer)
    return text


async def _canonical_stories(session: AsyncSession) -> list[Story]:
    return list(
        (await session.execute(select(Story).where(Story.is_canonical.is_(True)))).scalars().all()
    )


async def start_session(
    session: AsyncSession,
    opportunity_id: int,
    mode: str,
    *,
    first_question: str | None = None,
) -> MockSession:
    """Open a mock session and pose the first question. The pending question is persisted as a
    transcript turn with a null answer, so the session is resumable before any answer is given."""
    if mode not in MODES:
        raise ValueError(f"unknown mock mode: {mode!r}")
    if first_question is None:
        # The role's own likely questions (P14, once it is marked Applied) open the session; a
        # role without a set gets the mode's stock opener.
        from kestrel.interview.questions import opener_for

        first_question = await opener_for(session, opportunity_id, mode)
    question = (first_question or _MODE_OPENERS[mode]).strip()
    ms = MockSession(
        opportunity_id=opportunity_id,
        mode=mode,
        transcript=[_pending_turn(question)],
        question_count=0,
        mean_scores={},
    )
    session.add(ms)
    await session.commit()
    await session.refresh(ms)
    return ms


class QuestionMoved(Exception):
    """The question an answer was written for is no longer waiting: it was answered or skipped from
    another press or tab, or the session ended. Nothing is stored under any other question."""


async def _locked(session: AsyncSession, mock_session_id: int) -> MockSession | None:
    """The session as it is now, read under SQLite's write lock: its transcript is one value, so a
    change made from an older read would undo whatever was saved in between (D-UI-39962). Commits
    what the caller had open; the caller commits or rolls back."""
    await session.commit()
    await session.execute(text("BEGIN IMMEDIATE"))
    return await session.get(MockSession, mock_session_id, populate_existing=True)


def turn_id(turn: dict) -> str:
    """Which question this is, wherever it stands in the session: Skip and an answer put another
    question in the same place, never the same id (D-UI-39964). A question stored before ids
    existed is known by its text."""
    return turn.get("id") or hashlib.sha256(str(turn.get("question")).encode()).hexdigest()[:12]


def waiting_turn(ms: MockSession | None) -> dict | None:
    """The question waiting for an answer; None when there is none or the session ended."""
    if ms is None or ms.ended_at is not None:
        return None
    return next((t for t in ms.transcript or []
                 if t.get("answer") is None and not t.get("skipped")), None)


def _open_turn(
    ms: MockSession | None, turn: str | None
) -> tuple[MockSession, list[dict], int]:
    """(the session, a copy of its transcript, the place of the question that waits). `turn` is the
    id of the question the page showed; another one waiting now, or none, raises QuestionMoved. A
    copy, because a JSON column is not change-tracked."""
    waiting = waiting_turn(ms)
    if ms is None or waiting is None or turn not in (None, turn_id(waiting)):
        raise QuestionMoved
    transcript = [dict(t) for t in ms.transcript or []]
    return ms, transcript, transcript.index(waiting)


def _unanswered(ms: MockSession | None, turn: str) -> tuple[MockSession, list[dict], dict]:
    """(the session, a copy of its transcript, the question with this id in it), skipped or not, in
    an ended session too. QuestionMoved when it has an answer or is gone."""
    if ms is not None:
        transcript = [dict(t) for t in ms.transcript or []]
        for t in transcript:
            if t.get("answer") is None and turn_id(t) == turn:
                return ms, transcript, t
    raise QuestionMoved


async def keep_draft(
    session: AsyncSession, mock_session_id: int, answer: str, *, turn: str | None = None
) -> str:
    """Store what the person typed on the question it was typed for (`turn`, see `_open_turn`),
    before anything can fail (D-UI-39961): the page shows it again until the answer is accepted.
    Returns that question's id. Commits."""
    try:
        ms, transcript, at = _open_turn(await _locked(session, mock_session_id), turn)
    except QuestionMoved:
        await session.rollback()
        raise
    transcript[at]["draft"] = answer
    ms.transcript = transcript
    await session.commit()
    return turn_id(transcript[at])


def _pending_turn(question: str) -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "question": question,
        "answer": None,
        "critique": None,
        "scores": None,
        "unsupported_claims": None,
    }


_RUBRIC = ("structure", "specificity", "relevance", "length", "ownership")


async def submit_answer(
    session: AsyncSession,
    client: Any,
    mock_session_id: int,
    answer: str,
    *,
    proof_points: list | None = None,
    stories: list[Story] | None = None,
    ran_on: str | None = None,
    turn: str | None = None,
) -> dict | None:
    """Critique the answer to the pending question (P9), record the turn, and pose the next
    question. Returns the filled transcript turn, or None if there was no pending question or the
    call failed. `turn` is the id of the question the answer is for (`keep_draft` returns it);
    without it the waiting one. A question skipped, or a session ended, while the model worked
    still gets its answer and score; the skip's question then stays the next one, and an ended
    session stays ended. Raises QuestionMoved when the question got another answer meanwhile, or
    is gone. The unsupported_claims list is preserved on the turn — it is the whole point."""
    ms = await session.get(MockSession, mock_session_id)
    if turn is None:
        waiting = waiting_turn(ms)
        if waiting is None:
            return None
        turn = turn_id(waiting)
    asked = _unanswered(ms, turn)[2]["question"]

    if proof_points is None:
        profile = load_profile("employment")
        proof_points = list(getattr(profile, "proof_points", None) or []) if profile else []
    if stories is None:
        stories = await _canonical_stories(session)
    proof_block, story_block = build_mock_context(proof_points, stories)

    spec = load_prompt("mock_critique/v2")
    user = _render_user(
        spec.user,
        proof_block=proof_block,
        story_block=story_block,
        question=asked,
        answer=answer,
    )
    messages = [{"role": "system", "content": spec.system}, {"role": "user", "content": user}]
    # Through the Hosted mode plan (D-PRIV-1): on an online tier the confidential employer is
    # redacted before the send, or the send is refused when nothing is marked.
    from kestrel.pipeline._shared import make_quarantine_hook, run_prompt_hosted

    hook = make_quarantine_hook(session, tier=9, opportunity_id=None, keep_kind=False)

    async def run(msgs: list[dict], reask: bool = False) -> Any:
        return await run_prompt_hosted(
            session, client, spec, msgs, quarantine_tier=2,
            on_quarantine=hook, reask=reask,  # a failed or refused re-ask leaves no row
        )

    result = await run(messages)
    if not result.ok or result.value is None:
        await session.commit()  # persist the quarantine row the hook staged (hard rule 3)
        return None

    # The person's own answer is quoted back in the critique (in revised_opening too): every
    # sentence and clause of it is skipped by span, never judged.
    plain = await enforce(
        spec, result.value, messages=messages, run=run, exempt=operator_spans(answer)
    )
    v = plain.value
    scores = v.scores.model_dump()
    try:
        ms, transcript, pending = _unanswered(await _locked(session, mock_session_id), turn)
    except QuestionMoved:
        await session.rollback()
        raise
    if pending.get("draft") == answer:  # text typed since then stays (D-UI-39964)
        del pending["draft"]
    pending.pop("skipped", None)
    pending["answer"] = answer
    pending["critique"] = {"worked_well": v.worked_well, "improvements": list(v.improvements)}
    pending["scores"] = scores
    pending["unsupported_claims"] = list(v.unsupported_claims)
    if plain.flags:
        pending["style_flags"] = plain.flags
    if ran_on:
        pending["ran_on"] = ran_on  # "computer" or "online", shown on the feedback

    ms.transcript = transcript
    if ms.ended_at is None and waiting_turn(ms) is None:
        ms.transcript = [*transcript, _pending_turn(v.next_question.strip())]
    ms.question_count = (ms.question_count or 0) + 1
    ms.mean_scores = _mean_scores(transcript)
    await session.commit()
    return pending


def _mean_scores(transcript: list[dict]) -> dict:
    answered = [t["scores"] for t in transcript if t.get("scores")]
    if not answered:
        return {}
    return {
        dim: round(sum(s.get(dim, 0) for s in answered) / len(answered), 2) for dim in _RUBRIC
    }


async def end_session(session: AsyncSession, mock_session_id: int) -> MockSession | None:
    """Close the session: drop the trailing unanswered question, unless it holds an answer that
    got no feedback (the person's own words stay in the session), and stamp ended_at."""
    ms = await _locked(session, mock_session_id)
    if ms is None:
        return None
    transcript = [
        t for t in (ms.transcript or []) if t.get("answer") is not None or t.get("draft")
    ]
    ms.transcript = transcript
    ms.mean_scores = _mean_scores(transcript)
    ms.ended_at = ms.ended_at or utcnow_iso()
    await session.commit()
    await session.refresh(ms)
    return ms


async def skip_question(
    session: AsyncSession, mock_session_id: int, candidates: list[str], *,
    answer: str = "", turn: str | None = None,
) -> str | None:
    """Swap the pending question for another of the role's likely questions that this session has
    not asked. Returns the new question, or None when there is nothing else to ask (the pending
    one stays). `answer` is what was typed so far: a question with text stays in the session with
    it, marked skipped, never counted or scored; one without leaves no trace (D-UI-39964). Raises
    QuestionMoved when `turn` (see `_open_turn`) does not wait."""
    ms = await _locked(session, mock_session_id)
    if ms is None:
        return None
    _, transcript, at = _open_turn(ms, turn)
    pending = transcript[at]
    if answer:
        pending["draft"] = answer
    asked = {str(t.get("question") or "").strip().casefold() for t in transcript}
    pick = next((q for q in candidates if q.strip().casefold() not in asked), None)
    if pick is not None:
        if pending.get("draft"):
            pending["skipped"] = True
        else:
            del transcript[at]
        transcript.append(_pending_turn(pick.strip()))
    ms.transcript = transcript
    await session.commit()
    return pick


async def acknowledge_claim(
    session: AsyncSession, mock_session_id: int, turn_index: int, claim_index: int
) -> bool:
    """"Got it" on a flagged claim: remember the operator has seen it, so it stays dismissed after
    a reload. The claim and the turn are left as they were (the flag is still on the record)."""
    ms = await _locked(session, mock_session_id)
    if ms is None:
        return False
    # copies: a JSON column is not change-tracked
    transcript = [dict(t) for t in ms.transcript or []]
    if not 0 <= turn_index < len(transcript):
        return False
    turn = transcript[turn_index]
    claims = turn.get("unsupported_claims") or []
    if not 0 <= claim_index < len(claims):
        return False
    seen = sorted({*(turn.get("claims_seen") or []), claim_index})
    turn["claims_seen"] = seen
    ms.transcript = transcript
    await session.commit()
    return True
