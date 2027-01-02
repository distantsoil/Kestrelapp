"""What the person is told when they change a setting while a run is working (#103).

A run keeps the settings it was confirmed with (the worker resolves them once per run, so the
whole run scores on one tier set, and a run the person confirmed for an online model finishes as
confirmed). The defect was only that nothing said so. This module holds the run's settings while
it is in flight, compares them with what is stored now, and words the notice that the Settings
and Models saves carry back with a Stop button.

Invariant: nothing here sends, starts or changes a run; Stop reuses `/runs/stop`. Online turned
on while a run that follows the stored choice is working is picked up by the worker at the next
role (#240, owner item 42), under the same standing consent as a run that starts online and the
one gate for online sends; the notice then says so (TO_ONLINE_MESSAGE) instead of "next run"."""

from __future__ import annotations

import json
from typing import Any

from kestrel import netloc
from kestrel.config import Settings

STOP_URL = "/runs/stop"
STOP_LABEL = "Stop the run"
EVENT = "k-run-notice"
_SHOWN_MS = 20000
# Said when online models were turned on while a run on the stored choice is working: the run
# picks them up at the next role (#240, D-PRIV-942). Owner-approved wording (item 76).
TO_ONLINE_MESSAGE = (
    "This run uses online models from the next role. Stop the run if you do not want it to "
    "continue."
)


def _tier(settings: Settings, tier: str) -> tuple[str, bool]:
    """The model a tier uses and whether it is an online one."""
    cfg = settings.llm.tiers.get(tier)
    if cfg is None or not cfg.model:
        return "", False
    backend = settings.llm.backends.get(cfg.backend)
    return str(cfg.model), bool(backend and backend.external)


def fingerprint(settings: Settings) -> dict[str, Any]:
    """The settings a run is confirmed on, as plain values to compare: where the models run, which
    models, the reasoning effort and the parallel requests."""
    return {
        "mode": settings.llm.mode,
        "tier1": _tier(settings, "tier1"),
        "tier2": _tier(settings, "tier2"),
        "reasoning": {name: b.hosted.reasoning_effort
                      for name, b in settings.llm.backends.items() if b.external},
        "concurrency": (settings.concurrency.tier1, settings.concurrency.tier2),
    }


def changed(run: Settings, stored: Settings) -> list[str]:
    """Plain names for what differs between the run's settings and the stored ones."""
    a, b = fingerprint(run), fingerprint(stored)
    names = (
        ("mode", "where the models run"), ("tier1", "the quick-screen model"),
        ("tier2", "the full-review model"), ("reasoning", "reasoning"),
        ("concurrency", "parallel requests"),
    )
    return [label for key, label in names if a[key] != b[key]]


def picks_up_online(run: Settings, stored: Settings, follows_stored: bool) -> bool:
    """Whether the worker will move this run to online models at its next role: the run follows
    the stored choice, a scoring tier it runs locally now runs online under the stored settings,
    and the one gate for online sends lets it (the worker's own rule, Worker._online_now)."""
    if not follows_stored or stored.llm.mode not in ("hosted", "both"):
        return False
    from kestrel.llm import credit
    from kestrel.llm.client import tier_credit_hold
    from kestrel.llm.consent import online_send_held

    if online_send_held(stored) is not None:
        return False
    has_holds = credit.any_held()
    return any(
        not _tier(run, tier)[1] and _tier(stored, tier)[1]
        and (not has_holds or tier_credit_hold(stored, tier, read_only=True) is None)
        for tier in ("tier1", "tier2")
    )


def describe_run(run: Settings) -> str:
    """"qwen3:14b on this computer" or "some/model online": the run's full-review model."""
    from kestrel.services import lan_servers

    model, online = _tier(run, "tier2")
    loc, host = lan_servers.tier_where(run, "tier2")
    where = "online" if online else netloc.label_for(loc, host)
    return f"{model} {where}" if model else f"the model you confirmed {where}"


def message(run: Settings) -> str:
    return (
        f"This run is still using {describe_run(run)}, as confirmed. Your change applies to the "
        "next run. Stop the run if you do not want it to continue."
    )


def toast_detail(run: Settings, *, to_online: bool = False) -> dict[str, Any]:
    """The toast the page shows: the notice with its Stop button (the toast's action button,
    which posts to /runs/stop). `to_online`: the run picks up online models at the next role
    (picks_up_online), so the notice says that rather than "applies to the next run"."""
    text = TO_ONLINE_MESSAGE if to_online else message(run)
    return {"message": text, "tone": "warn", "undoUrl": STOP_URL,
            "undoLabel": STOP_LABEL, "timeout": _SHOWN_MS}


def merge_trigger(existing: str | None, detail: dict[str, Any]) -> str:
    """The response's HX-Trigger header with the notice event added, keeping what a route already
    set (a JSON object of events, or htmx's plain comma-separated event names)."""
    events: dict[str, Any] = {}
    raw = (existing or "").strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            events = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            events = {}
    elif raw:
        events = {name.strip(): True for name in raw.split(",") if name.strip()}
    events[EVENT] = detail
    return json.dumps(events, ensure_ascii=True)
