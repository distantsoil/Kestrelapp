"""Connect a hosted provider in one step (D-UI-7), shared by Settings > Hosted and the onboarding
model step (D-UI-30).

With the disclosure acknowledged: verify the key (a pasted key is checked before it replaces the
stored one), list the models that can honor a JSON schema, pick one per tier the way
`kestrel setup --hosted` does, and write the same setting rows (acknowledgement, hosted
assignments, frontier, and the mode switch unless `switch` is off). A blank key uses the stored
one. Nothing is written until the provider accepts the key; past that only the key is kept if no
model fits. The only network calls are the provider's key check and model list, which carry
nothing about the operator or any opportunity (hard rule 1 holds: no action on their behalf)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.config import RUN_CARD_KEYS, Settings
from kestrel.db.base import utcnow_iso
from kestrel.db.models import Setting
from kestrel.errors import classify_model_failure, is_model_failure
from kestrel.llm import consent
from kestrel.llm import providers as prov
from kestrel.llm.service_name import service_name
from kestrel.web.errors import DB_BUSY_MESSAGE, fixed_reason

log = structlog.get_logger()


DEFAULTS_NOTE = (
    "These are defaults: override any tier on the Models page, and connecting again keeps "
    "your overrides."
)


# Providers with free models, listed first with "Free models available" beside them in the
# onboarding model step and Settings > Hosted (release round R1).
FREE_PROVIDERS: tuple[str, ...] = ("openrouter",)


def provider_order() -> list[str]:
    """Every preset id, the free-model providers first, otherwise in PRESETS order."""
    ids = list(prov.PRESETS)
    return [p for p in ids if p in FREE_PROVIDERS] + [p for p in ids if p not in FREE_PROVIDERS]


@dataclass
class ConnectOutcome:
    """One Connect's result (D-UI-40): `headline` is the one sentence the operator must read
    (connected, and which model Tier 1 and Tier 2 use; or not connected), `detail` the rest (the
    reason on a failure; prices, scope and next step on a success)."""

    ok: bool
    headline: str
    detail: str = ""
    key: Any = None  # the provider's key check, when it rejected the key
    # True when the models named are Connect's automatic defaults: the result box then links to
    # the Models page, where any tier can be overridden (D-UI-42).
    defaults: bool = False

    @property
    def message(self) -> str:
        return f"{self.headline} {self.detail}".strip()


# Plain names for tier and backend keys, as the Models and Bench pages use them
# (kestrel.web.deps.tier_label, kestrel.web.words.PLAIN). Lower case: these sit inside sentences.
_TIER_PLAIN = {
    "tier1": "quick screen",
    "tier2": "full review",
    "tier3": "deeper read",
    "frontier": "deeper reads",
    "docsel": "document selection",
    "trigger": "trigger classification",
}


def tier_label(tier: str) -> str:
    """A tier as the user knows it: "full review (Tier 2)", with the setting name beside the plain
    one, or "deeper reads" for the hosted escalation backend. Never a bare internal key such as
    "frontier" or "tier2"."""
    plain = _TIER_PLAIN.get(tier)
    if plain and tier.startswith("tier") and tier[4:].isdigit():
        return f"{plain} (Tier {tier[4:]})"
    return plain or tier


def tiers_sentence(tier1: str | None, tier2: str | None) -> str:
    """"Tier 1 and Tier 2 will use X." or one clause per tier when the picks differ."""
    if tier1 and tier1 == tier2:
        return f"Tier 1 and Tier 2 will use {tier1}."
    parts = [f"Tier 1 will use {tier1}" if tier1 else "", f"Tier 2 will use {tier2}" if tier2
             else ""]
    joined = " and ".join(p for p in parts if p)
    return f"{joined}." if joined else ""


def _refused(provider: str, reason: str, why: str, *, label: str | None = None,
             key: Any = None) -> ConnectOutcome:
    """A refusal: logged with a short code (never the key), headline says not connected."""
    log.info("hosted_connect_result", provider=provider, ok=False, reason=reason)
    head = f"Not connected to {label}." if label else "Not connected."
    return ConnectOutcome(False, head, why, key=key)


async def _set(session: AsyncSession, key: str, value: Any) -> None:
    row = await session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = utcnow_iso()


# The rows that record the person's online consent: written only from a ticked disclosure form.
CONSENT_ROWS = consent.CONSENT_ROWS
CHANGED_MEANWHILE = ("The service was changed or removed while Connect was running. Open "
                     "Models again and connect it at the address shown there. Nothing was "
                     "approved, and no step was pointed at it.")
SETTINGS_CHANGED = "The settings changed since you looked. Review them again."


async def _option_writes(session: AsyncSession, backend: str, provider: str) -> dict[str, str]:
    """Detect newer edits to the settings Connect can write alongside its model picks."""
    if provider == "openrouter":
        keys = ("llm.hosted_mode.free_only",
                *consent.backend_option_row(backend, "data_collection", None))
    elif provider == "openmodel":
        keys = tuple(consent.backend_option_row(backend, "protocol", None))
    else:
        return {}
    rows = await session.execute(
        select(Setting.key, Setting.updated_at).where(Setting.key.in_(keys)),
    )
    return dict(rows.tuples().all())


async def connect_provider(
    session: AsyncSession, settings: Settings, *, provider: str, api_key: str,
    acknowledged: bool, free_only: bool, switch: bool, profile: str | None,
    allow_training: bool = False, standing_consent: bool = False,
    shown_address: str | None = None,
) -> ConnectOutcome:
    """Connect a provider. `shown_address` is the address the form showed beside the tick, for a
    service of the person's own: the acceptance is for that exact address, so a form that
    showed none, or another one, connects nothing (issue 321, D-UI-32102).
    `acknowledged` is the disclosure box ticked on the form that posted
    this request; only then are the consent rows (llm.hosted_mode.enabled, acknowledged_at,
    acknowledged_terms) written. `standing_consent` is a caller with no such form (Free models
    only): it may only change the picks while online models are already in use, asks the
    provider nothing otherwise, and never writes a consent row (D-REL-41, D-PRIV-790)."""
    from kestrel.private_logging import private_values, redact

    # Protect a pasted replacement key during verification as well as saved credentials.
    from kestrel.services.other_service import is_service

    own = is_service(provider)
    protected = own or provider == "opencode-go"
    with private_values(api_key if protected else ""):
        out = await _connect_provider(
            session, settings, provider=provider, api_key=api_key, acknowledged=acknowledged,
            free_only=free_only, switch=switch, profile=profile, allow_training=allow_training,
            standing_consent=standing_consent, shown_address=shown_address,
        )
        if protected:
            out.headline, out.detail = redact(out.headline), redact(out.detail)
            if out.key is not None:
                out.key = replace(out.key, detail=redact(out.key.detail))
        return out


async def _connect_provider(
    session: AsyncSession,
    settings: Settings,
    *,
    provider: str,
    api_key: str,
    acknowledged: bool,
    free_only: bool,
    switch: bool,
    profile: str | None,
    allow_training: bool = False,
    standing_consent: bool = False,
    shown_address: str | None = None,
) -> ConnectOutcome:
    """Run the connect. Commits the session on success; writes nothing on a refusal."""
    from kestrel import setup as setup_mod
    from kestrel.services import hosted_models
    from kestrel.services.setting_overrides import load_settings_with_db

    value = api_key.strip()
    preset = prov.presets(settings).get(provider)
    backend = prov.external_backends(settings).get(preset["backend"]) if preset else None
    if preset is None or backend is None or not backend.api_key_env:
        return _refused(provider, "no_provider", "Choose a provider.")
    label, env = preset["label"], backend.api_key_env
    saved_key = prov.secret_value(env)
    if not value and not saved_key:
        return _refused(provider, "no_key", f"Paste your {label} API key.", label=label)
    if provider == "opencode-go":
        # Reuse only a current, enabled receipt. Check the live card again below.
        if consent.may_send(consent.state_of(settings), "connect").allowed:
            standing_consent = True
        # OpenRouter settings have no effect on Go and cannot relax its privacy filter.
        free_only = allow_training = False
    if standing_consent:
        # Before any request: with no ticked form, only online already in use may connect.
        why_not = await consent.connect_refusal_now(session, settings)
        if why_not is not None:
            return _refused(provider, "online_not_in_use", f"{why_not} Nothing was changed.",
                            label=label)
    elif not acknowledged:
        return _refused(
            provider, "not_acknowledged",
            'Tick "I understand" under the disclosure to connect; nothing was saved.',
            label=label,
        )
    if consent.service_stem(env) and not (
            shown_address and consent.key_at_home(env, shown_address)
            and consent.normal_address(shown_address)
            == consent.normal_address(backend.base_url)):
        # Before any request: the tick must be for the address this service has now.
        return _refused(
            provider, "address_not_shown",
            "Connect a service of your own on Models, where its address is shown. Nothing was "
            "saved." if not shown_address else
            "The service address changed since this page was opened. Read it again, then "
            "connect. Nothing was saved.",
            label=label,
        )
    # Free OpenRouter models are almost all served by endpoints that train on prompts, and
    # Kestrel sends `data_collection: deny` on every request (D-BYOK privacy default), which
    # overrides the account's own setting. Free-only without allowing that connects and then
    # fails every call with "No endpoints found matching your data policy" (D-UI-32).
    if free_only and backend.provider == "openrouter" and not allow_training:
        return _refused(
            provider, "free_needs_training_opt_in",
            "Free models on OpenRouter are offered by providers that may store or train on "
            "what Kestrel sends, and Kestrel blocks those by default. To use free models, also "
            'tick "Allow providers that may train on what Kestrel sends". Otherwise clear '
            '"Free models only" to use paid models. Nothing was saved.',
            label=label,
        )
    shape = prov.key_shape_problem(value)
    if shape:
        # A pasted sentence or a key with a stray space: refused here in fixed words, before
        # any request, so the HTTP library's own text (which can carry the key) is never shown.
        return _refused(provider, "key_malformed", f"{shape}. Nothing was saved.", label=label)
    routing = hosted_models.routing_state(settings)
    options = await _option_writes(session, preset["backend"], backend.provider)
    candidate = backend.model_copy(update={"api_key": value or backend.api_key or saved_key})
    key = await prov.verify_key(candidate, purpose="key_check")
    if not key.ok:
        kept = " Your saved key was not changed." if value else ""
        detail = key.detail.rstrip(".")
        return _refused(provider, "key_rejected", f"{label} rejected the key: {detail}.{kept}",
                        label=label, key=key)
    try:
        fit = prov.models_fit_for_tier3(
            await prov.list_models(candidate, purpose="key_check"), candidate)
    except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError,
            AttributeError) as exc:
        # A failed call reads as a fixed sentence by kind (never the URL or the provider's text);
        # any other fault names only its type.
        why_list_failed = (classify_model_failure(exc)[2] if is_model_failure(exc)
                           else f"the list could not be read ({fixed_reason(exc)}).")
        log.warning("hosted_model_list_failed", provider=provider, error_type=type(exc).__name__)
        return _refused(
            provider, "model_list_failed",
            f"{label} accepted the key, but the model list failed: "
            f"{why_list_failed} Nothing was saved.",
            label=label,
        )
    if provider == "opencode-go" and not fit:
        from kestrel.llm import opencode_go

        return _refused(provider, "no_fitting_model", opencode_go.HELD, label=label)
    own = consent.service_stem(env) is not None
    pool = prov.free_models(fit) if free_only else fit
    picks = setup_mod.default_picks(pool, backend.provider)
    ready = len(picks) >= len(setup_mod.PICK_TIERS)
    # One lock with Save all, Reset to default and an edit or Remove of a service of the
    # person's own, from the last look at the address to the commit: nothing is read, approved
    # or written here with another writer in between (D-UI-37605).
    async with hosted_models.STATE_LOCK:
        if not consent.key_at_home(env, backend.base_url):
            # A service of the person's own was edited or removed while this ran: the key and the
            # tick were for the address shown, which is no longer its address.
            return _refused(provider, "address_changed", CHANGED_MEANWHILE, label=label)
        if ready:
            try:
                # Re-read the saved route and approval inside the same SQLite
                # writer lock that protects the commit.
                conn = await session.connection()
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
                live = await load_settings_with_db(session)
                live_options = await _option_writes(session, preset["backend"], backend.provider)
            except SQLAlchemyError:
                await session.rollback()
                return _refused(provider, "settings_busy", DB_BUSY_MESSAGE, label=label)
            if (hosted_models.routing_state(live) != routing
                    or live.llm.hosted_mode.free_only != settings.llm.hosted_mode.free_only
                    or live_options != options):
                await session.rollback()
                return _refused(provider, "settings_changed", SETTINGS_CHANGED, label=label)
        if prov.secret_value(env) != saved_key:
            if ready:
                await session.rollback()
            return _refused(provider, "key_changed", SETTINGS_CHANGED, label=label)
        if value:
            try:
                consent.save_key(env, value)
            except ValueError as exc:
                return _refused(provider, "key_not_saved", str(exc), label=label)
        saved = "Key saved. " if value else ""
        if not ready:
            why = (
                "no free model here can honor a JSON schema (only OpenRouter reports prices, "
                "and data collection deny can exclude every free model)"
                if free_only
                else "the provider lists no model that can honor a JSON schema"
            )
            return _refused(provider, "no_fitting_model", f"{saved}No model fits: {why}.",
                            label=label)
        try:
            rows = setup_mod.hosted_rows(
                preset["backend"], backend, picks, utcnow_iso(), free_only=free_only,
                profile=profile, terms=settings.llm.hosted_mode.disclosure_terms(),
            )
        except ValueError as exc:
            return _refused(provider, "rows_refused", f"{saved}{exc}.", label=label)
        if not standing_consent and consent.service_stem(env):
            # A service of the person's own: the ticked form named it and showed this address, and
            # the acceptance is for exactly that address (issue 321, D-UI-32102). Written before
            # the rows, so a step never points at it on the strength of a write that failed.
            try:
                consent.accept_service(env, backend.base_url)
            except (ValueError, OSError):
                if not consent.key_at_home(env, backend.base_url):
                    return _refused(provider, "address_changed", CHANGED_MEANWHILE, label=label)
                return _refused(provider, "acceptance_not_saved",
                                f"{saved}Your approval could not be saved on this computer. "
                                "Nothing else was saved.", label=label)
        if not switch:
            # Not switching: neither run card row is written, so the choice and the mode stay
            # together as they are (#227; with the switch both come from the one mapping).
            for k in RUN_CARD_KEYS:
                rows.pop(k, None)
        if standing_consent:
            # Consent is written only by the form that showed the disclosure and had it ticked.
            for k in CONSENT_ROWS:
                rows.pop(k, None)
        if backend.provider == "openrouter":
            # The privacy choice follows the model choice: free needs allow; paid goes back to the
            # private default unless the operator set allow on Settings > Hosted themselves.
            option = "data_collection"
            if free_only:
                rows.update(consent.backend_option_row(preset["backend"], option, "allow"))
            elif not allow_training and backend.hosted.data_collection == "allow" and \
                    settings.llm.hosted_mode.free_only:
                rows.update(consent.backend_option_row(preset["backend"], option, "deny"))
        # Record the automatic picks as the defaults and put every standing Models page override
        # back into the rows, so connecting again never clobbers one (D-UI-42).
        # Every kept override is re-checked against the backend as this Connect leaves it (its
        # data_collection may have just changed), so a now-blocked one falls back to the default.
        hosted_key = f"llm.backends.{preset['backend']}.hosted.data_collection"
        after = candidate.model_copy(update={"hosted": candidate.hosted.model_copy(
            update={"data_collection": rows.get(hosted_key, candidate.hosted.data_collection)}
        )})
        ov = await hosted_models.apply_connect(session, rows, preset["backend"], fit, after)
        for k, v in rows.items():
            await _set(session, k, v)
        await session.commit()
    hosted_models.prime(preset["backend"], candidate, fit)
    settings = await load_settings_with_db(session)
    free_ids = {m.id for m in prov.free_models(fit)}
    chosen = "; ".join(
        setup_mod.pick_reason(t, picks[t], free_ids) for t in setup_mod.PICK_TIERS
    )
    tail = (
        "Kestrel now runs on online models; no restart needed."
        if settings.llm.mode == "hosted"
        else ("Local models stay active; choose Online model under Settings > This computer, or "
              "online for one run on Runs.")  # owner, item 84 (#228 N4)
    )
    paid = ov.paid
    if free_only and paid:
        # Mostly free with a paid override is allowed; it is never presented as all free.
        scope = (
            "Defaults picked from free models only, but your paid override for "
            f"{', '.join(tier_label(t) for t in paid)} is billed by "
            f"{label if own else service_name(backend.base_url)}."
        )
    elif free_only:
        scope = "Picked from free models only; to use paid models, connect again with the box " \
            "cleared."
    else:
        scope = (
            "Picked from every model that honors a JSON schema; tick Free models only and "
            "connect again to stay at zero cost."
        )
    tier1 = rows["llm.hosted_tiers.tier1.model"]
    tier2 = rows["llm.hosted_tiers.tier2.model"]
    if "tier1" in paid:
        tier1 = f"{tier1} (paid override)"
    if "tier2" in paid:
        tier2 = f"{tier2} (paid override)"
    overrides = "".join(
        f" Your override for {tier_label(t)} stays: {m}{' (paid)' if p else ''}."
        for t, m, p in ov.kept
    )
    if ov.dropped:
        overrides += (
            " These overrides cannot run and were cleared, so the tier uses its default: "
            f"{'; '.join(ov.dropped)}."
        )
    log.info(
        "hosted_connect_result", provider=provider, ok=True, backend=preset["backend"],
        tier1=tier1, tier2=tier2, free_only=free_only, mode=settings.llm.mode,
        key_saved=bool(value), overrides_kept=len(ov.kept), overrides_dropped=len(ov.dropped),
        overrides_paid=len(paid),
    )
    return ConnectOutcome(
        True,
        f"Connected to {label}. {tiers_sentence(tier1, tier2)}",
        f"{saved}Default models: {chosen}. Tier 3 work and escalation use the tier2 model."
        f"{overrides} {scope} {tail} {DEFAULTS_NOTE}",
        defaults=True,
    )
