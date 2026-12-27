"""Pay read from posting text, and the pay floor that uses it (hard rule 4): only a stated
ceiling below the person's floor sets a job aside. Invented postings."""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from kestrel.ingest.base import RawPosting
from kestrel.ingest.comp import parse_comp
from kestrel.ingest.normalize import _resolve_comp
from kestrel.rules import helpers
from kestrel.rules.margin import as_if_comparable, comp_max_near_floor


def _role(text: str, track: str = "employment") -> SimpleNamespace:
    comp, source = _resolve_comp(RawPosting(external_id="x"), text, track, "US")
    return SimpleNamespace(
        track=track, comp_source=source, comp_min=comp and comp.min, comp_max=comp and comp.max,
        comp_currency=comp and comp.currency, comp_currency_known=comp and comp.currency_known,
        comp_interval=comp and comp.interval, comp_interval_known=comp and comp.interval_known,
    )


def _pay(text: str):
    comp = parse_comp(text)
    return comp and (comp.min, comp.max, comp.interval)


@pytest.mark.parametrize("text", [
    "Get a $10,000 sign-on bonus.",
    "Sign-on bonus: $10,000",
    "**Sign-on bonus**\n\n$10,000",
    "Up to $20,000 sign-on bonus. Competitive salary.",
    "Earn up to $15,000 in bonuses each year.",
    "We pay a referral bonus of $12,000 - $15,000.",
    "Relocation assistance of $15,000 per year.",
    "Up to $12,000 per year in tuition reimbursement.",
    "Benefits worth $18,000 a year.",
    "You will manage a $2,000,000 budget.",
    "Own a budget of $50,000 - $90,000.",
    "A company with $900,000 in revenue.",
    "Typical deals of $10,000 - $50,000.",
    "Serving 10k-50k users.",
    "Last year we gave $50,000 to a local school.",
    "Meals up to $75 per day.",
    "We pay $20,000 - $30,000 per project.",
    "New nurses get a $10,000 - $20,000 sign-on bonus.",
    "You will own a $50,000 - $90,000 budget.",
])
def test_money_that_is_not_pay_is_never_pay(text):
    assert parse_comp(text) is None


@pytest.mark.parametrize("text, pay", [
    ("Get a $10,000 sign-on bonus. Base pay is $150,000 per year.", (150000, 150000, "year")),
    ("A $10,000 sign-on bonus and base pay of $150,000.", (150000, 150000, "year")),
    ("$25,000 sign-on bonus. Salary: $180-220k", (180000, 220000, "year")),
    ("Manage a $2,000,000 budget. Salary: $120,000 - $150,000", (120000, 150000, "year")),
    ("Salary $120,000 - $150,000 plus bonus and equity", (120000, 150000, "year")),
    ("Compensation and benefits: $120,000 - $150,000", (120000, 150000, "year")),
    ("Budget Analyst\n$70,000 - $80,000 a year", (70000, 80000, "year")),
    ("Salary: $90,000 - 401k - dental", (90000, 90000, "year")),
    ("Budget: $600 - $800 a day", (600, 800, "day")),
    ("Pay: $70,000 - $90,000 depending on education", (70000, 90000, "year")),
    ("$70,000 - $90,000 a year based on training", (70000, 90000, "year")),
    ("Savannah: $70,000 - $80,000 a year for full time employees", (70000, 80000, "year")),
    ("Between $90,000 and $120,000 per year", (90000, 120000, "year")),
    ("Total compensation: $180,000 - $220,000 including bonus", (180000, 220000, "year")),
    ("**Benefits**\n* 401k match up to $5,000 per year\n\n**Salary**\n\n$95,000 - $110,000",
     (95000, 110000, "year")),
    ("This job is $150,000 a year.", (150000, 150000, "year")),
    ("Pay: $120,000 - $150,000 per year, depending on experience.", (120000, 150000, "year")),
])
def test_the_pay_is_found_beside_other_money(text, pay):
    assert _pay(text) == pay


@pytest.mark.parametrize("text, pay", [
    ("Pay starts from $85,000 per year.", (85000, None, "year")),
    ("Starting at $85,000", None),  # money with no pay word is not read as pay
    ("Salary starting at $85,000", (85000, None, "year")),
    ("Starting salary: $85,000", (85000, None, "year")),
    ("Salary: $85,000+", (85000, None, "year")),
    ("Pay: $45+/hr", (45, None, "hour")),
    ("Salary: $120,000 - $150,000+", (120000, None, "year")),
    ("Salary up to $90,000 per year", (None, 90000, "year")),
    ("Maximum salary of $90,000", (None, 90000, "year")),
    ("Up to $60 an hour", (None, 60, "hour")),
    ("Salary: $85,000 + bonus", (85000, 85000, "year")),
])
def test_from_and_up_to_give_one_end_only(text, pay):
    assert _pay(text) == pay


@pytest.mark.parametrize("text, pay", [
    ("$50 an hour", (50, 50, "hour")),
    ("$25 - $30 hourly", (25, 30, "hour")),
    ("Hourly rate: $25 - $30", (25, 30, "hour")),
    ("$25/hr - $30/hr", (25, 30, "hour")),
    ("Day rate: $600 - $800", (600, 800, "day")),
    ("Pay: $12,000 - $15,000/mo", (12000, 15000, "month")),
    ("Monthly salary: $12,000 - $15,000", (12000, 15000, "month")),
    ("$120,000/yr - $150,000/yr", (120000, 150000, "year")),
])
def test_the_period_is_read_as_written(text, pay):
    assert _pay(text) == pay


def test_a_period_kestrel_does_not_know_is_not_a_year():
    assert parse_comp("Pay: $12,000 - $15,000 biweekly") is None


_READ_PAY = """
import json, sys
from kestrel.ingest.comp import parse_comp
comp = parse_comp(sys.stdin.read())
print(json.dumps(comp and [comp.min, comp.max, comp.interval]))
"""


@pytest.mark.timeout(60)
@pytest.mark.parametrize("text, pay", [
    ("$5" + " " * 100_000, None), ("1" * 100_000, None), ("1," * 100_000, None),
    ("$1 " * 50_000, None), ("$50,000 bonus " * 20_000, None),
    ("$90,000 - " * 20_000, (90000, None, "year")), ((" " * 2_000 + "5") * 50, None),
], ids=["spaces", "digits", "commas", "figures", "bonuses", "ranges", "gaps"])
def test_a_hostile_posting_is_read_in_bounded_time(text, pay):
    """Read in a process of its own, so a reading that never ends is a wrong answer here and not
    a test run cut off by its time limit."""
    try:
        got = json.loads(subprocess.run(
            [sys.executable, "-c", _READ_PAY], input=text, capture_output=True, text=True,
            encoding="utf-8", check=True, timeout=45).stdout)
    except subprocess.TimeoutExpired:
        got = "still reading after 45 seconds"
    assert got == (pay and list(pay))


@pytest.mark.parametrize("text", [
    "Get a $10,000 sign-on bonus. Base pay is $150,000 per year.",
    "Pay starts from $85,000 per year.",
    "Salary: $85,000+",
    "The salary is $85,000.",
    "$40 an hour",
])
def test_the_pay_floor_keeps_a_role_with_no_stated_top(text):
    role = _role(text)
    assert role.comp_source == "parsed"
    assert helpers.comp_max_below(role, 100000) is False
    assert comp_max_near_floor(role, 100000, 15) is False


def test_the_day_rate_floor_keeps_a_lead_with_one_figure():
    assert helpers.comp_max_below(_role("Rate $500/day", "consulting"), 900) is False
    assert helpers.comp_max_below(_role("Rate from $500/day", "consulting"), 900) is False


@pytest.mark.parametrize("text, track, floor", [
    ("Salary: $70,000 - $85,000 per year", "employment", 100000),
    ("Salary up to $85,000 per year", "employment", 100000),
    ("Pay: $25 - $30 an hour", "employment", 100000),
    ("Rate: $400 - $500/day", "consulting", 900),
    ("Rate up to $500 per day", "consulting", 900),
])
def test_a_stated_top_below_the_floor_still_counts(text, track, floor):
    assert helpers.comp_max_below(_role(text, track), floor) is True


@pytest.mark.parametrize("text", ["Salary: $200,000", "Salary from $200,000"])
def test_one_figure_at_the_target_still_counts_as_at_least(text):
    assert helpers.comp_max_at_least(_role(text), 180000) is True


def test_the_one_time_correction_reads_pay_as_it_was_read_then():
    """prescore.py takes off what the old rules added, so inside as_if_comparable one figure is
    still a top and a missing top is still missing."""
    one = SimpleNamespace(track="employment", comp_source="parsed", comp_min=90000.0,
                          comp_max=90000.0, comp_currency="GBP", comp_currency_known=True)
    low = SimpleNamespace(**{**vars(one), "comp_max": None})
    with as_if_comparable():
        assert comp_max_near_floor(one, 100000, 15) is True
        assert helpers.comp_max_at_least(one, 90000) is True
        assert helpers.comp_max_at_least(low, 90000) is False
    assert helpers.comp_max_at_least(one, 90000) is False


@pytest.mark.parametrize("lo, hi, words", [
    (85000.0, None, "$85,000 or more"), (None, 90000.0, "$90,000 or less"),
    (85000.0, 85000.0, "$85,000"), (85000.0, 90000.0, "$85,000 to $90,000"),
])
def test_every_page_says_which_end_of_the_pay_is_stated(lo, hi, words):
    from kestrel.web.calibrate_view import pay_line
    from kestrel.web.pipeline_view import pay_text
    from kestrel.web.routes_pages import _comp_line

    opp = SimpleNamespace(comp_min=lo, comp_max=hi, comp_currency="USD", comp_interval="year",
                          comp_source="parsed")
    assert pay_text(opp) == words
    assert pay_line(opp) == words
    assert _comp_line(opp) == words.replace("85,000", "85k").replace("90,000", "90k")
    opp.comp_interval, opp.comp_source = "day", "inferred"  # a board estimate
    tail = " or more" if hi is None else " or less" if lo is None else ""
    assert pay_text(opp).endswith(f" a day{tail} est.")


def test_a_role_set_aside_on_one_figure_is_not_told_that_it_is_the_top():
    from kestrel.web import fit

    opp = SimpleNamespace(track="employment", comp_min=85000.0, comp_max=85000.0,
                          comp_currency="USD", comp_currency_known=True, comp_interval="year",
                          comp_source="parsed")
    profile = SimpleNamespace(employment_terms=SimpleNamespace(comp_floor_usd=100000))
    assert fit._detail("comp_floor", opp, profile, None, None) == (
        "the posted pay is $85,000, below your floor of $100,000")
    opp.comp_min = 70000.0
    assert fit._detail("comp_floor", opp, profile, None, None).startswith(
        "the top of the posted pay is $85,000")


def test_the_ranking_features_keep_a_missing_top_at_the_stated_figure():
    from kestrel.learning.features import FeatureSpec

    spec = FeatureSpec(track="employment")
    base = dict(title="Buyer", comp_source="parsed", stage_reason=None, pre_score=0.0,
                description_tokens=0, seen_count=1, ghost_score=0.0, date_posted=None,
                remote_type=None, source=None, trigger_data=None)
    names = spec.tabular_names()
    for lo, hi in ((85000.0, None), (None, 85000.0), (85000.0, 85000.0)):
        row = spec.tabular_row(SimpleNamespace(comp_min=lo, comp_max=hi, **base), None)
        got = dict(zip(names, row, strict=True))
        assert (got["comp_min"], got["comp_max"]) == (85.0, 85.0)


async def test_the_pipeline_pay_filter_keeps_a_role_with_no_stated_top(sm):
    """"At or above my minimum" reads the pay as the pay floor does."""
    from kestrel.db.models import Opportunity
    from kestrel.web.queries import OppFilters, _base_stmt

    pay = {"one": (85000, 85000), "from": (85000, None), "band": (70000, 85000),
           "up-to": (None, 85000), "enough": (90000, 120000)}
    async with sm() as s:
        s.add_all([
            Opportunity(external_id=name, track="employment", opp_type="job_posting",
                        title="Buyer", stage="t2_done", seen_count=1, ghost_score=0.1,
                        comp_min=lo, comp_max=hi, comp_currency="USD", comp_currency_known=True,
                        comp_interval="year", comp_interval_known=True, comp_source="parsed")
            for name, (lo, hi) in pay.items()
        ])
        await s.commit()
    flt = OppFilters(track="employment", pay="floor", pay_min=100000.0)
    async with sm() as s:
        kept = (await s.execute(_base_stmt(flt, Opportunity.external_id))).scalars().all()
    assert set(kept) == {"one", "from", "enough"}
