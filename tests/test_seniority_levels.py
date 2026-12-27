"""The level floor never rejects a title at or above the level a person chose (hard rule 4); a
title whose level is unclear is unknown and passes. Every floor is one the Profile page offers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kestrel import paths
from kestrel.config import get_settings
from kestrel.pipeline.tier0 import evaluate_tier0
from kestrel.rules import helpers
from kestrel.services.profile_edit import SENIORITY_FLOORS


def _below(title: str, floor: str) -> bool:
    """The shipped seniority_floor rule, through Tier 0."""
    assert floor in dict(SENIORITY_FLOORS)
    opp = SimpleNamespace(track="employment", title=title, stage_reason=None)
    profile = SimpleNamespace(
        employment_terms=SimpleNamespace(seniority_floor=floor, comp_floor_usd=None,
                                         comp_floor_margin_pct=5, comp_target_usd=None,
                                         target_titles=[], anti_titles=[]),
        geo_rules=None, requires_sponsorship=False, must_have=[], must_avoid=[])
    for name in ("description_md", "date_posted", "comp_min", "comp_max", "comp_source",
                 "ghost_score", "seen_count", "url"):
        setattr(opp, name, 0 if name in ("ghost_score", "seen_count") else None)
    result = evaluate_tier0(
        opp=opp, org=None, profile=profile, source=None, settings=get_settings(),
        filters=helpers.load_filters(str(paths.config_file("filters.yml"))), track="employment")
    assert result.fired_rule in (None, "seniority_floor"), result.fired_rule
    return not result.passed


@pytest.mark.parametrize("title, floor", [
    ("Sr. Manager, IT Operations", "senior manager"),
    ("Sr Manager, Payroll", "senior manager"),
    ("Senior Engineering Manager", "senior manager"),
    ("Sr. Health & Safety Manager", "senior manager"),
    ("Senior Sales and Marketing Manager", "senior manager"),
    ("Finance Manager, Senior", "senior manager"),
    ("Senior IT Director", "senior director"),
    ("Sr. Human Resources Director", "senior director"),
    ("Senior Vice President, Retail", "svp"),
    ("Sr. Vice President of Technology", "svp"),
    ("Sr VP, Finance", "svp"),
    ("Senior VP Operations", "svp"),
    ("Senior Group Vice President", "svp"),
    ("Executive Vice President", "svp"),
    ("EVP, Supply Chain", "svp"),
    ("General Manager", "director"),
    ("Regional General Manager", "vp"),
    ("General Manager / Director of Operations", "vp"),
    ("Managing Director", "vp"),
    ("Executive Director", "senior director"),
    ("President and Director of Sales", "vp"),
    ("Manager / Director of Nursing", "director"),
    ("Director or Vice President, Finance", "vp"),
    ("Chief Information Security Officer and Director", "chief technology officer"),
    ("Snr Manager, Payroll", "senior manager"),
    ("Snr. IT Manager", "senior manager"),
    ("Finance Manager, Snr", "senior manager"),
    ("Snr Director, IT", "senior director"),
    ("Snr Vice President", "svp"),
    ("Principal Engineer", "lead"),
    ("Staff Engineer", "lead"),
    ("Senior Staff Software Engineer", "lead"),
    ("Principal Analyst", "lead"),
    ("Managing Director, Reporting", "vp"),
    ("General Manager to lead three stores", "director"),
])
def test_a_title_at_or_above_the_floor_is_kept(title, floor):
    assert _below(title, floor) is False


@pytest.mark.parametrize("title, floor", [
    ("IT Manager", "senior manager"),
    ("Assistant Manager", "senior manager"),
    ("Senior Assistant Manager", "senior manager"),
    ("Assistant General Manager", "director"),
    ("Assistant to the General Manager", "director"),
    ("Senior Analyst to the Manager", "senior manager"),
    ("Senior Engineer/Manager", "senior manager"),
    ("Manager, Senior Living Community", "senior manager"),
    ("Senior Manager, Payroll", "director"),
    ("Senior Engineering Manager", "director"),
    ("Director of Nursing", "senior director"),
    ("Associate Director", "senior director"),
    ("Senior Associate Director", "senior director"),
    ("Senior Assistant to the Director", "senior director"),
    ("Senior IT Director", "vp"),
    ("Vice President, Finance", "svp"),
    ("Senior Assistant Vice President", "svp"),
    ("Executive Vice President", "chief technology officer"),
    ("Director, Office of the President", "vp"),
    ("Vice-President, Sales Manager", "svp"),
    ("Data Analyst", "lead"),
    ("Principal Engineer", "manager"),
    ("Staff Engineer", "director"),
    ("Coordinator, President's Office", "lead"),
    ("Coordinator, President’s Office", "lead"),
    ("President's Office Coordinator", "lead"),
    ("Administrator, President's Office", "manager"),
    ("Sales Specialist, President's Club", "lead"),
    ("Specialist to the General Manager", "director"),
    ("Coordinator to the Executive Director", "vp"),
    ("Analyst, Office of the Managing Director", "vp"),
    ("Coordinator, Executive Director's Office", "vp"),
    ("Executive Director Office Coordinator", "vp"),
    ("Project Manager/President Liaison", "director"),
    ("Technician and President Support", "lead"),
    ("Specialist, General Manager Training", "director"),
    ("Engineer, General Manager Track", "director"),
    ("Senior Software Engineer", "manager"),
])
def test_a_title_clearly_below_the_floor_is_still_set_aside(title, floor):
    assert _below(title, floor) is True


def test_the_floors_the_profile_offers_keep_their_ranks():
    assert [helpers.seniority_rank(value) for value, _ in SENIORITY_FLOORS] == [
        -1, 1, 2, 3, 4, 5, 6, 7, 8]


def test_the_words_shown_for_a_level_are_the_titles_own():
    assert helpers.seniority_match("Lead, Sr. IT Manager") == (3, "Sr. IT Manager")
    assert helpers.seniority_match("General Manager") == (-1, None)
