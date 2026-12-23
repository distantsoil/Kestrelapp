"""Only pay stated in US dollars is compared with the person's floor (issue 319, D-SCORE-920).

The floor and target are US dollars, a year for a role and a day for a lead (D-UI-109). Pay in
another currency, pay whose currency was assumed or is unknown, and a lead's rate that is not
stated per day have no read: Tier 0 keeps them untagged (hard rule 4), the model's pay
blocker is never upheld for them, no screen shows a position or a pay sentence for them, the
Pipeline pay filter never hides them, and a role set aside before this fix says what was posted
instead of calling it "below" a dollar floor.
Kestrel converts no currency and no period. A role with no posted figure follows the same rule: the
model's own read of the pay has no stated currency, so it is never set against the floor. The
Role page's similar-roles numbers and the comp corpus range (Offers, negotiation, the MCP tool)
pool only observations whose currency was stated, and a day rate only when the day was stated;
the offer card holds an offer against the posted range only when the posting stated US dollars;
every pay line names the stored period; and the re-check after a profile save counts only the
roles it can release. Stated US dollar pay keeps its behavior. The scoring paths (the model's
prompts, the learned ranker, a stored pre_score and the priorities from it) are changed in their
own change, not here: the prompt's corpus summary keeps its pool, pinned below.
Invented data only; nothing reaches a network."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kestrel import paths
from kestrel.config import get_settings
from kestrel.db.models import CompObservation, Offer, Opportunity, Org, Pursuit, Source
from kestrel.ingest.base import RawPosting
from kestrel.ingest.comp import Comp
from kestrel.ingest.normalize import _comp_observation, _resolve_comp, attach_description
from kestrel.intelligence.comp import comp_range
from kestrel.negotiation.benchmark import benchmark_offer
from kestrel.pipeline import profile as profile_mod
from kestrel.pipeline import recheck, scoring
from kestrel.pipeline.context import comp_intel_count, comp_intel_stats, comp_intel_summary
from kestrel.pipeline.tier0 import evaluate_tier0, run_tier0_batch
from kestrel.rules import helpers, margin
from kestrel.web import calibrate_view as cv
from kestrel.web import fit
from kestrel.web import offers_view as ov
from kestrel.web import pipeline_view as pv
from kestrel.web import role_view as rv
from kestrel.web.pages.offers import _build_cards, _market_groups
from kestrel.web.pages.pursuits import _pay_line
from kestrel.web.queries import OppFilters, _base_stmt
from kestrel.web.quick_view import build_card
from kestrel.web.routes_learning import _card_ctx
from kestrel.web.routes_pages import _comp_line
from kestrel.web.settings_view import why_hidden

FLOOR, TARGET, RATE_FLOOR, RATE_TARGET = 65_000, 80_000, 600, 900
NO_READ = "Kestrel has no read on this pay."
PAY_SENTENCES = tuple(rv._PAY_SENTENCES.values()) + tuple(
    s.replace("The pay", "The rate") for s in rv._PAY_SENTENCES.values())


def _opp(**kw) -> SimpleNamespace:
    base = dict(
        track="employment", title="Operations Analyst", description_md="Reports.",
        comp_min=48_000.0, comp_max=60_000.0, comp_currency="GBP", comp_currency_known=True,
        comp_interval="year", comp_interval_known=True, comp_source="structured",
        stage_reason=None, date_posted=None, event_date=None, remote_type="remote",
        country="GB", state=None, city=None, location_raw="Remote", seen_count=1,
        ghost_score=0.1, url="https://example.invalid/job", trigger_data={"engagement_days": 40},
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _usd(**kw) -> SimpleNamespace:
    return _opp(**{"comp_currency": "USD", "country": "US", **kw})


def _lead(**kw) -> SimpleNamespace:
    base = dict(track="consulting", comp_min=40.0, comp_max=60.0, comp_currency="USD",
                comp_interval="hour", country="US")
    base.update(kw)
    return _opp(**base)


PROFILE = SimpleNamespace(
    employment_terms=SimpleNamespace(
        comp_floor_usd=FLOOR, comp_target_usd=TARGET, comp_floor_margin_pct=5,
        target_titles=[], anti_titles=[], seniority_floor=None,
    ),
    consulting_terms=SimpleNamespace(
        day_rate_floor=RATE_FLOOR, day_rate_target=RATE_TARGET, day_rate_floor_margin_pct=5,
    ),
    geo_rules=SimpleNamespace(remote_ok=True), requires_sponsorship=False, must_have=[],
    must_avoid=[],
)

# Every named case that has no read, employment and consulting.
NOT_COMPARABLE = [
    pytest.param(_opp(), id="gbp"),
    pytest.param(_opp(comp_currency="eur"), id="eur-lowercase"),
    pytest.param(_usd(comp_currency_known=False), id="assumed-usd"),
    pytest.param(_opp(comp_currency=None, comp_currency_known=None), id="null-currency"),
    pytest.param(_usd(comp_currency_known=None), id="unrecorded-usd"),
    pytest.param(_lead(), id="lead-usd-hour"),
    pytest.param(_lead(comp_interval="week", comp_min=400.0, comp_max=500.0), id="lead-week"),
    pytest.param(_lead(comp_interval="month", comp_min=400.0, comp_max=500.0), id="lead-month"),
    pytest.param(_lead(comp_interval="year", comp_interval_known=False, comp_min=300.0,
                       comp_max=500.0), id="lead-no-period"),
    pytest.param(_lead(comp_interval=None, comp_min=300.0, comp_max=500.0), id="lead-null-period"),
    pytest.param(_lead(comp_interval="day", comp_currency="GBP", comp_min=400.0,
                       comp_max=500.0), id="lead-gbp-day"),
    pytest.param(_lead(comp_interval="day", comp_currency_known=False, comp_min=400.0,
                       comp_max=500.0), id="lead-assumed-usd-day"),
    pytest.param(_lead(comp_interval="day", comp_interval_known=False, comp_min=400.0,
                       comp_max=500.0), id="lead-usd-assumed-day"),
    pytest.param(_opp(comp_min=None, comp_max=None, comp_currency=None, comp_currency_known=None,
                      comp_interval=None, comp_interval_known=None, comp_source="none"),
                 id="no-pay-posted"),
    pytest.param(_lead(comp_min=None, comp_max=None, comp_currency=None, comp_currency_known=None,
                       comp_interval=None, comp_interval_known=None, comp_source="none"),
                 id="lead-no-pay-posted"),
]


_STATS = {"n": 7, "lo": 60_000.0, "hi": 100_000.0, "median": 80_000.0, "p25": 70_000.0,
          "p75": 90_000.0, "scope": "all geographies"}


def _ev(vs: str, consulting: bool = False) -> dict:
    return {"blocks": {("d_economics" if consulting else "d_comp"): {"vs_floor": vs}}}


def _tier0(opp):
    return evaluate_tier0(
        opp=opp, org=SimpleNamespace(sector=None, ownership=None, size_band=None, signals=[]),
        profile=PROFILE, source=SimpleNamespace(kind="greenhouse"), settings=get_settings(),
        filters=helpers.load_filters(str(paths.config_file("filters.yml"))), track=opp.track,
    )


# ------------------------------------------------------------------------- the owning function
@pytest.mark.parametrize("opp", NOT_COMPARABLE)
def test_pay_with_no_read_is_not_comparable(opp):
    assert margin.floor_comparable(opp) is False
    assert margin.posted_comp_max(opp) is None


@pytest.mark.parametrize("opp", [
    pytest.param(_usd(), id="stated-usd"),
    pytest.param(_usd(comp_currency="usd"), id="stated-usd-lowercase"),
    pytest.param(_lead(comp_interval="day", comp_min=500.0, comp_max=700.0), id="lead-usd-day"),
])
def test_only_stated_dollar_pay_is_comparable(opp):
    assert margin.floor_comparable(opp) is True


@pytest.mark.parametrize("country, period, known", [
    ("US", " a year", True), (None, " a year", False), ("GB", " a year", False), ("US", "", True),
])
def test_a_bare_dollar_sign_is_stated_dollars_only_in_a_us_posting(country, period, known):
    """A role's period is a year at ingest; one the posting did not state ("", or "a year", which
    the parser does not read) is still compared for a role (D-SCORE-920), never for a lead."""
    raw = RawPosting(title="Operations Analyst",
                     description_md=f"Pay: $50,000 - $60,000{period}.")
    comp, _source = _resolve_comp(raw, raw.description_md, "employment", country)
    opp = _usd(comp_min=comp.min, comp_max=comp.max, comp_currency=comp.currency,
               comp_currency_known=comp.currency_known, comp_interval=comp.interval,
               comp_interval_known=comp.interval_known, country=country)
    assert (comp.currency, comp.currency_known, comp.interval_known) == ("USD", known, False)
    assert margin.floor_comparable(opp) is known
    assert _tier0(opp).passed is not known  # $60,000 against a $65,000 floor


def test_a_board_that_sends_no_currency_is_assumed_dollars_and_not_compared():
    raw = RawPosting(title="Operations Analyst", comp_min=50_000.0, comp_max=60_000.0,
                     comp_currency="USD", comp_interval="year", comp_currency_assumed=True)
    comp, _source = _resolve_comp(raw, None, "employment", "US")
    assert comp.currency_known is False
    assert _tier0(_usd(comp_currency_known=comp.currency_known)).passed


# ------------------------------------------------------------------------------------ Tier 0
@pytest.mark.parametrize("opp", NOT_COMPARABLE)
def test_tier0_keeps_pay_with_no_read_untagged(opp):
    result = _tier0(opp)
    assert result.passed and result.tags == []
    assert "near_floor" not in result.soft_hits and "comp_above_target" not in result.soft_hits


def test_tier0_never_counts_pay_in_another_currency_above_target():
    result = _tier0(_opp(comp_min=95_000.0, comp_max=120_000.0))
    assert result.passed and "comp_above_target" not in result.soft_hits
    assert helpers.comp_max_at_least(_opp(comp_max=120_000.0), TARGET) is False


def test_tier0_still_rejects_tags_and_rewards_stated_dollars():
    rejected = _tier0(_usd(comp_max=60_000.0))
    assert not rejected.passed and rejected.fired_rule == "comp_floor"
    near = _tier0(_usd(comp_max=63_000.0))
    assert near.passed and near.tags == ["Below your minimum"]
    assert "comp_above_target" in _tier0(_usd(comp_max=90_000.0)).soft_hits
    lead = _tier0(_lead(comp_interval="day", comp_min=400.0, comp_max=500.0))
    assert not lead.passed and lead.fired_rule == "rate_floor"


# ---------------------------------------------------------------- the model's pay blocker check
def _check(opp) -> tuple[str, str]:
    (b,) = scoring.check_blockers(
        [{"kind": "rate" if opp.track == "consulting" else "comp", "detail": "Invented."}],
        track=opp.track, opp=opp, profile=PROFILE, work_auth_signal=None,
        requires_sponsorship=False)
    return b["check"], b["check_reason"]


@pytest.mark.parametrize("opp", NOT_COMPARABLE)
def test_a_model_pay_blocker_is_never_upheld_on_pay_with_no_read(opp):
    assert _check(opp)[0] != scoring.UPHELD


@pytest.mark.parametrize("interval", ["hour", "week", "month"])
def test_a_lead_rate_posted_per_hour_week_or_month_is_not_compared(interval):
    assert _check(_lead(comp_interval=interval, comp_min=10.0, comp_max=20.0)) == (
        scoring.NEEDS_CONFIRMING, "not_day_rate")


def test_a_lead_rate_with_no_period_is_unknown():
    assert _check(_lead(comp_interval="year", comp_interval_known=False)) == (
        scoring.NEEDS_CONFIRMING, "no_interval")
    assert _check(_lead(comp_interval=None)) == (scoring.NEEDS_CONFIRMING, "no_interval")


def test_an_assumed_day_rate_is_not_compared():
    """The reviewer's case: a day the board did not state is a guess, so the floor is not set
    against it, in Tier 0 or in the claim check (KF-039)."""
    lead = _lead(comp_interval="day", comp_interval_known=False, comp_min=400.0, comp_max=500.0)
    assert margin.floor_comparable(lead) is False
    assert _tier0(lead).passed and _tier0(lead).tags == []
    assert _check(lead) == (scoring.NEEDS_CONFIRMING, "no_interval")


def test_a_dollar_day_rate_below_the_floor_is_still_upheld():
    assert _check(_lead(comp_interval="day", comp_min=400.0, comp_max=500.0)) == (
        scoring.UPHELD, "band_below_floor")
    assert _check(_usd(comp_min=40_000.0, comp_max=50_000.0)) == (
        scoring.UPHELD, "band_below_floor")


def test_the_claim_check_reads_the_currency_as_the_owning_rule_does():
    """r8, sweep P9 in the change 2 spec: a "stated" currency with no code recorded is never read
    as dollars, and a stated lower-case "usd" is dollars, in the claim check as in
    floor_comparable (KF-038)."""
    no_code = _usd(comp_currency=None, comp_min=40_000.0, comp_max=50_000.0)
    assert margin.floor_comparable(no_code) is False
    assert _check(no_code) == (scoring.NEEDS_CONFIRMING, "currency_unknown")
    lower = _usd(comp_currency="usd", comp_min=40_000.0, comp_max=50_000.0)
    assert margin.floor_comparable(lower) is True
    assert _check(lower) == (scoring.UPHELD, "band_below_floor")


def test_the_new_check_reason_has_words():
    assert fit._CHECK_REASONS["not_day_rate"] == (
        "the rate is not posted per day, so Kestrel did not compare it with your day rate")


# ------------------------------------------------------------------------- Pay box and band
def _tagged(opp) -> SimpleNamespace:
    """A copy of `opp` that Tier 0 tagged near the floor before this fix."""
    return SimpleNamespace(**{**vars(opp), "stage_reason": "soft: near_floor"})


@pytest.mark.parametrize("opp, text", [
    (_opp(), "\u00a348,000 to \u00a360,000"),
    (_opp(comp_currency="EUR"), "\u20ac48,000 to \u20ac60,000"),
    (_opp(comp_currency="CHF"), "CHF 48,000 to CHF 60,000"),
    (_usd(comp_currency_known=False), "$48,000 to $60,000"),
    (_lead(), "$40 to $60 an hour"),
    (_lead(comp_interval="week", comp_min=400.0, comp_max=500.0), "$400 to $500 a week"),
    (_lead(comp_interval="month", comp_min=400.0, comp_max=500.0), "$400 to $500 a month"),
    (_lead(comp_interval="day", comp_currency="GBP", comp_min=400.0, comp_max=500.0),
     "\u00a3400 to \u00a3500 a day"),
    (_lead(comp_interval="day", comp_interval_known=False, comp_min=400.0, comp_max=500.0),
     "$400 to $500 a day"),
])
def test_the_pay_box_shows_the_posted_pay_and_no_read(opp, text):
    # An old "near_floor" tag is stored, so the no-tag clause below could fail (review, r5).
    opp = _tagged(opp)
    box = pv.pay_box(opp, _ev("below_floor", opp.track == "consulting"))
    assert box["text"] == text
    assert box["pos"] is None and box["note"] == NO_READ and "near_floor" not in box


_NO_FIGURE = dict(comp_min=None, comp_max=None, comp_currency=None, comp_currency_known=None,
                  comp_interval=None, comp_interval_known=None, comp_source="none")


@pytest.mark.parametrize("vs", ["above_target", "above_floor", "at_floor", "below_floor"])
def test_the_models_own_read_of_pay_with_no_posted_figure_has_no_position(vs):
    """No posted figure: the model's d_comp.stated is shown as written, but its currency was
    never stated to Kestrel, so it is never set against the floor (owner, 2026-12-07)."""
    opp = _opp(**_NO_FIGURE)
    ev = {"blocks": {"d_comp": {"vs_floor": vs, "stated": "$150,000 a year"}}}
    box = pv.pay_box(opp, ev)
    assert (box["text"], box["pos"], box["note"]) == ("$150,000 a year", None, NO_READ)
    band = rv.pay_band(opp, ev, dict(_STATS), 7, float(FLOOR), float(TARGET))
    assert band["note"] == NO_READ and band["tone"] == ""
    assert band["band"]["marker"] is None and band["band"]["bracket"] is not None
    bare = pv.pay_box(opp, _ev(vs))
    assert (bare["text"], bare["pos"], bare["note"]) == (
        "Pay not listed", None, "No pay posted. Kestrel kept it.")
    lead = pv.pay_box(_lead(**_NO_FIGURE), _ev(vs, True))
    assert (lead["text"], lead["pos"], lead["note"]) == (
        "Pay not listed", None, "No pay posted. Kestrel kept it.")


def test_a_pay_blocker_on_a_role_with_no_posted_figure_still_needs_confirming():
    assert _check(_opp(**_NO_FIGURE)) == (scoring.NEEDS_CONFIRMING, "no_band")
    assert _check(_lead(**_NO_FIGURE)) == (scoring.NEEDS_CONFIRMING, "no_band")


def test_an_old_near_floor_tag_is_shown_only_on_stated_dollars():
    assert pv.near_floor(_opp(stage_reason="soft: near_floor")) is False
    assert pv.near_floor(_usd(comp_currency_known=False, stage_reason="soft: near_floor")) is False
    assert pv.near_floor(_usd(stage_reason="soft: near_floor")) is True
    day = dict(comp_interval="day", comp_min=550.0, comp_max=590.0, stage_reason="soft: near_floor")
    assert pv.near_floor(_lead(**day)) is True
    assert pv.near_floor(_lead(**{**day, "comp_interval_known": False})) is False
    assert pv.near_floor(_lead(**{**day, "comp_currency": "GBP"})) is False
    assert pv.near_floor(_lead(**{**day, "comp_interval": "hour"})) is False


@pytest.mark.parametrize("opp", [_opp(), _usd(comp_currency_known=False)])
def test_the_pay_band_has_no_marker_but_keeps_the_dollar_bracket(opp):
    opp = _tagged(opp)  # the stored tag makes the near_floor clause able to fail (review, r5)
    band = rv.pay_band(opp, _ev("below_floor"), dict(_STATS), 7, float(FLOOR), float(TARGET))
    assert band["note"] == NO_READ and band["tone"] == "" and band["near_floor"] is False
    assert band["band"]["marker"] is None and band["band"]["bracket"] is not None
    assert band["similar"]["text"] == "Most similar roles pay $70,000 to $90,000 (7 roles)."


def test_the_pay_band_has_no_marker_for_a_lead_rate_per_hour():
    band = rv.pay_band(_lead(), _ev("below_floor", True), None, 0, float(RATE_FLOOR),
                       float(RATE_TARGET))
    assert band["note"] == NO_READ and band["tone"] == ""
    assert band["band"]["marker"] is None


def test_stated_dollar_pay_keeps_its_marker_note_tone_and_sentences():
    usd = _usd(comp_min=70_000.0, comp_max=90_000.0)
    box = pv.pay_box(usd, _ev("above_floor"))
    assert (box["pos"], box["note"]) == (58, "Above your minimum")
    band = rv.pay_band(usd, _ev("above_floor"), dict(_STATS), 7, float(FLOOR), float(TARGET))
    assert band["tone"] == "good" and band["band"]["marker"] is not None
    card = rv.read_card(usd, _ev("above_floor"), "good fit")
    assert card is not None and "The pay is above your minimum." in card["text"]
    assert "The pay is below your minimum." in rv._weak_reasons(_usd(), _ev("below_floor"))
    lead = _lead(comp_interval="day", comp_min=400.0, comp_max=500.0)
    assert "The rate is below your minimum." in rv._weak_reasons(lead, _ev("below_floor", True))


# --------------------------------------------------------------------------------- sentences
@pytest.mark.parametrize("opp", NOT_COMPARABLE)
def test_no_pay_or_rate_sentence_comes_from_the_model_for_pay_with_no_read(opp):
    consulting = opp.track == "consulting"
    for vs in ("above_target", "above_floor", "at_floor", "below_floor"):
        card = rv.read_card(opp, _ev(vs, consulting), "good fit")
        text = card["text"] if card else ""
        weak = " ".join(rv._weak_reasons(opp, _ev(vs, consulting)))
        assert not any(s in text or s in weak for s in PAY_SENTENCES)


# ---------------------------------------------------------- a role set aside before this fix
def _why(opp, rule: str) -> str:
    return fit.explain_rule(f"blocker:{rule}: Comp ceiling below floor", opp=opp,
                            profile=PROFILE).sentence


@pytest.mark.parametrize("opp, rule, sentence", [
    (_opp(), "comp_floor",
     "Set aside by your pay rule: the posted pay is \u00a348,000 to \u00a360,000, which Kestrel "
     "cannot compare with your floor of $65,000. Change it in Profile > Employment."),
    (_usd(comp_currency_known=False), "comp_floor",
     "Set aside by your pay rule: the posted pay is $48,000 to $60,000, which Kestrel cannot "
     "compare with your floor of $65,000. Change it in Profile > Employment."),
    (_lead(), "rate_floor",
     "Set aside by your rate rule: the posted rate is $40 to $60 an hour, which Kestrel cannot "
     "compare with your day rate floor of $600. Change it in Profile > Consulting."),
    (_lead(comp_interval="day", comp_currency="GBP", comp_min=400.0, comp_max=500.0),
     "rate_floor",
     "Set aside by your rate rule: the posted rate is \u00a3400 to \u00a3500 a day, which Kestrel "
     "cannot compare with your day rate floor of $600. Change it in Profile > Consulting."),
])
def test_an_old_rejection_says_what_was_posted_and_never_below(opp, rule, sentence):
    assert _why(opp, rule) == sentence


_NO_FLOOR = SimpleNamespace(
    employment_terms=SimpleNamespace(comp_floor_usd=None),
    consulting_terms=SimpleNamespace(day_rate_floor=None),
)
_GENERIC = {
    "comp_floor": "Set aside by your pay rule. Change it in Profile > Employment.",
    "rate_floor": "Set aside by your rate rule. Change it in Profile > Consulting.",
}


@pytest.mark.parametrize("profile", [
    _NO_FLOOR,
    {"employment_terms": {"comp_floor_usd": None}, "consulting_terms": {"day_rate_floor": None}},
    None,
], ids=["floor-unset", "floor-unset-dict", "no-profile"])
@pytest.mark.parametrize("opp, rule", [
    (_opp(), "comp_floor"),
    (_usd(comp_currency_known=False), "comp_floor"),
    (_lead(), "rate_floor"),
    (_lead(comp_interval="day", comp_currency="GBP", comp_min=400.0, comp_max=500.0),
     "rate_floor"),
])
def test_an_old_rejection_with_no_floor_or_no_profile_is_never_called_below(opp, rule, profile):
    """D-SCORE-920 (review r1 blocker): pay Kestrel cannot compare is never described as below a
    floor, whether the floor is unset or the profile did not load; the generic sentence stands."""
    why = fit.explain_rule(f"blocker:{rule}: Comp ceiling below floor", opp=opp,
                           profile=profile).sentence
    assert "below" not in why
    assert why == _GENERIC[rule]


def test_a_dollar_rejection_keeps_its_sentence():
    assert _why(_usd(), "comp_floor") == (
        "Set aside by your pay rule: the top of the posted pay is $60,000, below your floor of "
        "$65,000. Change it in Profile > Employment.")
    assert _why(_lead(comp_interval="day", comp_min=400.0, comp_max=500.0), "rate_floor") == (
        "Set aside by your rate rule: the top of the posted rate is $500, below your day rate "
        "floor of $600. Change it in Profile > Consulting.")


def test_an_old_estimate_rejection_keeps_the_base_sentence():
    """Owner item 12, "C, leave them": a role set aside before #66 on a job-board estimate that is
    not stated US dollars keeps the base's sentence, "$" and "below" included (D-SCORE-920
    exception). Preserved behavior: green at the base and after."""
    for opp in (_opp(comp_source="inferred"),
                _usd(comp_source="inferred", comp_currency_known=False)):
        assert _why(opp, "comp_floor") == (
            "Set aside by your pay rule: the job board's pay estimate tops out at $60,000, below "
            "your floor of $65,000. An estimate is not posted pay. Change it in Profile > "
            "Employment.")
    lead = _lead(comp_interval="day", comp_currency="GBP", comp_min=400.0, comp_max=500.0,
                 comp_source="inferred")
    assert _why(lead, "rate_floor") == (
        "Set aside by your rate rule: the job board's rate estimate tops out at $500, below your "
        "day rate floor of $600. An estimate is not a posted rate. Change it in Profile > "
        "Consulting.")


def test_the_set_aside_list_names_the_posted_pay_in_its_own_currency():
    settings = get_settings()
    assert why_hidden("employment", "pay", _opp(), None, settings) == (
        "Pay posted as \u00a348,000 to \u00a360,000")
    assert why_hidden("consulting", "rate", _lead(), None, settings) == (
        "Rate posted as $40 to $60 an hour")
    assert why_hidden("employment", "pay", _usd(), None, settings) == (
        "Pay posted as $48,000 to $60,000")


async def test_a_role_already_set_aside_stays_as_stored(sm):
    """No automatic re-run: the Tier 0 sweep takes only `new` roles, so a role rejected before
    this fix keeps its stage and stored reason (owner, 2026-12-07)."""
    reason = "blocker:comp_floor: Comp ceiling below floor"
    async with sm() as s:
        o = Opportunity(track="employment", opp_type="job_posting", title="Operations Analyst",
                        comp_min=48_000, comp_max=60_000, comp_currency="GBP",
                        comp_currency_known=True, comp_interval="year", comp_source="structured",
                        remote_type="remote", country="GB", seen_count=1, ghost_score=0.1,
                        stage="t0_reject", stage_reason=reason, description_md="Reports.")
        s.add(o)
        await s.commit()
        oid = o.id
    await run_tier0_batch(sm, settings=get_settings())
    async with sm() as s:
        o = await s.get(Opportunity, oid)
        assert (o.stage, o.stage_reason) == ("t0_reject", reason)


@pytest.mark.usefixtures("example_operator_profile")
async def test_a_later_profile_save_leaves_an_old_pay_rejection_alone(sm, monkeypatch):
    """The re-check after a profile save (D-RULES-RECHECK) never releases a role a pay rule set
    aside on pay with no read, and does not count it as one it will look at; it still releases a
    role whose own rule no longer applies."""
    state = {"floor": "director"}
    real = profile_mod._load_yaml

    def load() -> dict:
        data = real()
        terms = dict(data["employment"]["employment_terms"])
        terms.update(seniority_floor=state["floor"], comp_floor_usd=190_000)
        data["employment"] = {**data["employment"], "employment_terms": terms}
        return data

    monkeypatch.setattr(profile_mod, "_load_yaml", load)
    monkeypatch.setattr(recheck, "_load_yaml", load)
    pay = "blocker:comp_floor: Comp ceiling below floor"
    async with sm() as s:
        src = Source(track="employment", kind="greenhouse", name="b", enabled=True)
        s.add(src)
        await s.flush()
        kw = dict(source_id=src.id, track="employment", opp_type="job_posting",
                  remote_type="remote", seen_count=1, ghost_score=0.1, country="US",
                  comp_interval="year", comp_source="structured", stage="t0_reject")
        gbp = Opportunity(title="Director of Operations", external_id="gbp", comp_min=40_000,
                          comp_max=50_000, comp_currency="GBP", comp_currency_known=True,
                          stage_reason=pay, **kw)
        guess = Opportunity(title="Director of Operations", external_id="guess",
                            comp_min=40_000, comp_max=50_000, comp_currency="USD",
                            comp_currency_known=False, stage_reason=pay, **kw)
        nocur = Opportunity(title="Director of Operations", external_id="nocur",
                            comp_min=40_000, comp_max=50_000, comp_currency=None,
                            comp_currency_known=None, stage_reason=pay, **kw)
        junior = Opportunity(title="Support Engineer", external_id="junior",
                             stage_reason="blocker:seniority_floor: low", **kw)
        s.add_all([gbp, guess, nocur, junior])
        await s.commit()
        ids = {"gbp": gbp.id, "guess": guess.id, "nocur": nocur.id, "junior": junior.id}
    async with sm() as s:
        assert await recheck.eligible_count(s, "employment") == 1
    await recheck.queue_after_save(sm, "employment")
    state["floor"] = ""
    assert await recheck.queue_after_save(sm, "employment") == 1
    assert await recheck.drain(sm, settings=get_settings()) == {"seen": 1, "released": 1}
    async with sm() as s:
        for name in ("gbp", "guess", "nocur"):
            o = await s.get(Opportunity, ids[name])
            assert (o.stage, o.stage_reason) == ("t0_reject", pay)
        assert (await s.get(Opportunity, ids["junior"])).stage == "new"


@pytest.mark.usefixtures("example_operator_profile")
async def test_a_later_profile_save_leaves_an_old_rate_rejection_alone(sm, monkeypatch):
    """The lead's twin of the role test above: the re-check releases a lead set aside on a rate
    it could read, and leaves every lead set aside on a rate it could not read, uncounted."""
    state = {"floor": 5_000}
    real = profile_mod._load_yaml

    def load() -> dict:
        data = real()
        terms = dict(data["consulting"]["consulting_terms"])
        terms.update(day_rate_floor=state["floor"])
        data["consulting"] = {**data["consulting"], "consulting_terms": terms}
        return data

    monkeypatch.setattr(profile_mod, "_load_yaml", load)
    monkeypatch.setattr(recheck, "_load_yaml", load)
    rate = "blocker:rate_floor: Comp ceiling below floor"
    async with sm() as s:
        src = Source(track="consulting", kind="greenhouse", name="b", enabled=True)
        s.add(src)
        await s.flush()
        kw = dict(source_id=src.id, track="consulting", opp_type="contract_posting",
                  remote_type="remote", seen_count=1, ghost_score=0.1, country="US",
                  title="Fractional Operations Lead", comp_source="structured",
                  stage="t0_reject", stage_reason=rate, comp_min=400.0, comp_max=500.0)
        rows = {
            "stated": dict(comp_currency="USD", comp_currency_known=True, comp_interval="day",
                           comp_interval_known=True),
            "gbp-day": dict(comp_currency="GBP", comp_currency_known=True, comp_interval="day",
                            comp_interval_known=True),
            "usd-hour": dict(comp_currency="USD", comp_currency_known=True,
                             comp_interval="hour", comp_interval_known=True),
            "usd-assumed-day": dict(comp_currency="USD", comp_currency_known=True,
                                    comp_interval="day", comp_interval_known=False),
            "assumed-usd-day": dict(comp_currency="USD", comp_currency_known=False,
                                    comp_interval="day", comp_interval_known=True),
            "null-currency": dict(comp_currency=None, comp_currency_known=None,
                                  comp_interval="day", comp_interval_known=True),
        }
        made = {n: Opportunity(external_id=n, **{**kw, **v}) for n, v in rows.items()}
        s.add_all(made.values())
        await s.commit()
        ids = {n: o.id for n, o in made.items()}
    async with sm() as s:
        assert await recheck.eligible_count(s, "consulting") == 1
    await recheck.queue_after_save(sm, "consulting")
    state["floor"] = 100
    assert await recheck.queue_after_save(sm, "consulting") == 1
    assert await recheck.drain(sm, settings=get_settings()) == {"seen": 1, "released": 1}
    async with sm() as s:
        assert (await s.get(Opportunity, ids["stated"])).stage == "new"
        for name in set(ids) - {"stated"}:
            o = await s.get(Opportunity, ids[name])
            assert (o.stage, o.stage_reason) == ("t0_reject", rate), name


@pytest.mark.usefixtures("example_operator_profile")
async def test_a_save_with_only_kept_pay_rejections_queues_no_recheck(sm):
    """Nothing the re-check could release: the save says nothing about a re-check."""
    async with sm() as s:
        s.add(Opportunity(track="employment", opp_type="job_posting", title="Analyst",
                          external_id="gbp-only", comp_min=40_000, comp_max=50_000,
                          comp_currency="GBP", comp_currency_known=True, comp_interval="year",
                          comp_source="structured", remote_type="remote", seen_count=1,
                          ghost_score=0.1, stage="t0_reject",
                          stage_reason="blocker:comp_floor: Comp ceiling below floor"))
        await s.commit()
    assert await recheck.queue_after_save(sm, "employment") == 0


_FIGURE = dict(comp_min=400.0, comp_max=500.0, comp_currency="USD", comp_currency_known=True,
               comp_interval_known=True)


def _set_aside(track: str, name: str, **kw) -> Opportunity:
    rule = "rate_floor" if track == "consulting" else "comp_floor"
    base = dict(
        track=track, title="Operations Analyst", external_id=name, remote_type="remote",
        opp_type="contract_posting" if track == "consulting" else "job_posting", seen_count=1,
        ghost_score=0.1, comp_source="structured", stage="t0_reject",
        stage_reason=f"blocker:{rule}: Comp ceiling below floor",
        **_FIGURE, comp_interval="day" if track == "consulting" else "year",
    )
    base.update(kw)
    return Opportunity(**base)


@pytest.mark.parametrize("track, kw", [
    pytest.param("employment", dict(comp_currency="GBP"), id="gbp"),
    pytest.param("employment", dict(comp_currency_known=False), id="assumed-usd"),
    pytest.param("employment", dict(comp_currency=None, comp_currency_known=None),
                 id="null-currency"),
    pytest.param("employment", dict(_NO_FIGURE), id="no-figure"),
    pytest.param("consulting", dict(comp_interval_known=False), id="lead-assumed-day"),
    pytest.param("consulting", dict(comp_interval="hour"), id="lead-hour"),
    pytest.param("consulting", dict(comp_interval="week"), id="lead-week"),
    pytest.param("consulting", dict(comp_currency=None, comp_currency_known=None),
                 id="lead-null-currency"),
    pytest.param("consulting", dict(_NO_FIGURE), id="lead-no-figure"),
])
async def test_the_recheck_count_leaves_out_a_role_kept_on_pay_with_no_read(sm, track, kw):
    """The N in "Kestrel will re-check N roles the rules set aside." counts the stated dollar
    rejection beside it and never the one kept on pay with no read (owner, 2026-12-07)."""
    async with sm() as s:
        s.add_all([_set_aside(track, "stated"), _set_aside(track, "kept", **kw)])
        await s.commit()
    async with sm() as s:
        assert await recheck.eligible_count(s, track) == 1


# ------------------------------------------------------------------ the Pipeline pay filter
_ROW = ("track", "title", "comp_min", "comp_max", "comp_currency", "comp_currency_known",
        "comp_interval", "comp_interval_known", "comp_source", "remote_type", "country")
_COMPARABLE = [
    pytest.param(_usd(), id="stated-usd"),
    pytest.param(_usd(comp_currency="usd"), id="stated-usd-lowercase"),
    pytest.param(_usd(comp_min=60_000.0, comp_max=70_000.0), id="stated-usd-70k"),
    pytest.param(_lead(comp_interval="day", comp_min=400.0, comp_max=500.0), id="lead-usd-day"),
    pytest.param(_lead(comp_interval="day", comp_min=600.0, comp_max=700.0),
                 id="lead-usd-day-700"),
    # A role's year is compared whether or not the posting wrote the period (owner item 9,
    # "salaries still assumed yearly"): a filter that asked a role for `comp_interval_known`
    # would keep both of these, and must fail.
    pytest.param(_usd(comp_interval_known=False), id="stated-usd-assumed-year"),
    pytest.param(_usd(comp_interval=None, comp_interval_known=None), id="stated-usd-null-period"),
]


@pytest.mark.parametrize("track, which, pay_min, hidden", [
    ("employment", "floor", FLOOR, {"stated-usd", "stated-usd-lowercase",
                                    "stated-usd-assumed-year", "stated-usd-null-period"}),
    ("employment", "target", TARGET, {"stated-usd", "stated-usd-lowercase", "stated-usd-70k",
                                      "stated-usd-assumed-year", "stated-usd-null-period"}),
    ("consulting", "floor", RATE_FLOOR, {"lead-usd-day"}),
    ("consulting", "target", RATE_TARGET, {"lead-usd-day", "lead-usd-day-700"}),
])
async def test_the_pipeline_pay_filter_hides_only_stated_dollars_under_the_number(
        sm, track, which, pay_min, hidden):
    """The Pipeline's Pay filter ("At or above my minimum" or "my target", queries._apply_filters)
    sets the floor or target against stated dollars only, by the same rule as
    margin.floor_comparable: every named case with no read is kept, as a role with no posted
    pay is (review r4 blocker; owner, 2026-12-07: "only compare pay stated in dollars")."""
    cases = [p for p in NOT_COMPARABLE + _COMPARABLE if p.values[0].track == track]
    async with sm() as s:
        s.add_all([
            Opportunity(external_id=p.id, stage="t2_done", seen_count=1, ghost_score=0.1,
                        opp_type="contract_posting" if track == "consulting" else "job_posting",
                        **{k: getattr(p.values[0], k) for k in _ROW})
            for p in cases
        ])
        await s.commit()
    flt = OppFilters(track=track, pay=which, pay_min=float(pay_min))
    async with sm() as s:
        kept = set((await s.execute(_base_stmt(flt, Opportunity.external_id))).scalars().all())
    assert {p.id for p in cases} - kept == hidden
    for p in cases:  # the filter and the owning function agree on every case
        opp = p.values[0]
        assert (p.id in kept) is (not margin.floor_comparable(opp) or opp.comp_max >= pay_min)



# ------------------------------------------- the similar-roles numbers and the comp corpus range
def _obs(title: str, mids: list[float], currency: str | None, interval: str | None,
         known: bool | None = True, interval_known: bool | None = True):
    return [CompObservation(normalized_title=title, geo_bucket="unknown", min=m - 5_000,
                            max=m + 5_000, currency=currency, interval=interval,
                            currency_known=known, interval_known=interval_known,
                            source="structured") for m in mids]


async def _seed_mixed(sm) -> None:
    t = "operations analyst"
    async with sm() as s:
        s.add_all(_obs(t, [70_000, 75_000, 80_000, 85_000, 90_000], "USD", "year"))
        s.add_all(_obs(t, [40_000, 42_000, 44_000, 46_000, 48_000], "GBP", "year"))
        s.add_all(_obs(t, [600, 650, 700, 750, 800], "USD", "day"))
        s.add_all(_obs(t, [60_000, 61_000], None, "year"))  # currency unknown
        # Dollars assumed, not stated, and a row from before the record existed: left out.
        s.add_all(_obs(t, [20_000, 21_000, 22_000, 23_000, 24_000], "USD", "year", known=False))
        s.add_all(_obs(t, [200_000, 210_000, 220_000, 230_000, 240_000], "USD", "year",
                       known=None))
        s.add_all(_obs(t, [100, 110, 120, 130, 140], "USD", "day", known=False))
        # Stated dollars a day the board did not state, and a day with no record: left out.
        s.add_all(_obs(t, [1_000, 1_100, 1_200, 1_300, 1_400], "USD", "day",
                       interval_known=False))
        s.add_all(_obs(t, [2_000, 2_100], "USD", "day", interval_known=None))
        await s.commit()


async def test_the_similar_roles_numbers_pool_only_dollars_a_year_for_a_role(sm):
    """The Role page bracket and its "Too few (n)" count (pages/role.py)."""
    await _seed_mixed(sm)
    opp = SimpleNamespace(title="Operations Analyst", track="employment", state=None,
                          country=None, city=None)
    async with sm() as s:
        stats = await comp_intel_stats(s, opp)
        assert (stats["n"], stats["lo"], stats["hi"], stats["median"]) == (
            5, 70_000, 90_000, 80_000)
        assert await comp_intel_count(s, opp) == 5


async def test_the_similar_roles_numbers_pool_only_a_stated_dollar_day_for_a_lead(sm):
    await _seed_mixed(sm)
    opp = SimpleNamespace(title="Operations Analyst", track="consulting", state=None,
                          country=None, city=None)
    async with sm() as s:
        stats = await comp_intel_stats(s, opp)
        assert (stats["n"], stats["median"]) == (5, 700)
        assert await comp_intel_count(s, opp) == 5


async def test_too_few_in_one_unit_reads_too_few(sm):
    t = "operations analyst"
    async with sm() as s:
        s.add_all(_obs(t, [70_000, 75_000, 80_000], "USD", "year"))
        s.add_all(_obs(t, [40_000, 42_000, 44_000], "GBP", "year"))
        await s.commit()
    opp = SimpleNamespace(title="Operations Analyst", track="employment", state=None,
                          country=None, city=None)
    async with sm() as s:
        assert await comp_intel_stats(s, opp) is None
        assert await comp_intel_count(s, opp) == 3


async def test_the_scoring_prompt_summary_pools_only_dollars_a_year_for_a_role(sm):
    """The scoring prompts' corpus line (comp_intel_summary) pools what the Role page bracket
    pools: of the mixed corpus only the five stated dollars a year, never the pounds, the day
    rates or the assumed and unrecorded currencies (D-SCORE-15801; before it, n=39 and a
    $22,000 median mixed all of them)."""
    await _seed_mixed(sm)
    opp = SimpleNamespace(title="Operations Analyst", track="employment", state=None,
                          country=None, city=None)
    async with sm() as s:
        assert await comp_intel_summary(s, opp) == (
            "median $80,000 (n=5, unknown; range $70,000-$90,000), from the "
            "operator's own observed corpus")


async def test_the_scoring_prompt_summary_pools_only_a_stated_dollar_day_for_a_lead(sm):
    await _seed_mixed(sm)
    opp = SimpleNamespace(title="Operations Analyst", track="consulting", state=None,
                          country=None, city=None)
    async with sm() as s:
        assert await comp_intel_summary(s, opp) == (
            "median $700 (n=5, unknown; range $600-$800), from the "
            "operator's own observed corpus")


async def test_the_scoring_prompt_summary_reads_too_few_when_only_other_currencies_make_five(sm):
    """Three dollars and three pounds are six observations but never five of one unit, so the
    prompt gets no figure (hard rule 6) rather than a pooled one."""
    t = "operations analyst"
    async with sm() as s:
        s.add_all(_obs(t, [70_000, 75_000, 80_000], "USD", "year"))
        s.add_all(_obs(t, [40_000, 42_000, 44_000], "GBP", "year"))
        await s.commit()
    opp = SimpleNamespace(title="Operations Analyst", track="employment", state=None,
                          country=None, city=None)
    async with sm() as s:
        assert await comp_intel_summary(s, opp) is None


async def test_the_scoring_prompt_summary_is_unchanged_on_a_dollar_only_corpus(sm):
    """A corpus holding only stated dollars a year renders the line it always did, so the
    prompt is byte for byte as before for that role (D-SCORE-6)."""
    async with sm() as s:
        s.add_all(_obs("operations analyst", [70_000, 75_000, 80_000, 85_000, 90_000],
                       "USD", "year"))
        await s.commit()
    opp = SimpleNamespace(title="Operations Analyst", track="employment", state=None,
                          country=None, city=None)
    async with sm() as s:
        assert await comp_intel_summary(s, opp) == (
            "median $80,000 (n=5, unknown; range $70,000-$90,000), from the "
            "operator's own observed corpus")


async def test_the_comp_corpus_range_pools_only_stated_currency(sm):
    """intelligence.comp.comp_range (Offers, negotiation, the MCP tool) follows the same rule
    (owner, 2026-12-07: "Yes, include it"): assumed, unrecorded and NULL currency are left out,
    in the currency asked for. Here USD a year (5) and USD a stated day (5) are kept, so the
    mixed corpus keeps its annual five; GBP keeps its five stated rows."""
    await _seed_mixed(sm)
    async with sm() as s:
        usd = await comp_range(s, normalized_title="operations analyst")
        gbp = await comp_range(s, normalized_title="operations analyst", currency="GBP")
    assert (usd.n, usd.median, usd.low, usd.high, usd.scope) == (
        5, 80_000, 70_000, 90_000, "unknown, annual only")
    assert (gbp.n, gbp.median, gbp.interval) == (5, 44_000, "year")


async def test_the_comp_corpus_range_pools_a_day_rate_only_when_the_day_was_stated(sm):
    """A day rate in the corpus counts only when its posting stated the day (interval_known
    True): an assumed day and a day with no record are left out (review, D-SCORE-920)."""
    t, few = "fractional controller", "fractional treasurer"
    async with sm() as s:
        s.add_all(_obs(t, [600, 650, 700, 750, 800], "USD", "day"))
        s.add_all(_obs(t, [100, 110, 120, 130, 140], "USD", "day", interval_known=False))
        s.add_all(_obs(t, [900, 950], "USD", "day", interval_known=None))
        s.add_all(_obs(few, [600, 650, 700], "USD", "day"))
        s.add_all(_obs(few, [100, 110, 120, 130, 140], "USD", "day", interval_known=False))
        await s.commit()
    async with sm() as s:
        day = await comp_range(s, normalized_title=t)
        thin = await comp_range(s, normalized_title=few)
    assert (day.n, day.median, day.interval, day.sufficient) == (5, 700, "day", True)
    assert (thin.n, thin.sufficient) == (3, False)


async def _ingested(s, track: str, text: str) -> CompObservation:
    """A posting and its observation as ingest writes them: pay parsed by `_resolve_comp`, the
    observation by `_comp_observation`, linked to the posting."""
    comp, source = _resolve_comp(RawPosting(external_id="x"), text, track, "US")
    opp = Opportunity(
        track=track, opp_type="job_posting" if track == "employment" else "contract_posting",
        title="Operations Analyst", remote_type="remote", seen_count=1, ghost_score=0.1,
        comp_min=comp.min, comp_max=comp.max, comp_currency=comp.currency,
        comp_currency_known=comp.currency_known, comp_interval=comp.interval,
        comp_interval_known=comp.interval_known, comp_source=source)
    s.add(opp)
    await s.flush()
    obs = _comp_observation(opp, None, comp, source, "US", None, None)
    s.add(obs)
    return obs


_BUDGET = "Budget $120,000 - $150,000 for this 6 month engagement."


async def _seed_lead_budgets(sm) -> None:
    """Four salaries in stated dollars a year, one role whose year ingest assumed (kept: owner
    item 9, "salaries still assumed yearly"), and five leads whose budget states no period, which
    ingest stores as stated dollars a "year" with the period assumed (review of revision 6)."""
    async with sm() as s:
        s.add_all(_obs("operations analyst", [70_000, 75_000, 80_000, 85_000], "USD", "year"))
        role = await _ingested(s, "employment", "Salary $85,000 - $95,000.")
        assert (role.interval, role.currency_known, role.interval_known) == ("year", True, False)
        for _ in range(5):
            lead = await _ingested(s, "consulting", _BUDGET)
            assert (lead.min, lead.max, lead.currency, lead.interval, lead.currency_known,
                    lead.interval_known) == (120_000, 150_000, "USD", "year", True, False)
        await s.commit()


async def test_a_leads_pay_with_no_stated_period_is_never_pooled_as_a_salary(sm):
    """Owner, 2026-12-07 (item 9): an assumed period is kept for salaries only. A lead's budget
    with no period is stored as a "year" with `interval_known` False; the Role page bracket and
    its count, the comp range (and so the MCP tool), the Offers benchmark and the Offers market
    groups leave it out, and keep the role whose year was assumed (D-SCORE-920)."""
    await _seed_lead_budgets(sm)
    pid = await _offer_on(sm)
    role = SimpleNamespace(title="Operations Analyst", track="employment", state=None,
                           country=None, city=None)
    async with sm() as s:
        stats = await comp_intel_stats(s, role)
        count = await comp_intel_count(s, role)
        rng = await comp_range(s, normalized_title="operations analyst")
        bench = await benchmark_offer(s, pid)
        (group,) = await _market_groups(s, "employment")
    assert (stats["n"], stats["lo"], stats["hi"], stats["median"], count) == (
        5, 70_000, 90_000, 80_000, 5)
    assert (rng.n, rng.median, rng.low, rng.high, rng.interval) == (
        5, 80_000, 70_000, 90_000, "year")
    assert (bench.comp.n, bench.comp.median) == (5, 80_000)
    assert (group["n"], group["ok"]) == (5, True)


async def test_a_leads_pay_with_a_stated_period_still_counts(sm):
    """The rule reads the period record, not the track alone: a lead whose posting stated "per
    year" is dollars a year, as on the base, and a lead's stated day stays in the day pool."""
    async with sm() as s:
        s.add_all(_obs("operations analyst", [70_000, 75_000, 80_000, 85_000], "USD", "year"))
        lead = await _ingested(s, "consulting", "Rate: $85,000 - $95,000 per year.")
        assert (lead.interval, lead.currency_known, lead.interval_known) == ("year", True, True)
        await s.commit()
    role = SimpleNamespace(title="Operations Analyst", track="employment", state=None,
                           country=None, city=None)
    async with sm() as s:
        stats = await comp_intel_stats(s, role)
        rng = await comp_range(s, normalized_title="operations analyst")
    assert (stats["n"], stats["median"], rng.n, rng.median) == (5, 80_000, 5, 80_000)


async def test_the_comp_range_summary_names_its_own_currency(sm):
    """The corpus line on the offer card and in the negotiation draft (CompRange.summary): a
    pound range in pounds, never "$"; a dollar range exactly as before (D-SCORE-920)."""
    await _seed_mixed(sm)
    async with sm() as s:
        usd = await comp_range(s, normalized_title="operations analyst")
        gbp = await comp_range(s, normalized_title="operations analyst", currency="GBP")
    assert usd.summary() == (
        "median $80,000 per year (n=5, unknown, annual only; range $70,000-$90,000; "
        "IQR $75,000-$85,000), from the operator's own observed corpus")
    assert gbp.summary() == (
        "median \u00a344,000 per year (n=5, unknown; range \u00a340,000-\u00a348,000; "
        "IQR \u00a342,000-\u00a346,000), from the operator's own observed corpus")


def test_the_company_page_pay_leaves_out_a_leads_pay_with_no_stated_period():
    """The company page's posted pay (company_view.pay_view) pools a company's yearly ranges on
    both tracks. A lead's budget with no stated period is stored as "year" and is left out; a
    lead that stated "per year" and a role whose year was assumed stay in (owner item 9)."""
    from kestrel.web.company_view import pay_view

    def row(i, **kw):
        base = dict(title=f"Role {i}", track="employment", comp_min=70_000.0 + i,
                    comp_max=80_000.0 + i, comp_currency="USD", comp_interval="year",
                    comp_interval_known=True, comp_source="structured")
        return SimpleNamespace(**{**base, **kw})

    salaries = [row(i) for i in range(3)] + [row(3, comp_interval_known=False)]
    budgets = [row(10 + i, track="consulting", comp_min=120_000.0, comp_max=150_000.0,
                   comp_interval_known=k) for i, k in enumerate((False, None, False, False))]
    assert pay_view(salaries + budgets) == {"n": 4, "enough": False}
    stated = row(20, track="consulting", comp_interval_known=True)
    assert pay_view(salaries + budgets + [stated])["n"] == 5


@pytest.mark.parametrize("currency, text", [
    ("USD", "$70,000"), ("CAD", "CA$70,000"), ("AUD", "A$70,000"), ("GBP", "£70,000"),
    ("CHF", "70,000 CHF"),
])
def test_the_company_page_names_canadian_and_australian_dollars(currency, text):
    """company_view.money: never "$" for a dollar that is not the US dollar (D-SCORE-920)."""
    from kestrel.web.company_view import money

    assert money(70_000.0, currency) == text


async def _offer_on(sm, *, base: float = 80_000, **kw) -> int:
    """A pursuit with a written offer of `base` on a role posted at 70,000 to 90,000 in stated
    US dollars a year, changed by `kw`. Returns the pursuit id."""
    pay = dict(comp_min=70_000, comp_max=90_000, comp_currency="USD", comp_currency_known=True,
               comp_interval="year", comp_interval_known=True, comp_source="structured")
    async with sm() as s:
        org = Org(name="Example Co", normalized_name="example co")
        s.add(org)
        await s.flush()
        opp = Opportunity(track="employment", opp_type="job_posting", org_id=org.id,
                          title="Operations Analyst", remote_type="remote", seen_count=1,
                          ghost_score=0.1, **{**pay, **kw})
        s.add(opp)
        await s.flush()
        pursuit = Pursuit(opportunity_id=opp.id, track="employment", status="offer")
        s.add(pursuit)
        await s.flush()
        s.add(Offer(pursuit_id=pursuit.id, base=base, status="written",
                    received_at="2026-01-01"))
        await s.commit()
        return pursuit.id


async def test_the_offer_benchmark_pools_only_stated_currency(sm):
    """benchmark_offer feeds the Offers benchmark card and the negotiation scripts."""
    await _seed_mixed(sm)
    pid = await _offer_on(sm)
    async with sm() as s:
        bench = await benchmark_offer(s, pid)
    assert (bench.comp.n, bench.comp.median, bench.comp.scope) == (
        5, 80_000, "unknown, annual only")


@pytest.mark.parametrize("base, kw, inside", [
    pytest.param(80_000, {}, True, id="stated-usd-inside"),
    pytest.param(100_000, {}, False, id="stated-usd-outside"),
    pytest.param(80_000, dict(comp_currency="usd"), True, id="stated-usd-lowercase"),
    pytest.param(80_000, dict(comp_currency="GBP"), None, id="gbp"),
    pytest.param(100_000, dict(comp_currency="EUR"), None, id="eur"),
    pytest.param(80_000, dict(comp_currency_known=False), None, id="assumed-usd"),
    pytest.param(100_000, dict(comp_currency_known=None), None, id="unrecorded-usd"),
    pytest.param(80_000, dict(comp_currency=None, comp_currency_known=None), None,
                 id="null-currency"),
])
async def test_an_offer_is_held_against_the_posted_range_only_in_stated_dollars(
        sm, base, kw, inside):
    """An offer has no currency and is read as dollars a year; the posting's band is set against
    it only when the posting stated US dollars (owner, 2026-12-07). The band itself is kept."""
    pid = await _offer_on(sm, base=base, **kw)
    async with sm() as s:
        bench = await benchmark_offer(s, pid)
    assert bench.stated_band == (70_000, 90_000)
    assert bench.inside_stated_band is inside


@pytest.mark.parametrize("currency, inside, posted, exact", [
    ("USD", True, "inside the posted range", "Posted range $70,000 to $90,000"),
    ("USD", False, "outside the posted range", "Posted range $70,000 to $90,000"),
    ("GBP", None, "Posted range £70,000 to £90,000",
     "Posted range £70,000 to £90,000"),
    ("EUR", None, "Posted range €70,000 to €90,000",
     "Posted range €70,000 to €90,000"),
    ("CHF", None, "Posted range CHF 70,000 to CHF 90,000",
     "Posted range CHF 70,000 to CHF 90,000"),
    (None, None, "Posted range $70,000 to $90,000", "Posted range $70,000 to $90,000"),
])
def test_the_offer_card_names_the_posted_range_in_its_own_currency(
        currency, inside, posted, exact):
    lines = ov.bench_lines(
        track="employment", value=80_000.0, floor=float(FLOOR), target=float(TARGET),
        similar=None, similar_n=0, posted=(70_000.0, 90_000.0), inside_posted=inside,
        posted_currency=currency,
    )
    assert (lines["posted"], lines["posted_exact"]) == (posted, exact)


@pytest.mark.parametrize("base, kw, posted, exact", [
    pytest.param(80_000, {}, "inside the posted range", "Posted range $70,000 to $90,000",
                 id="stated-usd"),
    pytest.param(80_000, dict(comp_currency="GBP"), "Posted range £70,000 to £90,000",
                 "Posted range £70,000 to £90,000", id="gbp"),
    pytest.param(100_000, dict(comp_currency_known=False), "Posted range $70,000 to $90,000",
                 "Posted range $70,000 to $90,000", id="assumed-usd"),
])
async def test_the_offers_page_card_says_inside_or_outside_only_in_stated_dollars(
        sm, base, kw, posted, exact):
    """The offer card the Offers page draws (pages/offers._build_cards): the clause beside the
    band, and the exact range behind Show details, in the posting's own currency."""
    await _offer_on(sm, base=base, **kw)
    async with sm() as s:
        (card,) = await _build_cards(s, "employment", "%Y-%m-%d")
    assert (card["bench"]["posted"], card["bench"]["posted_exact"]) == (posted, exact)


@pytest.mark.parametrize("interval, text", [
    ("hour", "$40 to $60 an hour"), ("day", "$40 to $60 a day"), ("week", "$40 to $60 a week"),
    ("month", "$40 to $60 a month"), ("year", "$40 to $60"), (None, "$40 to $60"),
])
async def test_calibrate_quick_view_and_learning_name_the_stored_period(sm, interval, text):
    """calibrate_view.pay_line reads the period names ingest stores (hour, day, week, month), so
    the Calibrate card (routes_learning._card_ctx) and the quick view card (quick_view.build_card)
    say the period of a rate (D-SCORE-920)."""
    opp = Opportunity(id=1, track="consulting", opp_type="contract_posting",
                      title="Fractional Controller", org_name="Example Co", comp_min=40.0,
                      comp_max=60.0, comp_currency="USD", comp_interval=interval,
                      comp_source="structured", remote_type="remote",
                      description_md="Close the books each month.")
    item = SimpleNamespace(opportunity=opp, uncertainty=0.5, components={}, previous=None,
                           evaluation=SimpleNamespace(dimensions={}, blocks=None, score=7.0))
    assert cv.pay_line(opp) == text
    async with sm() as s:
        assert (await build_card(s, item)).pay == text
        assert (await _card_ctx(s, "consulting", item, revisit=None))["pay"] == text


@pytest.mark.parametrize("interval, text", [
    ("week", "$400 to $500 a week"), ("day", "$400 to $500 a day"),
    ("hour", "$400 to $500 an hour"), ("month", "$400 to $500 a month"), ("year", "$400 to $500"),
])
def test_the_pursuits_pay_line_names_a_week(interval, text):
    """routes_pages._comp_line, the pay line on each Pursuits card (pages/pursuits._pay_line)."""
    opp = SimpleNamespace(comp_min=400.0, comp_max=500.0, comp_currency="USD",
                          comp_interval=interval)
    assert _comp_line(opp) == text
    assert _pay_line(opp) == text


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("interval_known", [True, False])
def test_ingest_records_whether_the_observed_currency_and_period_were_stated(
        known, interval_known):
    opp = SimpleNamespace(id=7, title="Operations Analyst")
    comp = Comp(min=50_000.0, max=60_000.0, currency="USD", interval="year",
                currency_known=known, interval_known=interval_known)
    obs = _comp_observation(opp, None, comp, "parsed", "US", None, None)
    assert (obs.currency, obs.currency_known, obs.interval_known) == (
        "USD", known, interval_known)


# ------------------------------------------------------------------- a pasted description
_PASTED = [
    pytest.param("consulting", "US", "Rate: $650 per day.", ("USD", True, "day", True),
                 id="lead-stated-day"),
    pytest.param("consulting", "US", "Rate: $80 per hour.", ("USD", True, "hour", True),
                 id="lead-stated-hour"),
    pytest.param("consulting", "GB", "Rate: $650 per day.", ("USD", False, "day", True),
                 id="lead-bare-dollar-outside-us"),
    pytest.param("employment", "US", "Pay: $50,000 - $60,000.", ("USD", True, "year", False),
                 id="role-no-period"),
]


async def _paste(sm, track: str, country: str, text: str) -> int:
    async with sm() as s:
        o = Opportunity(track=track, title="Operations Analyst", remote_type="remote",
                        opp_type="contract_posting" if track == "consulting" else "job_posting",
                        country=country, seen_count=1, ghost_score=0.1, comp_source="none")
        s.add(o)
        await s.flush()
        await attach_description(s, o, text)
        await s.commit()
        return o.id


@pytest.mark.parametrize("track, country, text, flags", _PASTED)
async def test_a_pasted_description_records_both_flags_on_the_role(
        sm, track, country, text, flags):
    """Regression pin, green before this change: normalize.attach_description (the paste form
    and the extension) already copies comp_currency_known and comp_interval_known onto the role."""
    oid = await _paste(sm, track, country, text)
    async with sm() as s:
        o = await s.get(Opportunity, oid)
        assert (o.comp_currency, o.comp_currency_known, o.comp_interval,
                o.comp_interval_known) == flags


@pytest.mark.parametrize("track, country, text, flags", _PASTED)
async def test_a_pasted_description_records_both_flags_on_its_observation(
        sm, track, country, text, flags):
    """The observation it writes records both flags too, and a pasted lead's stated day is
    compared while an assumed currency is not."""
    from sqlalchemy import select

    oid = await _paste(sm, track, country, text)
    async with sm() as s:
        o = await s.get(Opportunity, oid)
        (obs,) = (await s.execute(select(CompObservation).where(
            CompObservation.opportunity_id == oid))).scalars().all()
    assert (obs.currency, obs.currency_known, obs.interval, obs.interval_known) == flags
    assert margin.floor_comparable(o) is (flags[1] and (
        track == "employment" or flags[2:] == ("day", True)))
