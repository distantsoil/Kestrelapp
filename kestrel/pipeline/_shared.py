"""Shared machinery for the Tier 1, Tier 2 and document-selection handlers: cached prompt specs,
the quarantine hook, the handler outcome type, and the Hosted mode send plan (SPEC.md 6.4): when
a tier's backend is external and Hosted mode is on, the handler redacts the confidential employer
before the payload is built and refuses (quarantines, never rejects) when there is nothing to
redact with, exactly as Tier 3 escalation does."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import Any

import structlog
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from kestrel import errors
from kestrel.config import Settings
from kestrel.db.engine import make_sync_engine
from kestrel.db.models import Quarantine, Setting
from kestrel.errors import STOP_EMPLOYER_CHANGED, STOP_TURNED_ON, STOP_UNREADABLE
from kestrel.llm import consent
from kestrel.llm.consent import (  # noqa: F401  re-exported: the owner since #230 step 4
    LOCAL_DERIVED_PREFIX,
    ModelOverrideError,
    derived_num_ctx,
    settings_with_override,
    tier_is_hosted,
)
from kestrel.llm.failure_kind import kind_of, tag
from kestrel.llm.guard import GuardResult, QuarantineHook, run_prompt
from kestrel.llm.prompts import PromptSpec, load_prompt
from kestrel.llm.seal import PrivacyStop, Seal, digest
from kestrel.privacy import EmployerMap

log = structlog.get_logger()


@dataclass
class HandlerOutcome:
    action: (
        str  # e.g. "t1_pass", "t1_reject", "t2_done", "promoted", "quarantined", "skip", "error"
    )
    tier: int
    verdict: str | None = None
    forced: bool = False
    needs_review: bool = False
    quarantined: bool = False
    error: str | None = None
    # The online key is out of credit (D-LLM-8): the worker puts the task back unstarted rather
    # than failing it, and stops leasing for that tier until sends can resume.
    out_of_credit: bool = False
    # The call could not reach the local engine (typed, llm.engine_cycle): the worker gives the
    # try back and the wait is written on the task row (D-WORKER-6 amended, round 11).
    engine_unreachable: bool = False


@cache
def prompt_spec(version: str) -> PromptSpec:
    """Prompt specs are immutable packaged files; load each once."""
    return load_prompt(version)


# A score-again of a role already scored that fails keeps the role's stage (its earlier score
# stands). Its quarantine row is marked by this prefix on `error`, carrying the score-again task's
# id, so Failed scoring lists it apart and "Try again" re-queues that task's own payload (the
# model override with it) without touching the stage. A prefix on an existing column, not a new
# column: no migration, and the text reads plainly on the page.
RESCORE_FAILED_MARK = "[score again"


def rescore_failure_prefix(task_id: int | None) -> str:
    return f"{RESCORE_FAILED_MARK} #{task_id}] " if task_id else f"{RESCORE_FAILED_MARK}] "


def parse_rescore_failure(error: str | None) -> tuple[bool, int | None, str]:
    """(is a score-again failure, its task id or None, the error without the mark)."""
    text = error or ""
    if not text.startswith(RESCORE_FAILED_MARK):
        return False, None, text
    head, sep, rest = text.partition("] ")
    if not sep:
        return False, None, text
    tag = head[len(RESCORE_FAILED_MARK):].strip()
    task_id = int(tag[1:]) if tag.startswith("#") and tag[1:].isdigit() else None
    return True, task_id, rest


def make_quarantine_hook(
    session: AsyncSession, *, tier: int, opportunity_id: int | None, error_prefix: str = ""
) -> QuarantineHook:
    """A hook that records the failed call to the SAME session the handler commits, so the
    quarantine row and the stage change are atomic. Signature matches guard.QuarantineHook:
    (messages, raw_response, error, model). `error_prefix` marks a score-again failure
    (rescore_failure_prefix)."""

    async def hook(messages: list[dict], raw_response: str, error: str, model: str) -> None:
        prompt_text = "\n\n".join(f"[{m.get('role')}]\n{m.get('content')}" for m in messages)
        session.add(
            Quarantine(
                opportunity_id=opportunity_id,
                tier=tier,
                model=model,
                prompt=prompt_text[:20000],
                raw_response=(raw_response or "")[:20000],
                # The kind the guard chose with the reason is stored on its own last line, after
                # the cut, so a long reason never loses it (D-UI-550).
                error=tag((error_prefix + (error or ""))[:3900], kind_of(error)),
                attempts=2,
            )
        )

    return hook


# ------------------------------------------------------------------------------- hosted mode
HOSTED_REFUSAL = errors.HOSTED_REFUSAL


@dataclass
class SendPlan:
    """What a handler must do before calling the model for one tier, and the one maker of the
    seal its send travels with (`seal`, #230 step 7).

    external: the tier's backend is external and Hosted mode is on and acknowledged, so the
        payload WILL leave the machine. False for local tiers, and also when the tier names an
        external backend while Hosted mode is off (the client then refuses the call as today).
    mapping: the confidential employer map whose tokens replace the employer before the send.
    refuse: a reason to quarantine instead of sending. Hard rule 4: the item is kept, not rejected.
    again: the privacy decision behind `mapping`, read again as the last step before every
        request under this plan, the first included (issue #295, D-ARCH-18 and its amendment;
        `_privacy_again`). Every seal the plan makes carries it. None for a plan that read no
        privacy setting.
    """

    external: bool = False
    mapping: EmployerMap = field(default_factory=EmployerMap)
    refuse: str | None = None
    again: Callable[[], str | None] | None = None

    def seal(
        self, messages: list[dict], *, book: Any = None, also: Any = None,
    ) -> tuple[list[dict], Seal]:
        """(the messages to send, the seal that covers exactly them): THE one place a seal is
        made. The plan's employer map codes the messages (D-PRIV-1, `encode_send`), and the seal
        records this plan's decision for the coded result, so the guard and the door can tell a
        send this plan decided from any other.

        `book` is a code book the caller already drew for a unit of several calls that must
        share their codes (an import, the deeper read from its preview to its send); the
        messages are coded with it. `also` is a map of the caller's own, used only where this
        plan has none (`kestrel bench`). A refused plan seals nothing for sending: its seal
        makes the guard return the refusal and the door send nothing."""
        if self.refuse:
            return messages, Seal(external=self.external, refuse=self.refuse,
                                  broken=UNREADABLE_REFUSAL, digest=digest(messages))
        if book is not None:
            sent = book.encode_messages(messages)
        else:
            sent, book = encode_send(messages, self.mapping or also)
        return sent, Seal(external=self.external, refuse=None, broken=UNREADABLE_REFUSAL,
                          digest=digest(sent), book=book, again=self.again)

    def as_written(self) -> SendPlan:
        """This plan after the person confirmed sending one text as written under Confidential
        mode with no employer marked (the import's own bound confirmation, D-PRIV-1): only that
        one refusal is lifted, and nothing is hidden. Any other plan is returned unchanged."""
        if self.refuse != HOSTED_REFUSAL:
            return self
        return SendPlan(external=self.external, again=self.again)


# The old name, kept for the construction sites tests/test_reason_words_contract.py reads and
# for callers until #230 step 9.
HostedPlan = SendPlan




def _sender_settings(sender: object) -> Settings | None:
    """The settings the call is actually made with: a client's own, or the settings a client
    is built from."""
    if isinstance(sender, Settings):
        return sender
    held = getattr(sender, "settings", None)
    return held if isinstance(held, Settings) else None


# Confidential mode could not be read: the stored setting is not a yes or no, or the call has no
# database session to read it from (D-PRIV-801). One refusal, which the pages already put into
# plain words ("Kestrel could not read your privacy setting, so nothing was sent").
UNREADABLE_REFUSAL = errors.UNREADABLE_REFUSAL
# Online switched off, or its tick gone stale, since the client was built (#282).
SWITCHED_OFF_REFUSAL = consent.SWITCHED_OFF_REFUSAL
NO_SESSION_REFUSAL = UNREADABLE_REFUSAL


async def plan_hosted_send(
    session: AsyncSession | None, settings: Settings | None, tier: str, *, sender: object,
    master_id: int | None = None, escalation: bool = False,
) -> HostedPlan:
    """THE one decision for every send that can reach an online model (issue #218, D-PRIV-679,
    D-PRIV-800): whether it leaves the machine, what hides the current employer, or why it is
    refused. Every call site that ends in the model client calls this, with the client that makes
    the call as `sender` (tests/test_confidential_contract.py walks them all). Decided BEFORE the
    prompt is rendered. Reads the operator's current confidential-mode setting and employer map
    from the session: the one document's map when the send is about one document (`master_id`,
    D-PRIV-1), else the union across documents.

    `sender` is the client that actually makes the call (or, for a disclosure shown before a
    client exists, the very settings object the client is then built from), and it is required.
    `settings` is whatever else the caller holds for the run (a task's held settings), or None. A
    task can hold settings that keep the tier local while the live client sends it online, so the
    send counts as external when EITHER would send the tier to an external backend under Hosted
    mode (`tier_is_hosted`, the reading the client itself applies: with Hosted mode off it
    refuses the send, so nothing leaves), and the employer is hidden when either asks for it.
    Under confidential mode nothing leaves with the current employer unredacted, whatever the mix.

    `escalation` is the confirmed deeper read (Tier 3), which goes to its external backend in
    either mode: always external, never stopped by Hosted mode being off, and the employer is
    hidden whenever confidential mode is on (it never depended on redact_confidential).

    With no session there is nothing to read confidential mode or the employer from: a send that
    would go online is refused (NO_SESSION_REFUSAL), never sent as written (D-PRIV-801)."""
    both = [s for s in (settings, _sender_settings(sender)) if s is not None]
    if not escalation and not any(tier_is_hosted(s, tier) for s in both):
        return HostedPlan()
    if session is None or not both:
        return HostedPlan(external=True, refuse=NO_SESSION_REFUSAL)
    if not escalation and (
        await _hosted_switched_off(session) or await _tick_stale_now(session, both[0])
    ):
        # A stale tick is refused here in the same words as the switch turned off, as every
        # route does (consent.send_refusal), never left to the client, whose refusal the
        # guard reported as a failed connection (#282).
        return HostedPlan(external=True, refuse=SWITCHED_OFF_REFUSAL)
    status, mapping = await employer_hiding(session, both[0], master_id=master_id,
                                            also=both[-1], always=escalation)
    if status == "invalid":
        return HostedPlan(external=True, refuse=UNREADABLE_REFUSAL)
    # The decision just read is what the messages are coded by. Every request under the plan,
    # the first included, reads it again as its last step and is not sent when it changed
    # (issue #295, D-ARCH-18 and its amendment).
    again = _privacy_again(session, both[0], (status, mapping), master_id=master_id,
                           also=both[-1], always=escalation)
    if status == "no_employer":
        # Refused; only the import's bound confirmation lifts it (`as_written`), and its later
        # requests then hold only while there is still no employer to hide.
        return HostedPlan(external=True, refuse=HOSTED_REFUSAL, again=again)
    return HostedPlan(external=True, mapping=mapping or EmployerMap(), again=again)


def privacy_refusal(
    was: tuple[str | None, EmployerMap | None], now: tuple[str | None, EmployerMap | None],
) -> str | None:
    """Why a request under a plan that decided `was` is not sent now that the stored state
    reads `now` (both as `employer_hiding` answers), or None while the plan still holds.

    - The same decision: the plan holds.
    - Confidential mode is off now: the plan holds. Whatever it hid stays hidden in the later
      request, exactly as before; sending less than the setting allows is safe.
    - Confidential mode is on with no employer marked, and the plan decided otherwise: refused
      in the words of any send refused for that.
    - Anything else, in the words of a send its seal does not cover: the setting cannot be
      read, or Confidential mode is on and hides something the plan did not decide (it was
      off, or another employer was marked). A new send plans afresh and goes coded."""
    status, mapping = now
    if (status, mapping or None) == (was[0], was[1] or None):
        return None
    if status is None and not mapping:
        return None
    if status == "no_employer":
        return HOSTED_REFUSAL
    return UNREADABLE_REFUSAL


def privacy_stop(
    was: tuple[str | None, EmployerMap | None], now: tuple[str | None, EmployerMap | None],
) -> str | None:
    """`privacy_refusal`, as a string that also says which change it is: Confidential mode turned
    on (it was off), the marked employer changed (it was on), or the setting is unreadable. The
    refusal text itself is unchanged; the seal raises the kind as a typed fact and the guard
    keeps it on `GuardResult.stop` (D-UI-993 amendment 5)."""
    refusal = privacy_refusal(was, now)
    if refusal is None:
        return None
    if now[0] == "invalid":
        kind = STOP_UNREADABLE
    elif was[0] is None and not was[1]:
        kind = STOP_TURNED_ON
    else:
        kind = STOP_EMPLOYER_CHANGED
    return PrivacyStop(refusal, kind)


# How long the privacy read may wait for a locked database, in milliseconds. The read runs on
# the event loop (nothing may be awaited between it and the request), so it must not stall it:
# measured at about 1 ms uncontended and under an ordinary writer, with single reads up to
# about 25 ms, while the app's own 5 s wait held the loop for 5.3 s against a database another
# connection held exclusively. 250 ms is ten times the slowest unlocked read seen and short
# enough not to be felt; past it the setting counts as unreadable and nothing is sent
# (D-ARCH-18, second addendum).
PRIVACY_READ_WAIT_MS = 250


def _wait_briefly(dbapi_conn: Any) -> None:
    dbapi_conn.execute(f"PRAGMA busy_timeout={PRIVACY_READ_WAIT_MS}")


def _wait_briefly_from_the_start(dbapi_conn: Any, _record: Any) -> None:
    """Before the connection's first PRAGMA: that one already waits for a lock."""
    _wait_briefly(dbapi_conn)


def _wait_briefly_after_the_engines_own(dbapi_conn: Any, _record: Any) -> None:
    """After the engine's own PRAGMAs, which end by setting the app's 5 s wait."""
    _wait_briefly(dbapi_conn)


class _ReadWaited(Exception):
    """The privacy read tried to wait. It must not: it is the last step before a request."""


class _Reads:
    """A plain (blocking) database session behind the one method `employer_hiding` and the
    employer map loader call on a session, so the same rule can be asked without waiting."""

    def __init__(self, session: Session) -> None:
        self._session = session

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self._session.execute(*args, **kwargs)


def _hiding_now(
    database: str | None, settings: Settings, *, master_id: int | None,
    also: Settings | None, always: bool,
) -> tuple[str | None, EmployerMap | None]:
    """`employer_hiding`'s answer at this instant, with nothing awaited: the same function (the
    one place Confidential mode is read), run to its end in one step over a blocking read of
    the database file the plan was read from. One SELECT of the setting, and the employer rows
    when the mode is on. A read that would wait, or a plan whose database is not a file, has
    no answer (`_ReadWaited`): the caller sends nothing. Its connection waits at most
    PRIVACY_READ_WAIT_MS for a locked database before the read fails."""
    if not database or database == ":memory:":
        raise _ReadWaited("the plan's database is not a file that can be read again")
    engine = make_sync_engine(database)
    # A locked database is given up on quickly, never waited out and never tried again: the
    # caller refuses the request (PRIVACY_READ_WAIT_MS).
    event.listen(engine, "connect", _wait_briefly_from_the_start, insert=True)
    event.listen(engine, "connect", _wait_briefly_after_the_engines_own)
    try:
        with Session(engine) as plain:
            asking = employer_hiding(
                _Reads(plain), settings,  # type: ignore[arg-type]
                master_id=master_id, also=also, always=always)
            try:
                asking.send(None)
            except StopIteration as done:
                return done.value
            asking.close()
            raise _ReadWaited("the privacy read waited")
    finally:
        engine.dispose()


def _privacy_again(
    session: AsyncSession, settings: Settings, was: tuple[str | None, EmployerMap | None], *,
    master_id: int | None, also: Settings | None, always: bool,
) -> Callable[[], str | None]:
    """The plan's `again`: the question `plan_hosted_send` asked, asked once more of the same
    database at the instant a request is about to leave, and answered without waiting
    (`_hiding_now`), so nothing can change between the answer and the request (issue #295).
    None while the plan's decision holds, else the refusal (`privacy_refusal`). A read that
    fails is an unreadable setting: nothing is sent (D-PRIV-801). It blocks for one short
    read, bounded by PRIVACY_READ_WAIT_MS when the database is locked; that is the price of
    leaving no gap."""
    bind = getattr(session, "bind", None)
    url = getattr(getattr(bind, "engine", bind), "url", None)
    database = getattr(url, "database", None)

    def changed() -> str | None:
        try:
            now = _hiding_now(database, settings, master_id=master_id, also=also,
                              always=always)
        except (SQLAlchemyError, OSError, _ReadWaited) as exc:
            log.warning("privacy_reread_failed", error_type=type(exc).__name__)
            return PrivacyStop(UNREADABLE_REFUSAL, STOP_UNREADABLE)
        return privacy_stop(was, now)

    return changed


async def _hosted_switched_off(session: AsyncSession) -> bool:
    """A read, never a write: whether Hosted mode was turned off in the stored settings. The
    client was built from settings read earlier (a cycle, or before a public fetch); Hosted mode
    turned off since then must stop the send, whatever the client still holds."""
    keys = ("llm.hosted_mode.enabled", "llm.hosted_mode.acknowledged_at")
    rows = await session.run_sync(consent.state_now, keys)
    # A row that is not stored is not "off": only a stored falsy value is.
    return any(not value for value in rows.values())


async def _tick_stale_now(session: AsyncSession, settings: Settings) -> bool:
    """A read, never a write: whether the stored tick is stale now (ticked under an older
    disclosure), judged by the one rule (`consent.may_send`, inference). Only the switch and
    tick rows are read; a row the switch check already judged as off never reaches here. A tick
    row that no longer decodes is left to the client's own check before the request, which
    refuses it, exactly as before (#282)."""
    keys = ("llm.hosted_mode.enabled", "llm.hosted_mode.acknowledged_at",
            "llm.hosted_mode.acknowledged_terms")
    try:
        rows = await session.run_sync(consent.state_now, keys)
    except ValueError:
        return False
    live = consent.hosted_mode_from_rows(settings.llm.hosted_mode, rows)
    now = settings.model_copy(update={"llm": settings.llm.model_copy(update={"hosted_mode": live})})
    decision = consent.may_send(consent.state_of(now), "inference")
    return decision.reason == "tick_stale"


async def plan_client_send(
    client: object, tier: str, *, sm: Any = None, master_id: int | None = None,
) -> HostedPlan:
    """`plan_hosted_send` for a caller that holds only the client that sends (the model check and
    `kestrel bench`): the same one decision, with a session opened only when the client would
    send the tier online. `sm` is the caller's sessionmaker, else the app's own."""
    plan = await plan_hosted_send(None, None, tier, sender=client, master_id=master_id)
    if not plan.external:
        return plan
    if sm is None:
        from kestrel.db.engine import get_sessionmaker

        sm = get_sessionmaker()
    async with sm() as session:
        return await plan_hosted_send(session, None, tier, sender=client, master_id=master_id)


async def employer_hiding(
    session: AsyncSession, settings: Settings, *, master_id: int | None = None,
    also: Settings | None = None, always: bool = False,
) -> tuple[str | None, EmployerMap | None]:
    """The one rule for hiding the current employer in a send that goes online: (status, map).
    Confidential mode on (read from the session) and Hosted mode's redact_confidential on, with an
    employer chosen, gives the map; with none chosen the status is "no_employer" and the send is
    refused; an unreadable setting is "invalid", refused too. `plan_hosted_send` and
    the correction lines a consent panel lists (learning.correction_lines) both decide through it,
    so what a panel shows hidden is what the send hides (D-PRIV-673)."""
    row = (await session.execute(
        select(Setting.value).where(Setting.key == "confidential_mode")
    )).first()
    try:
        confidential = (
            TypeAdapter(bool).validate_python(row[0]) if row else settings.confidential_mode
        )
    except ValidationError:
        return "invalid", None
    # Confidential mode alone decides (issue #218, D-PRIV-805). `llm.hosted_mode.
    # redact_confidential` is no longer read: no page sets it, but a settings file or a restored
    # backup could turn it off, and every tier but the deeper read then sent the employer by
    # name with Confidential mode on. `also` and `always` are kept for callers; neither can
    # switch the hiding off.
    if not confidential:
        return None, None
    from kestrel.docs.current_employer import load_employer_map

    mapping = await load_employer_map(session, master_id=master_id)
    if not mapping:
        return "no_employer", None
    return None, mapping


def encode_send(messages: list[dict], mapping):
    """(messages to send, the guard's reply filter) for one call (D-PRIV-1). With a map, every
    listed name of each current employer becomes a fresh random code for this call only, and the
    filter restores exactly those codes in the reply. Without one, (messages, None)."""
    if not mapping:
        return messages, None
    book = mapping.codebook(m.get("content") or "" for m in messages)
    return book.encode_messages(messages), book


# Tokens a Tier 2 sized prompt spends outside the description: the system prompt and global
# rules, the full profile, the organization context, the few-shot examples and the comp corpus
# line. Generous on purpose: an overestimate only trims a little earlier.
HOSTED_PROMPT_OVERHEAD = 6000
# Tiers whose description slice is a HEAD only (SPEC.md 6.2: Tier 1 decides from the first 1200
# tokens; the trigger classifier is a Tier 1 sized prompt). Their hosted slice stays what it was,
# so the disclosure's "first N tokens" stays true.
_HEAD_ONLY_TIERS = frozenset({"tier1", "trigger"})


def hosted_jd_ceiling(settings: Settings) -> int:
    """The most description a hosted Tier 2 call can carry: the figure the Hosted mode
    disclosure states (D-LLM-3), from the same terms the acknowledgement is checked against."""
    return int(settings.llm.hosted_mode.disclosure_terms()["tier2_ceiling_tokens"])


# cl100k (the counter Kestrel trims with) and a hosted model's own tokenizer disagree; a slice
# that fits by cl100k can overflow the window by this much on another tokenizer.
TOKENIZER_MARGIN = 0.15


def jd_budget(settings: Settings, tier: str, default: int, *, external: bool | None = None) -> int:
    """The description slice for this tier. Locally: `default`. On a tier whose call goes to a
    hosted model (D-LLM-3; `external` forces the answer, for the frontier escalation, which is
    hosted in either mode): sized to that model's context window as the provider listed it
    (`llm.hosted_model_caps`):

        budget = (context - prompt overhead - the tier's output budget), less a 15% margin for
        tokenizer mismatch, clamped to [0, hosted_jd_ceiling].

    Below the floor (hosted_mode.max_jd_tokens, 3000) the floor is used only when the window
    really holds it (context >= floor + overhead + output); otherwise the smaller figure, since
    a slice past the window is truncated or refused by the provider. With the context unknown,
    the local budget, at least the floor and at most the ceiling. Tier 1 (head only) keeps the
    smaller of its head and the floor."""
    hosted = tier_is_hosted(settings, tier) if external is None else external
    if not hosted:
        return default
    hm = settings.llm.hosted_mode
    if tier in _HEAD_ONLY_TIERS:
        return max(1, min(default, hm.max_jd_tokens))
    ceiling = hosted_jd_ceiling(settings)
    floor = hm.max_jd_tokens
    tcfg = settings.llm.tiers.get(tier)
    caps = settings.llm.hosted_model_caps.get(tcfg.model) if tcfg else None
    ctx = caps.context_length if caps is not None else None
    if not ctx:
        return max(1, min(ceiling, max(floor, default)))
    output = (tcfg.max_tokens or 0) if tcfg else 0
    raw = ctx - HOSTED_PROMPT_OVERHEAD - output
    budget = max(0, min(ceiling, int(raw * (1 - TOKENIZER_MARGIN))))
    if budget < floor and ctx >= floor + HOSTED_PROMPT_OVERHEAD + output:
        budget = min(floor, ceiling)
    return max(1, budget)


async def run_prompt_hosted(
    session: AsyncSession | None,
    client: Any,
    spec: PromptSpec,
    messages: list[dict],
    *,
    quarantine_tier: int,
    opportunity_id: int | None = None,
    on_quarantine: QuarantineHook | None = None,
    master_id: int | None = None,
    schema: dict | None = None,
    reask: bool = False,
) -> GuardResult:
    """guard.run_prompt with the Hosted mode plan applied first (SPEC.md 6.4): the one path for
    every prompt outside the Tier 1/2/docsel handlers (tier3 work, trigger classification) so a
    tier routed to a hosted backend redacts the confidential employer before the send and is
    refused (a quarantine row with attempts=0, never a rejection) when there is nothing to
    redact with. A local tier passes straight through. Reads the plan off `client.settings`, the
    settings the call will actually be made with. `schema` is a per-call JSON schema (the P3 and
    P13 pattern: enums of real ids); `spec.model_cls` must then be the matching per-call model.
    `reask` marks the plain-writing re-ask (kestrel/llm/plain_repair.py): the first reply already
    passed, so a failed or refused re-ask writes no row at all, neither quarantine nor refusal."""
    if reask:
        on_quarantine = None
    settings = getattr(client, "settings", None)
    if settings is None:  # a test double with no settings: it cannot be routed anywhere hosted
        return await run_prompt(
            client, spec, messages, schema=schema, on_quarantine=on_quarantine, seal=None
        )
    plan = await plan_hosted_send(session, settings, spec.tier, sender=client,
                                  master_id=master_id)
    if plan.refuse:
        if reask or session is None:
            # A re-ask: the original reply stands; nothing was sent and nothing is recorded. No
            # session: there is nowhere to record the refusal, and nothing was sent either.
            return GuardResult(ok=False, quarantined=False, error=plan.refuse,
                               refused=session is None)
        tcfg = client.settings.llm.tiers.get(spec.tier)
        record_refusal(
            session,
            tier=quarantine_tier,
            opportunity_id=opportunity_id,
            model=tcfg.model if tcfg else "",
            reason=plan.refuse,
            messages=messages,
        )
        return GuardResult(ok=False, quarantined=True, error=plan.refuse, refused=True)
    sent, seal = plan.seal(messages)
    return await run_prompt(
        client, spec, sent, schema=schema, on_quarantine=on_quarantine, seal=seal
    )


def record_refusal(
    session: AsyncSession,
    *,
    tier: int,
    opportunity_id: int | None,
    model: str,
    reason: str,
    messages: list[dict] | None = None,
    error_prefix: str = "",
) -> None:
    """A refused hosted send is a quarantine row with attempts=0 (nothing was sent) so it shows up
    where every other unprocessed item does, with the reason, never silently skipped."""
    prompt_text = (
        "\n\n".join(f"[{m.get('role')}]\n{m.get('content')}" for m in messages)
        if messages
        else None
    )
    session.add(
        Quarantine(
            opportunity_id=opportunity_id,
            tier=tier,
            model=model,
            prompt=(prompt_text or "")[:20000] or None,
            raw_response=None,
            error=(error_prefix + reason)[:4000],
            attempts=0,
        )
    )










def client_for(client: Any, settings: Settings) -> Any:
    """A shallow copy of `client` that resolves tiers from `settings`; the shared client (and its
    HTTP connection pool) is reused, its own settings untouched."""
    if getattr(client, "settings", None) is settings:
        return client
    import copy

    clone = copy.copy(client)
    clone.settings = settings
    return clone
