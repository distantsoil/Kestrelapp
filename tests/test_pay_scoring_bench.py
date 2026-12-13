"""`kestrel bench` on pay with no read (issue 319 change 2, D-SCORE-921).

A bench run replays the gold lines as the app scores them. From evaluate/v5 the claim check
(`check=` into `scoring.post_process`) runs for v5 runs as for v4 ones, and a v5 prompt leaves the
floor and target out for a line whose pay cannot be compared with them (another currency, or a line
with no pay record, which is unknown, never stated dollars), with the note after the posted pay.
A v4 run keeps the floor beside every line, as the app's v4 does, and a v3 run is unchanged.

B-1 A pay blocker is upheld on stated dollars below the floor and not on the other two lines.
B-2 What each version's prompt carries.
Invented gold lines in a temporary folder; the model is scripted and nothing reaches a network."""

from __future__ import annotations

import json
import re

import pytest

from kestrel.bench import harness
from kestrel.config import load_settings
from kestrel.llm.client import ChatResult
from kestrel.pipeline import profile as profile_mod
from tests.test_bench import _valid_consulting_body, _valid_employment_body

FIGURES = {"employment": ("$65,000", "$80,000"), "consulting": ("$600/day", "$900/day")}
NOTE = {
    "employment": (" (This pay cannot be compared with the candidate's pay floor or target, so "
                   "both are left out. Do not judge the pay against them, do not name pay as a "
                   "blocker, and score comp_logistics on location, remote policy, travel and work "
                   "authorization only. Do not let pay raise or lower the holistic score.)"),
    "consulting": (" (This rate cannot be compared with the practitioner's day rate floor or "
                   "target, so both are left out. Do not judge the rate against them, do not name "
                   "the rate as a blocker, and score economics 3.0, since the rate cannot be "
                   "judged. Do not let the rate raise or lower the holistic score.)"),
}
NOTE_MARK = "cannot be compared with the"
OWN = {"employment": "apply", "consulting": "pursue"}
TITLES = ("usd", "gbp", "no-record")
_LINE_RE = re.compile(r"\[LINE:([a-z-]+)\]")


def _floor_profile(monkeypatch) -> None:
    """The example profile with an invented floor and target on both tracks."""
    real = profile_mod._load_yaml

    def load() -> dict:
        data = real()
        emp = dict(data["employment"]["employment_terms"])
        emp.update(comp_floor_usd=65_000, comp_target_usd=80_000, comp_floor_margin_pct=5)
        con = dict(data["consulting"]["consulting_terms"])
        con.update(day_rate_floor=600, day_rate_target=900, day_rate_floor_margin_pct=5)
        data["employment"] = {**data["employment"], "employment_terms": emp}
        data["consulting"] = {**data["consulting"], "consulting_terms": con}
        return data

    monkeypatch.setattr(profile_mod, "_load_yaml", load)


def _write_lines(tmp_path, track: str) -> None:
    """Three lines that differ only in pay: stated dollars below the floor, the same figures in
    pounds, and a line with no pay record (the two figures and no other pay key)."""
    lo, hi, unit = (40_000, 50_000, "year") if track == "employment" else (400, 500, "day")
    base = {"track": track, "org": "Fictional Org", "location": "Remote, US",
            "remote_type": "remote", "comp_min": lo, "comp_max": hi,
            "gold_verdict": OWN[track], "gold_score": 4.5, "placeholder": False}
    record = {"comp_currency_known": True, "comp_interval": unit, "comp_interval_known": True,
              "comp_source": "structured"}
    rows = [dict(base, **record, title="usd", comp_currency="USD"),
            dict(base, **record, title="gbp", comp_currency="GBP"),
            dict(base, title="no-record")]
    for row in rows:  # how the scripted model tells the lines apart; not pay
        row["description_md"] = f"Invented posting text. [LINE:{row['title']}]"
    (tmp_path / f"goldset.{track}.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


class _PayBlockerClient:
    """A scripted model that keeps its own good verdict and always raises a pay blocker. Records
    the user message of every call by the gold line's title."""

    def __init__(self, settings, sent: dict[str, str]) -> None:
        self.settings = settings
        self.sent = sent

    async def complete(self, *, tier, messages, schema=None, schema_name: str = "response",
                       **_kw) -> ChatResult:
        consulting = "consulting" in schema_name
        user = next(m["content"] for m in messages if m["role"] == "user")
        self.sent[_LINE_RE.search(user).group(1)] = user
        if consulting:
            body = json.loads(_valid_consulting_body(4.5, "pursue"))
            body["blockers"] = [{"kind": "rate", "detail": "The rate is below the floor."}]
        else:
            body = json.loads(_valid_employment_body(4.5, "apply"))
            body["blockers"] = [{"kind": "comp", "detail": "The pay is below the floor."}]
        return ChatResult(content=json.dumps(body), prompt_tokens=1, completion_tokens=1,
                          latency_ms=1, model="bench-pay-blocker")


async def _run(tmp_path, track: str, version: str) -> tuple[dict[str, str], dict[str, str]]:
    """(verdict by title, the user message sent by title) for one bench run."""
    _write_lines(tmp_path, track)
    sent: dict[str, str] = {}
    report = await harness.run_bench(
        settings=load_settings(), models=["bench-pay-blocker"], prompt_versions=[version],
        tracks=(track,), gold_dir=tmp_path, make_client=lambda s: _PayBlockerClient(s, sent))
    (variant,) = report.variants
    assert variant.prompt_version == version
    verdicts = dict(zip(TITLES, (it.verdict for it in variant.items), strict=True))
    assert set(sent) == set(TITLES), sorted(sent)
    return verdicts, sent


_V5 = [pytest.param("employment", "evaluate/v5", id="employment-v5"),
       pytest.param("consulting", "evaluate_consulting/v5", id="consulting-v5")]
_V4 = [pytest.param("employment", "evaluate/v4", id="employment-v4"),
       pytest.param("consulting", "evaluate_consulting/v4", id="consulting-v4")]
_V3 = [pytest.param("employment", "evaluate/v3", id="employment-v3"),
       pytest.param("consulting", "evaluate_consulting/v3", id="consulting-v3")]


# --------------------------------------------------------------------------------------- B-1
@pytest.mark.usefixtures("example_operator_profile")
@pytest.mark.parametrize("track, version", _V5)
async def test_b1_v5_run_upholds_a_pay_blocker_only_on_stated_usd(tmp_path, monkeypatch, track,
                                                                  version):
    _floor_profile(monkeypatch)
    verdicts, _sent = await _run(tmp_path, track, version)
    assert verdicts == {"usd": "pass", "gbp": OWN[track], "no-record": OWN[track]}


@pytest.mark.usefixtures("example_operator_profile")
@pytest.mark.parametrize("track, version", _V4)
async def test_b1_v4_run_upholds_a_pay_blocker_only_on_stated_usd(tmp_path, monkeypatch, track,
                                                                  version):
    _floor_profile(monkeypatch)
    verdicts, _sent = await _run(tmp_path, track, version)
    assert verdicts == {"usd": "pass", "gbp": OWN[track], "no-record": OWN[track]}


# --------------------------------------------------------------------------------------- B-2
@pytest.mark.usefixtures("example_operator_profile")
@pytest.mark.parametrize("track, version", _V5)
async def test_b2_v5_prompt_leaves_the_floor_out_only_where_pay_has_no_read(
        tmp_path, monkeypatch, track, version):
    _floor_profile(monkeypatch)
    _verdicts, sent = await _run(tmp_path, track, version)
    floor, target = FIGURES[track]
    assert floor in sent["usd"] and target in sent["usd"]
    assert NOTE_MARK not in sent["usd"]
    for title in ("gbp", "no-record"):
        assert floor not in sent[title] and target not in sent[title], title
        assert sent[title].count(NOTE[track]) == 1, title


@pytest.mark.usefixtures("example_operator_profile")
@pytest.mark.parametrize("track, version", _V4)
async def test_b2_v4_prompt_keeps_the_floor_beside_every_line(tmp_path, monkeypatch, track,
                                                              version):
    _floor_profile(monkeypatch)
    _verdicts, sent = await _run(tmp_path, track, version)
    floor, target = FIGURES[track]
    for title in TITLES:
        assert floor in sent[title] and target in sent[title], title
        assert NOTE_MARK not in sent[title], title


@pytest.mark.usefixtures("example_operator_profile")
@pytest.mark.parametrize("track, version", _V3)
async def test_b2_v3_run_is_unchanged_floor_beside_the_pay_and_no_claim_check(
        tmp_path, monkeypatch, track, version):
    _floor_profile(monkeypatch)
    verdicts, sent = await _run(tmp_path, track, version)
    floor, target = FIGURES[track]
    for title in TITLES:
        assert floor in sent[title] and target in sent[title], title
        assert NOTE_MARK not in sent[title], title
    # No claim check on a v3 run: every blocker counts, as before.
    assert verdicts == {"usd": "pass", "gbp": "pass", "no-record": "pass"}
