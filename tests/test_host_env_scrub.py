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


# What the nested run must not inherit: the stress run's order and clock settings (it loads no
# plugin that reads them) and the parent's pytest options and xdist worker identity.
NOT_INHERITED = ("PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT")
TARGET = "tests/test_host_env_scrub.py::test_a_test_sees_only_the_git_variables_the_fixture_sets"


def _child_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in NOT_INHERITED
        and not k.upper().startswith("KESTREL_STRESS_")
        and k.upper() != "KESTREL_CLOCK_RATE"
    }
    env.update(HOST)
    return env


def _child_command(tmp_path: Path) -> list[str]:
    # Its own temp root: as it ends, pytest prunes older folders in the shared one (KF-093).
    return [
        sys.executable, "-m", "pytest", "-q", "--basetemp", str(tmp_path / "child"),
        "-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:randomly", TARGET,
    ]


def test_the_nested_run_has_its_own_temp_folders_and_no_stress_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("KESTREL_STRESS_SEED", "1")
    monkeypatch.setenv("KESTREL_CLOCK_RATE", "10")
    cmd = _child_command(tmp_path)
    assert Path(cmd[cmd.index("--basetemp") + 1]).parent == tmp_path
    env = _child_env()
    assert not [k for k in env if k.startswith("KESTREL_STRESS_") or k == "KESTREL_CLOCK_RATE"]
    assert all(env[k] == v for k, v in HOST.items())


@pytest.mark.timeout(180)  # above the child run's own 120 s, so a slow child fails, never kills
def test_a_host_that_exports_git_variables_does_not_reach_the_test(tmp_path):
    proc = subprocess.run(
        _child_command(tmp_path),
        cwd=ROOT,
        env=_child_env(),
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
