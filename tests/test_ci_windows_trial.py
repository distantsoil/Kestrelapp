"""The parallel Windows gate in ci.yml (D-CI-3345). Reads YAML only; no network."""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
PARALLEL = "${{ runner.os == 'Windows' && '-n 4 --dist worksteal' || '' }}"


def _jobs() -> dict:
    return yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]


def _pytest_step() -> dict:
    (step,) = [s for s in _jobs()["test"]["steps"] if "uv run pytest" in str(s.get("run", ""))]
    return step


def test_one_test_job_so_the_check_names_stay_the_matrix_names():
    assert list(_jobs()) == ["test"]
    assert _jobs()["test"]["name"] == "${{ matrix.os }}"
    assert "windows-latest" in _jobs()["test"]["strategy"]["matrix"]["os"]


def test_windows_is_parallel_and_the_other_systems_stay_serial():
    run = _pytest_step()["run"]
    assert run == f"uv run pytest -q {PARALLEL} --durations=50 --junitxml=pytest-junit.xml"


def test_the_gate_still_fails_the_job_and_keeps_the_per_test_timeout():
    job, step = _jobs()["test"], _pytest_step()
    assert "continue-on-error" not in job and "continue-on-error" not in step
    assert "if" not in step
    assert "no:timeout" not in step["run"] and "--timeout" not in step["run"]
    assert job["timeout-minutes"] == "${{ matrix.os == 'windows-latest' && 150 || 120 }}"
