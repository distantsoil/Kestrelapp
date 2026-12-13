"""Comp corpus query (intelligence layer): correct percentiles and sample size, and a refusal below
five observations (constraint 6). Fully offline."""

from __future__ import annotations

from kestrel.db.base import utcnow_iso
from kestrel.db.models import CompObservation, Opportunity
from kestrel.intelligence.comp import comp_range

_TITLE = "vp of it"


async def _obs(
    sm, mids: list[float], *, geo="CA", size="mid", currency="USD", interval="year",
    interval_known=True,
) -> None:
    async with sm() as s:
        for m in mids:
            s.add(
                CompObservation(
                    normalized_title=_TITLE, geo_bucket=geo, org_size_band=size,
                    min=m, max=m, currency=currency, interval=interval, source="posting",
                    currency_known=True, interval_known=interval_known,
                    observed_at=utcnow_iso(),
                )
            )
        await s.commit()


async def test_day_rates_are_never_pooled_with_annual_salaries(sm):
    # Five annual figures plus three fractional day rates under the same title: the range is
    # computed on the annual subset ONLY, and n states that subset.
    await _obs(sm, [100000, 200000, 300000, 400000, 500000])
    await _obs(sm, [1200, 1500, 1800], interval="day")
    async with sm() as s:
        rng = await comp_range(s, normalized_title=_TITLE, geo_bucket="CA", org_size_band="mid")
    assert rng.sufficient is True and rng.n == 5
    assert rng.median == 300000 and rng.low == 100000  # a 1200/day never dragged the range down
    assert rng.interval == "year" and "annual only" in rng.scope
    assert rng.as_dict()["interval"] == "year"


async def test_mixed_corpus_with_too_few_annual_stays_insufficient(sm):
    # Three annual + four day rates is NOT seven observations (hard rule 6).
    await _obs(sm, [200000, 250000, 300000])
    await _obs(sm, [1200, 1300, 1400, 1500], interval="day")
    async with sm() as s:
        rng = await comp_range(s, normalized_title=_TITLE, geo_bucket="CA", org_size_band="mid")
    assert rng.sufficient is False and rng.n == 3


async def test_single_interval_corpus_of_day_rates_pools_and_says_so(sm):
    await _obs(sm, [1000, 1200, 1400, 1600, 1800], interval="day")
    async with sm() as s:
        rng = await comp_range(s, normalized_title=_TITLE, geo_bucket="CA", org_size_band="mid")
    assert rng.sufficient is True and rng.n == 5 and rng.interval == "day"
    assert "per day" in rng.summary()


async def test_percentiles_are_correct(sm):
    # Midpoints 100,200,300,400,500 -> median 300, p25 200, p75 400 (inclusive quartiles).
    await _obs(sm, [100000, 200000, 300000, 400000, 500000])
    async with sm() as s:
        rng = await comp_range(s, normalized_title=_TITLE, geo_bucket="CA", org_size_band="mid")
    assert rng.sufficient is True
    assert rng.n == 5
    assert rng.median == 300000
    assert rng.p25 == 200000
    assert rng.p75 == 400000
    assert rng.low == 100000 and rng.high == 500000
    d = rng.as_dict()
    assert d["sufficient"] is True and d["insufficient_message"] is None


async def test_refuses_below_five(sm):
    await _obs(sm, [200000, 250000, 300000])  # only 3
    async with sm() as s:
        rng = await comp_range(s, normalized_title=_TITLE, geo_bucket="CA", org_size_band="mid")
    assert rng.sufficient is False
    assert rng.n == 3
    assert rng.median is None and rng.p25 is None
    d = rng.as_dict()
    assert d["sufficient"] is False
    assert "not enough data yet" in d["insufficient_message"]


async def _src_obs(sm, mids, source) -> None:
    async with sm() as s:
        for m in mids:
            s.add(CompObservation(
                normalized_title=_TITLE, geo_bucket="CA", org_size_band="mid", min=m, max=m,
                currency="USD", currency_known=True, interval="year", source=source,
                observed_at=utcnow_iso(),
            ))
        await s.commit()


async def test_job_board_estimates_are_not_market_pay(sm):
    # Three posted + four job-board estimates is three observations, not seven (hard rule 6).
    await _src_obs(sm, [200000, 250000, 300000], "posting")
    await _src_obs(sm, [90000, 95000, 99000, 99500], "inferred")
    async with sm() as s:
        rng = await comp_range(s, normalized_title=_TITLE, geo_bucket="CA", org_size_band="mid")
    assert rng.sufficient is False and rng.n == 3


async def test_estimates_never_move_a_sufficient_range_and_null_source_counts(sm):
    await _src_obs(sm, [200000, 250000, 300000, 350000], "posting")
    await _src_obs(sm, [300000], None)
    await _src_obs(sm, [1000, 1000, 1000], "inferred")
    async with sm() as s:
        rng = await comp_range(s, normalized_title=_TITLE, geo_bucket="CA", org_size_band="mid")
    assert rng.sufficient is True and rng.n == 5 and rng.low == 200000


async def test_calibrate_pay_line_marks_an_estimate(sm):
    from kestrel.web.calibrate_view import pay_line

    opp = Opportunity(comp_min=90000, comp_max=110000, comp_currency="USD",
                      comp_interval="year", comp_source="inferred")
    assert pay_line(opp).endswith("est.")
    opp.comp_source = "structured"
    assert not pay_line(opp).endswith("est.")
