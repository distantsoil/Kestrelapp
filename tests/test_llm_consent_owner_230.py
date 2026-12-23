"""#230 step 4, move the owner down: `kestrel/llm/consent.py` holds the consent rule, the reader
of the stored consent state and the pure consent functions of design memo 2.1, and the modules
they came from re-exported each name until step 9d (D-ARCH-23003), which moved every caller to
the owner and deleted the delegates: each name now lives in the owner and nowhere else.

Also held here: the model client imports nothing from kestrel.services, and the llm layer
imports nothing from a layer above it except the listed lines, each with its reason.
Nothing here touches the network.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Each name the owner holds, by the module it came from (which no longer has it, #230 step 9d).
MOVED: dict[str, tuple[str, ...]] = {
    "kestrel.services.setup_state": (
        # the rule
        "CHOICES", "CHOICE_KEY", "MODE_KEY", "run_choice",
        "ONLINE_OFF", "LOCAL_CHOSEN", "STATE_UNREADABLE", "NO_CARD", "ESCALATION_NOT_CONFIRMED",
        "OnlineState", "UNREADABLE_STATE", "state_of", "Decision", "ALLOWED", "PURPOSES",
        "may_send", "online_not_in_use", "online_send_held",
        "OFF_REASONS", "SWITCHED_OFF_REFUSAL", "REPAIR_OFF_REFUSAL", "send_refusal",
        # the reader
        "HOSTED_ROW_PREFIX", "hosted_mode_from_rows", "state_now", "_stored_online_rows",
        "inference_now", "online_send_held_now", "connect_refusal_now", "online_not_in_use_now",
        # the predicates, defined in kestrel.config (D-ARCH-11) and asked through the owner
        "switched_on", "ticked", "tick_current", "tick_stale",
    ),
    "kestrel.services.online_consent": (
        "CONSENT_KEY", "CONSENT_DEST_KEY", "APPROVAL_KEY",
        "tier_goes_online", "backend_is_off_machine", "configured_model", "destination_id",
        "approval_for", "read_approval", "approval_covers", "held_for_approval",
        "_names_external", "_unstamped_override_online", "confirmation_matches",
        "held_for_consent",
    ),
    "kestrel.pipeline._shared": (
        "tier_is_hosted", "LOCAL_DERIVED_PREFIX", "ModelOverrideError", "derived_num_ctx",
        "settings_with_override", "SWITCHED_OFF_REFUSAL",
    ),
    "kestrel.services.hosted_models": ("context_budget", "_CTX_TIER", "_CTX_FALLBACK"),
}

# The only imports of a higher layer left in kestrel/llm, by file and function, with why.
LLM_UPWARD_LISTED = {
    ("kestrel/llm/providers.py", "presets", "kestrel.services.other_service"):
        "the Other service's preset constants; listed by #230 step 4 as an exception",
    ("kestrel/llm/providers.py", "online_key_env_names", "kestrel.services.other_service"):
        "the Other service's key name; listed by #230 step 4 as an exception",
    ("kestrel/llm/plain_repair.py", "reask_fits", "kestrel.ingest.tokens"):
        "the token counter; inherited (08bbda00, 0.7.3), not a consent read (D-ARCH-12)",
}


def _inventory():
    spec = importlib.util.spec_from_file_location("inventory_under_test_llm_consent",
                                                  ROOT / "scripts" / "inventory.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("old", sorted(MOVED))
def test_the_owner_holds_each_name_and_the_old_module_no_longer_has_it(old):
    consent = importlib.import_module("kestrel.llm.consent")
    module = importlib.import_module(old)
    missing = [n for n in MOVED[old] if not hasattr(consent, n)]
    assert not missing, f"kestrel.llm.consent lacks {missing}"
    left = [n for n in MOVED[old] if hasattr(module, n)]
    assert not left, f"{old} still has {left}; read them from kestrel.llm.consent (D-ARCH-23003)"


def test_each_moved_function_is_defined_in_the_owner():
    consent = importlib.import_module("kestrel.llm.consent")
    elsewhere = sorted(
        n for names in MOVED.values() for n in names
        if callable(obj := getattr(consent, n)) and hasattr(obj, "__module__")
        and n not in ("switched_on", "ticked", "tick_current", "tick_stale")
        and obj.__module__ != "kestrel.llm.consent"
    )
    assert not elsewhere, f"defined outside kestrel.llm.consent: {elsewhere}"


def test_the_model_client_imports_nothing_from_services():
    inv = _inventory()
    found = [f"{i.path}:{i.line} {i.target}"
             for i in inv.imports_of(ROOT / "kestrel/llm/client.py", ROOT)
             if i.target.startswith("kestrel.services")]
    assert not found, f"kestrel/llm/client.py imports services: {found}"


def test_the_llm_layer_imports_nothing_above_it_but_the_listed_lines():
    inv = _inventory()
    lm = inv.layer_map(inv.load_toml("layers.toml"))
    found = {(i.path, i.function, i.target) for pair, i in inv.upward(lm, ROOT)
             if pair.startswith("llm>")}
    unlisted = sorted(found - set(LLM_UPWARD_LISTED))
    assert not unlisted, f"kestrel/llm imports a higher layer outside the list: {unlisted}"
    gone = sorted(set(LLM_UPWARD_LISTED) - found)
    assert not gone, f"listed but no longer imported; remove from the list: {gone}"
