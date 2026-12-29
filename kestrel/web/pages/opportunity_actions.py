"""What Shortlist and Remove do to a role, for every surface that offers them: the Role page
(role.py), Pipeline (pipeline.py), Applications (pursuits.py) and the browser extension
(extension_api.py). `add_to_list` makes the pursuit and records the "operator agreed" label the
learning loop reads (D-UI-45); `remove_from_list` takes back exactly that (D-UI-75).
`action_context` is what the role's own pages need about its pursuit and documents. This module has
no routes: the old decision panel and its routes are gone (D-ARCH-40143)."""

from __future__ import annotations

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.base import utcnow_iso
from kestrel.db.enums import PURSUIT_STATUS, valid_pursuit_status
from kestrel.db.models import (
    DocMaster,
    EngagementOffer,
    InterviewQuestionSet,
    Notification,
    Offer,
    Opportunity,
    Outcome,
    Pursuit,
    StatusEvent,
    VerdictOverride,
)
from kestrel.learning.capture import bulk_marks, not_bulk
from kestrel.web.fit import GOOD, IMPORTED_REASON, verdict_for_fit
from kestrel.web.queries import latest_evaluation, record_override
from kestrel.web.words import words


async def action_context(
    session: AsyncSession, opp_id: int, *, opp: Opportunity | None = None
) -> dict:
    """The keys the actions partial needs BEYOND opp/org: the pursuit and the track's document
    masters.

    Deliberately excludes opp and org so the opportunity detail route can merge this into a context
    where it has already applied confidential-mode redaction. Overwriting those with freshly loaded
    rows would silently undo the redaction and put the current employer's real name back on the
    page, which is a privacy regression, not a cosmetic one.
    """
    if opp is None:
        opp = await session.get(Opportunity, opp_id)
    if opp is None:
        return {"pursuit": None, "masters": []}
    pursuit = (
        await session.execute(select(Pursuit).where(Pursuit.opportunity_id == opp_id))
    ).scalar_one_or_none()
    masters = list(
        (
            await session.execute(
                select(DocMaster).where(DocMaster.track == opp.track, DocMaster.is_active.is_(True))
            )
        )
        .scalars()
        .all()
    )
    return {
        "pursuit": pursuit,
        "pursuit_column": _status_word(pursuit) if pursuit is not None else None,
        "masters": masters,
    }


# ================================================================== the label an Add writes
_POSITIVE = ("apply", "pursue")

# Every label an Add writes carries one of these reasons, so Remove can take back exactly the
# labels the Add wrote and leave every other judgment alone (D-UI-75).
ADD_REASON = "Added to my shortlist."
ADD_REASON_WITH_MODEL = "Added to my shortlist, siding with the model."
ADD_REASONS = (ADD_REASON, ADD_REASON_WITH_MODEL)


async def _latest_label(
    session: AsyncSession, opp_id: int, ev_id: int | None, *, bulk: bool = True
) -> VerdictOverride | None:
    """The operator's latest word on this evaluation (on no evaluation when ev_id is None). A
    decision made one role at a time passes bulk=False: a bulk row is no considered word, so it
    never stands in for one (D-PIPE-116)."""
    stmt = select(VerdictOverride).where(VerdictOverride.opportunity_id == opp_id)
    stmt = stmt.where(
        VerdictOverride.evaluation_id == ev_id
        if ev_id is not None
        else VerdictOverride.evaluation_id.is_(None)
    )
    if not bulk:
        stmt = stmt.where(not_bulk())
    return (
        await session.execute(stmt.order_by(VerdictOverride.id.desc()).limit(1))
    ).scalar_one_or_none()


async def record_add_label(
    session: AsyncSession, opp: Opportunity, *, commit: bool = True, bulk: bool = False
) -> VerdictOverride | None:
    """The label Add to my shortlist teaches the ranker. Idempotent per evaluation: it is
    skipped only when the operator's LATEST word on this evaluation is already a yes (apply /
    pursue). Any other latest word (a Not for me pass, then Unhide, then Add) is superseded by a
    new label, so the learning loop reads the operator's current judgment, not a stale one.

    A positive system read (apply / pursue) is an agree. A "your call" whose model read was
    positive records the model's verdict: the operator sided with the model, at the model's
    score when that clears the apply bar and at the "good fit" training score otherwise (an
    apply label carrying a consider-range score would teach the ranker a contradiction).
    Anything else (a maybe, a not a fit, nothing scored yet) records the "good fit" word,
    because adding a role the system did not rate is a disagreement, not an agreement."""
    ev = await latest_evaluation(session, opp.id)
    latest = await _latest_label(session, opp.id, ev.id if ev else None, bulk=bulk)
    if latest is not None and latest.operator_verdict in _POSITIVE:
        return None
    # A bulk Shortlist records the state (the role is decided) but carries the bulk mark, so no
    # learning reader counts it (D-PIPE-116).
    marks = bulk_marks() if bulk else None
    good_verdict, good_score = verdict_for_fit(GOOD, opp.track)
    if ev is not None and ev.tier != 1 and ev.verdict in _POSITIVE:
        return await record_override(
            session, opp_id=opp.id, mode="agree", reason=ADD_REASON, commit=commit,
            dimension_corrections=marks,
        )
    if ev is not None and ev.needs_review and ev.verdict_model in _POSITIVE:
        score = ev.score if ev.score is not None and ev.score >= good_score else good_score
        return await record_override(
            session, opp_id=opp.id, mode="override", operator_verdict=ev.verdict_model,
            operator_score=score, reason=ADD_REASON_WITH_MODEL, commit=commit,
            dimension_corrections=marks,
        )
    return await record_override(
        session, opp_id=opp.id, mode="override", operator_verdict=good_verdict,
        operator_score=good_score, reason=ADD_REASON, commit=commit,
        dimension_corrections=marks,
    )


def _status_word(p: Pursuit) -> str:
    """A pursuit's board column as the operator says it ("To apply"), never the stored status."""
    from kestrel.services import pursuit_board as board_svc

    key = board_svc.column_key(p.track, p.status)
    col = board_svc.column_by_key(p.track, key) if key else None
    return col.label if col else p.status.replace("_", " ")


async def add_to_list(
    session: AsyncSession, opp: Opportunity, *, bulk: bool = False
) -> tuple[Pursuit | None, str]:
    """Create the pursuit (idempotent) and record the Add label in ONE transaction, so a label
    failure can never leave a pursuit the message says was not added. Returns
    (pursuit, message); pursuit is None when the track has no valid first status. `bulk` marks a
    Pipeline bulk Shortlist: the pursuit is made, the label carries the bulk mark and teaches
    nothing (D-PIPE-116)."""
    existing = (
        await session.execute(select(Pursuit).where(Pursuit.opportunity_id == opp.id))
    ).scalar_one_or_none()
    if existing is not None:
        await record_add_label(session, opp, bulk=bulk)
        where = words(opp.track)["on_list"].replace("my", "your")
        return existing, f"Already {where} ({_status_word(existing)})."
    status = PURSUIT_STATUS[opp.track][0]
    if not valid_pursuit_status(opp.track, status):
        return None, f"No valid initial pursuit status configured for track {opp.track}."
    prior_labels = set(
        (
            await session.execute(
                select(VerdictOverride.id).where(VerdictOverride.opportunity_id == opp.id)
            )
        ).scalars()
    )
    pursuit = Pursuit(
        opportunity_id=opp.id, track=opp.track, status=status, last_activity_at=utcnow_iso()
    )
    session.add(pursuit)
    await session.flush()
    await record_add_label(session, opp, commit=False, bulk=bulk)
    await session.flush()
    from kestrel.services import pursuit_undo

    labels = list(
        set(
            (
                await session.execute(
                    select(VerdictOverride.id).where(VerdictOverride.opportunity_id == opp.id)
                )
            ).scalars()
        )
        - prior_labels
    )
    token = await pursuit_undo.save_added(session, pursuit, labels)
    session.info.setdefault("added_undo", {})[opp.id] = token
    # Every Shortlist queues a suggested tailored resume, whatever the score (#242, D-DOC-961):
    # this is the one function every Shortlist path calls. On an online model it waits, held,
    # for the person's confirmation; nothing is sent from here.
    from kestrel.services.resume_suggest import queue_on_shortlist

    await queue_on_shortlist(session, opp)
    await session.commit()
    return pursuit, f"Added to your {words(opp.track)['list']} ({_status_word(pursuit)})."


async def remove_from_list(
    session: AsyncSession,
    opp: Opportunity,
    *,
    commit: bool = True,
    label_ids: list[int] | None = None,
    clear_import_archive: bool = True,
) -> str:
    """Undo an Add, at any stage, in ONE transaction (D-UI-75). The pursuit goes with its status
    history, outcome and offers, so a role added by mistake, or tracked as the wrong application,
    leaves nothing in the board, the funnel or the training signal. The labels the Add wrote go
    too (they carry ADD_REASONS); every other judgment stays, so the learning loop reads the
    operator's word from before the mistake. A notification about the role stays, unlinked."""
    where = words(opp.track)["on_list"].replace("my", "your")
    pursuit = (
        await session.execute(select(Pursuit).where(Pursuit.opportunity_id == opp.id))
    ).scalar_one_or_none()
    if pursuit is None:
        return f"Not {where}."
    for model in (StatusEvent, Outcome, Offer, EngagementOffer, InterviewQuestionSet):
        await session.execute(delete(model).where(model.pursuit_id == pursuit.id))
    await session.execute(
        update(Notification).where(Notification.pursuit_id == pursuit.id).values(pursuit_id=None)
    )
    labels = delete(VerdictOverride).where(
        VerdictOverride.opportunity_id == opp.id, VerdictOverride.reason.in_(ADD_REASONS)
    )
    if label_ids is not None:
        labels = labels.where(VerdictOverride.id.in_(label_ids))
    await session.execute(labels)
    # Hidden as applied (the applied-history import) was part of the same mistake: unhide it, or
    # the role stays hidden and every re-post of it is hidden as applied (normalize.py).
    if clear_import_archive and opp.archive_reason == "applied":
        opp.archived_at = None
        opp.archive_reason = None
        if opp.stage_reason == IMPORTED_REASON:
            opp.stage_reason = None
    # A suggested tailored resume that has not started is cancelled; approved lines stay.
    from kestrel.services.resume_suggest import cancel_unstarted

    await cancel_unstarted(session, opp.id)
    await session.delete(pursuit)
    if commit:
        await session.commit()
    else:
        await session.flush()
    return f"Removed from your {words(opp.track)['list']}."
