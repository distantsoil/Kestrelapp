"""tests/timeout_stderr_plugin.py: a pytest-timeout thread timeout on an xdist worker says which
test ran too long and where every thread was, in output CI keeps. Without the plugin the worker
dies with only "node down: Not properly terminated" (PR 180 run 50176904176)."""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HANGS = '''
import time

def test_fine():
    pass

def test_hangs():
    print("printed before the hang")
    time.sleep(120)
'''


def _child(tmp_path: Path, *plugin: str) -> str:
    (tmp_path / "test_toy.py").write_text(HANGS, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])}
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    limit = float(data["tool"]["pytest"]["ini_options"]["timeout"]) * 0.75  # under our own
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c",
         str(tmp_path / "pytest.ini"), "--basetemp", str(tmp_path / "child-basetemp"),
         *plugin, "-n", "1", "--timeout", "3", "-o", "timeout_method=thread",
         str(tmp_path / "test_toy.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=limit, check=False,
    )
    return proc.stdout + proc.stderr


def test_a_worker_ended_by_a_thread_timeout_names_the_test_and_its_stacks(tmp_path):
    out = _child(tmp_path, "-p", "tests.timeout_stderr_plugin")
    assert "node down" in out, out  # the worker still ends, as pytest-timeout ends it
    assert "Timeout: test_toy.py::test_hangs ran past 3.0 s on worker gw0" in out, out
    assert "printed before the hang" in out, out
    assert "in test_hangs" in out, out  # faulthandler's frame line for the hanging test


def test_without_the_plugin_the_worker_dies_silently(tmp_path):
    """The failure the plugin exists for, so the test above could fail."""
    out = _child(tmp_path)
    assert "node down" in out, out
    assert "ran past" not in out and "in test_hangs" not in out, out
