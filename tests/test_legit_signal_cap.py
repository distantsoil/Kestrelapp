"""The full read's eight-signal legitimacy cap never drops a sign Kestrel can prove (issue #340).

INVARIANT: a legitimacy signal that `scoring._check_signal` upholds from Kestrel's own data keeps
`suspect` (and its score cap) wherever the model named it, ninth or later included. The schema
sent to the model is byte for byte what it was. Invented postings only; no network.
"""

from __future__ import annotations

import hashlib
import json
import typing
from types import SimpleNamespace

from kestrel.config import get_settings
from kestrel.llm.client import json_schema_for
from kestrel.llm.schemas import SCHEMA_BY_VERSION, P2LegitSignal
from kestrel.pipeline import scoring

_EVALUATE = ("evaluate/v1", "evaluate/v2", "evaluate/v3", "evaluate/v4", "evaluate/v5")
# The data cannot check any of these, so none can be upheld.
_UNCHECKABLE = ["no_company_detail", "generic_boilerplate", "staffing_agency_unnamed_client",
                "unlimited_earning_language", "personal_email_contact",
                "upfront_cost_or_purchase", "mlm_pattern", "unrealistic_requirements_for_comp"]
_DIMS = dict.fromkeys(
    ("role_fit", "domain_match", "company_context", "comp_logistics", "trajectory"), 4.2)


def _opp(**over):
    base = dict(remote_type="onsite", country="US", state="TX", city="Dallas",
                location_raw="Dallas, TX", is_remote=False, title="Freight Planner",
                description_md="Plan inbound freight. You will lead a team of six planners.",
                comp_min=None, comp_max=None, comp_source="none", seen_count=9,
                ghost_score=0.85)
    base.update(over)
    return SimpleNamespace(**base)


def _bare_opp():
    """A posting with a description but no pay, place or team, seen often."""
    return _opp(country=None, state=None, city=None, location_raw=None,
                description_md="Plan inbound freight across the network.")


def _legit_cls(version: str):
    return SCHEMA_BY_VERSION[version].model_fields["legitimacy"].annotation


def _parse(version: str, signals: list[str], status: str = "suspect") -> dict:
    return _legit_cls(version).model_validate(
        {"status": status, "confidence": 0.7, "signals": signals}).model_dump()


def _post(legitimacy: dict, opp):
    return scoring.post_process(
        track="employment", dimension_scores=_DIMS, holistic=4.2, model_verdict="apply",
        blockers=[], legitimacy_status=legitimacy["status"], work_auth_signal="not_mentioned",
        requires_sponsorship=False, settings=get_settings(), opp=opp, profile=None,
        legitimacy=legitimacy,
    )


def test_a_repost_sign_named_ninth_keeps_suspect_on_every_evaluate_version():
    for version in _EVALUATE:
        legit = _parse(version, [*_UNCHECKABLE, "reposted_repeatedly"])
        assert "reposted_repeatedly" in legit["signals"], version
        r = _post(legit, _opp())
        assert r.legitimacy_status == "suspect", version
        assert r.legitimacy["signals"] == ["reposted_repeatedly"], version
        assert r.displayed_score == min(4.2, scoring._SUSPECT_CAP), version
        assert "legitimacy_suspect_cap" in (r.forced_by or ""), version


def test_a_nothing_posted_sign_named_tenth_keeps_suspect():
    legit = _parse("evaluate/v5", [*_UNCHECKABLE, "commission_only",
                                   "no_comp_no_location_no_team"])
    r = _post(legit, _bare_opp())
    assert r.legitimacy_status == "suspect"
    assert r.legitimacy["signals"] == ["no_comp_no_location_no_team"]


def test_the_provable_signs_go_first_in_their_order_then_the_rest_then_the_cap():
    legit = _parse("evaluate/v5", ["no_company_detail", "generic_boilerplate",
                                   "no_comp_no_location_no_team", "mlm_pattern",
                                   "generic_boilerplate", *_UNCHECKABLE[2:],
                                   "commission_only", "reposted_repeatedly"])
    assert legit["signals"] == ["no_comp_no_location_no_team", "reposted_repeatedly",
                                "no_company_detail", "generic_boilerplate", "mlm_pattern",
                                "staffing_agency_unnamed_client",
                                "unlimited_earning_language", "personal_email_contact"]


def test_a_reply_with_no_provable_sign_keeps_its_order_and_cap():
    signals = [*_UNCHECKABLE, "commission_only", "pipeline_building_not_real_opening"]
    assert _parse("evaluate/v5", signals)["signals"] == signals[:8]
    assert _parse("evaluate/v3", signals[:3])["signals"] == signals[:3]


def test_every_sign_the_check_can_uphold_survives_the_cap_when_named_last():
    """Drift guard: a signal `_check_signal` learns to uphold must also be kept by the cap."""
    every = list(typing.get_args(P2LegitSignal))
    for opp in (_opp(), _bare_opp()):
        for sig in every:
            if scoring._check_signal(sig, opp)[0] != scoring.UPHELD:
                continue
            filler = [s for s in every if s != sig][:11]
            assert sig in _parse("evaluate/v5", [*filler, sig])["signals"], sig


def test_the_schema_sent_to_the_model_is_unchanged():
    pinned = {
        "evaluate/v1": "a5da88c9db98309f407945a00d38e8507173f34ab31bc10099cb7cf772590fb0",
        "evaluate/v2": "a5da88c9db98309f407945a00d38e8507173f34ab31bc10099cb7cf772590fb0",
        "evaluate/v3": "a5da88c9db98309f407945a00d38e8507173f34ab31bc10099cb7cf772590fb0",
        "evaluate/v4": "37f3781b4e3609c5fbf1bb5d0ba84893c4e9db4449aeceb1d7bde610df68b676",
        "evaluate/v5": "37f3781b4e3609c5fbf1bb5d0ba84893c4e9db4449aeceb1d7bde610df68b676",
    }
    for version, digest in pinned.items():
        text = json.dumps(json_schema_for(SCHEMA_BY_VERSION[version]), sort_keys=True)
        assert hashlib.sha256(text.encode()).hexdigest() == digest, version
        assert json_schema_for(_legit_cls(version))["properties"]["signals"]["maxItems"] == 8
