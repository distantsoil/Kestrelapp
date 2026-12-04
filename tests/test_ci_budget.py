"""scripts/ci_budget.py: p50, p95 and the 75 minute verdict from run durations (D-CI-1006).

Synthetic durations only; `gh` is never called.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "ci_budget_under_test", Path(__file__).resolve().parent.parent / "scripts" / "ci_budget.py"
)
budget = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(budget)

MIN = 60.0


def test_percentile_is_nearest_rank():
    data = [float(n) for n in range(1, 101)]
    assert budget.percentile(data, 50) == 50.0
    assert budget.percentile(data, 95) == 95.0
    assert budget.percentile([7.0], 95) == 7.0
    assert budget.percentile([3.0, 1.0, 2.0], 50) == 2.0


def test_budget_is_75_minutes():
    assert budget.BUDGET_SECONDS == 75 * MIN


def test_summary_inside_budget_names_p50_p95_and_sample_size():
    secs = [(40 + n) * MIN for n in range(10)]  # 40..49 minutes
    out = budget.summarize(secs, "Windows job")
    assert "10 runs" in out
    assert "p50 44.0 min" in out and "p95 49.0 min" in out
    assert "Within the 75 minute budget" in out


def test_summary_over_budget_is_called_out():
    secs = [(70 + n) * MIN for n in range(10)]  # 70..79 minutes, p95 79
    out = budget.summarize(secs, "Windows job")
    assert "p95 79.0 min" in out
    assert "Over the 75 minute budget" in out


def test_p95_exactly_at_the_budget_is_within():
    secs = [75 * MIN] * 6
    assert "Within the 75 minute budget" in budget.summarize(secs, "x")


def test_fewer_than_five_runs_is_insufficient_not_a_verdict():
    out = budget.summarize([100 * MIN, 101 * MIN, 99 * MIN], "Windows job")
    assert "3 runs" in out and "Insufficient data" in out
    assert "Over the 75 minute budget" not in out and "Within the 75 minute budget" not in out


def test_no_runs_says_so():
    assert "No completed runs" in budget.summarize([], "Windows job")


def test_one_run_reports_its_own_wall_time_against_the_budget():
    assert "113.0 min" in budget.single(113 * MIN, "Pytest stage")
    assert "Over the 75 minute budget" in budget.single(113 * MIN, "Pytest stage")
    assert "Within the 75 minute budget" in budget.single(40 * MIN, "Pytest stage")
    assert "single run" in budget.single(40 * MIN, "Pytest stage")


def test_durations_from_gh_run_list_json_skips_unfinished_and_cancelled():
    rows = [
        {"conclusion": "success", "startedAt": "2026-12-01T10:00:00Z",
         "updatedAt": "2026-12-01T11:30:00Z"},
        {"conclusion": "failure", "startedAt": "2026-12-01T10:00:00Z",
         "updatedAt": "2026-12-01T10:45:30Z"},
        {"conclusion": "cancelled", "startedAt": "2026-12-01T10:00:00Z",
         "updatedAt": "2026-12-01T12:00:00Z"},
        {"conclusion": "", "startedAt": "2026-12-01T10:00:00Z",
         "updatedAt": "2026-12-01T10:05:00Z"},
        {"conclusion": "success", "startedAt": "garbage", "updatedAt": "2026-12-01T10:05:00Z"},
        {"conclusion": "success", "startedAt": "2026-12-01T10:00:00Z",
         "completedAt": "2026-12-01T10:20:00Z"},  # a job row carries completedAt
    ]
    assert budget.durations_from_rows(rows) == [90 * MIN, 45.5 * MIN, 20 * MIN]


def test_main_reads_runs_from_a_file_and_prints_the_summary(tmp_path, capsys):
    rows = [{"conclusion": "success", "startedAt": "2026-12-01T10:00:00Z",
             "updatedAt": f"2026-12-01T11:{n:02d}:00Z"} for n in range(5, 15)]
    path = tmp_path / "runs.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    assert budget.main(["runs", str(path), "--label", "Windows job"]) == 0
    assert "10 runs" in capsys.readouterr().out


def test_main_never_fails_on_a_missing_or_broken_file(tmp_path, capsys):
    assert budget.main(["runs", str(tmp_path / "missing.json")]) == 0
    assert "unavailable" in capsys.readouterr().out
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert budget.main(["runs", str(bad)]) == 0
    assert "unavailable" in capsys.readouterr().out


def test_main_one_prints_the_single_run_verdict(capsys):
    assert budget.main(["one", "--start", "1000", "--end", str(1000 + 80 * 60),
                        "--label", "Pytest stage"]) == 0
    out = capsys.readouterr().out
    assert "80.0 min" in out and "Over the 75 minute budget" in out


def test_main_one_with_a_missing_clock_prints_unavailable(capsys):
    assert budget.main(["one", "--start", "", "--end", "5", "--label", "x"]) == 0
    assert "unavailable" in capsys.readouterr().out


def test_a_failed_pytest_measurement_prints_no_budget_verdict():
    out = budget.single(40 * MIN, "Pytest stage", exit_code="1")
    assert "Trial FAILED: pytest exited 1; timing not valid" in out
    assert "Within the 75 minute budget" not in out and "Over the 75 minute budget" not in out
    assert "40.0 min" not in out


def test_a_pytest_that_never_reported_an_exit_code_is_not_a_valid_measurement():
    for missing in ("", "unknown"):
        out = budget.single(40 * MIN, "Pytest stage", exit_code=missing)
        assert "Trial FAILED: pytest did not finish; timing not valid" in out
        assert "Within the 75 minute budget" not in out


def test_a_clean_exit_code_still_gets_the_verdict():
    out = budget.single(40 * MIN, "Pytest stage", exit_code="0")
    assert "Within the 75 minute budget" in out and "FAILED" not in out


def test_main_one_with_a_failing_exit_code_labels_the_trial_failed(capsys):
    assert budget.main(["one", "--start", "1000", "--end", "2000", "--exit-code", "1",
                        "--label", "Whole job"]) == 0
    out = capsys.readouterr().out
    assert "Trial FAILED: pytest exited 1; timing not valid" in out
    assert "budget." not in out
