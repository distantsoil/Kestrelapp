"""The one owner of consent for anything that may reach an online provider (#230, design memo
2.1; step 4 moved it here from services/setup_state.py, services/online_consent.py,
pipeline/_shared.py and services/hosted_models.py, which re-export every name).

It sits in the llm layer so the model client can ask it, and it needs only config, db, paths
and the llm layer's own modules. Three parts:

- the rule: `may_send(state, purpose)` over an `OnlineState`, with `online_send_held` and
  `online_not_in_use` as its two long-standing faces;
- the reader: `state_now`, the one read of the stored consent rows, and the readers that judge
  what the rows hold at this moment (`inference_now`, `online_not_in_use_now`,
  `connect_refusal_now`);
- the pure functions of settings and a payload: `tier_is_hosted`, `tier_goes_online`,
  `held_for_approval`, `held_for_consent`, `approval_covers`, `confirmation_matches` and
  `settings_with_override`, with the helpers they need.

The writers came here in #230 step 8: the switch rows (`turn_on`, `turn_off`, `clear_tick`,
step 8a), the step and server rows (`assign_step`, `unassign_step`, `set_local_model`,
`save_backend`, `remove_backend`, `set_backend_option`, step 8b) and the model keys
(`save_key`, `remove_key`, step 8c, D-ARCH-21).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import delete, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from kestrel import errors, paths
from kestrel.config import (
    ONLINE_CONSENT_HOW,
    RUN_CARD_KEYS,
    HostedMode,
    Settings,
    switched_on,
    tick_current,
    tick_stale,
    ticked,
)
from kestrel.db.models import Setting
from kestrel.llm import providers as prov

log = structlog.get_logger()

CHOICES: tuple[str, ...] = ("local", "hosted", "both")
CHOICE_KEY = "setup.run_choice"
MODE_KEY = "llm.mode"

CONSENT_KEY = "consented_model"
CONSENT_DEST_KEY = "consented_destination"
APPROVAL_KEY = "online_approval"

# -------------------------------------------------------------------------- run mode choice
def run_choice(settings: Settings, rows: dict[str, Any]) -> tuple[str, bool]:
    """The Local / Hosted / Both card. Once online models were set up and then switched off, it
    shows Local, whatever was chosen before; the stored choice is kept and shows again when they
    are switched back on (D-REL-41, D-PRIV-791). A Hosted or Both choice made before online was
    ever set up stays shown: that is the pending setup the page walks through (steps 6 and 7).
    Otherwise a stored choice wins; else it is derived from the stored `llm.mode` (the effective
    mode in Settings falls back to local when hosted cannot run, so the row is read, not the
    resolved value) and whether hosted is configured."""
    stored = rows.get(CHOICE_KEY)
    if ticked(settings) and not switched_on(settings):
        return "local", stored in CHOICES
    if stored in CHOICES:
        return str(stored), True
    mode = rows.get(MODE_KEY) or settings.llm.mode
    if mode == "hosted":
        return "hosted", False
    configured = ticked(settings) and any(
        prov.credential_present(b, name)
        for name, b in prov.external_backends(settings).items()
    )
    return ("both" if configured else "local"), False


# One place names where the confirmation is made (config.ONLINE_CONSENT_HOW, #208).
ONLINE_OFF = f"Online models are off. To turn them on, {ONLINE_CONSENT_HOW}."
LOCAL_CHOSEN = (
    "On this computer is chosen under Settings > This computer, so online models are not in "
    "use. Choose Online model or Both there to use them."
)
# Said when the stored state cannot be read at the moment of a send: when unsure, nothing goes.
STATE_UNREADABLE = (
    "Kestrel could not read whether online models are in use right now, so nothing was sent."
)


# No run choice is saved, so the card only shows a default: the provider reads stay off for it
# (#283, owner question 1 of the #230 memo); a send the person confirms is not refused for it.
NO_CARD = (
    "No choice is saved under Settings > This computer, so online models are not in use. "
    "Choose Online model or Both there to use them."
)
ESCALATION_NOT_CONFIRMED = "Nothing was sent: a deeper read goes online only once you confirm it."


# ------------------------------------------------------------ the one rule, with purposes (#230)
# The predicates switched_on, ticked, tick_current and tick_stale are defined in kestrel.config
# beside HostedMode, so config's own rules ask them too (config sits below every owner); this
# module imports them, and callers ask them here.


@dataclass(frozen=True)
class OnlineState:
    """The stored consent state one decision is made from (#230 step 3). `card_choice` and
    `card_is_stored` are read only when the switch is on, the tick current and a card is known
    (rows were given, or the settings were built from the setting rows); otherwise the card
    plays no part in any purpose, and `card_choice` is None. `card_is_stored` is a choice the
    person saved, never a default the card only shows. `readable` is False when the rows could
    not be read at the moment of the decision."""

    switch_on: bool
    tick_current: bool
    tick_stale: bool
    card_choice: str | None
    card_is_stored: bool
    readable: bool = True


UNREADABLE_STATE = OnlineState(False, False, False, None, False, readable=False)


def state_of(settings: Settings, card: Mapping[str, Any] | None = None) -> OnlineState:
    """The OnlineState of a Settings object already loaded. `card` is the run card's rows read for
    this call; without it the card these settings were loaded with (HostedMode._run_card) is used,
    and settings not built from the setting rows carry none."""
    on, current = switched_on(settings), tick_current(settings)
    if card is None:
        card = getattr(settings.llm.hosted_mode, "_run_card", None)
    choice: str | None = None
    stored = False
    if on and current and card is not None:
        choice, stored = run_choice(settings, dict(card))
    return OnlineState(on, current, tick_stale(settings), choice, stored)


@dataclass(frozen=True)
class Decision:
    """One answer of `may_send`: whether the purpose may reach an online provider now, the
    reason as a fixed word, and the sentence a person is shown, chosen together."""

    allowed: bool
    reason: str | None = None
    sentence: str | None = None


ALLOWED = Decision(True)
PURPOSES: tuple[str, ...] = (
    "inference", "provider_read", "connect", "escalation", "key_check", "local")


def may_send(state: OnlineState, purpose: str, *, approval: object | None = None) -> Decision:
    """THE rule for anything that may reach an online provider, with the purpose named by the
    caller (#230 design memo, part 2):

    - inference: switch on, tick current, and On this computer not chosen. A default card is not
      the person's choice, so it does not refuse a send they confirm (owner, question 1).
    - provider_read (the model list, the balance, a page view's reads): switch on, tick current,
      and a card is saved and not on Local. A default card counts as not chosen: with no card
      saved the reads stay off (#283, owner question 1).
    - connect: the person's own Connect press under standing consent (hosted_connect), which
      saves the key and picks models: switch on, tick current, and the card not on Local (a
      default Local counts). A card with no saved choice does not refuse it; #283 changed the
      provider reads only (#230 step 3 review round 1).
    - escalation: a confirmed deeper read; allowed when its approval is passed.
    - key_check: credential-only requests, including the fixed ChatGPT authorization,
      revocation and catalog endpoints (D-PRIV-820, D-HOSTED-40517). No work content.
    - local: always; the address is this computer or the local network (D-LLM-15).

    Unreadable rows refuse inference and provider reads (when unsure, nothing goes)."""
    if purpose in ("key_check", "local"):
        return ALLOWED
    if purpose == "escalation":
        if approval is None:
            return Decision(False, "not_confirmed", ESCALATION_NOT_CONFIRMED)
        return ALLOWED
    if purpose not in ("inference", "provider_read", "connect"):
        raise ValueError(f"unknown purpose {purpose!r}; expected one of {', '.join(PURPOSES)}")
    if not state.readable:
        return Decision(False, "unreadable", STATE_UNREADABLE)
    if not state.switch_on:
        return Decision(False, "switched_off", ONLINE_OFF)
    if not state.tick_current:
        return Decision(False, "tick_stale" if state.tick_stale else "not_ticked", ONLINE_OFF)
    if purpose == "inference":
        if state.card_choice == "local" and state.card_is_stored:
            return Decision(False, "local_chosen", LOCAL_CHOSEN)
        return ALLOWED
    if state.card_choice == "local":
        return Decision(False, "local_chosen", LOCAL_CHOSEN)
    if purpose == "connect":
        return ALLOWED
    if not state.card_is_stored:
        return Decision(False, "no_card", NO_CARD)
    return ALLOWED


@dataclass(frozen=True)
class EscalationApproval:
    """The approval of one confirmed deeper read (#230 step 6, D-ARCH-15): the person confirmed
    the preview, and that confirmation is reserved as the FrontierTransmission row named by
    `transmission_id`. It is made in one place, pipeline/tier3.transmit_escalation, after the
    reservation is stored (tests/test_typed_approval_230.py holds that), and the guard passes it
    to LLMClient.complete for the first attempt and the repair alike. A deeper read goes online
    on this approval alone; the run card and the online models switch do not hold it."""

    transmission_id: int

    def __post_init__(self) -> None:
        tid = self.transmission_id
        if isinstance(tid, bool) or not isinstance(tid, int) or tid < 1:
            raise ValueError(
                f"an escalation approval names a stored transmission row, not {tid!r}")


def escalation_confirmed(approval: object | None) -> bool:
    """Whether a request is a confirmed deeper read, which the client sends to an online backend
    without the online models gate: `approval` must be an EscalationApproval (anything else
    raises TypeError, so a stray True, a dict, a subclass or a Mock cannot stand in for one: the
    type is checked exactly, not with isinstance)."""
    if approval is not None and type(approval) is not EscalationApproval:
        raise TypeError(
            f"approval must be an EscalationApproval, not {type(approval).__name__}")
    return may_send(UNREADABLE_STATE, "escalation", approval=approval).allowed


def online_not_in_use(settings: Settings, rows: dict[str, Any]) -> str | None:
    """Why online models are not in use now for the provider reads (the model list, the balance,
    D-REL-41), or None when they are: `may_send`'s provider_read purpose on the card `rows`."""
    return may_send(state_of(settings, rows), "provider_read").sentence


def online_send_held(settings: Settings) -> str | None:
    """THE gate for anything that would be sent to an online provider (D-PRIV-798): why nothing
    may go now, or None when it may. Every inference path asks here and nowhere else: the
    worker's hold check, a one-run model pick, the client itself, and each route that confirms
    an online send. It applies `online_not_in_use`'s rule to the card rows these settings were
    loaded with (config.HostedMode._run_card): switched off, a stale tick, or On this computer
    chosen all hold the send, including work queued and confirmed earlier, and retries.

    "Chosen" is the stored choice. With no choice stored the card only shows a default (Local
    when no key is saved), and a default is not the person's decision: the provider reads stay
    off for it (`online_not_in_use`), but a send the person confirms is not refused as if they
    had chosen On this computer.

    Settings that were not built from the setting rows (`_run_card` is None: a bare
    `load_settings()`, a test's hand-built object) carry no card, so only the switch and the tick
    are judged. Every loader the app sends through reads the rows (load_settings_with_db, the
    doctor's sync copy, the worker's live re-read). `may_send`'s inference purpose."""
    return may_send(state_of(settings), "inference").sentence


HOSTED_ROW_PREFIX = "llm.hosted_mode."

# The online models switch (#230 step 8a, D-ARCH-19). These rows are written only here: turn_on
# by a form on this computer that showed the disclosure and had it ticked (Settings > Online
# models, Connect, `kestrel setup --hosted` after its yes), turn_off and clear_tick from any
# path, since turning online off is always allowed.
ENABLED_KEY = "llm.hosted_mode.enabled"
ACKED_AT_KEY = "llm.hosted_mode.acknowledged_at"
ACKED_TERMS_KEY = "llm.hosted_mode.acknowledged_terms"
# The rows that record the person's online consent: written only from a ticked disclosure form.
CONSENT_ROWS = (ENABLED_KEY, ACKED_AT_KEY, ACKED_TERMS_KEY)


def turn_on_rows(now: str, terms: dict[str, Any]) -> dict[str, Any]:
    """The rows that turn online models on, in the order they are written: the switch, when the
    disclosure was accepted and what it said then (HostedMode.disclosure_terms), so a later
    change to the disclosure voids this acceptance. For a caller that writes a batch of rows
    (setup.hosted_rows); the caller has checked the tick."""
    return {ENABLED_KEY: True, ACKED_AT_KEY: now, ACKED_TERMS_KEY: terms}


async def _write_row(session: AsyncSession, key: str, value: Any, *, stamp: bool = True) -> None:
    """Store `value` under `key`. With `stamp` the row's timestamp moves even when the value is
    the one already stored (what the forms' own writers did); without it a repeat of the stored
    value changes nothing at all, and a real change is still stamped by the column itself."""
    from kestrel.db.base import utcnow_iso

    row = await session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
        if stamp:
            row.updated_at = utcnow_iso()


async def turn_on(
    session: AsyncSession, now: str, terms: dict[str, Any], *, resume: bool = False,
) -> None:
    """Turn online models on after checking approval. Resuming preserves the receipt."""
    for key, value in turn_on_rows(now, terms).items():
        await _write_row(session, key, value, stamp=not resume)


async def turn_off(session: AsyncSession) -> None:
    """Turn online models off in `session` (not committed). The acceptance stays as a record."""
    await _write_row(session, ENABLED_KEY, False)


async def clear_tick(session: AsyncSession) -> None:
    """Withdraw the acceptance in `session` (not committed), so online models are held until
    the disclosure is ticked again. The switch row is left as it is."""
    await _write_row(session, ACKED_AT_KEY, None)


# The step and server rows (#230 step 8b, D-ARCH-20): which backend and model each step uses
# (llm.tiers.* on this computer or the network, llm.hosted_tiers.* online) and the saved servers
# with their options (llm.backends.*). These rows are written only here. Assigning a step turns
# nothing on: the switch rows above decide whether an online assignment may send. Every caller
# has checked its own input (the step, the server, the model) before it calls.


def assign_step_rows(tier: str, backend: Any, model: Any, *, online: bool) -> dict[str, Any]:
    """The two rows that point `tier` at `model` on `backend`, backend first: in the online set
    when `online`, else in the first set. The deeper read is online in both modes and has always
    lived in the first set (D-HOSTED-2). For a caller that writes a batch of rows
    (setup.hosted_rows, setup.embed_rows, hosted_models.apply_connect)."""
    head = "llm.hosted_tiers." if online and tier != prov.FRONTIER_TIER else "llm.tiers."
    return {f"{head}{tier}.backend": backend, f"{head}{tier}.model": model}


def step_keys(tier: str, *, online: bool) -> tuple[str, str]:
    """(the backend key, the model key) of `tier` in that set, for a reader of the rows."""
    backend_key, model_key = assign_step_rows(tier, None, None, online=online)
    return backend_key, model_key


# The options of one backend this writer stores, each its own row under llm.backends.<name>.
# "protocol" sits on the backend itself; the other three are its online privacy and effort
# options and sit one level down.
BACKEND_OPTIONS = frozenset({"protocol", "zdr", "data_collection", "reasoning_effort"})


def backend_option_row(name: str, option: str, value: Any) -> dict[str, Any]:
    """The one row that stores `option` of backend `name`. An option outside BACKEND_OPTIONS is
    refused with a fixed message, so no caller can reach another field of the backend (its
    address, its key name) through this writer."""
    if option not in BACKEND_OPTIONS:
        raise ValueError("not a backend option this writer stores")
    head = "llm.backends."
    if option == "protocol":
        return {f"{head}{name}.protocol": value}
    return {f"{head}{name}.hosted.{option}": value}


async def _drop_row(session: AsyncSession, key: str) -> None:
    row = await session.get(Setting, key)
    if row is not None:
        await session.delete(row)


async def assign_step(
    session: AsyncSession, tier: str, backend: str, model: str, *, online: bool,
    stamp: bool = True,
) -> None:
    """Point `tier` at `model` on `backend` in `session` (not committed). `stamp=False` is for
    the command line, whose repeat of the stored assignment has always left the rows and their
    timestamps as they were."""
    for key, value in assign_step_rows(tier, backend, model, online=online).items():
        await _write_row(session, key, value, stamp=stamp)


async def unassign_step(
    session: AsyncSession, tier: str, *, online: bool, at_once: bool = False
) -> None:
    """Remove the assignment of `tier` from that set in `session` (not committed), so the step
    runs what the shipped configuration and the other set say. As the forms always did, each
    row is looked up and deleted if it is there. `at_once` is for the network page, which has
    always sent one DELETE statement for both rows straight away, stored or not, so a database
    that cannot be written refuses right there."""
    if at_once:
        await session.execute(
            delete(Setting).where(Setting.key.in_(list(step_keys(tier, online=online))))
        )
        return
    for key in step_keys(tier, online=online):
        await _drop_row(session, key)


async def set_local_model(
    session: AsyncSession, tier: str, model: str | None, *, at_once: bool = False
) -> None:
    """The model `tier` runs on this computer, in `session` (not committed): only the model row
    of the first set, the backend row is left as it is. None removes the row, so the step is
    back on its shipped default. Picking the model already stored changes nothing, its timestamp
    included, as on the Models page before. `at_once` with None is the page's Reset, which
    has always sent its DELETE statement straight away, stored row or not."""
    key = f"llm.tiers.{tier}.model"
    if model is None and at_once:
        await session.execute(delete(Setting).where(Setting.key == key))
    elif model is None:
        await _drop_row(session, key)
    else:
        await _write_row(session, key, model, stamp=False)


async def save_backend(session: AsyncSession, name: str, row: dict[str, Any]) -> None:
    """Store the whole row of a server the person added (not committed)."""
    await _write_row(session, f"llm.backends.{name}", row)


async def remove_backend(session: AsyncSession, name: str) -> None:
    """Remove the row of a server the person added (not committed): one DELETE statement, sent
    straight away whether or not the row is stored, so a failure is raised here, before the
    caller goes on to the server's key."""
    await session.execute(delete(Setting).where(Setting.key == f"llm.backends.{name}"))


async def set_backend_option(session: AsyncSession, name: str, option: str, value: Any) -> None:
    """Store one option of backend `name` in `session` (not committed)."""
    for key, stored in backend_option_row(name, option, value).items():
        await _write_row(session, key, stored)


# The model keys (#230 step 8c, D-ARCH-21): the key of an online provider, of the Other service
# and of a server on the network. They are written only here, to Kestrel's private key store
# through providers.write_secret, which checks the name and the value and never logs the value.
# The job-source keys (web/pages/sources.py) and the Other service's address stay on
# write_secret: they are not model keys. Saving a key turns nothing on; the switch rows above
# decide whether anything may be sent. Every caller has resolved the key name itself (a preset,
# a configured backend or a saved server) before it calls.


def save_key(env_name: str, value: str) -> None:
    """Store the model key `value` under `env_name`. An empty value removes the key, as the
    Settings form's blank save always did. Raises providers.SecretWriteError (fixed words, no
    key) for a name or value the store refuses, and OSError when the file cannot be written."""
    prov.write_secret(env_name, value)


def remove_key(env_name: str) -> None:
    """Remove the model key stored under `env_name`; nothing happens when none is stored."""
    save_key(env_name, "")


# A service of the person's own (issue 321, D-UI-32102): its address, key, name and acceptance
# live only in the private key store, under one stem per service ("OTHER_SERVICE_" for the first
# one, "OTHER_SERVICE_<six hex>_" for each further one). The acceptance is the address the
# person ticked the disclosure for; it is written and withdrawn only here. No entry means not
# accepted, for every service: nothing an older version stored says which address the person
# accepted, so the first service of an old install is asked once too (D-UI-32108).
OWN_KEY_ENV = re.compile(r"^OTHER_SERVICE_(?:[0-9A-F]{6}_)?API_KEY$")
SERVICE_GONE = errors.SERVICE_GONE
SERVICE_NOT_ACCEPTED = errors.SERVICE_NOT_ACCEPTED


def normal_address(value: object) -> str:
    """The one form a service address is stored, compared, accepted and sent to in: the scheme
    and host in lower case, no default port, no trailing slash. An address with a login, a
    query or a fragment, or one that does not parse, is returned as it is (stripped), so it
    equals nothing else."""
    from urllib.parse import urlsplit

    text = str(value or "").strip().rstrip("/")
    try:
        url = urlsplit(text)
        host, port = url.hostname, url.port
    except ValueError:
        return text
    if not url.scheme or not host or url.username is not None or url.password is not None \
            or url.query or url.fragment:
        return text
    scheme = url.scheme.lower()
    host = f"[{host}]" if ":" in host else host
    if port is not None and port != {"https": 443, "http": 80}.get(scheme):
        host = f"{host}:{port}"
    return f"{scheme}://{host}{url.path}".rstrip("/")


def _own_entries() -> dict[str, str]:
    """The private store, read at this moment. One that cannot be read holds every service."""
    from kestrel.config import _dotenv_state, load_dotenv_into_environ

    try:
        load_dotenv_into_environ()
    except (OSError, ValueError):
        return {}
    return _dotenv_state["secrets"]  # type: ignore[return-value]


def key_at_home(key_env: str | None, address: object) -> bool:
    """The one answer to "may this key go to this address": False when `key_env` is the key of
    a service of the person's own and `address` is not exactly the address saved for that
    service now. Any other key name answers True (it is not judged here)."""
    stem = service_stem(key_env)
    if stem is None:
        return True
    saved = normal_address(_own_entries().get(stem + "URL_SECRET"))
    return bool(saved) and saved == normal_address(address)


def service_stem(key_env: str | None) -> str | None:
    """The stem of the private entries of the own service whose key is named `key_env`."""
    return key_env.removesuffix("API_KEY") if key_env and OWN_KEY_ENV.match(key_env) else None


def accept_service(key_env: str, address: str) -> None:
    """Record that the person accepted the disclosure for this service at exactly `address`.
    Only the ticked Connect form calls it (hosted_connect). Refused, as save_key refuses, when
    `address` is not the address saved for the service at this moment: an edit or a remove made
    while Connect ran leaves nothing accepted."""
    stem = service_stem(key_env)
    if stem is None or not key_at_home(key_env, address):
        # Not a SecretWriteError: that class is ONL-009, "the key was not saved", and this is
        # an address that changed. The one caller says so in its own words.
        raise ValueError("that is not this service's saved address")
    save_key(stem + "ACCEPTED_SECRET", normal_address(address))


def withdraw_service(key_env: str) -> None:
    """Withdraw the acceptance of this service: its entry is removed."""
    stem = service_stem(key_env)
    if stem is not None:
        remove_key(stem + "ACCEPTED_SECRET")


def service_held(backend: Any, *, confirmed: bool = False) -> str | None:
    """Why nothing may be sent to `backend` now, or None. A plan needs the active account.
    A service of the person's own is identified by key name. Read from the private
    store at this moment, never from the settings a client was built with: the saved address
    must be the backend's address, so a request after a remove or an edit is not sent, and the
    address must be the accepted one unless the person `confirmed` this send item by item.
    A service with no acceptance on record is held."""
    if getattr(backend, "provider", None) == "claude-code":
        from kestrel.llm import claude_plan

        account = backend.claude_account()
        if not account or not claude_plan.connected(account):
            return claude_plan.SIGN_IN
        return None
    if getattr(backend, "provider", None) == "chatgpt":
        from kestrel.llm import chatgpt_auth

        account = getattr(backend, "chatgpt_account_id", None)
        if not account or not chatgpt_auth.connected(account):
            return "Sign in to the selected ChatGPT account in Models."
        return None
    key_env = getattr(backend, "api_key_env", None)
    stem = service_stem(key_env)
    if stem is None:
        return None
    address = normal_address(getattr(backend, "base_url", ""))
    if not key_at_home(key_env, address):
        return SERVICE_GONE
    if confirmed:
        return None
    accepted = normal_address(_own_entries().get(stem + "ACCEPTED_SECRET"))
    return None if accepted == address else SERVICE_NOT_ACCEPTED


def step_held(settings: Settings, tiers: Iterable[str]) -> str | None:
    """Why work on one of `tiers` has to wait: its step names a service of the person's own
    that `service_held` holds now (removed, moved, or not accepted at its address). None
    otherwise. The one question queued work asks about a service (issue 321, review round 2):
    held_for_approval, held_for_consent, the dialogs and every drain ask it, so such work is
    held with its try kept, never sent to the client to be refused (D-UI-32111)."""
    steps = getattr(settings.llm, "tiers", None) or {}
    backends = getattr(settings.llm, "backends", None) or {}
    for tier in tiers:
        tcfg = steps.get(tier)
        backend = backends.get(tcfg.backend) if tcfg is not None else None
        why = service_held(backend) if backend is not None and backend.external else None
        if why is not None:
            return why
    return None


async def online_stopped_now(sm: Any, settings: Settings, tier: str) -> bool:
    """Whether `tier` names an online model under `settings` (the ones a client was built from)
    and online models are not in use now, read from the rows as they are: switched off, unticked
    or On this computer chosen since (D-UI-37607)."""
    if not isinstance(settings, Settings) or not _names_external(settings, tier):
        return False
    try:
        async with sm() as s:
            rows = await s.run_sync(state_now)
    except (SQLAlchemyError, ValueError) as exc:
        log.warning("online_state_unreadable", error=type(exc).__name__)
        return False  # not known to be stopped
    live = hosted_mode_from_rows(settings.llm.hosted_mode, rows)
    now = settings.model_copy(update={"llm": settings.llm.model_copy(update={"hosted_mode": live})})
    return online_send_held(now) is not None


def own_service_refusal(backend: Any, what: str, *, confirmed: bool) -> str | None:
    """The refusal for a request to `backend` when it is a service of the person's own that
    `service_held` holds, else None. Asked by the client before it builds a request and by the
    doorway (kestrel/llm/egress.py) before each one, of the backend itself: no other service,
    and no shipped provider, is judged by an address that looks like this one's."""
    why = service_held(backend, confirmed=confirmed)
    if why is None:
        return None
    if getattr(backend, "provider", None) in ("chatgpt", "claude-code"):
        return f"Nothing was sent. {why}"
    return f"{what} is a service of your own that cannot be sent to now ({why}); nothing was sent"


def hosted_mode_from_rows(hosted: HostedMode, rows: Mapping[str, Any]) -> HostedMode:
    """`hosted` with every `llm.hosted_mode.<field>` row laid over it and the run card's rows as
    `rows` hold them: Hosted mode as the setting table says it is now. A row that no longer
    validates reads as off. With no card row and a `hosted` that never read the card (settings
    not built from the setting rows) there is still no card to judge by. Shared by the worker's
    per-task re-read and the client's check before each request (D-PRIV-798)."""
    data = hosted.model_dump()
    card: dict[str, Any] = {}
    for key, value in rows.items():
        if key in RUN_CARD_KEYS:
            card[key] = value
            continue
        field_name = key[len(HOSTED_ROW_PREFIX):]
        # resume_lines follows the prompt version (Settings), never a stored row.
        if key.startswith(HOSTED_ROW_PREFIX) and "." not in field_name and (
            field_name != "resume_lines"
        ):
            data[field_name] = value
    try:
        live = HostedMode.model_validate(data)
    except ValueError as exc:
        log.warning("hosted_mode_row_invalid", error=str(exc))
        return HostedMode(enabled=False)
    known = card or getattr(hosted, "_run_card", None) is not None
    live._run_card = card if known else None
    return live


def state_now(
    conn: Connection | Session, keys: tuple[str, ...] | None = None
) -> dict[str, Any]:
    """THE read of the stored consent state (#230 step 2): every `llm.hosted_mode.<field>` row
    and the run card rows (RUN_CARD_KEYS), key to value, as stored at this moment. Every reader
    of that state asks here: the client's check before each request (_stored_online_rows), the
    worker's per-task re-read (Worker._hosted_now), the send plan's switch check
    (_shared._hosted_switched_off) and the provider reads (online_not_in_use_now, which
    hosted_models._online_not_in_use calls). Synchronous so the client can run it on its own
    engine in a thread; an async caller passes it to `AsyncSession.run_sync`. It only reads: a
    row that is not stored is absent, and a database error is raised, so each caller keeps its
    own answer for both (a missing row is "not off" to the send plan; an error reads as off to
    the worker and as "could not read" to the client).

    `keys` narrows the read to those keys, selected in SQL: a reader that judges only some rows
    names them, so a row it never reads (one that no longer decodes, say) cannot change its
    answer. Without `keys` every consent row is read."""
    from sqlalchemy import or_

    if keys is None:
        where = or_(Setting.key.like(HOSTED_ROW_PREFIX + "%"), Setting.key.in_(RUN_CARD_KEYS))
    else:
        where = Setting.key.in_(keys)
    found = conn.execute(select(Setting.key, Setting.value).where(where)).all()
    return {k: v for k, v in found}


def plan_route_current(settings: Settings, tier: str, name: str, model: str) -> bool:
    """Check the saved step, including a deeper read, after login or token refresh.

    Use one snapshot with no event-loop handoff between this check and the seal's last
    look. Account-backed plans need a saved backend too. Go uses a fixed
    shipped preset and needs only the two assignment rows.
    A bare, settings-only client has no stored assignment to reload (D-PRIV-798).
    """
    step = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(name)
    if not step or not backend or (step.backend, step.model) != (name, model):
        return False
    if settings.llm.hosted_mode._run_card is None:
        return True
    from kestrel.db.engine import make_sync_engine

    expected = assign_step_rows(tier, name, model, online=True)
    key = f"llm.backends.{name}"
    try:
        db = paths.db_path()
        if not db.is_file():
            return False
        engine = make_sync_engine(db)
        try:
            with engine.connect() as conn:
                rows = state_now(conn, (*expected, key))
        finally:
            engine.dispose()
        if not all(rows.get(k) == v for k, v in expected.items()):
            return False
        if backend.provider == "opencode-go" and key not in rows:
            return name == "opencode-go" and backend.valid_go_backend()
        return type(backend).model_validate(rows.get(key)) == backend
    except (SQLAlchemyError, OSError, ValueError, TypeError):
        return False


def _stored_online_rows() -> dict[str, Any] | None:
    """The Hosted mode rows and the run card rows, read now with a plain sync engine (the
    caller runs it in a thread; no shared engine, so no event loop is involved). None when there
    is no database or no setting table yet: nothing is stored, the settings are the whole
    truth."""
    from sqlalchemy.exc import OperationalError

    from kestrel.db.engine import make_sync_engine

    db = paths.db_path()
    if not db.exists():
        return None
    engine = make_sync_engine(db)
    try:
        with engine.connect() as conn:
            return state_now(conn)
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return None
        raise
    finally:
        engine.dispose()


async def inference_now(settings: Settings, *, require_provider_read: bool = False) -> Decision:
    """`may_send`'s inference purpose, judged on what the setting rows hold at this moment
    instead of on what `settings` held when it was loaded. The client asks this immediately
    before every request to an online provider, so a repair or a retry made after the person
    chose On this computer (or switched online off) is not sent on the strength of an earlier
    check (D-PRIV-798 round 2). A database that cannot be read holds the send."""
    # A pre-send catalog check is a provider read too. It needs a saved non-local
    # card even for a confirmed deeper read. The final inference check stays separate.
    purpose = "provider_read" if require_provider_read else "inference"
    hosted = settings.llm.hosted_mode
    if not isinstance(hosted, HostedMode):
        return may_send(state_of(settings), purpose)
    try:
        rows = await asyncio.to_thread(_stored_online_rows)
    except (SQLAlchemyError, OSError) as exc:
        log.warning("online_state_unreadable", error=type(exc).__name__)
        return may_send(UNREADABLE_STATE, purpose)
    if rows is None:
        return may_send(state_of(settings), purpose)
    live = hosted_mode_from_rows(hosted, rows)
    now = settings.model_copy(update={"llm": settings.llm.model_copy(update={"hosted_mode": live})})
    return may_send(state_of(now), purpose)


async def online_send_held_now(settings: Settings) -> str | None:
    """`inference_now`'s sentence: why nothing may be sent now, or None."""
    return (await inference_now(settings)).sentence


# The reasons that mean online sending is off for now (switched off, or the tick missing or
# stale), and the one refusal a send stopped for them shows: the send plan's and, on a repair,
# the guard's (#282). Pages put it in plain words (web/retry_words.py).
OFF_REASONS: frozenset[str] = frozenset({"switched_off", "tick_stale", "not_ticked"})
SWITCHED_OFF_REFUSAL = errors.SWITCHED_OFF_REFUSAL
# The same reason on a repair: the first request of the call had already gone out, so the
# refusal must never read as "nothing was sent" (#230 step 3 round 3).
REPAIR_OFF_REFUSAL = errors.REPAIR_OFF_REFUSAL


def send_refusal(why: str, off_sentence: str) -> str:
    """The sentence a route shows for `why` (a non-None online_send_held answer): its own
    long-standing words when online is switched off or the tick is stale, and the reason itself
    when On this computer is chosen, so the words always match the cause."""
    return off_sentence if why == ONLINE_OFF else f"Nothing was sent. {why}"


async def connect_refusal_now(session: AsyncSession, settings: Settings) -> str | None:
    """Why a Connect under standing consent may not run now, or None: `may_send`'s connect
    purpose on the card rows read for this call (the two card keys, as online_not_in_use_now)."""
    card = await session.run_sync(state_now, (MODE_KEY, CHOICE_KEY))
    return may_send(state_of(settings, card), "connect").sentence


async def online_not_in_use_now(session: AsyncSession, settings: Settings) -> str | None:
    """`online_not_in_use` with the card rows read from the database for this call (state_now,
    narrowed to the two card keys, as before)."""
    return online_not_in_use(settings, await session.run_sync(state_now, (MODE_KEY, CHOICE_KEY)))



# ---------------------------------------------- pure functions of settings and a payload

def tier_goes_online(settings: Settings, tier: str) -> bool:
    """True when a call on `tier` could reach an external backend: Hosted mode active for it, or
    the tier simply pointed at an external backend. Deliberately the wider reading, so an
    automatic task holds rather than risks a send."""
    if tier_is_hosted(settings, tier):
        return True
    llm = settings.llm
    if llm.mode == "hosted" and tier in llm.hosted_tiers:
        return True
    tcfg = llm.tiers.get(tier)
    backend = llm.backends.get(tcfg.backend) if tcfg is not None else None
    return backend_is_off_machine(backend)


def backend_is_off_machine(backend: Any) -> bool:
    """True when a call to BACKEND could leave the person's own network (D-SEC-10, D-LLM-15): the
    `external` flag is set, or its base URL ADDRESS is on the internet. This computer and a
    server on the person's local network (home or office) are not off-machine: no consent dialog
    and no Hosted mode, for any server type. No name is looked up (no DNS, D-LLM-15 amendment):
    only a literal loopback or private address is local, and every host name counts as the
    internet. The in-process engine never leaves."""
    if backend is None:
        return False
    return bool(backend.external)


def configured_model(settings: Settings, tier: str) -> str:
    tcfg = settings.llm.tiers.get(tier)
    return tcfg.model if tcfg is not None else ""


def destination_id(settings: Settings, tier: str) -> str:
    """Where a `tier` call goes: backend id, base URL and model, as one stable string. This is
    what a confirmation is bound to (a dialog that named provider A must not approve provider B
    that happens to use the same model name)."""
    tcfg = settings.llm.tiers.get(tier)
    if tcfg is None:
        return ""
    backend = settings.llm.backends.get(tcfg.backend)
    url = str(getattr(backend, "base_url", "") or "")
    return f"{tcfg.backend}|{url}|{tcfg.model}"


def approval_for(settings: Settings, tiers: Iterable[str]) -> dict[str, list[str]]:
    """Destinations for the resolved online tiers used by one action or candidate."""
    return {
        tier: [destination_id(settings, tier)]
        for tier in tiers
        if tier_goes_online(settings, tier) and tier in settings.llm.tiers
    }


def read_approval(value: object) -> dict[str, list[str]]:
    """Read a posted JSON approval or the same value persisted on a task."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    if not isinstance(value, dict):
        return {}
    if any(
        not isinstance(tier, str)
        or not isinstance(destinations, list)
        or any(not isinstance(destination, str) for destination in destinations)
        for tier, destinations in value.items()
    ):
        return {}
    return {tier: sorted(set(destinations)) for tier, destinations in value.items()}


def approval_covers(expected: Mapping[str, list[str]], value: object) -> bool:
    """Every destination actually used must have appeared in the posted approval."""
    approved = read_approval(value)
    return all(set(destinations) <= set(approved.get(tier, []))
               for tier, destinations in expected.items())


def held_for_approval(
    settings: Settings, tiers: Iterable[str], payload: Mapping[str, Any] | None,
) -> bool:
    """Hold queued work an operator confirmed for named destinations when its actual client's
    destinations are no longer among them, or online models are not in use (switched off, a
    stale tick, or On this computer chosen: online_send_held, D-PRIV-798). Held
    work stays queued with its payload untouched and is released when the hold ends
    (queue.release_holds): it then runs online if online is in use again, or on this computer if
    its step now resolves to a local model. Unstamped work is the scheduled pipeline: the
    accepted Hosted mode disclosure is its standing consent (SPEC 6.4) and the client enforces
    it per call, so it is not held here, with these exceptions. A task that names its own model
    (`model_override`) on an online destination is never the scheduled pipeline, so without a
    stamp it is held, whoever queued it (D-SEC-22). And while online models are not in use (On
    this computer chosen, the switch off, no tick or a stale one), a task whose step still names
    an online destination (a cycle that began online) is held rather than sent to the client to
    be refused and spend a try into Needs another try (D-PRIV-799, #363, D-UI-37607). And
    the same holds, stamped or not, while the step names a service of the person's own that is
    held (`step_held`, issue 321): the client refuses every such send, so the work waits for
    Connect, or for another model to be chosen."""
    tiers = tuple(tiers)
    if step_held(settings, tiers) is not None:
        return True
    why_not = online_send_held(settings)
    not_in_use = why_not is not None
    stamped = (payload or {}).get(APPROVAL_KEY)
    if stamped is None:
        return _unstamped_override_online(settings, tiers, payload) or (
            not_in_use and any(_names_external(settings, tier) for tier in tiers)
        )
    expected = approval_for(settings, tiers)
    return bool(expected) and (not_in_use or not approval_covers(expected, stamped))


def _names_external(settings: Settings, tier: str) -> bool:
    """Whether `tier` is configured on an external backend, whatever Hosted mode says."""
    tcfg = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(tcfg.backend) if tcfg is not None else None
    return bool(backend is not None and backend.external)


def _unstamped_override_online(
    settings: Settings, tiers: Iterable[str], payload: Mapping[str, Any] | None,
) -> bool:
    """True when the payload's `model_override` would send a `tiers` call online. An override
    that cannot run falls back to the configured model (the worker's rule), which the standing
    disclosure covers, so it is not counted."""
    override = (payload or {}).get("model_override")
    if not isinstance(override, dict) or not override.get("model"):
        return False
    for tier in tiers:
        if tier not in settings.llm.tiers:
            continue
        try:
            effective = settings_with_override(settings, tier, override)
        except ModelOverrideError:
            continue
        if tier_goes_online(effective, tier):
            return True
    return False


def confirmation_matches(
    route: Mapping[str, Any], form: Mapping[str, Any], *, model_field: str = "model"
) -> bool:
    """True when the posted model AND destination equal the ones configured now (`route` carries
    "model" and "dest"). A missing destination never matches."""
    return (
        str(form.get(model_field) or "") == route["model"]
        and bool(route.get("dest"))
        and str(form.get("dest") or "") == route["dest"]
    )


def held_for_consent(settings: Settings, tier: str, payload: Mapping[str, Any] | None) -> bool:
    """Run-time check for a drain: True when `tier` is online now and the task does not carry a
    confirmation for the model configured now. Such a task must not send."""
    if not tier_goes_online(settings, tier):
        return False
    if step_held(settings, (tier,)) is not None:
        return True  # a held service of the person's own: no confirmation covers it
    got = payload or {}
    return got.get(CONSENT_KEY) != configured_model(settings, tier) or (
        got.get(CONSENT_DEST_KEY) != destination_id(settings, tier)
    )



def tier_is_hosted(settings: Settings, tier: str) -> bool:
    """True when a call on this tier would go to an external backend now: the tier names one
    and online models are in use (online_send_held, D-PRIV-798)."""
    tcfg = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(tcfg.backend) if tcfg else None
    if not (backend and backend.external):
        return False
    return online_send_held(settings) is None


# --------------------------------------------------------------- per-task model override
# Score again with a different model, this time only (D-UI-50). The task payload carries
# `model_override` = {backend, model, json_mode[, context_length]}; the worker builds that task's
# settings from a deep copy with the tier's model replaced, the same one-off mechanism the
# Documents Assess popup uses (kestrel/web/pages/documents.py `_assess_settings`). The worker's
# own settings, and every setting row, are never touched.
LOCAL_DERIVED_PREFIX = "kestrel-"


class ModelOverrideError(ValueError):
    """The override cannot run as given (unknown backend, Hosted mode off, a raw Ollama tag, a
    local model whose context window is below the tier's budget)."""


def derived_num_ctx(tag: str) -> int | None:
    """The context window baked into a Kestrel derived local model (`kestrel-<tier>`, SPEC.md
    8.2), from the active hardware profile in models.yml (the catalog floor when none is
    saved). None for a name that is not one of the derived tiers: its window is unknown."""
    from kestrel.llm import profiles as prof

    base = str(tag or "").split(":", 1)[0]
    tier = next((t for t in prof.TIERS if prof.derived_name(t) == base), None)
    if tier is None:
        return None
    try:
        catalog = prof.load_catalog()
        active = prof.load_active_profile()
        if active is not None and active.profile in catalog.profiles:
            return catalog.profile(active.profile).num_ctx.for_tier(tier)
        return catalog.num_ctx.for_tier(tier)
    except (KeyError, ValueError, OSError, AttributeError):
        return None


def settings_with_override(settings: Settings, tier: str, override: dict | None) -> Settings:
    """`settings` with `tier` pointed at the override's backend and model, as a copy. Returns
    `settings` itself when there is no override. A hosted override runs only while online models
    are in use (online_send_held: switched on, the disclosure ticked as it reads now,
    and the run card not on Local); a local one only on a Kestrel derived model,
    which carries its own num_ctx (a raw tag would truncate silently)."""
    if not override:
        return settings
    from kestrel.config import HOSTED_MAX_TOKENS, HostedModelCaps, apply_profile_concurrency

    backend_name = str(override.get("backend") or "")
    model = str(override.get("model") or "")
    backend = settings.llm.backends.get(backend_name)
    tcfg = settings.llm.tiers.get(tier)
    if backend is None or not model or tcfg is None:
        raise ModelOverrideError(f"no backend {backend_name!r} or tier {tier!r} for {model!r}")
    if backend.external:
        why_not = online_send_held(settings)
        if why_not == ONLINE_OFF:
            raise ModelOverrideError(f"{model} is an online model and online models are off")
        if why_not is not None:
            raise ModelOverrideError(
                f"{model} is an online model and online models are not in use: "
                "On this computer is chosen"
            )
    if not backend.external and not model.startswith(LOCAL_DERIVED_PREFIX):
        raise ModelOverrideError(f"{model} is not one of Kestrel's local models")
    if not backend.external:
        # The pick's own window must hold this tier's prompt (CLAUDE.md traps: a short num_ctx
        # truncates silently). Unknown (not a derived tier name) is refused the same way.
        ctx, budget = derived_num_ctx(model), context_budget(tier)
        if ctx is None or ctx < budget:
            raise ModelOverrideError(
                f"{model}'s context window ({ctx or 'unknown'}) is below {tier}'s {budget}"
            )
    run = settings.model_copy(deep=True)
    update: dict[str, Any] = {"backend": backend_name, "model": model}
    if backend.external:
        update["max_tokens"] = max(tcfg.max_tokens or 0, HOSTED_MAX_TOKENS.get(tier, 0)) or None
        caps = run.llm.hosted_model_caps.get(model) or HostedModelCaps()
        json_mode = override.get("json_mode")
        if json_mode in ("schema", "json_object", "prompt", "unknown"):
            caps = caps.model_copy(update={"json_mode": json_mode})
        ctx = override.get("context_length")
        if isinstance(ctx, int) and ctx > 0:
            caps = caps.model_copy(update={"context_length": ctx})
        run.llm.hosted_model_caps[model] = caps
    run.llm.tiers[tier] = tcfg.model_copy(update=update)
    apply_profile_concurrency(run)  # a local pick for an online step runs at the local count
    return run



# Tiers with no num_ctx row of their own borrow the budget of the prompt they send: the trigger
# classifier is a Tier 1 sized prompt, the frontier escalation sends the Tier 2 prompt.
_CTX_TIER = {"trigger": "tier1", prov.FRONTIER_TIER: "tier2"}


# SPEC.md 8.2 floors, used only when the packaged models.yml cannot be read.
_CTX_FALLBACK = {"tier1": 4096, "tier2": 16384, "tier3": 20480, "docsel": 8192}


def context_budget(tier: str) -> int:
    """The tier's context budget (SPEC.md 8.2, resources/config/models.yml num_ctx floor)."""
    key = _CTX_TIER.get(tier, tier)
    try:
        from kestrel.llm.profiles import load_catalog

        return load_catalog().num_ctx.for_tier(key)
    except (KeyError, ValueError, OSError, AttributeError) as exc:
        log.warning("context_budget_fallback", tier=tier, error=type(exc).__name__)
        return _CTX_FALLBACK.get(key, _CTX_FALLBACK["tier2"])
