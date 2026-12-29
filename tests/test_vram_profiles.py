"""The most requests at once each hardware profile declares, and how the settings layer reads it
(card DIS-136; D-LLM-38201, D-LLM-38202). tests/test_vram_limits.py holds what a person gets.

Invented data only; no network, no model."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from kestrel import config
from kestrel.llm import profiles
from kestrel.llm.profiles import Hardware

# What models.yml declares: a change to the file is a visible change to this test.
DECLARED = {
    "cpu_8gb": 1,
    "gpu_12gb": 2,
    "gpu_16gb": 1,
    "gpu_24gb": 2,
    "mac_16gb": 2,
    "mac_32gb": 3,
    "mac_64gb": 4,
}


def test_every_local_profile_declares_its_limit_and_the_online_one_none():
    cat = profiles.load_catalog()
    assert {n: p.concurrency.parallel for n, p in cat.profiles.items()} == {
        **DECLARED, profiles.HOSTED_PROFILE: None}


@pytest.mark.parametrize("name", sorted(DECLARED))
def test_the_declared_memory_is_what_the_fit_check_works_out(name):
    """The same figure as profiles.check_model_fit for the profile's largest model."""
    cat = profiles.load_catalog()
    prof = cat.profile(name)
    needs = []
    for tier in profiles.DERIVED_TIERS:
        base = prof.models.for_tier(tier)
        kv = profiles.kv_cache_gb(cat, base, prof.num_ctx.for_tier(tier), DECLARED[name])
        needs.append(round(cat.model_sizes_gb[base] + kv + profiles.FIT_HEADROOM_GB, 1))
    assert prof.concurrency.parallel_needs_gb == max(needs)


@pytest.mark.parametrize("hw", [
    Hardware(os="windows", gpu_vendor="nvidia", vram_gb=11.9, ram_gb=64.0),
    Hardware(os="macos", gpu_vendor="apple", vram_gb=18.0, ram_gb=18.0, apple_silicon=True),
    Hardware(os="linux", ram_gb=15.5),
    Hardware(os="windows", gpu_vendor="nvidia", vram_gb=16.0),
    Hardware(os="unknown"),
])
def test_the_settings_layer_reads_the_same_memory_as_the_fit_check(hw):
    assert config.recorded_memory_gb(hw.model_dump()) == profiles.memory_budget_gb(hw)[0]


@pytest.mark.parametrize("hardware", [
    None, {}, [], "nvidia", {"gpu_vendor": "nvidia", "vram_gb": "24", "ram_gb": True},
    {"ram_gb": -4},
])
def test_a_record_that_names_no_memory_keeps_the_declared_limit(hardware):
    assert config.recorded_memory_gb(hardware) is None
    assert config._profile_limits_for("gpu_24gb", hardware) == (4, 2, 2)


def test_less_memory_than_the_limit_needs_gives_one_request():
    def limits(vram: float):
        return config._profile_limits_for("gpu_24gb", {"gpu_vendor": "nvidia", "vram_gb": vram})

    assert limits(23.8) == (4, 2, 2)
    assert limits(23.7) == (4, 2, 1)


def _models_yml(monkeypatch, tmp_path: Path, counts: str) -> None:
    (tmp_path / "models.yml").write_text(
        "profiles:\n  invented:\n    kind: gpu\n    models: {tier1: a, tier2: b}\n"
        f"    concurrency: {counts}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config.paths, "packaged_config", lambda: tmp_path)


@pytest.mark.parametrize(("counts", "expected"), [
    ("{tier1: 4, tier2: 3, parallel: 2}", (2, 2)),
    ("{tier1: 3, tier2: 1, parallel: 8}", (3, 1)),  # only ever lowers
    ("{tier1: 3, tier2: 1}", (3, 1)),
])
def test_each_count_stops_at_the_declared_limit(monkeypatch, tmp_path, counts, expected):
    _models_yml(monkeypatch, tmp_path, counts)
    assert config.profile_counts_for("invented") == expected


@pytest.mark.parametrize("value", ["0", "true", "'2'", "1.5", "-1", "null"])
def test_a_malformed_limit_reads_no_counts(monkeypatch, tmp_path, value):
    _models_yml(monkeypatch, tmp_path, f"{{tier1: 4, tier2: 2, parallel: {value}}}")
    assert config.profile_counts_for("invented") is None


@pytest.mark.parametrize("value", [None, True, False, "2", 2.0, 0, -1])
def test_the_catalog_refuses_a_limit_that_is_not_a_whole_number(value):
    with pytest.raises(ValidationError):
        profiles.Concurrency.model_validate({"tier1": 4, "tier2": 2, "parallel": value})
