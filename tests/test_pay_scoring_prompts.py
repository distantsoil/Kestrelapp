"""Pay with no read in the scoring prompts (issue 319 change 2, D-SCORE-921): rendering only.

A role whose posted pay cannot be set against the person's floor (`margin.floor_comparable` says
no: another currency, an assumed or unknown currency, or a lead's rate not stated per day) is a
"no-read role". Its Tier 1 prompt (triage/v3, triage_consulting/v3) and its Tier 2 and Tier 3
prompt (evaluate/v5, evaluate_consulting/v5) leave the floor and target out, say why in one line,
and add a note after the posted pay. Every other role renders byte for byte as the predecessor
version (triage/v2, evaluate/v4). No model is called; invented data only."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kestrel.llm.prompts import load_prompt
from kestrel.pipeline.context import (
    build_tier1_values,
    build_tier2_values,
    comp_display,
    org_signals_lines,
    profile_compact,
    profile_full_v4,
    render_user,
)
from kestrel.pipeline.profile import load_example_profile

FLOOR, TARGET, RATE_FLOOR, RATE_TARGET = 65_000, 80_000, 600, 900
EMP_FIGURES = ("$65,000", "$80,000")
CON_FIGURES = ("$600/day", "$900/day")

PROFILE_T1_EMP = (
    "Comp floor and target: left out for this posting, because its pay cannot be compared with "
    "them."
)
PROFILE_T1_CON = (
    "Day rate floor and target: left out for this item, because its rate cannot be compared with "
    "them."
)
PROFILE_T2_EMP = (
    "Pay floor and target: left out for this posting, because its pay cannot be compared with "
    "them."
)
PROFILE_T2_CON = (
    "Day rate floor and target: left out for this opportunity, because its rate cannot be "
    "compared with them."
)
NOTE_T1_EMP = (
    " (This pay cannot be compared with the candidate's floor or target, so both are left out. "
    "Do not use this pay as a reason to kill.)"
)
NOTE_T1_CON = (
    " (This rate cannot be compared with the practitioner's day rate floor or target, so both are "
    "left out. Do not use this rate as a reason to kill.)"
)
NOTE_T2_EMP = (
    " (This pay cannot be compared with the candidate's pay floor or target, so both are left out."
    " Do not judge the pay against them, do not name pay as a blocker, and score comp_logistics on"
    " location, remote policy, travel and work authorization only. Do not let pay raise or lower"
    " the holistic score.)"
)
NOTE_T2_CON = (
    " (This rate cannot be compared with the practitioner's day rate floor or target, so both are"
    " left out. Do not judge the rate against them, do not name the rate as a blocker, and score"
    " economics 3.0, since the rate cannot be judged. Do not let the rate raise or lower the"
    " holistic score.)"
)

# (tier, track) -> (predecessor version, new version, profile line, note, floor and target)
VERSIONS = {
    ("tier1", "employment"): ("triage/v2", "triage/v3", PROFILE_T1_EMP, NOTE_T1_EMP, EMP_FIGURES),
    ("tier1", "consulting"): (
        "triage_consulting/v2", "triage_consulting/v3", PROFILE_T1_CON, NOTE_T1_CON, CON_FIGURES),
    ("tier2", "employment"): (
        "evaluate/v4", "evaluate/v5", PROFILE_T2_EMP, NOTE_T2_EMP, EMP_FIGURES),
    ("tier2", "consulting"): (
        "evaluate_consulting/v4", "evaluate_consulting/v5", PROFILE_T2_CON, NOTE_T2_CON,
        CON_FIGURES),
}


def _profile(track: str) -> SimpleNamespace:
    """The shipped fictional profile with the rendering check's floor and target."""
    prof = load_example_profile(track)
    if track == "employment":
        prof.employment_terms.comp_floor_usd = FLOOR
        prof.employment_terms.comp_target_usd = TARGET
    else:
        prof.consulting_terms.day_rate_floor = RATE_FLOOR
        prof.consulting_terms.day_rate_target = RATE_TARGET
    return prof


def _org() -> SimpleNamespace:
    return SimpleNamespace(name="Invented Fernway Ltd", sector="logistics", size_band="100-500",
                           ownership="private", signals=[])


def _opp(track: str = "employment", **kw) -> SimpleNamespace:
    base = dict(
        track=track,
        opp_type="job_posting" if track == "employment" else "contract_posting",
        title="Operations Analyst" if track == "employment" else "Reporting cleanup, 4 weeks",
        org_name="Invented Fernway Ltd",
        description_md="Own weekly reporting for two invented warehouses. " * 6,
        location_raw="Remote",
        remote_type="remote",
        employment_type="full_time",
        comp_min=None, comp_max=None, comp_currency=None, comp_currency_known=None,
        comp_interval=None, comp_interval_known=None, comp_source="parsed",
        date_posted="2026-11-01", event_date=None, trigger_data=None,
        url="https://board.example.test/jobs/1", seen_count=1,
        first_seen_at="2026-11-01T00:00:00+00:00", last_seen_at="2026-11-02T00:00:00+00:00",
        version=1, ghost_score=0.1, state=None, country=None, city=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _emp(cur, known, lo=71_000, hi=76_000, interval="year", interval_known=True):
    return _opp("employment", comp_min=lo, comp_max=hi, comp_currency=cur,
                comp_currency_known=known, comp_interval=interval,
                comp_interval_known=interval_known)


def _con(cur, known, interval, interval_known, lo=700, hi=750):
    return _opp("consulting", comp_min=lo, comp_max=hi, comp_currency=cur,
                comp_currency_known=known, comp_interval=interval,
                comp_interval_known=interval_known)


def _trigger() -> SimpleNamespace:
    return _opp(
        "consulting", opp_type="trigger_event", description_md=None, title="Finance lead left",
        event_date="2026-11-01", date_posted=None,
        trigger_data={"event_type": "leader_departure", "evidence_quote": "The controller left.",
                      "implied_need": "interim reporting help"},
    )


# Every role whose pay keeps its read (or that has no posted figure): renders as the predecessor.
COMPARABLE = {
    "emp-usd-stated": lambda: _emp("USD", True),
    "emp-usd-stated-lowercase": lambda: _emp("usd", True),
    "emp-usd-stated-mixed-case": lambda: _emp("Usd", True),
    "emp-usd-stated-no-period": lambda: _emp("USD", True, interval="year", interval_known=False),
    "emp-usd-stated-null-period": lambda: _emp("USD", True, interval=None, interval_known=None),
    "emp-no-figure": lambda: _opp("employment"),
    "con-usd-stated-day-stated": lambda: _con("USD", True, "day", True),
    "con-usd-lowercase-day-stated": lambda: _con("usd", True, "day", True),
    "con-no-figure": lambda: _opp("consulting"),
    "con-trigger-event": _trigger,
}

# Every no-read named case.
NO_READ = {
    "emp-gbp": lambda: _emp("GBP", True),
    "emp-eur": lambda: _emp("EUR", True),
    "emp-chf": lambda: _emp("CHF", True),
    "emp-cad": lambda: _emp("CAD", True),
    "emp-usd-assumed": lambda: _emp("USD", False),
    "emp-null-currency": lambda: _emp(None, None),
    "emp-usd-null-known": lambda: _emp("USD", None),
    "con-gbp-day": lambda: _con("GBP", True, "day", True),
    "con-eur-day": lambda: _con("EUR", True, "day", True),
    "con-chf-day": lambda: _con("CHF", True, "day", True),
    "con-usd-assumed-day": lambda: _con("USD", False, "day", True),
    "con-null-currency-day": lambda: _con(None, None, "day", True),
    "con-usd-null-known-day": lambda: _con("USD", None, "day", True),
    "con-usd-hour": lambda: _con("USD", True, "hour", True, lo=70, hi=85),
    "con-usd-week": lambda: _con("USD", True, "week", True, lo=3_500, hi=4_000),
    "con-usd-month": lambda: _con("USD", True, "month", True, lo=14_000, hi=16_000),
    "con-usd-year-no-period": lambda: _con("USD", True, "year", False, lo=45_000, hi=50_000),
    "con-usd-null-period": lambda: _con("USD", True, None, None, lo=45_000, hi=50_000),
    "con-usd-day-assumed": lambda: _con("USD", True, "day", False),
    "con-usd-day-null-known": lambda: _con("USD", True, "day", None),
}


def _render(version: str, opp: SimpleNamespace, tier: str) -> tuple[str, str]:
    """(SYSTEM, USER) as the tier's handler renders them for a local send."""
    spec = load_prompt(version)
    org = _org()
    profile = _profile(opp.track)
    if tier == "tier1":
        values = build_tier1_values(opp=opp, org=org, profile=profile, source_name="board",
                                    n_tokens=1200)
    else:
        values = build_tier2_values(opp=opp, org=org, profile=profile, source_name="board",
                                    max_jd_tokens=6000, few_shot="", comp_intel=None,
                                    resume_digest="")
    trigger_event = bool(opp.trigger_data or opp.event_date)
    posted = bool(opp.description_md)
    user = render_user(spec.user, values, trigger_event=trigger_event,
                       posted=posted or not trigger_event, org_signals=org_signals_lines(org))
    return spec.system, user


def _cases(table: dict) -> list:
    return [pytest.param(name, tier, id=f"{tier}-{name}") for name in table
            for tier in ("tier1", "tier2")]


# --------------------------------------------------------------------------------- R-1
@pytest.mark.parametrize(("name", "tier"), _cases(COMPARABLE))
def test_r1_comparable_roles_render_byte_for_byte_as_the_predecessor(name, tier):
    opp = COMPARABLE[name]()
    old, new, *_ = VERSIONS[(tier, opp.track)]
    before = _render(old, opp, tier)
    after = _render(new, opp, tier)
    assert after[0] == before[0], f"{new} SYSTEM differs from {old}"
    assert after[1] == before[1], f"{new} USER differs from {old} for {name}"


# --------------------------------------------------------------------------------- R-2
@pytest.mark.parametrize(("name", "tier"), _cases(NO_READ))
def test_r2_no_read_roles_leave_the_floor_and_target_out_and_carry_the_note(name, tier):
    opp = NO_READ[name]()
    old, new, profile_line, note, figures = VERSIONS[(tier, opp.track)]
    _sys_old, before = _render(old, opp, tier)
    # The predecessor carries both figures, so the absence below is a real change.
    for figure in figures:
        assert figure in before, f"{old} should still carry {figure}"
    pay = comp_display(opp)
    assert pay
    pay_lines = [line for line in before.split("\n") if pay in line]
    assert len(pay_lines) == 1, pay_lines

    system, after = _render(new, opp, tier)
    text = system + "\n" + after
    assert text.count(profile_line) == 1, f"{new}: profile line not there exactly once"
    assert text.count(note) == 1, f"{new}: note not there exactly once"
    for figure in figures:
        assert figure not in text, f"{new} still carries {figure} for {name}"
    # The note is appended to the existing pay line, which is printed as before.
    assert pay_lines[0] + note in after.split("\n")
    assert profile_line in after.split("\n")


# --------------------------------------------------------------------------------- R-3
@pytest.mark.parametrize("tier", ["tier1", "tier2"])
def test_r3_a_pound_pair_differs_only_in_the_pay_line(tier):
    low = _emp("GBP", True, lo=20_000, hi=25_000)
    high = _emp("GBP", True, lo=200_000, hi=250_000)
    _old, new, *_ = VERSIONS[(tier, "employment")]
    sys_low, user_low = _render(new, low, tier)
    sys_high, user_high = _render(new, high, tier)
    assert sys_low == sys_high
    a, b = user_low.split("\n"), user_high.split("\n")
    assert len(a) == len(b)
    diff = [i for i, (x, y) in enumerate(zip(a, b, strict=True)) if x != y]
    assert len(diff) == 1, [(a[i], b[i]) for i in diff]
    assert comp_display(low) in a[diff[0]] and comp_display(high) in b[diff[0]]


# --------------------------------------------------------------------------------- R-4
@pytest.mark.parametrize("track", ["employment", "consulting"])
@pytest.mark.parametrize("kind", ["no-figure", "usd-stated"])
def test_r4_pay_values_unchanged_for_a_role_with_no_figure_or_stated_usd(track, kind):
    from kestrel.pipeline.context import pay_values

    if kind == "no-figure":
        opp = _opp(track)
    elif track == "employment":
        opp = _emp("USD", True)
    else:
        opp = _con("USD", True, "day", True)
    profile = _profile(track)
    t1 = pay_values(opp, profile, "tier1")
    assert t1["PROFILE_COMPACT_V3"] == profile_compact(profile)
    assert t1["pay_no_read"] == ""
    t2 = pay_values(opp, profile, "tier2")
    assert t2["PROFILE_FULL_V5"] == profile_full_v4(profile)
    assert t2["pay_no_read"] == ""
