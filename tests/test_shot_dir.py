"""Screenshots from a test run never share a folder with another run (D-TEST-1018).

Two browser files saved fixed names (pp-diff-light-1280.png) straight into the shared temp
folder, so two runs on one machine (the exported-tree run beside the base run) overwrote each
other's files. tests/shot_dir.py gives KESTREL_SHOT_DIR when it is set (the gate launcher sets
one per run) and otherwise a folder of this pytest run under the temp folder.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

import pytest

from tests import shot_dir

TESTS = Path(__file__).resolve().parent


@pytest.fixture
def own_temp(tmp_path, monkeypatch):
    """The temp folder is this test's own, so the folders made here are not left in the
    machine's shared one."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def test_the_folder_the_caller_named_wins(tmp_path):
    got = shot_dir.shot_dir({"KESTREL_SHOT_DIR": str(tmp_path / "mine")})
    assert got == tmp_path / "mine" and got.is_dir()


def test_without_one_each_run_gets_its_own_folder_under_the_temp_folder(own_temp):
    a = shot_dir.shot_dir({"PYTEST_XDIST_TESTRUNUID": "run-a"})
    b = shot_dir.shot_dir({"PYTEST_XDIST_TESTRUNUID": "run-b"})
    assert a != b
    assert a.parent == b.parent == Path(tempfile.gettempdir())
    assert a.is_dir() and b.is_dir()


def test_one_run_shares_one_folder_between_its_workers(own_temp):
    env = {"PYTEST_XDIST_TESTRUNUID": "run-c", "PYTEST_XDIST_WORKER": "gw3"}
    assert shot_dir.shot_dir(env) == shot_dir.shot_dir({**env, "PYTEST_XDIST_WORKER": "gw0"})


def test_a_run_key_cannot_climb_out_of_the_temp_folder(own_temp):
    got = shot_dir.shot_dir({"PYTEST_XDIST_TESTRUNUID": "../../escape"})
    assert got.parent == Path(tempfile.gettempdir())


SHARED_TEMP = re.compile(r"SHOTS?\w*\s*=.*gettempdir\(\)")


def test_no_test_module_saves_screenshots_straight_into_the_shared_temp_folder():
    hits = [
        f"{p.name}:{n}"
        for p in sorted(TESTS.glob("*.py"))
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if SHARED_TEMP.search(line)
    ]
    assert hits == []


class _Page:
    def __init__(self, engine):
        self.shots = []
        self.context = type("C", (), {"browser": type("B", (), {
            "browser_type": type("T", (), {"name": engine})()})()})()

    def screenshot(self, **kw):
        self.shots.append(kw)


@pytest.mark.parametrize(("engine", "taken"), [("chromium", 1), ("webkit", 0)])
def test_a_webkit_screenshot_is_not_taken_its_injected_style_breaks_the_policy_watch(
        tmp_path, monkeypatch, engine, taken):
    monkeypatch.setenv("KESTREL_SHOT_DIR", str(tmp_path))
    page = _Page(engine)
    shot_dir.save_shot(page, "x", full_page=False)
    assert page.shots == [{"path": str(tmp_path / "x.png"), "full_page": False}] * taken


def test_without_a_named_folder_no_screenshot_is_taken(monkeypatch):
    monkeypatch.delenv("KESTREL_SHOT_DIR", raising=False)
    page = _Page("chromium")
    shot_dir.save_shot(page, "x")
    assert page.shots == []
