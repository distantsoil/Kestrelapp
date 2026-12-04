"""Sum pytest time per test file from a junit xml and print a markdown table (D-CI-1005).

CI runs `pytest --junitxml=...` and appends this script's output to $GITHUB_STEP_SUMMARY so each
run shows where its minutes went:

    python scripts/junit_timing.py pytest-junit.xml [--top 25]

It only reads the report. A missing or unreadable file prints one line saying so and exits 0,
because a timing summary must never fail the job (the workflow step is also continue-on-error).
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET  # noqa: S405 - reads the report our own pytest just wrote
from collections import defaultdict
from pathlib import Path


def per_file_seconds(report: Path) -> tuple[dict[str, float], int]:
    """Return seconds and test count per test file, from the testcase `classname` attribute."""
    seconds: dict[str, float] = defaultdict(float)
    count = 0
    for case in ET.parse(report).getroot().iter("testcase"):  # noqa: S314
        # classname is "tests.test_x" or "tests.test_x.TestY"; the file is the module part.
        parts = (case.get("classname") or "unknown").split(".")
        module = [p for p in parts if not p[:1].isupper()]
        name = "/".join(module) + ".py"
        try:
            seconds[name] += float(case.get("time") or 0.0)
        except ValueError:
            continue
        count += 1
    return dict(seconds), count


def render(seconds: dict[str, float], count: int, top: int = 25, workers: int = 1) -> str:
    total = sum(seconds.values())
    lines = [
        "### Test time per file",
        "",
        f"{count} tests in {len(seconds)} files, {total / 60:.1f} minutes of test time "
        "(sum of per-test durations; collection is not included).",
    ]
    if workers > 1:
        lines += [
            "",
            f"Run on {workers} parallel workers: the sum is CPU-style test time and is larger "
            "than the wall time of the pytest step.",
        ]
    lines += [
        "",
        "| # | File | Seconds | Share |",
        "|---|---|---:|---:|",
    ]
    ranked = sorted(seconds.items(), key=lambda kv: kv[1], reverse=True)[:top]
    for rank, (name, secs) in enumerate(ranked, 1):
        share = 100 * secs / total if total else 0.0
        lines.append(f"| {rank} | `{name}` | {secs:.1f} | {share:.1f}% |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("report", type=Path)
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--workers", type=int, default=1, help="xdist workers the run used")
    args = ap.parse_args(argv)
    try:
        seconds, count = per_file_seconds(args.report)
    except (OSError, ET.ParseError) as exc:
        sys.stdout.write(f"Timing summary unavailable: {type(exc).__name__}: {exc}\n")
        return 0
    sys.stdout.write(render(seconds, count, args.top, args.workers))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
