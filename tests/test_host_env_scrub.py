"""No git variable of the host reaches a test (D-TEST-1017).

An agent's shell exports GIT_TERMINAL_PROMPT=0. A test that asserted the preflight's own value
passed from the host's value alone, and a test that asserted absence failed on the host's value.
The autouse fixture in tests/conftest.py removes every GIT_* variable the host exported and then
sets only the two it owns (GIT_CONFIG_GLOBAL, GIT_CONFIG_NOSYSTEM; D-TEST-577).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_OWNS = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
# What hosts really export: an agent shell, an editor, a partial clone helper, a git hook.
HOST = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ALLOW_PROTOCOL": "file",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_EDITOR": "true",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "core.invented",
    "GIT_CONFIG_VALUE_0": "yes",
    "GIT_CONFIG_GLOBAL": "elsewhere",
}


def _git_names() -> dict[str, str]:
    return {k.upper(): v for k, v in os.environ.items() if k.upper().startswith("GIT_")}


def test_a_test_sees_only_the_git_variables_the_fixture_sets():
    assert _git_names() == FIXTURE_OWNS


@pytest.mark.timeout(180)  # above the child run's own 120 s, so a slow child fails, never kills
def test_a_host_that_exports_git_variables_does_not_reach_the_test(tmp_path):
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in ("PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT")
    }
    env.update(HOST)
    target = (
        "tests/test_host_env_scrub.py::test_a_test_sees_only_the_git_variables_the_fixture_sets"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-p",
            "no:randomly",
            # its own temp root: as it ends, pytest prunes older folders in the shared one (KF-093)
            "--basetemp",
            str(tmp_path / "child"),
            target,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    last = [line for line in proc.stdout.splitlines() if line.strip()][-1:]
    assert proc.returncode == 0 and last and last[0].startswith("1 passed"), proc.stdout[-2000:]


def test_git_children_skip_the_windows_locale_scan():
    """D-GATE-3352: every git a test starts inherits this; without it git stops scaling."""
    assert os.name != "nt" or os.environ.get("LC_CTYPE")
