"""Every prompt loads by version, GLOBAL_RULES substituted, metadata + model class resolve."""

from __future__ import annotations

from kestrel.llm.prompts import all_versions, global_rules, load_prompt
from kestrel.llm.schemas import SCHEMA_BY_VERSION


def test_prompts_registered():
    # P7 became three prompts (outline, role map, per-slot wordings) in D-IMPORT-3; P13, the
    # resume assessment, was added in D-DOC-2; P14 (interview questions) in D-INTERVIEW-1 and
    # P15 (suggested titles) in D-TTL-3 and P16 (company summary) in D-LLM-9.
    # The nine free-prose prompts gained a /v2 with the plain-writing block (issue #93); their
    # /v1 files stay. Plus the /v1 of triage, triage_consulting and
    # evaluate, kept beside their /v2 (D-LLM-12). cover/v3 and engagement_outline/v3 (first
    # person, D-UI-241) sit beside their /v2. cover/v4 (accepted stories as a source, D-LETTER-2)
    # sits beside cover/v3. story_consolidate/v3 (themes narrowed to the eight behavioral themes
    # with at most three, and the plain-writing rules named up front, D-LLM-13) sits beside v2.
    # evaluate/v3 and evaluate_consulting/v3 (the operator's stated facts, D-SCORE-1) sit beside
    # their /v2. evaluate/v4 and evaluate_consulting/v4 (issue #208, D-SCORE-24) sit beside v3.
    # story_consolidate/v4 (a reflection only when a sketch or note states one, D-STORY-219)
    # sits beside v3. story_line/v1 (P18, story-drafted resume lines, #242) is new.
    # triage/v3, triage_consulting/v3, evaluate/v5 and evaluate_consulting/v5 (pay with no read,
    # D-SCORE-921) sit beside triage/v2 and evaluate/v4.
    # negotiate/v3 (the key of each situation, D-LLM-39753) sits beside v2.
    assert len(all_versions()) == 49


def test_every_prompt_loads_and_substitutes_global_rules():
    rules = global_rules()
    for version in all_versions():
        p = load_prompt(version)
        assert p.system, f"{version}: empty system"
        assert "{GLOBAL_RULES}" not in p.system, f"{version}: GLOBAL_RULES not substituted"
        assert rules in p.system, f"{version}: global rules missing"
        assert p.tier, f"{version}: no tier"
        assert p.temperature is not None and p.max_tokens, f"{version}: missing temp/max_tokens"
        assert p.model_cls is SCHEMA_BY_VERSION[version]


def test_specific_prompt_metadata():
    p = load_prompt("evaluate/v2")
    assert p.id == "P2"
    assert p.tier == "tier2"
    assert p.temperature == 0.2
    assert p.max_tokens == 4000
    assert "executive recruiter" in p.system
    # context-block placeholders are preserved for the caller to fill at render time
    assert "{PROFILE_FULL}" in p.user
