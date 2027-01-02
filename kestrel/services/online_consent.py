"""Ask-first consent for work that would go to an online model (hard rule: asks before anything
goes to an online model). One place for the facts every surface needs:

- `tier_goes_online`: would a call on this tier leave the computer with the settings in effect now.
- `online_route`: what the ask-first panel shows (provider, model, what is sent from the Hosted
  mode disclosure, and what happens to a confidential current employer).
- `consent_problem`: the server-side re-check of a posted confirmation. A page is never trusted.
- `payload_consent` / `held_for_consent`: a queued task carries the model and destination the
  operator confirmed;
  a drain that finds the tier online without a matching confirmation holds the task instead of
  sending (an automatic task never sends without a click)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, cast

from sqlalchemy import CursorResult, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel import netloc
from kestrel.config import Settings
from kestrel.db import send_mark
from kestrel.errors import REFUSED_HELD, REFUSED_OFF
from kestrel.llm import consent

# The research and summary tasks name theirs differently; same meaning.
CONFIRMED_ONLINE_KEY = "confirmed_online"
CONFIRMED_MODEL_KEY = "confirmed_model"
CONFIRMED_DEST_KEY = "confirmed_dest"
# The digest of the correction lines a Score again confirmation showed for the role
# (kestrel.learning.correction_lines, D-SCORE-3): Tier 2 holds the task when they changed.
CORRECTIONS_KEY = "consented_corrections"
# EVERY task payload key that records an online confirmation, in one place (D-SEC-10). A task
# writer records a confirmation only under one of these, and a restore removes all of them: a
# confirmation is a click on THIS computer, so a restored task must be held for a fresh one.
CONSENT_PAYLOAD_KEYS = (
    consent.CONSENT_KEY, consent.CONSENT_DEST_KEY, consent.APPROVAL_KEY,
    CONFIRMED_ONLINE_KEY, CONFIRMED_MODEL_KEY, CONFIRMED_DEST_KEY, CORRECTIONS_KEY,
)
# Every task type, sorted by whether it can send anything to an online model. A new type must be
# added to one of the two (tests/test_online_task_types.py fails until it is), and a type in the
# first needs a test that a restored one is held.
ONLINE_TASK_TYPES = frozenset({
    "t1", "t2", "letter_draft", "build_stories", "interview_questions", "title_suggestions",
    "org_summary", "org_research", "org_contacts", "follow_up", "bench", "resume_suggest",
})
LOCAL_TASK_TYPES = frozenset({
    "embed", "scrape", "t0_recheck", "t0_prescore", "suggestion_check", "train_reranker",
    "ollama_pull", "ollama_create",
})
SCORING_TIERS = ("tier1", "tier2")
RUN_TIERS = ("tier1", "tier2", "trigger")
APPROVAL_HOLD = "held: online destination changed or was not confirmed"
# The mark of a send on its task's row; the doorway sets it (kestrel/db/send_mark.py).
SENDING_KEY = send_mark.KEY
CHANGED = (
    "Nothing was sent. The model or online service changed since the dialog opened. Press the "
    "button again to see what would be sent."
)
NOT_CONFIRMED = (
    "Nothing was sent. Confirm the online send first: tick the box that says what will be sent."
)
HELD = REFUSED_HELD  # defined in kestrel.errors, so a stored refusal reads the same (#230)
HOSTED_OFF = REFUSED_OFF  # owner, item 84 (#228 N3)
# The registry code for each refusal above, keyed by the sentence itself, so a code and its
# words are one decision (#174, D-ERR-512). Wording and codes only: nothing here decides whether
# anything is sent.
REFUSAL_CODES: dict[str, str] = {
    NOT_CONFIRMED: "ONL-003",
    CHANGED: "ONL-004",
    HELD: "ONL-005",
    HOSTED_OFF: "ONL-006",
}












def merge_approvals(*approvals: Mapping[str, list[str]]) -> dict[str, list[str]]:
    """Combine the destinations disclosed for several candidates of the same tier."""
    merged: dict[str, list[str]] = {}
    for approval in approvals:
        for tier, destinations in approval.items():
            merged[tier] = sorted(set(merged.get(tier, [])) | set(destinations))
    return merged






async def approval_problem(
    session: AsyncSession, settings: Settings, tiers: Iterable[str], form: Mapping[str, Any],
    *, expected: Mapping[str, list[str]] | None = None,
) -> str | None:
    """Validate the disclosed destinations against resolved settings, including defaults."""
    approval = consent.approval_for(settings, tiers) if expected is None else expected
    if not approval:
        return None
    if str(form.get("confirmed") or "") != "1":
        return NOT_CONFIRMED
    if not consent.approval_covers(approval, form.get(consent.APPROVAL_KEY)):
        return CHANGED
    from kestrel.llm.consent import online_send_held, send_refusal

    why_not = online_send_held(settings) or consent.step_held(settings, approval)
    if why_not is not None:
        return send_refusal(why_not, HOSTED_OFF)
    if await employer_state(session, settings) == "held":
        return HELD
    return None










async def employer_state(session: AsyncSession, settings: Settings) -> str:
    """ "hidden" (confidential mode, an employer chosen), "held" (confidential mode, none chosen:
    the send is refused) or "off"."""
    if not settings.confidential_mode:  # the one condition the send itself reads (D-PRIV-805)
        return "off"
    from kestrel.docs.current_employer import load_employer_map

    return "hidden" if await load_employer_map(session) else "held"


def _provider_label(settings: Settings, tier: str) -> str:
    """Who the words that ask before sending name: a service of the person's own by its name
    and its address (issue 321), through the one label function."""
    from kestrel.services.other_service import backend_label

    tcfg = settings.llm.tiers.get(tier)
    return backend_label(tcfg.backend if tcfg else None, address=True) \
        or "the online service"


def plan_label(settings: Settings, tier: str) -> str:
    """Identify billing by the step's actual backend, never a user-supplied display name."""
    step = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(step.backend) if step else None
    if backend and backend.claude_account():
        return "Claude plan"
    if backend and backend.plan_account():
        return "ChatGPT plan"
    return ""


async def online_route(
    session: AsyncSession, settings: Settings, tier: str, *, this_send: str = "",
    reask: bool = False, sends: str = "",
) -> dict[str, Any]:
    """Where a `tier` call goes. {"online": False} when it stays on this computer. Otherwise the
    provider, the configured model, `sends` (the tier's line of the Hosted mode disclosure, the
    text the operator acknowledged), `this_send` (what this action adds) and the employer state.
    The server re-checks the same facts when the action is asked for. `reask=True` marks an
    action whose reply goes through the plain-writing check, which can send one more request to
    the same model; the panel then says so (disclosure only, it changes nothing that is sent).
    `sends` replaces the tier's general line with exactly what this action sends, for an action
    that sends less than the tier's whole line (a story build, D-STORY-3); it must never name
    less than the action actually sends."""
    if not consent.tier_goes_online(settings, tier):
        from kestrel.services import lan_servers

        loc, host = lan_servers.tier_where(settings, tier)
        # `where` names a model on another computer on the person's network (D-LLM-15); empty
        # when it is on this computer.
        if loc == netloc.LOCAL_NETWORK:
            return {"online": False, "where": netloc.label_for(loc, host)}
        return {"online": False}
    sends = sends or settings.llm.hosted_mode.disclosure_terms()["sends"][tier]
    from kestrel.llm.consent import online_send_held

    # The one gate for online sends (D-PRIV-798), then the step's own service (issue 321).
    online_held = online_send_held(settings) or consent.step_held(settings, (tier,))
    return {
        "online": True,
        "hosted_active": online_held is None, "online_held": online_held,
        "tier": tier,
        "model": consent.configured_model(settings, tier),
        "dest": consent.destination_id(settings, tier),
        "provider": _provider_label(settings, tier), "plan": plan_label(settings, tier),
        "sends": sends[:1].upper() + sends[1:],
        "this_send": this_send,
        "reask": reask,
        "employer": await employer_state(session, settings),
    }


STEP_LABELS = {"tier1": "Quick screen", "tier2": "Full review", "trigger": "Signals check"}


def step_disclosures(settings: Settings, tiers: Iterable[str]) -> list[dict[str, str]]:
    """One entry per online tier in `tiers`, in order: the step's name, provider, configured model
    and the Hosted mode line it sends (the text the operator acknowledged). Every ask-first panel
    for an action that reaches several tiers lists these, so the disclosure covers exactly the
    tiers `approval_for` asks the operator to approve."""
    terms = settings.llm.hosted_mode.disclosure_terms()["sends"]
    out = []
    for tier in consent.approval_for(settings, tiers):
        sends = terms.get(tier, "")
        out.append({
            "tier": tier, "label": STEP_LABELS.get(tier, tier),
            "provider": _provider_label(settings, tier), "plan": plan_label(settings, tier),
            "model": consent.configured_model(settings, tier),
            "sends": sends[:1].upper() + sends[1:],
        })
    return out


def consent_problem(route: Mapping[str, Any], form: Mapping[str, Any]) -> str | None:
    """None when the action may go ahead; else the plain reason nothing was sent. A local route
    always passes. An online one needs confirmed=1, the posted model equal to the configured one,
    and no confidential hold."""
    if not route.get("online"):
        return None
    if str(form.get("confirmed") or "") != "1":
        return NOT_CONFIRMED
    if not consent.confirmation_matches(route, form):
        return CHANGED
    if not route.get("hosted_active"):
        why_not = route.get("online_held")
        if not why_not:
            return HOSTED_OFF
        from kestrel.llm.consent import send_refusal

        return send_refusal(str(why_not), HOSTED_OFF)
    if route.get("employer") == "held":
        return HELD
    return None


def consent_payload(route: Mapping[str, Any]) -> dict[str, Any]:
    """The task payload fragment recording what the operator confirmed (empty for a local route)."""
    if not route.get("online"):
        return {}
    return {consent.CONSENT_KEY: route["model"], consent.CONSENT_DEST_KEY: route.get("dest", "")}




async def held_at_run_time(
    sm: Any, settings: Settings, tier: str, payload: Mapping[str, Any] | None
) -> bool:
    """`held_for_consent` against the settings in effect now (the worker's copy can be stale: the
    operator may have switched Tier 2 online after the task was queued) as well as the worker's."""
    from kestrel.services.setting_overrides import load_settings_with_db

    async with sm() as s:
        fresh = await load_settings_with_db(s)
    return consent.held_for_consent(fresh, tier, payload) or (
        isinstance(settings, Settings) and consent.held_for_consent(settings, tier, payload)
    )


RUN_UNCONFIRMED = "Not started. Nothing was sent: confirm in the sheet first."
RUN_HELD = (
    "Not started. Nothing was sent: confidential mode is on and no current employer is chosen. "
    "Choose it in Settings first."
)


async def online_run_refusal(
    session: AsyncSession, settings: Settings, *, mode: str, confirmed: object,
    approval: object = None,
) -> tuple[str, int] | None:
    """The checks every route that starts a run on an online model makes (the Runs page sheet,
    POST /api/run/now, POST /runs/now): `confirmed=1`, and no confidential hold. (message,
    status) when the run must not start, else None."""
    if mode not in ("hosted", "both"):
        return None
    if str(confirmed or "") != "1":
        return RUN_UNCONFIRMED, 400
    expected = consent.approval_for(settings, RUN_TIERS)
    if expected and not consent.approval_covers(expected, approval):
        return CHANGED, 400
    if await employer_state(session, settings) == "held":
        return RUN_HELD, 409
    return None


async def close_stopped_send(s: AsyncSession, task: Any, sentence: str) -> bool:
    """The one owner of a send that was cut off (D-UI-39208). A task left waiting with its send
    mark set was stopped by a quit or crash after its first request may have gone. It is closed
    here with its stopped-partway sentence, as the worker's next pass would close it, so no page
    calls it held or says nothing was sent, and a new confirmation makes a new task and never
    inherits the mark. True when it is closed, or is to be shown as closed.

    A page read never waits on this write or fails for it (D-UI-39210): with the database
    busy nothing is saved, the row is still reported as not live (each kind's `summary` reads
    the mark as stopped partway), and the next read or the worker's pass closes it."""
    from kestrel.db.base import utcnow_iso
    from kestrel.db.locks import is_lock_error
    from kestrel.db.models import Task

    if task is None or task.status != "pending" or not (task.payload or {}).get(SENDING_KEY):
        return False
    # Its own session: a failed write must not roll back, or expire, what the page has read.
    async with AsyncSession(s.bind, expire_on_commit=False) as w:
        try:
            await w.execute(text("PRAGMA busy_timeout=250"))
            res = await w.execute(
                update(Task).where(Task.id == task.id, Task.status == "pending")
                .values(status="dead", last_error=sentence, retry_at=None,
                        updated_at=utcnow_iso())
            )
            await w.commit()
        except OperationalError as exc:
            await w.rollback()
            if not is_lock_error(exc):
                raise
            return True
        finally:
            await w.execute(text("PRAGMA busy_timeout=5000"))  # what every connection is given
    await s.refresh(task)
    return cast(CursorResult, res).rowcount == 1  # 0: a worker leased it first, so it is still live
