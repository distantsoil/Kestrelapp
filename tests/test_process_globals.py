"""Process-global state never crosses from one test to the next (D-TEST-25). The first test
dirties every one the way app code does (no monkeypatch); the second, which runs after it in
file order, must start clean. Under the stress run's random order the second can run first,
where it passes trivially; file order is the proof."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from kestrel import startup_health
from kestrel.llm import client as llm_client
from kestrel.services import count_cache, tracks

ROOT = Path(__file__).resolve().parents[1]
_STARTED_IN_SAFE_MODE = startup_health.SAFE_MODE_ENV in os.environ

# The nested run is bounded by its own subprocess timeout; the outer test's pytest-timeout sits
# above it so the subprocess limit fires first and fails this test cleanly (as in
# tests/test_pytest_guards.py).
NESTED_RUN_TIMEOUT_SECONDS = 120
OUTER_TEST_TIMEOUT_SECONDS = NESTED_RUN_TIMEOUT_SECONDS + 30
_PAIR = (
    "tests/test_process_globals.py::test_app_code_dirties_the_process_globals",
    "tests/test_process_globals.py::test_the_next_test_starts_with_clean_process_globals",
)


def test_app_code_dirties_the_process_globals():
    os.environ[startup_health.SAFE_MODE_ENV] = "1"  # as the safe-start button does
    tracks._cache["value"] = ("consulting",)
    count_cache._entries[("invented", 1)] = (3, 0.0, None)
    llm_client.note_used("kestrel-tier1", "http://127.0.0.1:11434/v1")  # as a local dispatch does
    assert tracks._cache["value"] == ("consulting",) and count_cache._entries
    assert llm_client._USED


def test_the_next_test_starts_with_clean_process_globals():
    assert tracks._cache["value"] is None
    assert count_cache._entries == {}
    assert llm_client._USED == {}
    assert (startup_health.SAFE_MODE_ENV in os.environ) is _STARTED_IN_SAFE_MODE


@pytest.mark.timeout(OUTER_TEST_TIMEOUT_SECONDS)
def test_the_pair_runs_in_file_order_in_one_process(tmp_path):
    """The pair proves the reset only when the dirtying test runs first, in the same process. The
    outer run may shuffle (stress seed) or spread tests over workers, so the two run here in a
    session of their own. Naming the two node IDs keeps this test out of that session."""
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in ("KESTREL_STRESS_SEED", "PYTEST_XDIST_WORKER", "PYTEST_ADDOPTS")
    }
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist",
            # its own temp root: as it ends, pytest prunes older folders in the shared one,
            # which under a gate are its own huge ones and took over 120 s (KF-093)
            "--basetemp", str(tmp_path / "child"),
            *_PAIR,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=NESTED_RUN_TIMEOUT_SECONDS,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "2 passed" in proc.stdout, proc.stdout
