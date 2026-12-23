"""The end-of-test thread check (tests/conftest.py, D-TEST-3308) must not turn a real product
thread leak into a pass. A child pytest run loads the same conftest and runs one generated test."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent

WATCHER_NEVER_FINISHED = """
    import os

    from kestrel.services import local_ai_egress

    # The watcher ends at once when it finds no Ollama process: give it one (D-TEST-20206).
    local_ai_egress._find_ollama_pids = lambda: [(os.getpid(), "ollama")]

    def test_child():
        local_ai_egress.ConnectionWatcher().start()
"""

BRIDGE_CHECK_NEVER_ENDED = """
    from kestrel.desktop import bridge_check

    def test_child():
        bridge_check.start(None)
"""


def _run_child(tmp_path: Path, body: str, *, marker: str = "") -> subprocess.CompletedProcess:
    source = "import pytest\n" + textwrap.dedent(body)
    if marker:
        source = source.replace("def test_child", f"@pytest.mark.{marker}\ndef test_child")
    (tmp_path / "test_child.py").write_text(source, encoding="utf-8")
    path = os.pathsep.join([str(TESTS_DIR), os.environ.get("PYTHONPATH", "")])
    env = {**os.environ, "PYTHONPATH": path}
    # --basetemp: in the shared root the child prunes older runs' folders as it ends (KF-093).
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "conftest", "-p", "no:cacheprovider",
         "--rootdir", str(tmp_path),
         "--basetemp", str(tmp_path / "base"), "-q", str(tmp_path / "test_child.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


@pytest.mark.parametrize("body, name", [
    (WATCHER_NEVER_FINISHED, "local-ai-egress"),
    (BRIDGE_CHECK_NEVER_ENDED, "bridge-check"),
], ids=["watcher", "bridge-check"])
def test_a_test_that_leaves_a_product_thread_waiting_fails(tmp_path, body, name):
    done = _run_child(tmp_path, body)
    out = done.stdout + done.stderr
    assert "1 error" in out and f"'{name}'" in out and "D-TEST-3308" in out, out


@pytest.mark.parametrize("body, name", [
    (WATCHER_NEVER_FINISHED, "local-ai-egress"),
    (BRIDGE_CHECK_NEVER_ENDED, "bridge-check"),
], ids=["watcher", "bridge-check"])
def test_a_test_whose_fakes_leave_the_thread_waiting_passes_when_it_says_so(tmp_path, body, name):
    done = _run_child(
        tmp_path, body, marker=f"fakes_leave_thread_waiting('{name}', 'its fakes never end it')")
    assert "1 passed" in done.stdout and "error" not in done.stdout, done.stdout + done.stderr


def test_the_child_keeps_its_temp_folders_in_its_own_folder(tmp_path, monkeypatch):
    # In the shared root the child prunes older runs' folders as it ends (KF-093).
    shared = tmp_path / "shared-temp-root"
    shared.mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(shared))
    done = _run_child(tmp_path, "def test_child():\n    pass\n")
    assert "1 passed" in done.stdout, done.stdout + done.stderr
    assert list(shared.iterdir()) == []


def test_a_marker_for_one_thread_does_not_release_another(tmp_path):
    done = _run_child(
        tmp_path, WATCHER_NEVER_FINISHED,
        marker="fakes_leave_thread_waiting('bridge-check', 'its fakes never end it')")
    assert "1 error" in done.stdout and "'local-ai-egress'" in done.stdout, (
        done.stdout + done.stderr)
