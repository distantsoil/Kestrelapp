"""The top of the pay is known only when it is clear (hard rule 4). A role is set aside on pay only
when every figure that could be pay is at or below a top the posting calls pay. Invented text."""

from __future__ import annotations

import random

import pytest

from kestrel.ingest.base import RawPosting
from kestrel.ingest.comp import parse_comp
from kestrel.ingest.normalize import normalize_and_store
from kestrel.rules import helpers
from tests.test_pay_single_figure import _pay, _role


def _aside(text: str, floor: int = 120_000, track: str = "employment") -> bool:
    return helpers.comp_max_below(_role(text, track), floor)


@pytest.mark.parametrize("text, pay", [
    ("Senior Nurse, Boston: $140,000 - $170,000\nBase pay in Ohio: $90,000 - $110,000",
     (90000, 170000, "year")),
    ("Texas: $100,000 - $115,000 per year\nCalifornia: $150,000 - $180,000 per year",
     (100000, 180000, "year")),
    ("In New York City the range is $150,000 - $180,000. Base salary for remote staff is "
     "$100,000 - $115,000.", (100000, 180000, "year")),
    ("Zone 1: $150,000 - $180,000\nZone 2 pay: $100,000 - $115,000", (100000, 180000, "year")),
    ("Senior level: $130,000 - $160,000. Junior level salary: $70,000 - $90,000.",
     (70000, 160000, "year")),
    ("San Francisco: $150,000 - $180,000. Base pay in all other locations is $85,000 - $95,000.",
     (85000, 180000, "year")),
    ("NY/CA: $140,000 - $170,000\nOther locations pay: $80,000 - $95,000",
     (80000, 170000, "year")),
    ("Minimum salary: $110,000\nMaximum salary: $150,000", (110000, 150000, "year")),
    ("Salary minimum: $110,000\nSalary maximum: $150,000", (110000, 150000, "year")),
    ("Salary\nMinimum: $110,000\nMaximum: $150,000", (110000, 150000, "year")),
    ("Starting salary: $110,000\nMaximum: $150,000", (110000, 150000, "year")),
    ("Minimum salary $110,000. Maximum salary $150,000", (110000, 150000, "year")),
    ("| Minimum salary | $110,000 |\n| Maximum salary | $150,000 |", (110000, 150000, "year")),
    ("Salary: $70,000 (min) to $150,000 (max)", (70000, 150000, "year")),
    ("Salary: $110,000\n\nMaximum flexibility, remote work", (110000, 110000, "year")),
    ("Salary up to $90,000. The team in Reno may see $140,000.", None),
    ("Salary: $90,000 - $110,000. Some people here see $170,000.", (90000, None, "year")),
    ("Salary: $90,000 - $110,000. Some people here see 170k.", (90000, None, "year")),
    ("Salary: $90,000 - $110,000. Some people here see USD 170,000.", (90000, None, "year")),
    ("Salary: $90,000 - $110,000. Some people here see $90 an hour.", (90000, None, "year")),
    ("Salary: $90,000 - $110,000. Some people here see 140,000 - 170,000.",
     (90000, None, "year")),
    ("Salary: £70,000 - £90,000. In Ohio the salary is $140,000 - $170,000.",
     (70000, None, "year")),
    ("Equity Research, Boston: $140,000 - $170,000\nBase pay in Ohio: $90,000 - $110,000",
     (90000, None, "year")),
    ("Base pay in Ohio: $90,000 - $110,000. $140,000 - $170,000 at our Boston Fund Office",
     (90000, None, "year")),
    ("Base pay in Ohio: $90,000 - $110,000. Fund of $140,000 - $170,000.",
     (90000, 110000, "year")),
    ("Equity Research: $140,000 - $170,000\nBase pay in Ohio: $90,000 - $110,000",
     (90000, None, "year")),
    ("Ohio salary: $90,000 - $110,000. Boston salary: $90,000 - $110,000+",
     (90000, None, "year")),
    ("Salary: $90,000 - $110,000. In Leeds the salary is £80,000 - £95,000.",
     (90000, None, "year")),
    ("Insurance Underwriter: $60,000 - $70,000", (60000, 70000, "year")),
    ("$60,000 - $70,000 full benefits", (60000, 70000, "year")),
])
def test_the_pay_runs_from_the_lowest_to_the_highest_clear_figure(text, pay):
    assert _pay(text) == pay
    assert _aside(text) is bool(pay and pay[1] and pay[1] < 120_000 and pay[0] != pay[1])


@pytest.mark.parametrize("text", [
    "Ohio: $25 - $30 an hour.",
    "Competitive pay. Nights add $5 - $8 an hour.",
    "$5 - $8 an hour shift differential",
    "Pay is competitive, with up to $7 an hour extra for nights",
    "Shift differential up to $7/hour",
    "Parking is up to $12 an hour",
    "Overtime up to $45 an hour",
    "Bonus pay: $10,000 - $20,000",
    "Bonuses pay up to $20,000",
    "Bonuses paid quarterly, up to $20,000 per year.",
    "Sign-on bonus paid in two parts: up to $20,000. Salary depends on experience.",
    "Referral program pays up to $10,000",
    "Incentive pay of up to $20,000 a year",
    "Retention pay: $10,000 - $15,000",
    "Holiday pay up to $20,000",
    "Commission rate: $20,000 - $40,000",
    "Earn an extra $10,000 - $20,000 per year",
    "Fund size: $50,000 - $90,000",
    "$50,000 - $90,000 fund for new ideas",
    "Our fund writes checks of $25,000 - $75,000 to founders.",
    "Penalties of $10,000 - $25,000",
    "Homes from $20,000 - $50,000 a year",
    "Clients with income of $30,000 - $60,000 a year",
    "Budget: $50,000 - $90,000",
    "Competitive salary and up to $15,000 a year for housing",
    "Competitive salary plus up to $20,000 per year",
    "Great pay, up to $12,000 per year towards housing.",
    "We pay up to $10,000 per year toward your master's degree",
    "We will pay up to $12,000 of your moving costs",
    "We pay up to $10,000 for your visa",
    "Your salary could rise by up to $20,000 per year",
    "Salary increases of up to $20,000 per year",
    "Benefits\n$50,000 - $90,000",
    "Weekly pay, $70,000 - $90,000",
    "Monthly salary: $70,000 - $90,000",
    "Salary up to $90,000 or more",
])
def test_a_figure_the_posting_does_not_call_pay_is_never_shown(text):
    assert parse_comp(text) is None


@pytest.mark.parametrize("text", ["$100 - $200 a day for hotel", "Up to $200 a day for hotel"])
def test_a_leads_side_money_is_not_its_rate(text):
    assert parse_comp(text) is None
    assert _pay(text + ". Rate: $1,500 a day") == (1500, 1500, "day")


_OTHER = [
    "$10,000 sign-on bonus.", "Bonus up to $15,000.", "Bonus pay: $10,000 - $20,000.",
    "Bonuses paid quarterly, up to $20,000 per year.", "401(k) match up to $5,000 a year.",
    "Tuition up to $8,000 per year.", "Shift differential $5 - $8 an hour.",
    "Nights add $5 - $8 an hour.", "Overtime up to $45 an hour.", "Parking is up to $12 an hour.",
    "Fund of $60,000 - $90,000.", "Equity $20,000 - $60,000.", "Budget: $50,000 - $90,000.",
    "Fine of $10,000 - $25,000.", "We manage a fund of $1,000,000 - $3,000,000.",
]
_LABELS = ["Salary: ", "Base pay: ", "Compensation: ", "Salary range: ", "Base salary: ",
           "Annual salary: ", "The salary range is ", "Salary range\n", "This role pays "]
_TAILS = ["", " per year", "/yr", " a year", " annually", " DOE", " plus bonus"]


def _band(rnd: random.Random, lo: int, hi: int) -> str:
    low = rnd.randrange(lo, hi - 5_000, 1_000)
    return f"${low:,} - ${rnd.randrange(low + 4_000, hi, 1_000):,}"


def test_other_money_never_changes_the_pay_or_the_decision():
    rnd = random.Random(39664)  # noqa: S311 (a seeded test, not a secret)
    for _ in range(1_500):
        clear = rnd.choice(_LABELS) + _band(rnd, 45_000, 200_000) + rnd.choice(_TAILS) + "."
        parts = rnd.sample(_OTHER, rnd.randint(1, 3))
        parts.insert(rnd.randint(0, len(parts)), clear)
        text = rnd.choice([" ", "\n", "\n\n", "\n- "]).join(parts)
        assert _pay(text) == _pay(clear), text
        assert _aside(text) is _aside(clear), text


@pytest.mark.parametrize("text", [
    "The base salary range for this position is $70,000 to $90,000 per year.",
    "Pay range: $70,000.00 - $90,000.00/year",
    "Compensation Range: $70K - $90K",
    "The US base salary range for this full-time position is $70,000-$90,000 + bonus + equity.",
    "Pay Transparency: The pay range for this role is $70,000 - $90,000.",
    "Salary Range:$70,000-$90,000 annually",
    "The expected annual salary for this role is between $70,000 and $90,000.",
    "The anticipated salary range for candidates who will work in Boston is $70,000 - $90,000.",
    "Job Type: Full-time\nPay: $35.00 - $40.00 per hour\nExpected hours: 40 per week",
    "We offer a competitive salary of $70,000 to $90,000 based on experience.",
    "Hiring range: $70,000 - $90,000",
    "**Salary:** $70,000 - $90,000 per year\n\n**Benefits:** medical, dental, 401(k) match",
])
def test_the_ways_a_posting_states_its_pay_are_read(text):
    low, top, _interval = _pay(text)
    assert (low, top) in ((70000, 90000), (35, 40))
    assert _aside(text) is True


def test_figures_with_no_pay_word_and_no_period_are_not_pay():
    assert parse_comp("Min $70,000\nMax $90,000") is None
    assert _pay("Salary $150,000 and up to $30,000 bonus") == (150000, 150000, "year")


def test_a_clear_lower_top_is_still_set_aside():
    rnd = random.Random(39665)  # noqa: S311 (a seeded test, not a secret)
    for _ in range(500):
        text = rnd.choice(_LABELS) + _band(rnd, 45_000, 119_000) + rnd.choice(_TAILS) + "."
        assert _aside(text) is True, text


def test_another_places_higher_range_or_a_line_break_never_sets_a_kept_role_aside():
    rnd = random.Random(39666)  # noqa: S311 (a seeded test, not a secret)
    for _ in range(1_500):
        place = rnd.choice(["Ohio", "New York", "Boston, MA", "Zone 2", "Remote", "Team Osprey"])
        low = rnd.choice([*_LABELS, "Ohio: "]) + _band(rnd, 45_000, 110_000)
        high = f"{place}{rnd.choice([': ', ' pays ', ' salary: '])}{_band(rnd, 125_000, 200_000)}"
        pair = [low + rnd.choice(_TAILS), high + rnd.choice(_TAILS)]
        rnd.shuffle(pair)
        assert _aside(rnd.choice(["\n", ". ", "\n\n"]).join(pair)) is False, pair
        words = (rnd.choice(["Salary: ", "Pay: "]) + _band(rnd, 125_000, 200_000)
                 + " per year. Bonus up to $15,000.").split(" ")
        words.insert(rnd.randrange(len(words)), "\n")
        assert _aside(" ".join(words)) is False, words


async def test_an_up_to_figure_counts_as_pay_on_a_repeat_visit(sm):
    from tests.test_ingest_normalize import _source

    scores = {}
    async with sm() as session:
        source = await _source(session)
        for name, pay in (("up-to", "Salary up to $90,000"), ("band", "Salary $80,000 - $90,000"),
                          ("none", "Salary negotiable")):
            for body in ("Count the rivets.", "Count the rivets.", "Count the bolts."):
                raw = RawPosting(external_id=name, url=f"https://jobs.test/{name}",
                                 title=f"Rivet Counter {name}", org_name=f"Marlowe {name}",
                                 description_md=f"{body} {pay}")
                got = await normalize_and_store(session, raw, source=source)
                scores.setdefault(name, []).append(got.opportunity.ghost_score)
    assert scores["up-to"] == scores["band"]
    assert all(a < b for a, b in zip(scores["band"], scores["none"], strict=True))


_EXTRAS = [
    "On-call pay up to $15 an hour", "On call pay: $15 - $20 an hour",
    "ON-CALL PAY UP TO $65 AN HOUR", "Intern pay: $20 - $30 an hour",
    "INTERN PAY: $20 - $30 AN HOUR", "Interns: $42,000 - $50,000",
    "Pay for interns is $20 - $30 an hour", "Pay: $20 - $30 an hour for interns",
    "Trainee pay: $18 - $22 an hour", "Trainee salary: $40,000 - $48,000",
    "Hardship pay $28,000 - $57,000", "Hardship pay\n$28,000 - $57,000",
    "Deferred compensation up to $36,000", "Compensation: $36,000 in deferred pay",
]


@pytest.mark.parametrize("extra", _EXTRAS)
def test_an_extra_beside_the_salary_is_never_the_salary(extra):
    for alone in (extra, f"Competitive pay. {extra}.",
                  f"Join a team of 40.\n- {extra}\n- Full time."):
        assert parse_comp(alone) is None, alone
        assert _aside(alone) is False, alone
    for text in (f"Salary: $150,000 - $180,000 per year. {extra}.",
                 f"{extra}\nSalary: $150,000 - $180,000 per year"):
        assert _pay(text) == (150000, 180000, "year"), text


@pytest.mark.parametrize("text, pay", [
    ("Salary: $150,000 - $180,000 and hardship pay of $15,000 - $30,000", (150000, 180000, "year")),
    ("On-call pay of $15 an hour and base pay of $150,000 - $180,000", (150000, 180000, "year")),
    ("Pay: $60 - $70 an hour (on-call pay $15 an hour)", (60, 70, "hour")),
    ("On-call Nurse pay: $60 - $70 an hour", (60, 70, "hour")),
    ("Intern Coordinator: $60,000 - $70,000", (60000, 70000, "year")),
    ("Expected compensation is $112,000 - $149,000 + benefits\n\nHardship pay $30,000 - $36,000",
     (112000, 149000, "year")),
    ("On-call pay up to $37 an hour\n- Per diem pay: $60 - $90 a day\n- Health plan included.\n"
     "- Base pay: $116,000 - $126,000 per year", (116000, 126000, "year")),
    ("Interns: $65,000 - $93,000. Salary: $207k", (207000, 207000, "year")),
    ("On-call pay up to $65 an hour. Salary from $85,000 per year", (85000, None, "year")),
])
def test_real_pay_beside_an_extra_still_counts(text, pay):
    assert _pay(text) == pay


@pytest.mark.parametrize("text", [
    "In this internship you count rivets. Intern pay: $20 - $30 an hour",
    "This internship pays $20 - $30 an hour",
    "As a kiln trainee, you load the shelves.\nTrainee pay: $20 - $30 an hour",
    "We are hiring a rivet intern. Pay for interns is $20 - $30 an hour",
    "Rivet Counting Intern\nCount the rivets.\nIntern pay: $20 - $30 an hour",
])
def test_an_internships_own_posting_keeps_its_pay(text):
    assert _pay(text) == (20, 30, "hour")


@pytest.mark.parametrize("text", [
    "We are hiring an intern coordinator. Intern pay: $20 - $30 an hour",
    "You will mentor an intern. Intern pay: $20 - $30 an hour",
])
def test_a_role_that_works_with_interns_is_not_an_internship(text):
    assert parse_comp(text) is None
