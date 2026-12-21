"""The non-blocking parallel Windows trial in ci.yml (D-CI-1006). Reads YAML only; no network."""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
TRIAL = "test-windows-xdist"


def _wf(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _trial() -> dict:
    return _wf("ci.yml")["jobs"][TRIAL]


def _runs(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in job["steps"])


def _needs(job: dict) -> list[str]:
    need = job.get("needs") or []
    return [need] if isinstance(need, str) else list(need)


def test_the_trial_can_never_fail_the_workflow():
    assert _trial()["continue-on-error"] is True


def test_the_trial_runs_on_push_to_main_only_never_on_a_pull_request():
    cond = str(_trial()["if"])
    assert "github.event_name == 'push'" in cond
    assert "pull_request" not in cond
    assert "github.repository == 'distantsoil/Kestrelapp'" in cond  # public repo only (D-CI-11)


def test_the_trial_is_windows_only_and_runs_the_suite_in_parallel():
    job = _trial()
    assert job["runs-on"] == "windows-latest"
    assert "strategy" not in job
    runs = _runs(job)
    assert "uv sync --extra dev" in runs
    assert "pytest" in runs and "-n 4" in runs and "--dist worksteal" in runs
    assert "--junitxml" in runs


def test_the_trial_keeps_the_per_test_timeout_working():
    """pyproject sets timeout = 60 and no timeout_method (Windows then uses the thread method,
    which stops a worker; xdist replaces it). The trial must not switch the timeout off."""
    runs = _runs(_trial())
    assert "no:timeout" not in runs
    assert "--timeout=0" not in runs and "--timeout 0" not in runs
    assert "--timeout-method" not in runs
    assert "timeout-minutes" in _trial() and _trial()["timeout-minutes"] <= 150


def test_the_trial_reuses_the_junit_timing_summary_and_writes_the_budget_verdict():
    steps = _trial()["steps"]
    runs = _runs(_trial())
    assert "scripts/junit_timing.py" in runs
    assert "scripts/ci_budget.py" in runs
    summary_steps = [
        step for step in steps
        if any(tool in str(step.get("run", "")) for tool in ("junit_timing.py", "ci_budget.py"))
    ]
    assert len(summary_steps) == 2
    assert all(step.get("continue-on-error") is True for step in summary_steps)
    assert all(str(step.get("if", "")).strip() == "always()" for step in summary_steps)
    assert all("GITHUB_STEP_SUMMARY" in step["run"] for step in summary_steps)


def test_no_job_in_any_workflow_waits_for_the_trial():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for name, job in _wf(path.name)["jobs"].items():
            assert TRIAL not in _needs(job), f"{path.name}: {name} needs the trial"
            assert TRIAL not in str(job.get("if", "")), f"{path.name}: {name} reads the trial"


def test_the_trial_waits_for_nothing_and_is_not_named_like_a_required_check():
    assert _needs(_trial()) == []
    assert "codeql" not in str(_trial().get("name", TRIAL)).lower()


def test_the_serial_gate_is_unchanged():
    job = _wf("ci.yml")["jobs"]["test"]
    assert "continue-on-error" not in job
    assert "-n " not in _runs(job) and "xdist" not in _runs(job)
    assert "uv run pytest -q --durations=50 --junitxml=pytest-junit.xml" in _runs(job)
    assert job["timeout-minutes"] == "${{ matrix.os == 'windows-latest' && 150 || 90 }}"
    assert "windows-latest" in job["strategy"]["matrix"]["os"]


def test_the_budget_step_is_told_pytest_s_exit_code():
    steps = _trial()["steps"]
    pytest_step = next(s for s in steps if "uv run pytest" in str(s.get("run", "")))
    assert 'KESTREL_CI_RC=$rc' in pytest_step["run"] and "GITHUB_ENV" in pytest_step["run"]
    budget_step = next(s for s in steps if "ci_budget.py" in str(s.get("run", "")))
    assert budget_step["run"].count('--exit-code "${KESTREL_CI_RC:-unknown}"') == 2


def test_ci_status_names_the_trial_by_its_real_check_name():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "ci_status_name_pin", WORKFLOWS.parent.parent / "scripts" / "ci_status.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert [_trial()["name"]] == list(mod.OPTIONAL_CHECKS)
