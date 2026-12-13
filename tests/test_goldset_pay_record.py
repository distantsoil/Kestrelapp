"""The bench's gold set keeps each role's pay record (D-SCORE-920, issue #319).

`kestrel goldset regen` and the in-app answer key write one line per rated role. Until now a line
held only the two figures, and `kestrel bench` replayed every line as stated US dollars a year (a
lead's as a stated day), so a pound role was benched against the dollar floor. A line now holds the
stored currency, period, their two known flags and the source, and the replay carries exactly what
the line records: a key a line lacks (an older regenerated file) is unknown, never stated dollars.
The replay is comparable exactly when the role was (`margin.floor_comparable`), and a v4 run does
not uphold a pay blocker the claim check refuses. Invented data only; no network, no model."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from types import SimpleNamespace

import pytest

from kestrel.bench import harness
from kestrel.bench.harness import GoldEntry, _synthetic_opportunity, load_goldset
from kestrel.config import load_settings
from kestrel.db.models import Label, Opportunity
from kestrel.evals.goldset import regenerate_goldset
from kestrel.llm.client import ChatResult
from kestrel.pipeline import profile as profile_mod
from kestrel.pipeline import scoring
from kestrel.rules import margin
from tests.test_bench import _valid_employment_body

PAY_KEYS = ("comp_currency", "comp_currency_known", "comp_interval", "comp_interval_known",
            "comp_source")

_YEAR = dict(comp_min=48_000.0, comp_max=60_000.0, comp_interval="year",
             comp_interval_known=True, comp_source="structured")
_DAY = dict(comp_min=400.0, comp_max=500.0, comp_interval="day", comp_interval_known=True,
            comp_source="structured")
# (id, track, the role's stored pay record): every named case of change 1 that has a figure, a
# job-board estimate, and a role with no posted pay.
CASES = [
    ("gbp", "employment", dict(_YEAR, comp_currency="GBP", comp_currency_known=True)),
    ("eur-lowercase", "employment", dict(_YEAR, comp_currency="eur", comp_currency_known=True)),
    ("assumed-usd", "employment", dict(_YEAR, comp_currency="USD", comp_currency_known=False)),
    ("null-currency", "employment", dict(_YEAR, comp_currency=None, comp_currency_known=None)),
    ("unrecorded-usd", "employment", dict(_YEAR, comp_currency="USD", comp_currency_known=None)),
    ("stated-usd", "employment", dict(_YEAR, comp_currency="USD", comp_currency_known=True)),
    ("stated-usd-assumed-year", "employment",
     dict(_YEAR, comp_currency="USD", comp_currency_known=True, comp_interval_known=False)),
    ("estimate", "employment",
     dict(_YEAR, comp_currency="USD", comp_currency_known=True, comp_source="inferred")),
    ("no-pay", "employment",
     dict(comp_min=None, comp_max=None, comp_currency=None, comp_currency_known=None,
          comp_interval=None, comp_interval_known=None, comp_source="none")),
    ("lead-usd-day", "consulting", dict(_DAY, comp_currency="USD", comp_currency_known=True)),
    ("lead-gbp-day", "consulting", dict(_DAY, comp_currency="GBP", comp_currency_known=True)),
    ("lead-usd-hour", "consulting",
     dict(_DAY, comp_currency="USD", comp_currency_known=True, comp_interval="hour")),
    ("lead-usd-assumed-day", "consulting",
     dict(_DAY, comp_currency="USD", comp_currency_known=True, comp_interval_known=False)),
    ("lead-assumed-usd-day", "consulting",
     dict(_DAY, comp_currency="USD", comp_currency_known=False)),
]
# What `margin.floor_comparable` says of the role with a figure (a no-figure role is never).
COMPARABLE = {"stated-usd", "stated-usd-assumed-year", "estimate", "lead-usd-day"}


async def _export(sm, tmp_path: Path) -> dict[str, tuple[SimpleNamespace, dict]]:
    """Each case as a rated role, exported: {case id: (the role's pay record, its gold line)}."""
    async with sm() as s:
        for name, track, pay in CASES:
            opp = Opportunity(
                track=track,
                opp_type="contract_posting" if track == "consulting" else "job_posting",
                title=name, org_name="Fictional Org", description_md=f"Invented posting {name}.",
                location_raw="Remote, US", remote_type="remote", stage="t2_done", seen_count=1,
                **pay)
            s.add(opp)
            await s.flush()
            s.add(Label(opportunity_id=opp.id, track=track, score=3.0, verdict="consider",
                        source="manual"))
        await s.commit()
    lines: dict[str, dict] = {}
    for track in ("employment", "consulting"):
        out = tmp_path / f"goldset.{track}.regenerated.jsonl"
        async with sm() as s:
            await regenerate_goldset(s, track, out_path=out)
        for raw in out.read_text(encoding="utf-8").splitlines():
            row = json.loads(raw)
            lines[row["title"]] = row
    return {name: (SimpleNamespace(track=track, **pay), lines[name]) for name, track, pay in CASES}


async def test_the_export_keeps_every_roles_pay_record(sm, tmp_path):
    for name, (role, line) in (await _export(sm, tmp_path)).items():
        for key in PAY_KEYS:
            assert key in line, (name, key)
            assert line[key] == getattr(role, key), (name, key)


async def test_a_replayed_entry_is_compared_exactly_when_its_role_was(sm, tmp_path):
    """The bench and the app agree on every named case: the same rule answer, and the same
    answer from the claim check on a pay blocker (`scoring._check_comp`)."""
    profile = SimpleNamespace(
        employment_terms=SimpleNamespace(comp_floor_usd=65_000, comp_floor_margin_pct=5),
        consulting_terms=SimpleNamespace(day_rate_floor=600, day_rate_floor_margin_pct=5))
    for name, (role, line) in (await _export(sm, tmp_path)).items():
        replay = _synthetic_opportunity(GoldEntry.model_validate(line))
        assert margin.floor_comparable(replay) is margin.floor_comparable(role), name
        assert (margin.floor_comparable(replay) and name != "no-pay") is (name in COMPARABLE), name
        assert scoring._check_comp(role.track, replay, profile) == scoring._check_comp(
            role.track, role, profile), name


@pytest.mark.parametrize("track, figures", [("employment", (210_000, 250_000)),
                                            ("consulting", (1_500, 1_800))])
def test_a_line_with_no_pay_record_is_unknown_never_stated_dollars(track, figures):
    """An older regenerated file has the two figures and no record: nothing is compared with the
    floor (KF-039), and the period prints as it always did (a year; a day for a lead)."""
    entry = GoldEntry.model_validate({
        "track": track, "title": "t", "org": "o", "description_md": "d", "comp_min": figures[0],
        "comp_max": figures[1], "gold_verdict": "pass", "gold_score": 1.0})
    assert [getattr(entry, k) for k in PAY_KEYS] == [None] * 5
    replay = _synthetic_opportunity(entry)
    assert margin.floor_comparable(replay) is False
    assert replay.comp_interval == ("day" if track == "consulting" else "year")
    assert replay.comp_interval_known is None and replay.comp_currency_known is None


@pytest.mark.parametrize("track", ["employment", "consulting"])
def test_the_shipped_lines_carry_their_pay_record(track):
    """Both copies (the repo's `evals/` and the packaged one) say stated dollars, in the track's
    unit, for every line with a figure, and nothing for a line without one."""
    root = Path(__file__).resolve().parent.parent / "evals"
    packaged = resources.files("kestrel").joinpath("resources", "evals", f"goldset.{track}.jsonl")
    assert packaged.read_bytes() == (root / f"goldset.{track}.jsonl").read_bytes()
    unit = "day" if track == "consulting" else "year"
    text = (root / f"goldset.{track}.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(x) for x in text.splitlines()]
    assert len(rows) == 20
    for row in rows:
        have = [row[k] for k in PAY_KEYS]
        no_figure = row["comp_min"] is None and row["comp_max"] is None
        assert have == ([None] * 5 if no_figure else ["USD", True, unit, True, "structured"])
    for entry in load_goldset(track, gold_dir=root):
        replay = _synthetic_opportunity(entry)
        figure = entry.comp_min is not None or entry.comp_max is not None
        assert margin.floor_comparable(replay) is figure


def _floor_profile(monkeypatch) -> None:
    real = profile_mod._load_yaml

    def load() -> dict:
        data = real()
        terms = dict(data["employment"]["employment_terms"])
        terms.update(comp_floor_usd=65_000, comp_floor_margin_pct=5)
        data["employment"] = {**data["employment"], "employment_terms": terms}
        return data

    monkeypatch.setattr(profile_mod, "_load_yaml", load)


class _PayBlockerClient:
    """A scripted model that always says "apply" and always raises a pay blocker."""

    def __init__(self, settings) -> None:
        self.settings = settings

    async def complete(self, *, tier, messages, schema=None, temperature=None, max_tokens=None,
                       schema_name: str = "response", timeout: float = 180.0,  # noqa: ASYNC109
                       allow_external: bool = False) -> ChatResult:
        body = json.loads(_valid_employment_body(4.5, "apply"))
        body["blockers"] = [{"kind": "comp", "detail": "The pay is below the floor."}]
        return ChatResult(content=json.dumps(body), prompt_tokens=1, completion_tokens=1,
                          latency_ms=1, model="bench-pay-blocker")


@pytest.mark.usefixtures("example_operator_profile")
async def test_a_bench_run_does_not_uphold_a_pay_blocker_on_pay_with_no_read(
        tmp_path, monkeypatch):
    """The claim check runs on a v4 bench run as it does in the app: a pay blocker on stated
    dollars below the floor stands (the verdict becomes pass); the same blocker on pay in pounds
    is not upheld (the model's verdict stays). A v3 run never checked, as before."""
    _floor_profile(monkeypatch)
    base = {"track": "employment", "org": "Fictional Org", "description_md": "Invented posting.",
            "location": "Remote, US", "comp_min": 40_000, "comp_max": 50_000,
            "remote_type": "remote", "gold_verdict": "apply", "gold_score": 4.5,
            "placeholder": False, "comp_currency_known": True, "comp_interval": "year",
            "comp_interval_known": True, "comp_source": "structured"}
    rows = [dict(base, title="usd", comp_currency="USD"),
            dict(base, title="gbp", comp_currency="GBP")]
    (tmp_path / "goldset.employment.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    report = await harness.run_bench(
        settings=load_settings(), models=["bench-pay-blocker"], prompt_versions=["evaluate/v4"],
        tracks=("employment",), gold_dir=tmp_path, make_client=lambda s: _PayBlockerClient(s))
    verdicts = [it.verdict for it in report.variants[0].items]
    assert verdicts == ["pass", "apply"]
