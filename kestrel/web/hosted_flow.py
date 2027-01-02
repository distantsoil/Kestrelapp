"""What leaves this machine, as the picture on Settings > Online models and Settings > This
computer draws it (#274).

One source for both pages: which steps send now is asked of the client's own rules (the step's
backend is online and the send gate is open, `tier_is_hosted`; its provider is not held as out of
credit, `tier_credit_hold`), the same two rules the Online models panel has used since #227. The
picture never reads the run choice or the mode row. Decides nothing about a send: every send
still asks the client itself."""

from __future__ import annotations

from typing import Any

from kestrel.llm import providers as prov
from kestrel.llm.client import tier_credit_hold
from kestrel.llm.consent import tier_is_hosted


def steps_sending(settings: Any) -> list[str]:
    """The steps whose calls go to an online service NOW. Deeper reads is not listed: it asks
    first for each one (it is sent on its own confirmation)."""
    return [
        t for t in prov.HOSTED_TIERS
        if t != prov.FRONTIER_TIER and tier_is_hosted(settings, t)
        and tier_credit_hold(settings, t, read_only=True) is None
    ]


def names_online(settings: Any, tier: str) -> bool:
    """The step's call goes to an online service (its backend is external), whether or not it may
    be sent now: the first half of tier_is_hosted, without the gate."""
    tcfg = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(tcfg.backend) if tcfg else None
    return bool(backend and backend.external)


def steps_blocked(settings: Any) -> list[str]:
    """The steps whose call goes to an online service but is refused now (its provider is held as
    out of credit, or the send gate is closed). They do not run on this computer either, so the
    picture lists them under neither line (round 1 review)."""
    sending = steps_sending(settings)
    return [
        t for t in prov.HOSTED_TIERS
        if t != prov.FRONTIER_TIER and t not in sending and names_online(settings, t)
    ]


def billing_types(settings: Any) -> dict[str, bool]:
    """Include both configured and currently active routes, never just a saved credential."""
    names = [step.backend for steps in (settings.llm.hosted_tiers, settings.llm.tiers)
             for tier, step in steps.items() if tier in prov.HOSTED_TIERS]
    types = {backend.provider for name in names
             if (backend := settings.llm.backends.get(name)) and backend.external}
    plans = types & {"chatgpt", "claude-code"}
    return {"claude": "claude-code" in plans, "chatgpt": "chatgpt" in plans,
            "using_plan": bool(plans), "mixed": bool(plans and types - plans)}


def facts(settings: Any) -> dict[str, Any]:
    """What the picture is drawn from, for a page that does not already decide it (This
    computer). The Online models panel decides the same names from the same values in its own
    template (hosted_status.html); a test renders both pages in every state and holds them
    equal."""
    from kestrel.llm import consent

    held_by = consent.online_send_held(settings)
    online_on = consent.switched_on(settings) and consent.tick_current(settings)
    sending = steps_sending(settings)
    rows = prov.assignment_status(settings)
    return {
        **billing_types(settings),
        "runs_online": bool(sending),
        "online_on": online_on,
        "sending": online_on and not held_by,
        "held": online_on and bool(held_by),
        "paused": consent.switched_on(settings) and consent.tick_stale(settings),
        "has_provider": any(
            r.external and r.tier in ("tier1", "tier2") and r.model for r in rows),
        "steps_sending": sending,
        "steps_blocked": steps_blocked(settings),
        # A deeper read names an online service (it is then sent on its own confirmation, in
        # every run choice): the This computer step list says "Online, asks first" for it.
        "deeper_online": any(r.tier == prov.FRONTIER_TIER and r.external for r in rows),
    }
