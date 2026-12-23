"""A changed soak-tier browser file in the full gate (scripts/check.py, D-CI-627).

D-CI-615 runs every changed `tests/*_browser.py` live in the full gate. A file listed under
[soak] in tests/browser_map.toml skips unless its own opt-in variable is set
(KESTREL_LAYOUT_CRAWL=1), and the soak tier is the only place it runs (D-UI-937: "The crawl
itself stays soak only"). So the gate leaves it out of the live run and says so by name, and an
all-skipped browser file names the variable its skip reason asks for instead of only "Install
Edge". All paths here are invented or read from the real map; nothing touches the network.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_caller_worker_settings(monkeypatch):
    """Worker settings exported by the caller do not reach these tests."""
    for name in ("KESTREL_BROWSER_WORKERS", "KESTREL_TEST_WORKERS", "KESTREL_KEEP_GOING"):
        monkeypatch.delenv(name, raising=False)


ROOT = Path(__file__).resolve().parents[1]
SOAK = "tests/test_layout_crawl_browser.py"
PLAIN = "tests/test_review_backend_browser.py"


@pytest.fixture
def check(monkeypatch):
    spec = importlib.util.spec_from_file_location("check_soak", ROOT / "scripts" / "check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.diff_gate, "diff_base", lambda: ("b" * 40, "base"))
    monkeypatch.setattr(module.stress, "read_test_texts", lambda root: {})
    monkeypatch.setattr(module.stress, "read_texts", lambda *args: {})
    monkeypatch.setattr(module.stress, "affected_test_files", lambda names, *args: [])
    return module


def _changed(check, monkeypatch, names):
    monkeypatch.setattr(check.diff_gate, "git_changes", lambda base: (list(names), {}))


def test_the_crawl_is_a_soak_file_in_the_real_map(check):
    assert Path(SOAK).name in check.diff_gate.load_map().soak
    assert (ROOT / SOAK).is_file() and (ROOT / PLAIN).is_file()


def test_a_changed_soak_file_is_not_run_live_and_the_gate_names_it(check, monkeypatch, capsys):
    _changed(check, monkeypatch, [SOAK, PLAIN])
    _tests, live = check._changed_selection()
    assert live == [PLAIN]
    out = capsys.readouterr().out
    assert f"NOT RUN in the gate (soak tier only, D-UI-937): {SOAK}" in out
    assert "KESTREL_LAYOUT_CRAWL=1" in out


def test_a_changed_plain_browser_file_still_runs_live_with_no_soak_note(check, monkeypatch, capsys):
    _changed(check, monkeypatch, [PLAIN])
    _tests, live = check._changed_selection()
    assert live == [PLAIN]
    assert "NOT RUN in the gate" not in capsys.readouterr().out


def test_an_all_skipped_file_names_the_opt_in_variable_from_its_skip_reason(
    check, monkeypatch, capsys, tmp_path
):
    problem = (
        "all 9 test(s) were skipped: soak tier: set KESTREL_LAYOUT_CRAWL=1 to run the layout crawl"
    )
    monkeypatch.setattr(check.diff_gate, "browser_evidence", lambda xml, files: {SOAK: problem})
    junit = tmp_path / "j.xml"
    junit.write_text("<testsuite/>", encoding="utf-8")
    assert check._browser_evidence_gate(junit, [SOAK]) is False
    out = capsys.readouterr().out
    assert "needs the opt-in variable KESTREL_LAYOUT_CRAWL=1" in out
    assert "Install Edge" not in out


def test_an_all_skipped_file_with_no_browser_keeps_the_install_hint(
    check, monkeypatch, capsys, tmp_path
):
    problem = "all 3 test(s) were skipped: no Edge or Chromium found"
    monkeypatch.setattr(check.diff_gate, "browser_evidence", lambda xml, files: {PLAIN: problem})
    junit = tmp_path / "j.xml"
    junit.write_text("<testsuite/>", encoding="utf-8")
    assert check._browser_evidence_gate(junit, [PLAIN]) is False
    assert "Install Edge or Chromium" in capsys.readouterr().out
