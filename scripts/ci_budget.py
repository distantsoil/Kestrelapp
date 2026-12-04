"""p50, p95 and the Windows 75 minute budget verdict from CI durations (D-CI-1006).

Two uses, both print markdown and always exit 0 (advice, never a gate):

    # inside a job: this run's own wall time, epoch seconds from `date +%s`
    python scripts/ci_budget.py one --start 1700000000 --end 1700004000 --label "Pytest stage"

    # on a workstation: the last runs of the workflow (a job list works too)
    gh run list --workflow ci.yml --branch main --status completed --limit 20 \
        --json conclusion,startedAt,updatedAt > runs.json
    python scripts/ci_budget.py runs runs.json --label "CI run on main"

`gh run list` reports whole runs, so its duration is the slowest job (Windows) plus queueing. A
job row from `gh run view --json jobs` (startedAt, completedAt) works the same way. Cancelled
and unfinished rows are skipped: a cancelled run has no finish time worth comparing.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path

BUDGET_MINUTES = 75
BUDGET_SECONDS = BUDGET_MINUTES * 60.0
MIN_RUNS = 5  # CLAUDE.md hard rule 6: fewer than five observations is labeled insufficient
_DONE = {"success", "failure"}


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile: the smallest value with at least pct percent at or below it."""
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[rank - 1]


def _stamp(text: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def durations_from_rows(rows: list[dict]) -> list[float]:
    """Seconds from startedAt to completedAt (or updatedAt) for each finished row."""
    out: list[float] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("conclusion") not in _DONE:
            continue
        start = _stamp(row.get("startedAt"))
        end = _stamp(row.get("completedAt") or row.get("updatedAt"))
        if start is None or end is None or end < start:
            continue
        out.append((end - start).total_seconds())
    return out


def _verdict(seconds: float) -> str:
    if seconds <= BUDGET_SECONDS:
        return f"Within the {BUDGET_MINUTES} minute budget."
    return f"Over the {BUDGET_MINUTES} minute budget."


def summarize(durations: list[float], label: str) -> str:
    head = f"### {label}: time against the {BUDGET_MINUTES} minute budget\n\n"
    n = len(durations)
    if n == 0:
        return head + "No completed runs to measure.\n"
    p50, p95 = percentile(durations, 50), percentile(durations, 95)
    line = (f"{n} runs: p50 {p50 / 60:.1f} min, p95 {p95 / 60:.1f} min, "
            f"max {max(durations) / 60:.1f} min.")
    if n < MIN_RUNS:
        return head + f"{line} Insufficient data for a verdict (fewer than {MIN_RUNS} runs).\n"
    return head + f"{line} {_verdict(p95)}\n"


def single(seconds: float, label: str, exit_code: str | None = None) -> str:
    """One run's wall time. With `exit_code` given, a pytest that did not exit 0 (or never
    reported an exit code) is a failed trial: its time is not a measurement, so no verdict."""
    head = f"### {label}: time against the {BUDGET_MINUTES} minute budget\n\n"
    if exit_code is not None:
        code = exit_code.strip()
        if code in ("", "unknown"):
            return head + "Trial FAILED: pytest did not finish; timing not valid.\n"
        if code != "0":
            return head + f"Trial FAILED: pytest exited {code}; timing not valid.\n"
    return (head + f"{seconds / 60:.1f} min in this single run (one run gives no p95). "
            f"{_verdict(seconds)}\n")


def _unavailable(exc: Exception) -> str:
    return f"Budget summary unavailable: {type(exc).__name__}: {exc}\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="mode", required=True)
    runs = sub.add_parser("runs", help="durations from a `gh run list --json` file")
    runs.add_argument("file", type=Path)
    one = sub.add_parser("one", help="this run's wall time from two epoch-second clocks")
    one.add_argument("--start", required=True)
    one.add_argument("--end", required=True)
    one.add_argument("--exit-code", default=None,
                     help="pytest's exit code; anything but 0 prints a failure, not a verdict")
    for p in (runs, one):
        p.add_argument("--label", default="Windows job")
    args = ap.parse_args(argv)
    try:
        if args.mode == "runs":
            rows = json.loads(args.file.read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                raise ValueError("expected a JSON list of runs")
            sys.stdout.write(summarize(durations_from_rows(rows), args.label))
        else:
            sys.stdout.write(single(float(args.end) - float(args.start), args.label,
                                         args.exit_code))
    except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
        sys.stdout.write(_unavailable(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
