"""A metro typed by hand as a bare name (`onsite_metros: [Brindleton]`) reads as the editor would
have saved it, `{name, aliases: [name]}` (issue 364): the prompts name it, Tier 0 matches it, the
generated searches use it, and saving Location keeps it. Well-formed metros render unchanged."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from kestrel.ingest.generated import build_specs
from kestrel.pipeline import context, profile
from kestrel.rules.helpers import geo_evaluate
from kestrel.services import profile_edit as pe

BARE = "Brindleton"
WELL_FORMED = {"name": "Quarrytown", "aliases": ["Quarrytown", "Mossgate"], "state": "ZZ"}


def _write(metros: list, *, titles: tuple[str, ...] = ()) -> None:
    pe.profile_path().parent.mkdir(parents=True, exist_ok=True)
    block = {
        "first_name": "Avery", "headline": "Invented headline",
        "employment_terms": {"target_titles": list(titles)},
        "geo_rules": {"remote_ok": False, "onsite_states": ["YY"], "onsite_metros": metros},
    }
    pe.profile_path().write_text(yaml.safe_dump({"employment": block}), encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_profile():
    pe.profile_path().unlink(missing_ok=True)
    yield
    pe.profile_path().unlink(missing_ok=True)
    pe.profile_path().with_name(pe.profile_path().name + ".bak").unlink(missing_ok=True)


def _renders(prof) -> list[str]:
    return [context.profile_compact(prof), context.profile_full(prof),
            context.profile_full_v4(prof)]


def test_a_bare_name_metro_is_named_in_every_profile_prompt_block():
    _write([BARE])
    prof = profile.load_profile("employment")
    compact, full, v4 = _renders(prof)
    assert f"metros {BARE}" in compact and "None" not in compact
    assert BARE in full and BARE in v4
    # It renders exactly as the same metro saved through the editor would.
    _write([{"name": BARE, "aliases": [BARE]}])
    assert _renders(profile.load_profile("employment")) == [compact, full, v4]


def test_well_formed_metros_render_byte_identical_to_the_unnormalized_profile(monkeypatch):
    _write([WELL_FORMED])
    fixed = _renders(profile.load_profile("employment"))
    monkeypatch.setattr(profile, "metro_entry", lambda m: m)  # the loader before issue 364
    assert _renders(profile.load_profile("employment")) == fixed


def test_tier0_keeps_an_onsite_role_in_a_bare_name_metro_outside_the_listed_state():
    _write([BARE])
    geo = profile.load_profile("employment").geo_rules
    opp = SimpleNamespace(remote_type="onsite", country="US", state="XX", city=BARE,
                          location_raw=f"{BARE}, XX")
    assert geo_evaluate(opp, geo) == (True, False)
    elsewhere = SimpleNamespace(remote_type="onsite", country="US", state="XX",
                                city="Elsewhere", location_raw="Elsewhere, XX")
    assert geo_evaluate(elsewhere, geo)[0] is False  # the metro widens, it does not open all


def test_saving_location_keeps_a_bare_name_metro_and_the_well_formed_one():
    _write([BARE, WELL_FORMED])
    block = pe.load_state().tracks["employment"]
    text = pe.metros_text(block)  # what the Location tab's textarea shows
    assert text.splitlines() == [BARE, "Quarrytown: Mossgate"]
    values = pe.section_from_form("location", {"onsite_states": "YY", "onsite_metros": text})
    pe.save_section("employment", "location", values)
    saved = pe.load_state().tracks["employment"]["geo_rules"]["onsite_metros"]
    # Unedited lines keep their entries exactly as stored, the bare name and the state included
    # (a save never rewrites a metro the person did not edit); the loader reads the bare name.
    assert saved == [BARE, WELL_FORMED]
    read = profile.load_profile("employment").geo_rules.onsite_metros[0]
    assert (read.name, read.aliases) == (BARE, [BARE])


def test_generated_searches_use_a_bare_name_metro():
    _write([BARE], titles=("Invented Role",))
    blocks = {"employment": pe.load_state().tracks["employment"]}
    names = [s.name for s in build_specs(blocks, ("employment",), None)]
    assert f"Jobs near {BARE}" in names
    con = {"consulting_terms": {"service_lines": ["invented service"]},
           "geo_rules": {"onsite_metros": [BARE]}}
    spec = next(s for s in build_specs({"consulting": con}, ("consulting",), None)
                if s.kind == "jobspy")
    assert spec.config["location"] == BARE
