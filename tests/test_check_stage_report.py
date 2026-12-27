"""scripts/check.py stage reporting (D-GATE-3341, D-GATE-3342): an end-of-run list of every
step's wall time on pass and on failure, in every tier, with the gate's last line unchanged; and
pytest's slowest-tests report on every pytest run the gate starts."""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "scripts" / "check.py"
HEADER = "==> stage times (wall clock, in run order):"


@pytest.fixture(autouse=True)
def _no_caller_worker_settings(monkeypatch):
    """Worker settings exported by the caller do not reach these tests."""
    for name in ("KESTREL_BROWSER_WORKERS", "KESTREL_TEST_WORKERS", "KESTREL_KEEP_GOING"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def check(monkeypatch, tmp_path):
    monkeypatch.delenv("KESTREL_TEST_WORKERS", raising=False)
    monkeypatch.delenv("KESTREL_KEEP_GOING", raising=False)
    monkeypatch.delenv("KESTREL_DIFF_BASE", raising=False)
    spec = importlib.util.spec_from_file_location("check_stage_report", CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # No real git, lint, coverage or pytest: every step is a stand-in that passes.
    monkeypatch.setattr(module, "_plan_diff_guards", lambda: ([], {}, []))
    monkeypatch.setattr(module, "_changed_selection", lambda: ([], []))
    monkeypatch.setattr(module, "_run", lambda *args: True)
    monkeypatch.setattr(module, "_static_gates", lambda: True)
    monkeypatch.setattr(module, "_export_lint", lambda *args: True)
    monkeypatch.setattr(module, "_stress_gate", lambda *args: True)
    monkeypatch.setattr(module, "_coverage_step", lambda *args: True)
    monkeypatch.setattr(module, "_red_first_gate", lambda: True)
    monkeypatch.setattr(module, "_skips_allowed", lambda *args: True, raising=False)
    monkeypatch.setattr(module, "_known_facts_line", lambda: None)
    monkeypatch.setattr(module.test_floor, "debt_history_problems", lambda *a: [], raising=False)
    monkeypatch.setattr(module, "FAILFAST_RECORD", tmp_path / "failfast-last.json")
    monkeypatch.setattr(module.subprocess, "run",
                        lambda *args, **kwargs: argparse.Namespace(stdout="", returncode=0))

    def fake_pytest(cmd, extra_env=None):
        module.LAST_RUN["exit"], module.LAST_RUN["passed"] = 0, 3
        return True, []

    monkeypatch.setattr(module, "_run_pytest", fake_pytest)
    return module


def _lines(capsys) -> list[str]:
    return [line for line in capsys.readouterr().out.splitlines() if line.strip()]


def _rows(lines: list[str]) -> list[str]:
    """The step labels of the summary, in the order printed, ending with "total"."""
    at = lines.index(HEADER)
    rows = []
    for line in lines[at + 1:]:
        if not (match := re.fullmatch(r" *\d+s  (.+)", line)):
            break
        rows.append(match.group(1))
    return rows


def test_a_passing_full_gate_lists_every_stage_and_still_ends_with_its_pass_line(check, capsys):
    assert check.main([]) == 0
    lines = _lines(capsys)
    assert _rows(lines) == ["ruff", "static checks", "export lint and ship preflight",
                            "S5 last failures", "S7 suite", "S8 stress", "S10 coverage",
                            "S11 red-first", "total"]
    assert lines[-1] == "Ready to push."
    assert lines.index(HEADER) < len(lines) - 1


@pytest.mark.parametrize("stage", ["S7 suite", "S6 browser"])
def test_a_skip_that_is_not_allowed_stops_the_full_gate_at_its_stage(
        check, monkeypatch, capsys, stage):
    """Each stage hands over the report its own pytest run wrote (#328, D-GATE-37701)."""
    browser = stage == "S6 browser"
    monkeypatch.setattr(check, "_plan_diff_guards",
                        lambda: (["tests/test_nav_browser.py"] if browser else [], {}, []))
    monkeypatch.setattr(check, "_browser_evidence_gate", lambda *args: True)
    written, read = [], []
    monkeypatch.setattr(check, "_run_pytest", lambda cmd, extra_env=None: (
        written.append(cmd[cmd.index("--junitxml") + 1] if "--junitxml" in cmd else None)
        or True, []))
    monkeypatch.setattr(check, "_skips_allowed", lambda path: read.append(str(path)) or False,
                        raising=False)
    assert check.main([]) == 1
    assert read == written[:1] and written[0] is not None
    assert _rows(_lines(capsys))[-2:] == [stage, "total"]


def test_a_failing_full_gate_lists_the_stages_that_ran_and_keeps_its_last_line(
        check, monkeypatch, capsys):
    def stress_fails(*args):
        print("Not ready to push: the stress run failed (1 condition(s): an invented one).")
        return False

    monkeypatch.setattr(check, "_stress_gate", stress_fails)
    assert check.main([]) == 1
    lines = _lines(capsys)
    rows = _rows(lines)
    assert rows[-2:] == ["S8 stress", "total"] and "S10 coverage" not in rows
    assert re.fullmatch(r" *\d+s  total", lines[-2])
    assert lines[-1] ==("Not ready to push: the stress run failed (1 condition(s): an "
                         "invented one).")
    assert "Ready to push." not in lines


@pytest.mark.parametrize(("argv", "suite"), [(["--quick"], "quick tests"),
                                             (["--fast"], "S7 suite")])
def test_light_tiers_list_their_steps_and_keep_their_pass_line(check, capsys, argv, suite):
    assert check.main(argv) == 0
    lines = _lines(capsys)
    assert _rows(lines) == ["ruff", "static checks", "export lint and ship preflight", suite,
                            "total"]
    assert lines[-1] == check.PASS_LINES[argv[0].lstrip("-")]


def test_a_failing_light_tier_lists_its_steps_and_keeps_its_last_line(check, monkeypatch, capsys):
    monkeypatch.setattr(check, "_run_pytest", lambda cmd, extra_env=None: (False, []))
    assert check.main(["--quick"]) == 1
    lines = _lines(capsys)
    assert _rows(lines)[-2:] == ["quick tests", "total"]
    assert lines[-1] == "Not ready to push: fix the failure above first."


@pytest.mark.parametrize("ok", [True, False])
def test_the_stress_tier_lists_its_steps_on_pass_and_on_failure(check, monkeypatch, capsys, ok):
    def stress(*args):
        if not ok:
            print("Not ready to push: the stress run failed (1 condition(s): an invented one).")
        return ok

    monkeypatch.setattr(check, "_stress_gate", stress)
    assert check.main(["--stress"]) == (0 if ok else 1)
    lines = _lines(capsys)
    assert _rows(lines) == ["export lint and ship preflight", "stress", "total"]
    assert lines[-1] == (check.PASS_LINES["stress"] if ok else
                         "Not ready to push: the stress run failed (1 condition(s): an "
                         "invented one).")


def test_a_failure_in_the_report_never_changes_the_result(check, monkeypatch, capsys):
    def broken(*args):
        raise ValueError("an invented reporting fault")

    monkeypatch.setattr(check, "stage_report", broken)
    assert check.main([]) == 0
    lines = _lines(capsys)
    assert HEADER not in lines
    assert lines[-1] == "Ready to push."


def test_the_closing_lines_of_a_failed_stage_stay_together_after_the_stage_times(
        check, monkeypatch, capsys):
    def suite_fails(cmd, extra_env=None):
        first = Path(cmd[cmd.index(check.FAILFAST_OPTION) + 1])
        first.write_text("tests/test_invented.py::test_one", encoding="utf-8")
        check.LAST_RUN["exit"], check.LAST_RUN["passed"] = 1, 0
        return False, []

    monkeypatch.setattr(check, "_run_pytest", suite_fails)
    assert check.main([]) == 1
    lines = _lines(capsys)
    at = lines.index("FIRST FAILURE in stage S7 suite: tests/test_invented.py::test_one")
    assert re.fullmatch(r" *\d+s  total", lines[at - 1])
    assert lines[at + 1:] == ["Skipped tests: 0",
                              "Not ready to push: fix the failure above first."]


def test_the_debt_line_stays_last(check, monkeypatch, capsys):
    debt = argparse.Namespace(DEBT_LINE="Inherited debt: an invented closing line.",
                              PLATFORM=check.sys.platform)
    monkeypatch.setattr(check, "_red_first_gate", lambda: check._DEBT_RUN.append(debt) or True)
    assert check.main([]) == 1  # the debt line is never a pass (D-GATE-1001)
    lines = _lines(capsys)
    assert _rows(lines)[-1] == "total"
    assert lines[-1] == "Inherited debt: an invented closing line."
    assert re.fullmatch(r" *\d+s  total", lines[-2])


def test_closing_lines_held_before_a_crash_are_still_printed(check, monkeypatch, capsys):
    def stress_crashes(*args):
        print("Not ready to push: an invented failure before a crash.")
        raise RuntimeError("an invented crash")

    monkeypatch.setattr(check, "_stress_gate", stress_crashes)
    with pytest.raises(RuntimeError):
        check.main([])
    lines = _lines(capsys)
    assert _rows(lines)[-2:] == ["S8 stress", "total"]
    assert lines[-1] == "Not ready to push: an invented failure before a crash."


def test_the_recorded_quick_run_still_records_its_pass_line(check, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(check, "_head_of", lambda root: "b" * 40)
    monkeypatch.setattr(check, "_tree_changes", lambda root: [])
    assert check._recorded_quick(["--quick"], tmp_path) == 0
    record = (tmp_path / check.QUICK_RECORD).read_text(encoding="utf-8")
    assert '"last_line": "Quick checks passed; run the full check before pushing."' in record
    assert '"passed": true' in record
    assert HEADER in _lines(capsys)


def test_a_callers_pytest_settings_never_choose_what_the_gate_runs(monkeypatch, tmp_path):
    """PYTEST_ADDOPTS="-k one" in the shell would pass a gate that ran one test (#328)."""
    (tmp_path / "test_two.py").write_text(
        "def test_one():\n    pass\n\n\ndef test_other():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k one")
    monkeypatch.setenv("PYTEST_PLUGINS", "invented_missing_plugin")
    spec = importlib.util.spec_from_file_location("check_callers_settings", CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.diff_gate, "ROOT", tmp_path)
    ok, _skips = module._run_pytest([sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
                                     "--basetemp", str(tmp_path / "t"), "--rootdir",
                                     str(tmp_path), str(tmp_path)])
    assert ok is True and module.LAST_RUN["passed"] == 2


def test_every_pytest_run_asks_for_the_slowest_tests_and_keeps_the_command_end(monkeypatch,
                                                                            capsys):
    spec = importlib.util.spec_from_file_location("check_real_pytest", CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    seen = []

    class Proc:
        stdout = iter(["3 passed in 1s\n"])

        def wait(self):
            return 0

    monkeypatch.setattr(module.subprocess, "Popen", lambda cmd, **k: seen.append(cmd) or Proc())
    ok, _skips = module._run_pytest(["py", "-m", "pytest", "-q", "--cov-report="])
    assert ok is True and module.LAST_RUN["passed"] == 3
    assert seen == [["py", "-m", "pytest", "--durations=10", "-q", "--cov-report="]]
    assert "==> pytest: py -m pytest --durations=10 -q --cov-report=" in capsys.readouterr().out
