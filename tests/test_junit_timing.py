"""scripts/junit_timing.py: per-file test time from a junit xml (D-CI-1005). Invented data."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "junit_timing", Path(__file__).resolve().parent.parent / "scripts" / "junit_timing.py"
)
junit_timing = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(junit_timing)

SAMPLE = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="5">
<testcase classname="tests.test_alpha" name="test_a" time="1.5"/>
<testcase classname="tests.test_alpha.TestGroup" name="test_b" time="2.5"/>
<testcase classname="tests.test_beta" name="test_c" time="10.0"/>
<testcase classname="tests.sub.test_gamma" name="test_d" time="0.25"/>
<testcase classname="tests.test_beta" name="test_e" time="bad"/>
</testsuite></testsuites>
"""


def _report(tmp_path: Path, text: str = SAMPLE) -> Path:
    path = tmp_path / "junit.xml"
    path.write_text(text, encoding="utf-8")
    return path


def test_sums_time_per_file_and_counts_tests(tmp_path):
    seconds, count = junit_timing.per_file_seconds(_report(tmp_path))
    assert seconds == {
        "tests/test_alpha.py": 4.0,
        "tests/test_beta.py": 10.0,
        "tests/sub/test_gamma.py": 0.25,
    }
    assert count == 4  # the testcase with a non-numeric time is skipped


def test_render_ranks_heaviest_first_and_limits_rows(tmp_path):
    seconds, count = junit_timing.per_file_seconds(_report(tmp_path))
    out = junit_timing.render(seconds, count, top=2)
    rows = [line for line in out.splitlines() if line.startswith("| ") and "`" in line]
    assert len(rows) == 2
    assert "tests/test_beta.py" in rows[0] and "tests/test_alpha.py" in rows[1]
    assert "tests/sub/test_gamma.py" not in out
    assert "4 tests in 3 files" in out and "0.2 minutes" in out


def test_main_never_fails_on_a_missing_or_broken_report(tmp_path, capsys):
    assert junit_timing.main([str(tmp_path / "missing.xml")]) == 0
    assert "Timing summary unavailable" in capsys.readouterr().out
    assert junit_timing.main([str(_report(tmp_path, "<not xml"))]) == 0
    assert "Timing summary unavailable" in capsys.readouterr().out


def test_main_prints_the_table_for_a_good_report(tmp_path, capsys):
    assert junit_timing.main([str(_report(tmp_path)), "--top", "1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("### Test time per file") and "tests/test_beta.py" in out


def test_render_says_the_sum_is_not_wall_time_for_a_parallel_run(tmp_path):
    seconds, count = junit_timing.per_file_seconds(_report(tmp_path))
    assert "parallel workers" not in junit_timing.render(seconds, count)
    out = junit_timing.render(seconds, count, workers=4)
    assert "Run on 4 parallel workers" in out and "larger than the wall time" in out
    assert "| # | File | Seconds | Share |" in out


def test_main_passes_the_worker_count_through(tmp_path, capsys):
    assert junit_timing.main([str(_report(tmp_path)), "--workers", "4"]) == 0
    assert "Run on 4 parallel workers" in capsys.readouterr().out
