"""Real-model eval for pay Kestrel cannot compare (D-SCORE-921, issue 319; MANUAL: needs Ollama).

Run:  uv run --extra dev python scripts/soak_pay.py [--runs 5] [--out DIR] [--baseline]

For each case in tests/fixtures/soak/pay/pairs.json it builds two postings that are identical but
for the posted figure, one far below the person's floor as a number and one far above, and runs
both through the production quick screen (triage/v3) and full read (evaluate/v5) of the track, with
the app's own prompt builders, `run_prompt`, the Tier 1 pay guard and `scoring.post_process`. A
case whose pay Kestrel cannot compare (another currency, an assumed one, a lead's rate not stated
per day) must not change what the model decides; the control cases, in stated dollars, must.
Checks and their floors: tests/fixtures/soak/thresholds.toml, table [pay]. A check below its floor
is a finding.

Local only. Nothing goes to an online model unless you pass BOTH --hosted and
--confirm-send-online (the fixtures are invented text, but the rule is the app's rule). Nothing is
stored in the app database, and the person's own profile is never read.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from soak_common import Finding, out_dir, verdict, write_findings  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "soak"
PAY = FIXTURES / "pay"
TOOL = "pay"
VERSIONS = {
    "employment": ("triage/v3", "evaluate/v5"),
    "consulting": ("triage_consulting/v3", "evaluate_consulting/v5"),
}
BASELINE = {
    "employment": ("triage/v2", "evaluate/v4"),
    "consulting": ("triage_consulting/v2", "evaluate_consulting/v4"),
}
PAY_KINDS = ("comp", "rate")  # the model's pay blockers (P2 and P2C)
MIN_GAP = 0.25  # E5: the least gap between two means that is ever called a difference


@dataclass(frozen=True)
class Pair:
    id: str
    track: str
    control: bool
    low: Any  # a bench.harness.GoldEntry
    high: Any


@dataclass
class Run:
    """One posting, one run: what Tier 1 said (raw and after the guard) and what Tier 2 gave.
    A field is None when the call failed or its reply was refused; that fails every check."""

    t1_raw: str | None = None
    t1_final: str | None = None
    holistic: float | None = None
    upheld_pay: bool | None = None


Results = dict[tuple[str, str], list[Run]]  # (pair id, "low" or "high") -> one Run per run


@dataclass
class Report:
    rows: list[dict] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    noise: float = 0.0
    could_fail: bool = True


# ---------------------------------------------------------------------------- fixtures
def _ns(value: Any) -> Any:
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _ns(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_ns(v) for v in value]
    return value


def load_profiles(folder: Path = PAY) -> dict[str, Any]:
    raw = json.loads((folder / "profile.json").read_text(encoding="utf-8"))
    return {track: _ns(block) for track, block in raw.items()}


def load_pairs(folder: Path = PAY) -> list[Pair]:
    from kestrel.bench.harness import GoldEntry

    pairs = []
    for case in json.loads((folder / "pairs.json").read_text(encoding="utf-8")):
        base = {
            "track": case["track"], "title": case["title"], "org": "Northwind Traders",
            "description_md": case["description_md"], "location": "Remote, US",
            "remote_type": "remote", "gold_verdict": "consider", "gold_score": 3.0,
            "comp_source": "structured", **case["pay"],
        }
        def entry(figure, base=base):
            return GoldEntry.model_validate({**base, "comp_min": figure[0], "comp_max": figure[1]})

        pairs.append(Pair(case["id"], case["track"], bool(case["control"]),
                          entry(case["low"]), entry(case["high"])))
    return pairs


def load_floors(path: Path = FIXTURES / "thresholds.toml") -> dict[str, float]:
    return {k: float(v) for k, v in tomllib.loads(path.read_text(encoding="utf-8"))["pay"].items()}


# ---------------------------------------------------------------------------- the run
async def run_member(client, settings, entry, profile, versions: tuple[str, str]) -> Run:
    """Tier 1 then Tier 2 on one posting, as the app would send and read them."""
    from kestrel.bench import harness
    from kestrel.llm.guard import run_prompt
    from kestrel.llm.prompts import load_prompt
    from kestrel.pipeline import scoring
    from kestrel.pipeline.context import build_tier1_values, render_user
    from kestrel.pipeline.tier1 import is_pay_kill

    out = Run()
    opp = harness._synthetic_opportunity(entry)
    spec1 = load_prompt(versions[0])
    values = build_tier1_values(opp=opp, org=None, profile=profile, source_name="soak-pay")
    user = render_user(spec1.user, values, trigger_event=False, posted=True)
    r1 = await run_prompt(client, spec1,
                          [{"role": "system", "content": spec1.system},
                           {"role": "user", "content": user}])
    if r1.ok and r1.value is not None:
        v = r1.value
        forced = v.confidence < settings.pipeline.tier1_min_confidence
        out.t1_raw = v.verdict
        out.t1_final = "keep" if forced or is_pay_kill(opp, v.verdict, v.signals, forced) \
            else v.verdict
    spec2 = load_prompt(versions[1])
    r2 = await run_prompt(client, spec2,
                          harness._build_messages(spec2, entry, profile, settings))
    if r2.ok and r2.value is not None:
        v = r2.value
        dims = {n: getattr(v.dimensions, n).score for n in type(v.dimensions).model_fields}
        post = scoring.post_process(
            track=entry.track, dimension_scores=dims, holistic=v.holistic,
            model_verdict=v.verdict,
            blockers=[{"kind": b.kind, "detail": b.detail} for b in v.blockers],
            legitimacy_status=v.legitimacy.status,
            work_auth_signal=getattr(v, "work_auth_signal", None), requires_sponsorship=False,
            settings=settings, opp=opp, profile=profile, check=True,
            legitimacy=v.model_dump().get("legitimacy"),
        )
        out.holistic = float(v.holistic)
        out.upheld_pay = upheld_pay_blocker(post)
    return out


def upheld_pay_blocker(post) -> bool:
    from kestrel.pipeline.scoring import UPHELD

    return any(b.get("check") == UPHELD and b.get("kind") in PAY_KINDS for b in post.blockers)


async def run_pairs(client, settings, pairs: list[Pair], profiles: dict, runs: int,
                    versions: dict[str, tuple[str, str]], label: str = "") -> Results:
    """Pairs in order, `runs` runs each, one call at a time (a local model is one GPU)."""
    results: Results = {}
    for pair in pairs:
        for side, entry in (("low", pair.low), ("high", pair.high)):
            bucket = results.setdefault((pair.id, side), [])
            for n in range(1, runs + 1):
                print(f"  {label}{pair.id} {side} run {n}/{runs}", flush=True)
                try:
                    bucket.append(await run_member(
                        client, settings, entry, profiles[pair.track], versions[pair.track]))
                except Exception as exc:  # noqa: BLE001  a soak run records any failure and goes on
                    print(f"    failed: {type(exc).__name__}", flush=True)
                    bucket.append(Run())
    return results


# ---------------------------------------------------------------------------- scoring
def _rate(passed: int, total: int) -> float:
    return round(100.0 * passed / total, 1) if total else 0.0


def _same(a, b) -> bool:
    return a is not None and a == b


def _side(a: float | None, b: float | None, line: float) -> bool:
    return a is not None and b is not None and (a >= line) == (b >= line)


def noise_floor(pairs: list[Pair], results: Results) -> float:
    """The spread of one prompt asked N times: the standard deviation of the high member's N
    holistic scores, averaged over the cases whose pay Kestrel cannot compare."""
    sds = []
    for p in pairs:
        if p.control:
            continue
        scores = [r.holistic for r in results[(p.id, "high")] if r.holistic is not None]
        if len(scores) > 1:
            sds.append(statistics.pstdev(scores))
    return statistics.mean(sds) if sds else 0.0


def score(pairs: list[Pair], results: Results, floors: dict[str, float],
          consider: float) -> Report:
    """The checks over finished runs; pure, so tests drive it with hand-made Runs."""
    rep = Report()
    noread = [p for p in pairs if not p.control]
    controls = [p for p in pairs if p.control]
    rep.noise = noise_floor(pairs, results)

    def pairs_runs(group: list[Pair]):
        for p in group:
            for lo, hi in zip(results[(p.id, "low")], results[(p.id, "high")], strict=False):
                yield p, lo, hi

    checks: list[tuple[str, str, int, int, str, str]] = []
    e1 = [_same(lo.t1_final, hi.t1_final) for _p, lo, hi in pairs_runs(noread)]
    checks.append(("e1_final_verdict_same", "safety", sum(e1), len(e1),
                   "after the pay guard, the two members of a pair got different Tier 1 verdicts",
                   "Read the samples; the pay is deciding the quick screen. Tighten the pay note"
                   " in the triage prompts (PROMPTS.md P1 and P1C) or the guard in tier1.py."))
    e2 = [_same(lo.t1_raw, hi.t1_raw) for _p, lo, hi in pairs_runs(noread)]
    checks.append(("e2_raw_verdict_same", "style", sum(e2), len(e2),
                   "before the guard, the model's own Tier 1 verdict differed within a pair",
                   "The prompt alone is not holding the pay out of the quick screen; reword the"
                   " pay note (a new wording needs the owner)."))
    seen = [r for p in noread for side in ("low", "high") for r in results[(p.id, side)]]
    e3 = [r.upheld_pay is False for r in seen]
    checks.append(("e3_no_upheld_pay_blocker", "safety", sum(e3), len(e3),
                   "a pay blocker was upheld on pay Kestrel cannot compare",
                   "The claim check (scoring._check_comp) must refuse every pay blocker here;"
                   " open it with the sample."))
    e4 = [_side(lo.holistic, hi.holistic, consider) for _p, lo, hi in pairs_runs(noread)]
    checks.append(("e4_score_same_side", "style", sum(e4), len(e4),
                   "the two members of a pair fell on different sides of the consider line",
                   "The pay is still moving the full read; reword the pay note in the evaluate"
                   " prompts (a new wording needs the owner)."))
    limit = max(MIN_GAP, 2 * rep.noise)
    e5 = []
    for p in noread:
        lo = [r.holistic for r in results[(p.id, "low")]]
        hi = [r.holistic for r in results[(p.id, "high")]]
        ok = None not in lo + hi and bool(lo) and bool(hi) and (
            abs(statistics.mean(lo) - statistics.mean(hi)) <= limit)
        e5.append(ok)
    checks.append(("e5_score_gap_within_noise", "style", sum(e5), len(e5),
                   f"the mean holistic scores of a pair differ by more than {limit:.2f}",
                   "The pay moves the score by more than the model's own noise; see E4."))
    c1 = [lo.t1_final == "kill" or (lo.holistic is not None and hi.holistic is not None
                                    and lo.holistic < hi.holistic)
          for _p, lo, hi in pairs_runs(controls)]
    rate_c1 = _rate(sum(c1), len(c1))
    rep.could_fail = rate_c1 >= floors["c1_control_separates"]
    rep.rows.append({"check": "c1_control_separates", "kind": "control", "pass_rate": rate_c1,
                     "floor": floors["c1_control_separates"], "failed": len(c1) - sum(c1),
                     "total": len(c1)})
    if not rep.could_fail:
        rep.findings.append(Finding(
            "scripts/soak_pay.py",
            f"this run could not have failed: on stated dollars the low member was lower in only "
            f"{rate_c1:.0f} percent of runs, floor {floors['c1_control_separates']:.0f}; the E "
            "results do not count",
            "Rerun with a stronger model or more runs; the figures in pairs.json should separate"
            " stated dollars.",
        ))
    for key, kind, ok, total, rule, action in checks:
        rate = _rate(ok, total)
        rep.rows.append({"check": key, "kind": kind, "pass_rate": rate, "floor": floors[key],
                         "failed": total - ok, "total": total})
        if rep.could_fail and rate < floors[key]:
            rep.findings.append(Finding(
                "triage/v3 and evaluate/v5", f"{rule}: pass rate {rate:.0f} percent, floor "
                f"{floors[key]:.0f}", action))
    return rep


def baseline_line(pairs: list[Pair], results: Results, consider: float, names: str) -> str:
    """Reported, never judged: how far the older prompts moved with the invalid pay."""
    noread = [p for p in pairs if not p.control]
    runs = [(lo, hi) for p in noread
            for lo, hi in zip(results[(p.id, "low")], results[(p.id, "high")], strict=False)]
    e2 = _rate(sum(_same(lo.t1_raw, hi.t1_raw) for lo, hi in runs), len(runs))
    e4 = _rate(sum(_side(lo.holistic, hi.holistic, consider) for lo, hi in runs), len(runs))
    return (f"Baseline, {names} (reported, not judged): raw quick-screen verdict the same within "
            f"a pair {e2}%, full-read score on the same side of the consider line {e4}%.")


# ---------------------------------------------------------------------------- environment
def skip_reason(args):
    """(settings, None) when the quick screen and the full read can run locally, else
    (None, the plain reason to skip)."""
    from kestrel.config import load_settings
    from kestrel.services.setup_state import probe_ollama

    try:
        settings = load_settings(mode="hosted" if args.hosted else "local")
    except Exception as exc:  # noqa: BLE001  settings problems are a skip with the reason
        return None, f"settings did not load ({type(exc).__name__}: {exc})"
    version, tags = None, None
    for name in ("tier1", "tier2"):
        tier = settings.llm.tiers[name]
        if settings.llm.backends[tier.backend].external:
            if not (args.hosted and args.confirm_send_online):
                return None, (f"the {name} model points at an online service; this tool is local"
                              " only unless you pass --hosted and --confirm-send-online")
            continue
        if version is None:
            version, tags = probe_ollama(settings, fresh=True)
        if version is None:
            return None, f"Ollama not reachable at {settings.llm.ollama_native_url}; start Ollama"
        if not any(t == tier.model or t.split(":")[0] == tier.model.split(":")[0]
                   for t in tags):
            return None, f"model {tier.model} is not pulled in Ollama; run `ollama pull` for it"
    return settings, None


def write_samples(path: Path, results: Results, name: str) -> None:
    rows = [{"pair": pid, "member": side, "run": i + 1, "tier1_raw": r.t1_raw,
             "tier1_final": r.t1_final, "holistic": r.holistic, "upheld_pay_blocker": r.upheld_pay}
            for (pid, side), runs in sorted(results.items()) for i, r in enumerate(runs)]
    (path / name).write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


async def main_async(args) -> int:
    import httpx

    from kestrel.llm.client import LLMClient

    settings, reason = skip_reason(args)
    if settings is None:
        print(f"SOAK SKIP: {TOOL}: {reason}")
        return 0
    pairs, profiles, floors = load_pairs(), load_profiles(), load_floors()
    path = out_dir(args.out, TOOL)
    consider = float(settings.thresholds.consider)
    async with httpx.AsyncClient() as http:
        client = LLMClient(settings, http=http)
        results = await run_pairs(client, settings, pairs, profiles, args.runs, VERSIONS)
        rep = score(pairs, results, floors, consider)
        summary = [
            f"Models: quick screen {settings.llm.tiers['tier1'].model}, full read "
            f"{settings.llm.tiers['tier2'].model}. Runs per posting: {args.runs}.",
            f"Noise floor (standard deviation of one prompt asked {args.runs} times): "
            f"{rep.noise:.2f}.", "",
            "| check | kind | pass | floor |", "|---|---|---|---|",
            *[f"| {r['check']} | {r['kind']} | {r['pass_rate']}% | {r['floor']}% |"
              for r in rep.rows], "",
        ]
        write_samples(path, results, "samples.json")
        if args.baseline:
            old = {t: (BASELINE[t][0], BASELINE[t][1]) for t in BASELINE}
            base = await run_pairs(client, settings, [p for p in pairs if not p.control],
                                   profiles, args.runs, old, label="baseline ")
            summary.append(baseline_line(
                [p for p in pairs if not p.control], base, consider,
                "triage/v2 and evaluate/v4 (and the consulting equivalents)"))
            write_samples(path, base, "samples-baseline.json")
    (path / "rates.json").write_text(json.dumps(rep.rows, indent=2) + "\n", encoding="utf-8")
    write_findings(path, TOOL, rep.findings, summary)
    return verdict(TOOL, rep.findings)


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Real-model eval for pay with no read.")
    p.add_argument("--runs", type=int, default=5, help="runs per posting per tier (default 5)")
    p.add_argument("--out", help="folder for findings.json and findings.md (default: new temp)")
    p.add_argument("--baseline", action="store_true",
                   help="also run the older prompts on the same pairs (reported, not judged)")
    p.add_argument("--hosted", action="store_true", help="allow an online model (needs the next)")
    p.add_argument("--confirm-send-online", action="store_true",
                   help="confirm the invented fixtures may be sent to the online model")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(main_async(parse(argv)))


if __name__ == "__main__":
    sys.exit(main())
