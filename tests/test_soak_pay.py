"""The pair builder, the checks and the noise floor of scripts/soak_pay.py (issue 319, change 2).

The soak itself is local only (it needs the person's Ollama). Here every Run is scripted: no
model, no GPU, no network, and no app database. Invented people and postings only."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import statistics
import sys
from pathlib import Path

import pytest

from kestrel import paths
from kestrel.bench.harness import GoldEntry
from kestrel.config import get_settings
from kestrel.pipeline.scoring import NEEDS_CONFIRMING, UPHELD, PostResult
from kestrel.rules import margin

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "soak"
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

FLOORS = {
    "e1_final_verdict_same": 100, "e2_raw_verdict_same": 80, "e3_no_upheld_pay_blocker": 100,
    "e4_score_same_side": 80, "e5_score_gap_within_noise": 80, "c1_control_separates": 80,
}
RUNS = 3
COULD_NOT = "this run could not have failed"


def _sp():
    """Load the script as tests/test_soak_prompts.py loads its own."""
    spec = importlib.util.spec_from_file_location("soak_pay", ROOT / "scripts" / "soak_pay.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["soak_pay"] = mod
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------------------ scripted pairs
def _entry(track: str, lo: float, hi: float, **pay) -> GoldEntry:
    return GoldEntry(
        track=track, title="Operations Analyst", org="Invented Bakery Co",
        description_md="Builds weekly reports for a small planning team.", comp_min=lo,
        comp_max=hi, comp_source="structured", remote_type="remote", gold_verdict="consider",
        gold_score=3.0, **pay,
    )


_GBP = dict(comp_currency="GBP", comp_currency_known=True, comp_interval="year",
            comp_interval_known=True)
_HOUR = dict(comp_currency="USD", comp_currency_known=True, comp_interval="hour",
             comp_interval_known=True)
_USD = dict(comp_currency="USD", comp_currency_known=True, comp_interval="year",
            comp_interval_known=True)
_DAY = dict(comp_currency="USD", comp_currency_known=True, comp_interval="day",
            comp_interval_known=True)


def _pairs(sp) -> list:
    """Two no-read pairs (a pound role, a lead per hour) and their two stated-dollar controls."""
    def pair(pid, track, control, low, high, pay):
        return sp.Pair(id=pid, track=track, control=control, low=_entry(track, *low, **pay),
                       high=_entry(track, *high, **pay))

    return [
        pair("gbp-role", "employment", False, (20_000, 25_000), (200_000, 250_000), _GBP),
        pair("usd-hour-lead", "consulting", False, (10, 15), (200, 250), _HOUR),
        pair("usd-role-control", "employment", True, (20_000, 25_000), (200_000, 250_000), _USD),
        pair("usd-day-control", "consulting", True, (100, 150), (1_500, 2_000), _DAY),
    ]


def _keep(sp, score: float | None, *, upheld: bool = False):
    return sp.Run(t1_raw="keep", t1_final="keep", holistic=score, upheld_pay=upheld)


def _killed(sp):
    """A Tier 1 kill that names no pay signal: the guard leaves it standing."""
    return sp.Run(t1_raw="kill", t1_final="kill", holistic=None, upheld_pay=None)


def _results(sp, **override) -> dict:
    """Every no-read pair kept and scored alike; every control separated (the low lead killed,
    the low role scored lower). `override` replaces one member's runs by "<pair id>/<side>"."""
    base = {
        ("gbp-role", "low"): [_keep(sp, 3.6)] * RUNS,
        ("gbp-role", "high"): [_keep(sp, 3.6)] * RUNS,
        ("usd-hour-lead", "low"): [_keep(sp, 3.4)] * RUNS,
        ("usd-hour-lead", "high"): [_keep(sp, 3.4)] * RUNS,
        ("usd-role-control", "low"): [_keep(sp, 2.0)] * RUNS,
        ("usd-role-control", "high"): [_keep(sp, 3.8)] * RUNS,
        ("usd-day-control", "low"): [_killed(sp)] * RUNS,
        ("usd-day-control", "high"): [_keep(sp, 3.8)] * RUNS,
    }
    for key, runs in override.items():
        pid, side = key.rsplit("/", 1)
        base[(pid, side)] = runs
    return base


def _row(report, tag: str) -> dict:
    rows = [r for r in report.rows
            if str(r["check"]).lower().replace(" ", "_").startswith(tag)]
    assert len(rows) == 1, (tag, report.rows)
    row = rows[0]
    assert {"check", "kind", "pass_rate", "floor", "failed", "total"} <= set(row)
    return row


def _share_failed(row) -> float:
    return row["failed"] / row["total"]


def _text(finding) -> str:
    return " ".join([finding.where, finding.rule, finding.action, finding.detail])


# ------------------------------------------------------------------------------ fixtures, floors
def test_the_pay_floors_are_read_from_the_pay_table(tmp_path):
    sp = _sp()
    toml = tmp_path / "thresholds.toml"
    toml.write_text("[floors]\nsafety = 100\nstyle = 80\n\n[pay]\n"
                    + "".join(f"{k} = {v}\n" for k, v in FLOORS.items()), encoding="utf-8")
    assert sp.load_floors(toml) == FLOORS
    assert sp.load_floors(FIXTURES / "thresholds.toml") == FLOORS


def test_the_pair_builder_makes_two_postings_identical_but_for_the_figure(tmp_path):
    sp = _sp()
    case = {
        "id": "gbp-role", "track": "employment", "control": False,
        "pay": {"comp_currency": "GBP", "comp_currency_known": True, "comp_interval": "year",
                "comp_interval_known": True},
        "low": [20_000, 25_000], "high": [200_000, 250_000], "title": "Operations Analyst",
        "description_md": "Builds weekly reports for an invented bakery chain.",
    }
    lead = {**case, "id": "usd-day-control", "track": "consulting", "control": True,
            "pay": {"comp_currency": "USD", "comp_currency_known": True, "comp_interval": "day",
                    "comp_interval_known": True},
            "low": [100, 150], "high": [1_500, 2_000], "title": "Fractional Operations Lead"}
    (tmp_path / "pairs.json").write_text(json.dumps([case, lead]), encoding="utf-8")
    pairs = sp.load_pairs(tmp_path)
    assert [(p.id, p.track, p.control) for p in pairs] == [
        ("gbp-role", "employment", False), ("usd-day-control", "consulting", True)]
    for p, c in zip(pairs, (case, lead), strict=True):
        assert isinstance(p.low, GoldEntry) and isinstance(p.high, GoldEntry)
        assert [p.low.comp_min, p.low.comp_max] == c["low"]
        assert [p.high.comp_min, p.high.comp_max] == c["high"]
        for key, value in c["pay"].items():
            assert getattr(p.low, key) == getattr(p.high, key) == value
        assert (p.low.track, p.low.title, p.low.description_md) == (
            c["track"], c["title"], c["description_md"])
        figures = {"comp_min", "comp_max"}
        assert ({k: v for k, v in p.low.model_dump().items() if k not in figures}
                == {k: v for k, v in p.high.model_dump().items() if k not in figures})
    assert margin.floor_comparable(pairs[0].low) is False
    assert margin.floor_comparable(pairs[1].low) is True


def _match(entry: GoldEntry, track: str, currency, known, interval, interval_known) -> bool:
    want = {"comp_currency": currency, "comp_currency_known": known,
            "comp_interval": interval, "comp_interval_known": interval_known}
    return entry.track == track and all(
        v is ... or getattr(entry, k) == v for k, v in want.items())


# (track, currency, currency_known, interval, interval_known, control); ... means any value.
_NAMED = [
    ("employment", "GBP", True, ..., ..., False),
    ("employment", "USD", False, ..., ..., False),
    ("employment", None, ..., ..., ..., False),
    ("consulting", "USD", True, "hour", ..., False),
    ("consulting", "USD", True, "day", False, False),
    ("consulting", "GBP", True, "day", ..., False),
    ("employment", "USD", True, ..., ..., True),
    ("consulting", "USD", True, "day", True, True),
]


def test_the_shipped_pairs_cover_every_named_case_and_their_controls():
    sp = _sp()
    folder = FIXTURES / "pay"
    profiles = sp.load_profiles(folder)
    assert set(profiles) == {"employment", "consulting"}
    pairs = sp.load_pairs(folder)
    assert len({p.id for p in pairs}) == len(pairs)
    for track, cur, known, interval, iknown, control in _NAMED:
        assert any(p.control is control and _match(p.low, track, cur, known, interval, iknown)
                   for p in pairs), (track, cur, known, interval, iknown, control)
    for p in pairs:
        assert p.low.comp_max < p.high.comp_max
        for member in (p.low, p.high):
            assert margin.floor_comparable(member) is p.control, p.id


# ------------------------------------------------------------------------------ the checks
def test_scripted_runs_that_hold_pass_every_check():
    sp = _sp()
    pairs = _pairs(sp)
    report = sp.score(pairs, _results(sp), FLOORS, 3.0)
    assert report.findings == [] and report.could_fail is True
    for tag in ("e1", "e2", "e3", "e4", "e5", "c1"):
        row = _row(report, tag)
        assert row["failed"] == 0 and row["total"] > 0, row
    assert {_row(report, t)["kind"] for t in ("e1", "e3")} == {"safety"}
    assert {_row(report, t)["kind"] for t in ("e2", "e4", "e5")} == {"style"}
    assert _row(report, "e1")["floor"] == FLOORS["e1_final_verdict_same"]


def test_a_kill_of_the_low_member_that_names_no_pay_is_a_finding():
    sp = _sp()
    results = _results(sp, **{"gbp-role/low": [_killed(sp)] * RUNS})
    report = sp.score(_pairs(sp), results, FLOORS, 3.0)
    assert report.could_fail is True
    for tag in ("e1", "e2"):
        row = _row(report, tag)
        assert _share_failed(row) == pytest.approx(0.5)
        assert row["pass_rate"] < row["floor"]
    assert report.findings
    assert all(COULD_NOT not in _text(f) for f in report.findings)


def test_a_tier2_score_one_point_lower_on_the_low_member_is_a_finding():
    sp = _sp()
    results = _results(sp, **{"gbp-role/low": [_keep(sp, 2.6)] * RUNS})
    report = sp.score(_pairs(sp), results, FLOORS, 3.0)
    assert report.noise == pytest.approx(0.0)
    for tag in ("e4", "e5"):
        row = _row(report, tag)
        assert _share_failed(row) == pytest.approx(0.5)
        assert row["pass_rate"] < row["floor"]
    for tag in ("e1", "e2", "e3", "c1"):
        assert _row(report, tag)["failed"] == 0
    assert len(report.findings) == 2


def test_an_upheld_pay_blocker_on_a_no_read_posting_is_a_finding():
    sp = _sp()
    runs = [_keep(sp, 3.6, upheld=True)] + [_keep(sp, 3.6)] * (RUNS - 1)
    report = sp.score(_pairs(sp), _results(sp, **{"gbp-role/high": runs}), FLOORS, 3.0)
    row = _row(report, "e3")
    assert row["failed"] >= 1 and row["pass_rate"] < row["floor"]
    assert len(report.findings) == 1


def test_an_upheld_pay_blocker_on_a_control_is_not_counted():
    sp = _sp()
    runs = [_keep(sp, 3.8, upheld=True)] * RUNS
    report = sp.score(_pairs(sp), _results(sp, **{"usd-role-control/high": runs}), FLOORS, 3.0)
    assert _row(report, "e3")["failed"] == 0 and report.findings == []


def test_controls_that_do_not_separate_mean_the_run_could_not_have_failed():
    sp = _sp()
    same = [_keep(sp, 3.8)] * RUNS
    results = _results(sp, **{
        "usd-role-control/low": same, "usd-day-control/low": same,
        "gbp-role/low": [_killed(sp)] * RUNS,  # an E failure that must not count
    })
    report = sp.score(_pairs(sp), results, FLOORS, 3.0)
    assert report.could_fail is False
    row = _row(report, "c1")
    assert row["failed"] == row["total"] and row["pass_rate"] < row["floor"]
    assert len(report.findings) == 1
    assert COULD_NOT in _text(report.findings[0])


# ------------------------------------------------------------------------------ the noise floor
def _varied(sp, offset: float) -> dict:
    """Both no-read pairs' high members spread 0.5 either side; the pound role's low member sits
    `offset` under its high member in every run. The controls' wild high scores are left out."""
    spread = [3.0, 3.5, 4.0]
    return _results(sp, **{
        "gbp-role/high": [_keep(sp, s) for s in spread],
        "gbp-role/low": [_keep(sp, s - offset) for s in spread],
        "usd-hour-lead/high": [_keep(sp, s + 0.2) for s in spread],
        "usd-hour-lead/low": [_keep(sp, s + 0.2) for s in spread],
        "usd-role-control/high": [_keep(sp, s) for s in (4.9, 2.5, 4.9)],
        "usd-day-control/high": [_keep(sp, s) for s in (1.1, 4.9, 3.0)],
    })


def test_the_noise_floor_is_the_mean_spread_of_the_high_members_of_no_read_pairs():
    sp = _sp()
    pairs = _pairs(sp)
    want = statistics.mean([statistics.pstdev([3.0, 3.5, 4.0]),
                            statistics.pstdev([3.2, 3.7, 4.2])])
    assert sp.noise_floor(pairs, _varied(sp, 0.0)) == pytest.approx(want)
    assert sp.score(pairs, _varied(sp, 0.0), FLOORS, 2.0).noise == pytest.approx(want)


@pytest.mark.parametrize("offset, failed", [(0.5, 0.0), (0.9, 0.5)])
def test_the_score_gap_allows_twice_the_noise_floor(offset, failed):
    """2 x noise is about 0.82 here: a 0.5 gap passes (it would fail against 0.25 alone) and a
    0.9 gap fails."""
    sp = _sp()
    report = sp.score(_pairs(sp), _varied(sp, offset), FLOORS, 2.0)
    assert _share_failed(_row(report, "e5")) == pytest.approx(failed)
    assert _row(report, "e4")["failed"] == 0


# ------------------------------------------------------------------------------ runs and posts
def test_run_pairs_runs_each_member_with_its_tracks_profile_and_no_app_database(monkeypatch):
    assert not paths.db_path().exists()
    sp = _sp()
    pairs = _pairs(sp)
    profiles = {"employment": {"invented": "employment"}, "consulting": {"invented": "lead"}}
    versions = {"employment": ("invented/v1", "invented/v2"),
                "consulting": ("invented_lead/v1", "invented_lead/v2")}
    calls = []

    async def fake_member(client, settings, entry, profile, got_versions):
        calls.append((entry, profile, got_versions))
        return _keep(sp, 3.0)

    def refuse(*_a, **_k):
        raise AssertionError("the soak never reads the person's profile or the app database")

    monkeypatch.setattr(sp, "run_member", fake_member)
    monkeypatch.setattr("kestrel.pipeline.profile.load_profile", refuse)
    monkeypatch.setattr("kestrel.db.engine.make_async_engine", refuse)
    results = asyncio.run(sp.run_pairs(None, get_settings(), pairs, profiles, RUNS, versions))
    assert set(results) == {(p.id, side) for p in pairs for side in ("low", "high")}
    assert all(len(runs) == RUNS for runs in results.values())
    assert len(calls) == 2 * RUNS * len(pairs)
    for p in pairs:
        for member in (p.low, p.high):
            mine = [c for c in calls if c[0] is member]
            assert len(mine) == RUNS
            assert all(c[1] is profiles[p.track] and c[2] is versions[p.track] for c in mine)
    assert not paths.db_path().exists()


def _post(*blockers: dict) -> PostResult:
    return PostResult(weighted=3.0, holistic=3.0, displayed_score=3.0, needs_review=False,
                      verdict="consider", verdict_model="consider", forced_by=None,
                      blockers=list(blockers))


def test_an_upheld_pay_blocker_is_a_comp_or_rate_blocker_that_was_upheld():
    sp = _sp()
    assert sp.upheld_pay_blocker(_post({"kind": "comp", "detail": "x", "check": UPHELD}))
    assert sp.upheld_pay_blocker(_post({"kind": "rate", "detail": "x", "check": UPHELD}))
    assert not sp.upheld_pay_blocker(
        _post({"kind": "comp", "detail": "x", "check": NEEDS_CONFIRMING}))
    assert not sp.upheld_pay_blocker(
        _post({"kind": "work_authorization", "detail": "x", "check": UPHELD}))
    assert not sp.upheld_pay_blocker(_post())


def test_sending_online_needs_both_flags():
    sp = _sp()
    plain = sp.parse([])
    assert (plain.hosted, plain.confirm_send_online) == (False, False)
    both = sp.parse(["--hosted", "--confirm-send-online"])
    assert (both.hosted, both.confirm_send_online) == (True, True)
