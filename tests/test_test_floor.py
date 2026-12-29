"""D-TEST-8 anti-gaming checks (scripts/test_floor.py), each fed the broken input it exists to
catch: a test file that lost asserts, a gate file changed without a decision, tests written to
pass, and a fix commit whose tests also pass on the old code."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_caller_worker_settings(monkeypatch):
    """Worker settings exported by the caller do not reach these tests."""
    for name in ("KESTREL_BROWSER_WORKERS", "KESTREL_TEST_WORKERS", "KESTREL_KEEP_GOING"):
        monkeypatch.delenv(name, raising=False)


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("test_floor", ROOT / "scripts" / "test_floor.py")
tf = importlib.util.module_from_spec(_spec)
sys.modules["test_floor"] = tf
_spec.loader.exec_module(tf)

GOOD = """\
import pytest

def test_one():
    assert 1 + 1 == 2
    assert "a" in "abc"

def test_two():
    with pytest.raises(ValueError):
        int("x")
"""


# ---- assertion floor ---------------------------------------------------------------------------


def test_file_stats_counts_asserts_raises_tests_and_skips():
    src = (
        GOOD
        + """
@pytest.mark.skip(reason="x")
def test_three():
    pytest.skip("later")
    assert True

@pytest.mark.skipif(True, reason="y")
@pytest.mark.xfail
async def test_four():
    assert 1
"""
    )
    stats = tf.file_stats(src)
    assert (stats.asserts, stats.tests, stats.skips) == (5, 4, 4)


def test_losing_an_assert_is_reported_with_file_counts_and_how_to_justify():
    weaker = GOOD.replace('    assert "a" in "abc"\n', "")
    problems = tf.floor_problems({"tests/test_a.py": GOOD}, {"tests/test_a.py": weaker}, set())
    assert len(problems) == 1
    msg = problems[0]
    assert "assertion floor" in msg and "tests/test_a.py" in msg
    assert "3 asserts" in msg and "2 asserts" in msg
    assert "decision ID" in msg and "tests/.removals.toml" in msg


def test_losing_a_test_or_gaining_a_skip_is_reported():
    fewer = GOOD.split("def test_two")[0]
    assert tf.floor_problems({"tests/test_a.py": GOOD}, {"tests/test_a.py": fewer}, set())
    skipped = GOOD.replace("def test_one", "@pytest.mark.skip\ndef test_one")
    assert tf.floor_problems({"tests/test_a.py": GOOD}, {"tests/test_a.py": skipped}, set())


def test_a_deleted_test_file_is_reported():
    problems = tf.floor_problems({"tests/test_a.py": GOOD}, {"tests/test_a.py": None}, set())
    assert problems and "deleted" in problems[0]


def test_more_proof_or_a_new_file_passes():
    stronger = GOOD + "\ndef test_three():\n    assert 3\n"
    assert tf.floor_problems({"tests/test_a.py": GOOD}, {"tests/test_a.py": stronger}, set()) == []
    assert tf.floor_problems({"tests/test_a.py": None}, {"tests/test_a.py": GOOD}, set()) == []


def test_a_decision_id_on_a_line_naming_the_file_justifies_the_drop():
    weaker = GOOD.replace('    assert "a" in "abc"\n', "")
    messages = "test: trim\n\nD-TEST-9: tests/test_a.py duplicated test_b.py\n"
    just = tf.justified_paths(messages, ["tests/test_a.py", "tests/test_c.py"])
    assert just == {"tests/test_a.py"}
    assert tf.floor_problems({"tests/test_a.py": GOOD}, {"tests/test_a.py": weaker}, just) == []


def test_an_id_and_a_file_on_different_lines_do_not_justify():
    messages = "D-TEST-9: something else\nremoved tests/test_a.py\n"
    assert tf.justified_paths(messages, ["tests/test_a.py"]) == set()


def test_removals_file_needs_a_decision_id_and_a_reason():
    good = '[[removal]]\nfile = "tests/test_a.py"\ndecision = "D-TEST-9"\nreason = "moved"\n'
    assert tf.read_removals(good) == {"tests/test_a.py": "D-TEST-9"}
    no_reason = '[[removal]]\nfile = "tests/test_a.py"\ndecision = "D-TEST-9"\nreason = " "\n'
    no_id = '[[removal]]\nfile = "tests/test_a.py"\ndecision = "later"\nreason = "moved"\n'
    assert tf.read_removals(no_reason) == {} and tf.read_removals(no_id) == {}
    assert tf.read_removals("not [ toml") == {}


# ---- protected paths ---------------------------------------------------------------------------

PYPROJECT = "[tool.pytest.ini_options]\ntimeout = 60\n[tool.ruff]\nline-length = 100\n"


def test_changing_a_gate_file_without_a_decision_fails_naming_the_path():
    problems = tf.protected_problems(
        ["scripts/check.py", ".github/workflows/ci.yml", "README.md"], {}, {}, "feat: a thing\n"
    )
    assert len(problems) == 2
    text = "\n".join(problems)
    assert "scripts/check.py" in text and ".github/workflows/ci.yml" in text
    assert all("decision ID" in p for p in problems) and "README.md" not in text


def test_a_decision_line_naming_the_path_allows_the_change():
    messages = "chore: gates\n\nD-TEST-8: scripts/check.py gains tiers\n"
    assert tf.protected_problems(["scripts/check.py"], {}, {}, messages) == []


def test_a_decision_id_without_the_path_does_not_allow_the_change():
    assert tf.protected_problems(["CLAUDE.md"], {}, {}, "D-TEST-8: unrelated\n")


@pytest.mark.parametrize(
    "path",
    [
        "tests/conftest.py",
        "tests/browser_plugin.py",
        "tests/browser_map.toml",
        "scripts/diff_gate.py",
        "scripts/test_floor.py",
        ".gitignore",
        "AGENTS.md",
        "tests/.removals.toml",
    ],
)
def test_every_listed_gate_file_is_protected(path):
    assert len(tf.protected_problems([path], {}, {}, "")) == 1


def test_pyproject_is_protected_only_for_pytest_and_ruff_sections():
    base = {"pyproject.toml": PYPROJECT}
    deps = PYPROJECT + '[project]\nname = "x"\n'
    assert tf.protected_problems(["pyproject.toml"], base, {"pyproject.toml": deps}, "") == []
    looser = PYPROJECT.replace("timeout = 60", "timeout = 6000")
    problems = tf.protected_problems(["pyproject.toml"], base, {"pyproject.toml": looser}, "")
    assert len(problems) == 1 and "pyproject.toml" in problems[0]
    ruff = PYPROJECT.replace("100", "300")
    assert tf.protected_problems(["pyproject.toml"], base, {"pyproject.toml": ruff}, "")


def test_contract_allowlists_are_protected_but_other_edits_to_the_file_are_not():
    base = (
        'HIDDEN_CONFIRMED_ALLOWED = {"a.html": "why"}\nOTHER = 1\n\ndef test_x():\n    assert 1\n'
    )
    grown = base.replace('"a.html": "why"', '"a.html": "why", "b.html": "because"')
    key = "tests/test_contracts.py"
    assert tf.protected_problems([key], {key: base}, {key: grown}, "")
    harmless = base.replace("OTHER = 1", "OTHER = 2")
    assert tf.protected_problems([key], {key: base}, {key: harmless}, "") == []


# ---- test-quality lint -------------------------------------------------------------------------

BAD_TESTS = """\
import inspect

def test_conditional(x=1):
    if x:
        assert x == 1

def test_source():
    from kestrel import paths
    src = inspect.getsource(paths)
    assert "def" in src

def test_inline_source():
    import kestrel
    assert "x" in inspect.getsource(kestrel)

def test_always():
    assert True

def test_nothing():
    value = 1 + 1
    print(value)

def test_either(x=1):
    assert x == 1 or x == 2

def test_fine():
    assert 1 == 1
"""


def _rules(findings):
    return sorted((f.rule, f.line) for f in findings)


def test_each_test_quality_rule_fires_on_its_broken_input():
    findings = tf.quality_findings("tests/test_bad.py", BAD_TESTS, None)
    rules = {f.rule for f in findings}
    assert rules == {
        "conditional assert",
        "source-text assert",
        "assert True",
        "test without assertion",
        "assert with or",
    }
    by_rule = {f.rule: f for f in findings}
    assert by_rule["conditional assert"].line == 5
    assert by_rule["assert with or"].warning is True
    assert not any(f.warning for f in findings if f.rule != "assert with or")
    source = [f for f in findings if f.rule == "source-text assert"]
    assert [f.line for f in source] == [10, 14]
    assert all(f.line != 1 and "test_fine" not in f.message for f in findings)


def test_findings_name_rule_file_line_and_fix():
    text = str(tf.quality_findings("tests/test_bad.py", BAD_TESTS, None)[0])
    assert text.startswith("RULE ") and "tests/test_bad.py:" in text and "Fix:" in text


def test_only_findings_on_changed_lines_count_for_an_existing_file():
    assert tf.quality_findings("tests/test_bad.py", BAD_TESTS, {30}) == []
    on_always = tf.quality_findings("tests/test_bad.py", BAD_TESTS, {17})
    assert _rules(on_always) == [("assert True", 17)]


def test_helpers_playwright_expect_and_raises_count_as_assertions():
    src = """\
import pytest

def _assert_page(p):
    assert p

def test_helper():
    _assert_page(1)

def test_expect(page):
    expect(page).to_have_title("x")

def test_raises():
    with pytest.raises(ValueError):
        int("x")

def test_mock(m):
    m.assert_called_once()
"""
    assert tf.quality_findings("tests/test_ok.py", src, None) == []


# ---- red-first proof ---------------------------------------------------------------------------


def test_verdicts():
    failed = tf.RunOutcome({"tests/test_x.py::test_a": ("failed", "")})
    passed = tf.RunOutcome({"tests/test_x.py::test_a": ("passed", "")})
    assert tf.red_first_verdict(1, 0, failed, passed) is None
    assert tf.red_first_verdict(2, 0, failed, passed) is None
    assert "PASSES on the parent" in tf.red_first_verdict(0, None, passed)
    assert "no tests" in tf.red_first_verdict(5, None, tf.RunOutcome({}))
    assert "also fail on the fix" in tf.red_first_verdict(1, 1, failed, failed)
    assert tf.red_first_verdict(3, None)


def test_fix_subjects_and_failed_ids():
    assert tf.is_fix_subject("fix: x") and tf.is_fix_subject("fix(web): x")
    assert not tf.is_fix_subject("feat: fix x") and not tf.is_fix_subject("test: fix")
    out = "FAILED tests/test_a.py::test_x - assert 1 == 2\nERROR tests/test_b.py::test_y\n"
    assert tf.failed_test_ids(out) == ["tests/test_a.py::test_x", "tests/test_b.py::test_y"]


def _git(repo: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_AUTHOR_DATE": "2027-01-04T12:00:00Z",  # after NEW_RULE_START, whatever the clock
        "PATH": _path(),
    }
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


def _path() -> str:
    import os

    return os.environ["PATH"]


@pytest.fixture
def toy(tmp_path):
    repo = tmp_path / "toy"
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "INSTRUCTIONS.md").write_text("private\n", encoding="utf-8")  # a private tree
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests" / "test_old.py").write_text("def test_old():\n    assert 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "chore: start")
    return repo


def test_a_fix_commit_whose_test_fails_on_the_parent_is_proved(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    logs: list[str] = []
    problems, warnings = tf.red_first_problems(base, log=logs.append, repo=toy)
    assert problems == [] and warnings == []
    assert any("ok" in line for line in logs)


def test_a_fix_commit_that_also_changes_a_data_file_under_tests_is_still_proved(toy):
    """A fix commit often touches a non-test file in tests/ too (a .toml map, a fixture). Those
    files are checked out for the run but never handed to pytest as test targets, which would end
    the run with a usage error (status 4) instead of the real verdict."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "map.toml").write_text("[pages]\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    logs: list[str] = []
    problems, _warnings = tf.red_first_problems(base, log=logs.append, repo=toy)
    assert problems == [], problems
    assert any("ok (a new test fails on the parent)" in line for line in logs)


def test_a_fix_commit_proved_only_by_a_browser_test_runs_that_test_live(toy):
    """Browser tests skip unless KESTREL_LIVE_BROWSER=1. Run without it, the new test skips on
    the parent and the skip reads as a pass, so a real browser fix fails the proof."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc_browser.py").write_text(
        "import os\n\nimport pytest\n\nfrom calc import add\n\n"
        "pytestmark = pytest.mark.skipif(\n"
        "    os.environ.get('KESTREL_LIVE_BROWSER') != '1', reason='needs a live browser'\n)\n\n"
        "def test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    logs: list[str] = []
    problems, _warnings = tf.red_first_problems(base, log=logs.append, repo=toy)
    assert problems == [], problems
    assert any("ok (a new test fails on the parent)" in line for line in logs)


def test_a_fix_commit_whose_test_passes_on_the_parent_fails_the_proof(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add_exists():\n    assert add\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    problems, _warnings = tf.red_first_problems(base, log=lambda _l: None, repo=toy)
    assert len(problems) == 1
    assert "red-first" in problems[0] and "PASSES on the parent" in problems[0]
    assert "Fix:" in problems[0]


# A skipped test proves nothing either way (D-GATE-963). On a Mac the parent of #195's fix ran
# its own tests/browser.py, which predated Chrome for Testing: every new test skipped, pytest
# ended 0, and the gate read that as "every new test PASSES on the parent". Outcomes come from a
# per-test record the run writes, never from pytest's summary text (which -q -q leaves out).


def _run(**tests: str) -> tf.RunOutcome:
    """A run's record: test name -> "passed", "failed", "error" or "skipped:<reason>"."""
    rows = {}
    for name, outcome in tests.items():
        kind, _, reason = outcome.partition(":")
        rows[f"tests/test_x.py::{name}"] = (kind, reason)
    return tf.RunOutcome(rows)


_ALL_SKIPPED = _run(
    test_a="skipped:Browser unavailable: msedge is not found",
    test_b="skipped:Browser unavailable: msedge is not found",
)


def test_a_parent_run_where_every_new_test_skipped_is_not_proven_not_a_pass():
    verdict = tf.red_first_verdict(0, None, _ALL_SKIPPED)
    assert isinstance(verdict, tf.NotProven)
    assert "PASSES" not in verdict
    assert "skipped" in verdict and "msedge is not found" in verdict


def test_a_parent_run_with_a_pass_and_a_skip_and_no_failure_is_not_proven():
    verdict = tf.red_first_verdict(0, None, _run(test_a="passed", test_b="skipped:only on Windows"))
    assert isinstance(verdict, tf.NotProven)
    assert "only on Windows" in verdict


def test_a_parent_run_with_no_record_is_not_proven():
    verdict = tf.red_first_verdict(0, None, None)
    assert isinstance(verdict, tf.NotProven)
    assert "record" in verdict


def test_a_parent_run_that_really_passes_is_still_flagged():
    verdict = tf.red_first_verdict(0, None, _run(test_a="passed", test_b="passed"))
    assert not isinstance(verdict, tf.NotProven)
    assert "PASSES on the parent" in verdict


def test_a_parent_run_that_really_fails_and_passes_on_the_fix_is_ok():
    assert tf.red_first_verdict(1, 0, _run(test_a="failed"), _run(test_a="passed")) is None


def test_tests_that_fail_on_the_parent_but_skip_on_the_fix_are_not_proven():
    fix = _run(test_a="skipped:Browser unavailable: no Edge")
    verdict = tf.red_first_verdict(1, 0, _run(test_a="failed"), fix)
    assert isinstance(verdict, tf.NotProven)
    assert "fix commit" in verdict and "no Edge" in verdict


@pytest.mark.parametrize("fix_exit", [4, 5])
def test_a_fix_side_rerun_that_runs_nothing_is_not_proven_not_a_failure(fix_exit):
    """Codex round 1 of the red-first skip fix, defect 3: exit 5 on the fix side (nothing
    collected) was reported as "also fail on the fix commit", a checked failure."""
    verdict = tf.red_first_verdict(1, fix_exit, _run(test_a="failed"), _run())
    assert isinstance(verdict, tf.NotProven)
    assert "also fail" not in verdict


@pytest.mark.parametrize("parent_exit", [1, 2])
def test_a_failing_parent_run_with_no_record_is_not_proven(parent_exit):
    """Codex round 2, defect 1: a parent that failed but left no record skipped the fix rerun
    and returned ok."""
    verdict = tf.red_first_verdict(parent_exit, None, None)
    assert isinstance(verdict, tf.NotProven)
    assert "record" in verdict


def test_a_failure_not_rerun_on_the_fix_commit_is_not_proven():
    verdict = tf.red_first_verdict(1, None, _run(test_a="failed"))
    assert isinstance(verdict, tf.NotProven)


def test_every_test_that_failed_on_the_parent_must_pass_on_the_fix():
    """Codex round 2, defect 2: one of two parent failures was deselected on the fix side and
    the run still read ok."""
    parent = _run(test_a="failed", test_b="failed")
    verdict = tf.red_first_verdict(1, 0, parent, _run(test_a="passed"))
    assert isinstance(verdict, tf.NotProven)
    assert "tests/test_x.py::test_b" in verdict
    assert tf.red_first_verdict(1, 0, parent, _run(test_a="passed", test_b="passed")) is None


def test_a_collection_error_is_covered_only_by_passes_in_that_module():
    parent = tf.RunOutcome({"tests/test_x.py": ("error", "")})
    passed = tf.RunOutcome({"tests/test_x.py::test_a": ("passed", "")})
    mixed = tf.RunOutcome(
        {"tests/test_x.py::test_a": ("passed", ""), "tests/test_x.py::test_b": ("skipped", "x")}
    )
    assert tf.red_first_verdict(2, 0, parent, passed) is None
    assert isinstance(tf.red_first_verdict(2, 0, parent, mixed), tf.NotProven)
    assert isinstance(tf.red_first_verdict(2, 0, parent, tf.RunOutcome({})), tf.NotProven)


def test_a_conftest_that_drops_the_reporter_is_not_proven(toy, monkeypatch):
    """Codex round 2, defect 1, end to end: the fix commit's conftest unregisters the outcome
    reporter, so the parent run fails with no record. That is not proof."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "conftest.py").write_text(
        "def pytest_configure(config):\n"
        f"    plugin = config.pluginmanager.get_plugin('{tf.RED_FIRST_REPORT_PLUGIN}')\n"
        "    if plugin is not None:\n"
        "        config.pluginmanager.unregister(plugin)\n",
        encoding="utf-8",
    )
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert result.checked == []
    assert len(result.problems) == 1 and "NOT proven" in result.problems[0]


def test_a_parent_failure_deselected_on_the_fix_commit_is_not_proven(toy, monkeypatch):
    """Codex round 2, defect 2, end to end: the fix commit's pytest.ini deselects one of the
    two tests that fail on the parent; that test still fails on the fix and must not read ok."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "pytest.ini").write_text(
        "[pytest]\naddopts = --deselect tests/test_calc.py::test_still_broken\n",
        encoding="utf-8",
    )
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\n"
        "def test_still_broken():\n    assert add(2, 2) == 5\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert result.checked == []
    assert len(result.problems) == 1 and "NOT proven" in result.problems[0]
    assert "test_still_broken" in result.problems[0]


def test_nothing_collected_on_the_parent_is_not_proven():
    verdict = tf.red_first_verdict(5, None, _run())
    assert isinstance(verdict, tf.NotProven)
    assert "no tests" in verdict


_OLD_HARNESS = (
    "import os\n\nimport pytest\n\n\ndef launch():\n"
    "    path = os.environ.get('KESTREL_BROWSER_PATH')\n"
    "    if not (path and os.path.isfile(path)):\n"
    "        pytest.skip('Browser unavailable: msedge is not found')\n"
)


def _browser_fix_on_an_old_harness(toy) -> str:
    """A fix commit proved only by a browser test, on a parent whose tests/browser.py cannot
    find a browser on this machine by itself. Returns the base."""
    (toy / "tests" / "browser.py").write_text(_OLD_HARNESS, encoding="utf-8")
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "test: a browser harness")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc_browser.py").write_text(
        "from calc import add\nfrom tests.browser import launch\n\n\n"
        "def test_add():\n    launch()\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    return base


@pytest.mark.parametrize("addopts", ["", "-q"])
def test_a_fix_whose_tests_all_skip_on_the_parent_fails_the_gate_as_not_proven(
    toy, monkeypatch, addopts
):
    """Codex round 1, defect 1: with PYTEST_ADDOPTS=-q the run got -q twice, pytest printed no
    counts, and the skip read as a pass again."""
    monkeypatch.delenv("KESTREL_BROWSER_PATH", raising=False)
    monkeypatch.setenv("PYTEST_ADDOPTS", addopts)
    base = _browser_fix_on_an_old_harness(toy)
    logs: list[str] = []
    result = tf.red_first_run(base, log=logs.append, repo=toy, workers=1)
    assert result.checked == []
    assert [e["subject"] for e in result.unchecked] == ["fix: add subtracted"]
    assert result.unchecked[0]["why"].startswith("not proven")
    assert len(result.problems) == 1
    assert "NOT proven" in result.problems[0] and "msedge is not found" in result.problems[0]
    assert "PASSES" not in result.problems[0]
    assert any("NOT PROVEN" in line for line in logs), logs


def test_a_fix_whose_failing_test_skips_on_the_fix_commit_is_not_proven_under_q(
    toy, monkeypatch
):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "import pytest\n\nfrom calc import add\n\n\ndef test_add():\n"
        "    if add(1, 2) == 3:\n        pytest.skip('only meaningful on the old code')\n"
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert result.checked == []
    assert len(result.problems) == 1
    assert "NOT proven" in result.problems[0]
    assert "only meaningful on the old code" in result.problems[0]


def test_the_parent_finds_the_browser_the_heads_discovery_finds(toy, monkeypatch):
    """A later commit taught the harness to find the browser (as main's Chrome for Testing
    lookup did on macOS). Only that discovery reaches the parent, as KESTREL_BROWSER_PATH, so
    the test is red there and the fix is proved instead of hidden behind a skip."""
    monkeypatch.delenv("KESTREL_BROWSER_PATH", raising=False)
    base = _browser_fix_on_an_old_harness(toy)
    (toy / "tests" / "fake-browser").write_text("a stand-in browser\n", encoding="utf-8")
    (toy / "tests" / "browser.py").write_text(
        _OLD_HARNESS + "\n\ndef fallback_chromium():\n"
        "    return os.path.join(os.path.dirname(__file__), 'fake-browser')\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "test: the harness finds the browser")
    # The harness commit changes a helper with no test module, which is unproven by itself
    # (D-GATE-29002). Waived so this test judges only the fix before it.
    _waive(toy, (_git(toy, "rev-parse", "HEAD")[:12], "D-TOY-1", "the harness change"))
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert result.problems == [], result.problems
    assert [(e["subject"], e["verdict"]) for e in result.checked] == [
        ("fix: add subtracted", "ok")
    ]


def test_the_heads_launch_changes_never_reach_the_parent(toy, monkeypatch):
    """Codex round 1, defect 2: copying the head's whole tests/browser.py changed real results
    (the head's launch switches made a test pass that fails with the commit's own). A head
    harness that launches differently but finds no browser leaves the parent run skipped."""
    monkeypatch.delenv("KESTREL_BROWSER_PATH", raising=False)
    base = _browser_fix_on_an_old_harness(toy)
    (toy / "tests" / "browser.py").write_text("def launch():\n    return None\n", encoding="utf-8")
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "test: the harness launches another way")
    # Unproven by itself (D-GATE-29002); waived so this test judges only the fix before it.
    _waive(toy, (_git(toy, "rev-parse", "HEAD")[:12], "D-TOY-1", "the harness change"))
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert result.checked == []
    assert len(result.problems) == 1 and "NOT proven" in result.problems[0]


def test_a_test_commit_is_not_checked_and_a_fix_without_a_test_is_unproven(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(toy, "commit", "-q", "-am", "fix: no test")
    fix = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "test_new.py").write_text("def test_n():\n    assert 1\n", encoding="utf-8")
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "test: more")
    more = _git(toy, "rev-parse", "HEAD")
    problems, warnings = tf.red_first_problems(base, log=lambda _l: None, repo=toy)
    assert len(problems) == 1 and warnings == [], (problems, warnings)
    assert fix[:10] in problems[0] and "adds no test module" in problems[0]
    assert more[:10] not in problems[0]


def _two_unchecked_fix_commits(toy) -> str:
    base = _git(toy, "rev-parse", "HEAD")
    for n in (1, 2):
        (toy / "tests" / f"test_slow{n}.py").write_text(
            "def test_a():\n    assert 0\n", encoding="utf-8"
        )
        _git(toy, "add", "-A")
        _git(toy, "commit", "-q", "-m", f"fix: skipped for time {n}")
    return base


def test_an_over_budget_run_without_a_waiver_is_a_problem_naming_every_unchecked_commit(toy):
    """#280: a red-first stage that ran out of time used to print a warning and the gate still
    ended "Ready to push." with fix commits nobody checked. Unchecked is now a problem."""
    base = _two_unchecked_fix_commits(toy)
    problems, _warnings = tf.red_first_problems(base, budget=-1, log=lambda _l: None, repo=toy)
    assert len(problems) == 1, problems
    assert "RULE red-first" in problems[0] and "NOT checked" in problems[0]
    assert "fix: skipped for time 1" in problems[0] and "fix: skipped for time 2" in problems[0]
    assert "waiver" in problems[0]


def test_an_over_budget_commit_says_to_run_again_and_that_proven_commits_are_kept(toy):
    base = _two_unchecked_fix_commits(toy)
    problems, _warnings = tf.red_first_problems(base, budget=-1, log=lambda _l: None, repo=toy)
    assert problems[0].count("budget: run again; proven commits are kept") == 2, problems


def test_an_over_budget_commit_says_a_red_commit_is_not_kept(toy):
    """No record is saved for a commit that a later one proves (D-GATE-29009)."""
    base = _two_unchecked_fix_commits(toy)
    problems, _warnings = tf.red_first_problems(base, budget=-1, log=lambda _l: None, repo=toy)
    assert problems[0].count("are kept, except red ones") == 2, problems


def _waive(toy, *entries: tuple[str, str, str], decisions: str = "D-TOY-1 (invented) ok\n"):
    (toy / "the private decision log").write_text(decisions, encoding="utf-8")
    waivers = toy / "docs" / "handoff" / "red-first-waivers.toml"
    waivers.parent.mkdir(parents=True, exist_ok=True)
    waivers.write_text(
        "".join(
            f'[[waiver]]\ncommit = "{c}"\ndecision = "{d}"\nreason = "{r}"\n\n'
            for c, d, r in entries
        ),
        encoding="utf-8",
    )


def test_a_recorded_waiver_excuses_exactly_the_unchecked_commits_it_names(toy):
    base = _two_unchecked_fix_commits(toy)
    first, second = _git(toy, "rev-list", "--reverse", f"{base}..HEAD").split()
    _waive(toy, (first[:12], "D-TOY-1", "checked by hand on a slow day"))
    result = tf.red_first_run(base, budget=-1, log=lambda _l: None, repo=toy)
    assert [e["sha"] for e in result.waived] == [first]
    assert len(result.problems) == 1, result.problems
    assert second[:10] in result.problems[0] and first[:10] not in result.problems[0]
    assert any("waived" in w and "D-TOY-1" in w for w in result.warnings)
    _waive(toy, *[(sha[:12], "D-TOY-1", "checked by hand") for sha in (first, second)])
    result = tf.red_first_run(base, budget=-1, log=lambda _l: None, repo=toy)
    assert result.problems == [] and len(result.waived) == 2


@pytest.mark.parametrize(
    ("commit", "decision", "reason", "why"),
    [
        ("SHORT", "D-TOY-1", "a reason", "10 hex"),
        (None, "D-TOY-9", "a reason", "opens no entry"),
        (None, "D-TOY-1", " ", "no reason"),
    ],
)
def test_a_waiver_without_a_long_sha_a_recorded_decision_or_a_reason_waives_nothing(
    toy, commit, decision, reason, why
):
    base = _two_unchecked_fix_commits(toy)
    shas = _git(toy, "rev-list", "--reverse", f"{base}..HEAD").split()
    _waive(toy, *[(commit or sha[:12], decision, reason) for sha in shas])
    result = tf.red_first_run(base, budget=-1, log=lambda _l: None, repo=toy)
    assert result.waived == []
    assert len(result.problems) == 1 and "NOT checked" in result.problems[0]
    assert any("waives nothing" in w and why in w for w in result.warnings), result.warnings


@pytest.mark.parametrize("reason", ["false", "true", "0", "1", "[]", '["a reason"]', '""'])
def test_a_waiver_whose_reason_is_not_a_non_empty_string_waives_nothing(toy, reason):
    """Codex review of #280 (KF-091): `reason = false` passed as the string "False". A reason is
    a non-empty TOML string; anything else waives nothing and a warning says so."""
    base = _two_unchecked_fix_commits(toy)
    shas = _git(toy, "rev-list", "--reverse", f"{base}..HEAD").split()
    _waive(toy)
    waivers = toy / "docs" / "handoff" / "red-first-waivers.toml"
    waivers.write_text(
        "".join(
            f'[[waiver]]\ncommit = "{sha[:12]}"\ndecision = "D-TOY-1"\nreason = {reason}\n\n'
            for sha in shas
        ),
        encoding="utf-8",
    )
    result = tf.red_first_run(base, budget=-1, log=lambda _l: None, repo=toy)
    assert result.waived == []
    assert len(result.problems) == 1 and "NOT checked" in result.problems[0]
    assert sum("waives nothing" in w and "no reason" in w for w in result.warnings) == 2


def test_a_waiver_never_excuses_a_commit_that_was_checked_and_failed(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add_exists():\n    assert add\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    _waive(toy, (_git(toy, "rev-parse", "HEAD")[:12], "D-TOY-1", "a reason"))
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy)
    assert result.waived == [] and result.unchecked == []
    assert len(result.problems) == 1 and "PASSES on the parent" in result.problems[0]
    assert result.checked[0]["verdict"] == "failed"


def test_the_budget_scales_with_the_commits_and_never_drops_below_the_old_floor():
    assert tf.red_first_budget(0, 0, 4) == tf.RED_FIRST_BUDGET_SECONDS == 600
    assert tf.red_first_budget(2, 0, 4) == 600
    # Wave 3's shape: 32 commits without a browser test on 4 workers, 11 browser commits.
    expected = 8 * tf.RED_FIRST_SECONDS_PER_COMMIT + 11 * tf.RED_FIRST_SECONDS_PER_BROWSER_COMMIT
    assert tf.red_first_budget(32, 11, 4) == expected > 600
    assert tf.red_first_budget(33, 0, 4) == 9 * tf.RED_FIRST_SECONDS_PER_COMMIT
    assert tf.red_first_budget(40, 0, 1) == 40 * tf.RED_FIRST_SECONDS_PER_COMMIT


def test_the_workers_are_a_quarter_of_the_cpus_and_at_most_four(monkeypatch):
    monkeypatch.setattr(tf.os, "cpu_count", lambda: 32)
    assert tf.red_first_workers() == 4
    monkeypatch.setattr(tf.os, "cpu_count", lambda: 8)
    assert tf.red_first_workers() == 2
    monkeypatch.setattr(tf.os, "cpu_count", lambda: None)
    assert tf.red_first_workers() == 1


def _fix_commit(toy, n: int, *, browser: bool = False) -> None:
    (toy / f"m{n}.py").write_text(f"def v():\n    return {n}\n", encoding="utf-8")
    name = f"test_m{n}_browser.py" if browser else f"test_m{n}.py"
    (toy / "tests" / name).write_text(
        f"from m{n} import v\n\ndef test_v():\n    assert v() == {n}\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", f"fix: module {n} returns {n}")


def test_every_fix_commit_is_checked_in_the_pool_and_listed_in_the_record(toy):
    """Commits without a browser test run in parallel; every one of them is checked and the
    record lists each with its verdict, in branch order."""
    base = _git(toy, "rev-parse", "HEAD")
    for n in (1, 2, 3):
        _fix_commit(toy, n)
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=2)
    assert result.problems == [] and result.unchecked == []
    record = result.record("abc")
    assert [e["subject"] for e in record["checked"]] == [
        f"fix: module {n} returns {n}" for n in (1, 2, 3)
    ]
    assert {e["verdict"] for e in record["checked"]} == {"ok"}
    assert {e["kind"] for e in record["checked"]} == {"plain"}
    assert record["unchecked"] == [] and record["workers"] == 2 and record["commit"] == "abc"
    assert _git(toy, "worktree", "list").count("\n") == 0  # every temporary worktree is gone


class _Timeout(BaseException):
    """Stands in for pytest-timeout's failure, a BaseException raised mid-run."""


def _worktree_paths(toy) -> list[str]:
    out = _git(toy, "worktree", "list", "--porcelain").splitlines()
    return [line[len("worktree ") :] for line in out if line.startswith("worktree ")]


def test_a_timeout_mid_pool_starts_no_new_commit_and_leaves_no_worktree(toy, monkeypatch):
    """Codex review of #280: pytest's timeout hit while the pool was busy, the pool kept running
    every queued commit, and a worktree git still held (locked) outlived the cleanup. Now the
    queue is dropped and every temporary worktree goes, locked or not."""
    base = _git(toy, "rev-parse", "HEAD")
    for n in (1, 2, 3):
        _fix_commit(toy, n)
    calls: list[str] = []

    def slow_pytest(worktree, files, *, ids=None, browser_path=None):
        calls.append(str(worktree))
        # A git that dies mid-add leaves its worktree locked ("initializing").
        _git(toy, "worktree", "lock", "--reason", "initializing", str(worktree))
        raise _Timeout

    monkeypatch.setattr(tf, "_pytest", slow_pytest)
    with pytest.raises(_Timeout):
        tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert len(calls) == 1, calls  # nothing queued ran after the timeout
    assert _worktree_paths(toy) == [_git(toy, "rev-parse", "--show-toplevel")]
    assert not Path(calls[0]).exists()


def test_a_run_first_removes_red_first_worktrees_an_earlier_dead_run_left(
    toy, tmp_path, monkeypatch
):
    """A run killed outright (a thread timeout, a second Ctrl+C) runs no cleanup at all; the next
    run removes what it left: worktrees under one of its kestrel-redfirst- folders whose owner
    record names a process that is gone. A live run's worktrees and every other worktree stay,
    and so does a locked registration whose folder (and owner record) is gone: nothing proves
    whose it was (round 2 of #280)."""
    import os
    import shutil

    parent = _scratch_parent(tmp_path, monkeypatch)
    base = _git(toy, "rev-parse", "HEAD")
    stale = parent / f"{tf.RED_FIRST_SCRATCH_PREFIX}dead" / "abc" / "wt"
    gone = parent / f"{tf.RED_FIRST_SCRATCH_PREFIX}gone" / "abc" / "wt"
    live = parent / f"{tf.RED_FIRST_SCRATCH_PREFIX}live" / "abc" / "wt"
    other = tmp_path / "a-worktree-of-the-owner"
    for path in (stale, gone, live, other):
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(toy, "worktree", "add", "--detach", str(path), "HEAD")
    for path in (stale, gone):
        _git(toy, "worktree", "lock", "--reason", "initializing", str(path))
    dead = str(_dead_pid())
    (stale.parent.parent / tf.RED_FIRST_OWNER).write_text(dead, encoding="utf-8")
    (gone.parent.parent / tf.RED_FIRST_OWNER).write_text(dead, encoding="utf-8")
    shutil.rmtree(gone.parent.parent)  # the folder is gone, the locked registration is not
    (live.parent.parent / tf.RED_FIRST_OWNER).write_text(str(os.getpid()), encoding="utf-8")
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy)
    assert result.problems == []
    left = {
        Path(p).name if "redfirst" not in p else Path(p).parts[-3] for p in _worktree_paths(toy)
    }
    assert left == {
        "toy",
        f"{tf.RED_FIRST_SCRATCH_PREFIX}live",
        f"{tf.RED_FIRST_SCRATCH_PREFIX}gone",
        "a-worktree-of-the-owner",
    }
    assert not stale.exists() and not stale.parent.parent.exists()
    assert live.exists() and other.exists()


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _scratch_parent(tmp_path, monkeypatch) -> Path:
    """Point the run's temporary folder (tempfile.gettempdir) at a folder of this test."""
    parent = tmp_path / "tmp"
    parent.mkdir()
    monkeypatch.setattr(tf.tempfile, "tempdir", str(parent))
    return parent


def _add_worktree(toy, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(toy, "worktree", "add", "--detach", str(path), "HEAD")
    (path / "notes.txt").write_text("someone's work\n", encoding="utf-8")


def test_the_startup_prune_never_removes_a_worktree_it_did_not_make(toy, tmp_path, monkeypatch):
    """Codex review round 2 of #280, defect 1: the prune removed any worktree with a
    kestrel-redfirst- folder anywhere in its path and no live owner, files and all. It may remove
    only a worktree under one of its own folders (in the temporary folder) that carries the owner
    record a run writes; everything else stays, whatever its name or location."""
    parent = _scratch_parent(tmp_path, monkeypatch)
    base = _git(toy, "rev-parse", "HEAD")
    elsewhere = tmp_path / "projects" / f"{tf.RED_FIRST_SCRATCH_PREFIX}notes" / "wt"
    forged = tmp_path / "work" / f"{tf.RED_FIRST_SCRATCH_PREFIX}copy" / "abc" / "wt"
    unowned = parent / f"{tf.RED_FIRST_SCRATCH_PREFIX}mine" / "wt"
    for path in (elsewhere, forged, unowned):
        _add_worktree(toy, path)
    # A folder outside the temporary folder that copies a dead run's owner record is not ours.
    (forged.parent.parent / tf.RED_FIRST_OWNER).write_text(str(_dead_pid()), encoding="utf-8")
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy)
    assert result.problems == []
    registered = {Path(p).resolve() for p in _worktree_paths(toy)}
    for path in (elsewhere, forged, unowned):
        assert path.resolve() in registered, path
        assert (path / "notes.txt").read_text(encoding="utf-8") == "someone's work\n"


@pytest.mark.parametrize("record", ["unreadable", "garbled", "empty"])
def test_an_owner_whose_pid_cannot_be_read_is_unknown_and_its_worktree_stays(
    toy, tmp_path, monkeypatch, record
):
    """Codex review round 2 of #280, defect 2: an owner.pid that could not be read (missing
    permission, garbled, empty) counted as a dead owner, so a live run's worktree could go. Only
    a pid read cleanly and proven dead may be pruned."""
    parent = _scratch_parent(tmp_path, monkeypatch)
    base = _git(toy, "rev-parse", "HEAD")
    busy = parent / f"{tf.RED_FIRST_SCRATCH_PREFIX}busy" / "abc" / "wt"
    _add_worktree(toy, busy)
    owner = busy.parent.parent / tf.RED_FIRST_OWNER
    if record == "unreadable":
        owner.write_text(str(_dead_pid()), encoding="utf-8")
        real_read = Path.read_text

        def read_text(self, *args, **kwargs):
            if self.name == tf.RED_FIRST_OWNER:
                raise PermissionError(13, "Permission denied", str(self))
            return real_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)
    else:
        owner.write_text("1x2\x00" if record == "garbled" else "", encoding="utf-8")
    tf.red_first_run(base, log=lambda _l: None, repo=toy)
    assert busy.resolve() in {Path(p).resolve() for p in _worktree_paths(toy)}
    assert (busy / "notes.txt").exists() and owner.exists()


def test_a_pid_the_os_will_not_signal_is_alive_not_dead(monkeypatch):
    """Without psutil, os.kill(pid, 0) raising PermissionError means the process exists and
    belongs to someone else: it is alive, not dead (defect 2 of the round 2 review)."""
    monkeypatch.setitem(sys.modules, "psutil", None)  # the import raises ImportError
    monkeypatch.setattr(tf.sys, "platform", "linux")

    def kill(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(tf.os, "kill", kill)
    assert tf._pid_alive(4242) is True


def test_an_exception_while_the_run_sets_up_still_removes_its_folder(toy, tmp_path, monkeypatch):
    """Codex review round 2 of #280, defect 3: an exception after the run made its folder but
    before the try that cleans up (here the pool cannot start) left the folder behind."""
    parent = _scratch_parent(tmp_path, monkeypatch)
    base = _git(toy, "rev-parse", "HEAD")
    _fix_commit(toy, 1)

    def no_pool(*_a, **_k):
        raise _Timeout

    monkeypatch.setattr(tf, "ThreadPoolExecutor", no_pool)
    with pytest.raises(_Timeout):
        tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert [p.name for p in parent.iterdir()] == []
    assert _worktree_paths(toy) == [_git(toy, "rev-parse", "--show-toplevel")]


def test_an_exception_in_a_commit_outside_its_check_starts_no_other(toy, monkeypatch):
    """Codex review round 2 of #280, defect 3: only an exception inside red_first_commit set the
    stop flag; one raised elsewhere in the same commit's step (here its log line) let the pool
    start the next queued commit. The caller sets the flag only after the worker moved on, so the
    fake Event holds the caller's set() until the next commit has looked at the flag."""
    import threading

    base = _git(toy, "rev-parse", "HEAD")
    for n in (1, 2, 3):
        _fix_commit(toy, n)
    calls: list[str] = []
    looked = threading.Event()

    class _Event(threading.Event):
        def __init__(self):
            super().__init__()
            self.checks = 0

        def is_set(self):
            answer = super().is_set()
            self.checks += 1
            if self.checks >= 2:
                looked.set()
            return answer

        def set(self):
            if self.checks and threading.current_thread() is threading.main_thread():
                looked.wait(10)
            super().set()

    def fake_commit(sha, files, scratch, repo=None, attempts=None):
        calls.append(sha)
        return None

    def log(line):
        if ": ok " in line:
            raise _Timeout

    monkeypatch.setattr(tf.threading, "Event", _Event)
    monkeypatch.setattr(tf, "red_first_commit", fake_commit)
    with pytest.raises(_Timeout):
        tf.red_first_run(base, log=log, repo=toy, workers=1)
    assert len(calls) == 1, calls
    assert _worktree_paths(toy) == [_git(toy, "rev-parse", "--show-toplevel")]


def test_with_browser_checks_switched_off_a_browser_commit_is_unchecked_and_fails(
    toy, monkeypatch
):
    base = _git(toy, "rev-parse", "HEAD")
    _fix_commit(toy, 1)
    _fix_commit(toy, 2, browser=True)
    monkeypatch.setattr(tf, "RED_FIRST_CHECK_BROWSER", False)
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy)
    assert [e["kind"] for e in result.checked] == ["plain"]
    assert [(e["kind"], e["why"]) for e in result.unchecked] == [
        ("browser", "browser commits are switched off")
    ]
    assert len(result.problems) == 1 and "fix: module 2 returns 2" in result.problems[0]


def test_browser_fix_commits_are_checked_in_the_gate_by_default():
    """Owner decision, 2026-11-26: "Check every one in the gate (+~50 min per wave)". The switch
    stays on, and the budget counts each browser commit (D-GATE-962 amendment)."""
    assert tf.RED_FIRST_CHECK_BROWSER is True
    assert tf.red_first_budget(0, 2, 4) == 2 * tf.RED_FIRST_SECONDS_PER_BROWSER_COMMIT


def test_the_waiver_file_is_a_protected_path():
    assert tf.RED_FIRST_WAIVERS in tf.PROTECTED_PATHS


def test_the_red_first_record_signer_is_a_protected_path():
    """It decides whether a stored record stands for a red-first run (D-GATE-997)."""
    assert "scripts/redfirst_sign.py" in tf.PROTECTED_PATHS


# ---- the whole static run against a real repository --------------------------------------------


def test_run_static_finds_floor_protected_and_quality_problems(toy, monkeypatch):
    (toy / "scripts").mkdir()
    (toy / "scripts" / "check.py").write_text("x = 1\n", encoding="utf-8")
    (toy / "tests" / "test_old.py").write_text(
        "def test_old():\n    assert 1\n    assert 2\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "chore: more")
    base = _git(toy, "rev-parse", "HEAD")
    monkeypatch.setattr(tf, "ROOT", toy)
    # branch work: weaken the test file, change a gate, add a bad new test
    (toy / "tests" / "test_old.py").write_text("def test_old():\n    pass\n", encoding="utf-8")
    (toy / "scripts" / "check.py").write_text("x = 2\n", encoding="utf-8")
    (toy / "tests" / "test_new.py").write_text(
        "def test_n(v=0):\n    if v:\n        assert v\n", encoding="utf-8"
    )
    changed = {"tests/test_old.py": {1, 2}, "scripts/check.py": {1}, "tests/test_new.py": {1, 2, 3}}
    problems, _warnings = tf.run_static(base, changed, sorted(changed))
    text = "\n".join(problems)
    assert "assertion floor: tests/test_old.py" in text
    assert "protected path: scripts/check.py" in text
    assert "conditional assert: tests/test_new.py:3" in text
    assert "test without assertion: tests/test_old.py:1" in text


@pytest.mark.parametrize("private", [True, False])
def test_missing_commit_rules_are_a_private_problem_only(tmp_path, monkeypatch, private):
    """The public export drops scripts/history_rules.py; the private tree must never lose it."""
    (tmp_path / "scripts").mkdir()
    if private:
        (tmp_path / "INSTRUCTIONS.md").write_text("private\n", encoding="utf-8")
    monkeypatch.setattr(tf, "__file__", str(tmp_path / "scripts" / "test_floor.py"))
    monkeypatch.setitem(sys.modules, "history_rules", None)
    problems = tf.branch_history_problems("HEAD")
    assert [("history_rules.py is missing" in p) for p in problems] == ([True] if private else [])


def test_run_static_accepts_a_branch_that_only_adds_proof(toy, monkeypatch):
    base = _git(toy, "rev-parse", "HEAD")
    monkeypatch.setattr(tf, "ROOT", toy)
    (toy / "tests" / "test_old.py").write_text(
        "def test_old():\n    assert 1 == 1\n    assert 2 == 2\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "test: stronger")
    assert tf.run_static(base, {"tests/test_old.py": {1, 2, 3}}, ["tests/test_old.py"]) == ([], [])


# ---- the public export skips only the history checks -----------------------------------------


def test_the_public_export_is_detected_by_the_missing_instructions_file(tmp_path):
    assert tf.public_export_note(tmp_path) is not None
    (tmp_path / "INSTRUCTIONS.md").write_text("x", encoding="utf-8")
    assert tf.public_export_note(tmp_path) is None


def test_this_tree_is_classed_by_its_own_marker_file():
    """The private tree has INSTRUCTIONS.md and runs the history checks; the public export does
    not and skips them. The same test passes in both repositories."""
    private = (tf.ROOT / "INSTRUCTIONS.md").is_file()
    assert (tf.public_export_note() is None) == private


def test_red_first_classes_the_repository_it_is_given_not_the_one_it_runs_from(tmp_path):
    """A repository without the marker is the public export even when the gate itself runs from
    the private tree, and the other way round, so the toy repositories behave the same in both."""
    repo = tmp_path / "public"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "chore: start")
    problems, warnings = tf.red_first_problems("HEAD", repo=repo)
    assert problems == []
    assert len(warnings) == 1 and "public export" in warnings[0]


def test_on_the_public_export_history_checks_are_skipped_and_the_rest_still_runs(monkeypatch):
    bad = "def test_conditional(x=1):\n    if x:\n        assert x\n"
    monkeypatch.setattr(tf, "public_export_note", lambda root=None: "NOTE public export")

    def _history(*a, **k):
        raise AssertionError("a history check ran on the public export")

    for name in ("floor_problems", "protected_problems", "branch_messages", "_git"):
        monkeypatch.setattr(tf, name, _history)
    monkeypatch.setattr(tf, "_read", lambda path: bad)
    problems, warnings = tf.run_static("origin/main", {"tests/test_x.py": {1, 2, 3}}, [])
    assert warnings[0] == "NOTE public export"
    assert any("conditional assert" in p and "tests/test_x.py" in p for p in problems)


def test_red_first_is_skipped_on_the_public_export(monkeypatch, tmp_path):
    monkeypatch.setattr(tf, "ROOT", tmp_path)  # a tree without INSTRUCTIONS.md
    problems, warnings = tf.red_first_problems("origin/main", repo=tmp_path)
    assert problems == []
    assert len(warnings) == 1 and "public export" in warnings[0]


# ---- changelog guard (D-CI-17) -----------------------------------------------------------------

VER = "kestrel/__init__.py"
APP = "kestrel/app.py"
LOG = "CHANGELOG.md"


@pytest.fixture
def release_repo(tmp_path):
    repo = tmp_path / "release"
    (repo / "kestrel").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "INSTRUCTIONS.md").write_text("private\n", encoding="utf-8")
    (repo / VER).write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (repo / APP).write_text("x = 1\n", encoding="utf-8")
    (repo / LOG).write_text("## [1.0.0] - 2026-01-01\n\n- Old note\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "chore: start")
    return repo


def _commit(repo: Path, subject: str, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


BUMP = {VER: '__version__ = "1.1.0"\n'}
NOTES_110 = {LOG: "## [1.1.0] - 2026-02-01\n\n- **Score again** says what happened.\n"
                  "\n## [1.0.0] - 2026-01-01\n\n- Old note\n"}
NOTES_UNRELEASED = {LOG: "## [Unreleased]\n\n- **Score again** says what happened.\n"
                         "\n## [1.0.0] - 2026-01-01\n\n- Old note\n"}


def test_work_then_bump_without_notes_is_flagged(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "fix(web): score again", {APP: "x = 2\n"})
    _commit(release_repo, "chore: bump", BUMP)
    problems = tf.changelog_problems(base, repo=release_repo)
    assert problems and all("RULE changelog" in p for p in problems)
    assert "fix(web): score again" in problems[0]
    assert "[1.1.0] section of CHANGELOG.md" in problems[0]


def test_work_then_bump_with_notes_passes(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "fix(web): score again", {APP: "x = 2\n"})
    _commit(release_repo, "chore: bump", {**BUMP, **NOTES_110})
    assert tf.changelog_problems(base, repo=release_repo) == []


def test_work_then_notes_then_bump_passes(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "fix: score again", {APP: "x = 2\n"})
    _commit(release_repo, "docs: notes", NOTES_UNRELEASED)
    _commit(release_repo, "chore: bump", {**BUMP, **NOTES_110})
    assert tf.changelog_problems(base, repo=release_repo) == []


def test_bump_notes_then_a_later_fix_is_flagged(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "chore: bump", {**BUMP, **NOTES_110})
    _commit(release_repo, "fix: one more thing", {APP: "x = 3\n"})
    problems = tf.changelog_problems(base, repo=release_repo)
    assert len(problems) == 1 and "after the last CHANGELOG.md edit" in problems[0]
    assert "one more thing" in problems[0]


def test_a_changelog_edit_that_adds_no_bullet_does_not_count(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "fix: score again", {APP: "x = 2\n"})
    empty = "## [1.1.0]\n\n## [1.0.0]\n\n- Old note\n"
    _commit(release_repo, "chore: bump", {**BUMP, LOG: empty})
    assert tf.changelog_problems(base, repo=release_repo)


def test_no_bump_and_a_fix_without_an_unreleased_note_is_flagged(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "fix: quiet", {APP: "x = 2\n"})
    problems = tf.changelog_problems(base, repo=release_repo)
    assert len(problems) == 1 and "[Unreleased] section" in problems[0]


LATE_NOTE = {LOG: "## [1.0.0] - 2026-01-01\n\n- A late fix\n- Old note\n"}


def test_a_late_fix_noted_under_the_version_not_yet_tagged_passes(release_repo):
    base = _head(release_repo)
    _git(release_repo, "tag", "v0.9.0")
    _git(release_repo, "tag", "v1.0.0-rc.1")  # a release candidate is not the release
    _commit(release_repo, "fix: late", {APP: "x = 2\n", **LATE_NOTE})
    assert tf.changelog_problems(base, repo=release_repo) == []


def test_a_fix_noted_under_a_version_already_tagged_is_flagged(release_repo):
    base = _head(release_repo)
    _git(release_repo, "tag", "v1.0.0")
    _commit(release_repo, "fix: late", {APP: "x = 2\n", **LATE_NOTE})
    problems = tf.changelog_problems(base, repo=release_repo)
    assert len(problems) == 1 and "[Unreleased] section" in problems[0]


def test_no_bump_with_an_unreleased_note_passes(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "feat: new page", {APP: "x = 2\n", **NOTES_UNRELEASED})
    assert tf.changelog_problems(base, repo=release_repo) == []


def test_no_bump_a_note_in_an_old_release_section_is_not_an_unreleased_note(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "fix: quiet", {APP: "x = 2\n"})
    older = "## [1.0.0] - 2026-01-01\n\n- Old note\n- More\n"
    _commit(release_repo, "docs: edit old", {LOG: older})
    assert tf.changelog_problems(base, repo=release_repo)


def test_commits_that_are_not_user_facing_are_ignored(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "test: more", {"tests/test_x.py": "def test_x():\n    assert 1\n"})
    _commit(release_repo, "fix: tooling only", {"scripts/tool.py": "y = 1\n"})
    _commit(release_repo, "chore: tidy", {APP: "x = 4\n"})
    _commit(release_repo, "chore: bump", BUMP)
    assert tf.changelog_problems(base, repo=release_repo) == []


def test_the_bump_commit_itself_is_not_held_to_the_changelog_rule(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "feat: release 1.1.0", BUMP)
    assert tf.changelog_problems(base, repo=release_repo) == []


def test_the_changelog_guard_is_skipped_on_the_public_export(release_repo):
    base = _head(release_repo)
    _commit(release_repo, "fix: x", {APP: "x = 2\n"})
    (release_repo / "INSTRUCTIONS.md").unlink()
    assert tf.changelog_problems(base, repo=release_repo) == []


def test_run_static_reports_the_changelog_problem(release_repo, monkeypatch):
    base = _head(release_repo)
    _commit(release_repo, "fix: x", {APP: "x = 2\n"})
    monkeypatch.setattr(tf, "ROOT", release_repo)
    problems, _warnings = tf.run_static(base, {}, [APP])
    assert any("RULE changelog" in p for p in problems)


def test_a_note_that_was_already_on_the_base_does_not_cover_a_new_fix(release_repo):
    _commit(release_repo, "docs: earlier note", {LOG: "## [Unreleased]\n\n- Earlier note\n"})
    base = _head(release_repo)
    _commit(release_repo, "fix: new thing", {APP: "x = 5\n"})
    problems = tf.changelog_problems(base, repo=release_repo)
    assert len(problems) == 1 and "new thing" in problems[0]


# ---- real-time limits: a small constant ceiling on real elapsed time (D-PROC-22) -----------------

TIMED_TESTS = '''\
import time
from time import perf_counter


def test_direct_ceiling():
    started = time.monotonic()
    work()
    assert time.monotonic() - started < 1.5


def test_named_ceiling():
    started = time.perf_counter()
    work()
    took = time.perf_counter() - started
    assert took <= 0.5


def test_wall_clock_and_reversed():
    t0 = time.time()
    work()
    assert 2 > time.time() - t0
    assert 4.9 >= perf_counter() - t0


def test_bounds_that_are_fine():
    grace = 0.3
    started = time.monotonic()
    work()
    took = time.monotonic() - started
    assert grace <= took < grace + CANCEL_WAIT_S + 1.0   # relative to the code's own setting
    assert time.monotonic() - started < 5.0              # a wide plain ceiling
    assert took >= 0.2                                   # a floor, not a ceiling
    assert took < limit                                  # a name, not a constant
    assert len(calls) < 3                                # not a time at all
    assert clock.now() - before < 1.0                    # a fake clock, not the real one
'''


def _realtime(changed):
    found = tf.quality_findings("tests/test_timed.py", TIMED_TESTS, changed)
    return [(f.line, f.warning) for f in found if f.rule == "real-time limit"]


def test_a_small_constant_ceiling_on_real_time_is_found_in_every_form():
    assert _realtime(None) == [(8, False), (15, False), (21, False), (22, False)]


def test_bounds_relative_to_a_setting_wide_ceilings_floors_and_fake_clocks_are_not_flagged():
    lines = {line for line, _warning in _realtime(None)}
    assert lines.isdisjoint(range(25, 40))


def test_an_old_line_warns_and_a_line_the_branch_changed_fails():
    assert _realtime({15}) == [(8, True), (15, False), (21, True), (22, True)]
    assert _realtime(set()) == [(8, True), (15, True), (21, True), (22, True)]


def test_the_message_names_the_limit_and_both_fixes():
    finding = next(f for f in tf.quality_findings("tests/test_timed.py", TIMED_TESTS, None)
                   if f.rule == "real-time limit")
    text = str(finding)
    assert text.startswith("RULE real-time limit: tests/test_timed.py:8: ")
    assert "under 1.5 s" in text
    assert "relative to the code's own setting" in text and "fake clock" in text
    old = next(f for f in tf.quality_findings("tests/test_timed.py", TIMED_TESTS, set())
               if f.rule == "real-time limit")
    assert str(old).startswith("WARNING real-time limit: ")


def test_the_quality_lint_fails_a_changed_line_and_only_warns_on_an_old_one(monkeypatch):
    monkeypatch.setattr(tf, "_read", lambda path: TIMED_TESTS)
    monkeypatch.setattr(tf, "_show", lambda base, path: "an older version")  # not a new file
    problems, warnings = [], []
    tf._quality_lint({"tests/test_timed.py": {15}}, problems, warnings, base="abc")
    assert [p.split(": ")[1] for p in problems] == ["tests/test_timed.py:15"]
    assert sorted(w.split(": ")[1] for w in warnings) == [
        "tests/test_timed.py:21", "tests/test_timed.py:22", "tests/test_timed.py:8"]


def test_the_quit_grace_file_passes_the_lint_as_it_stands():
    """The file that taught the lesson: its wide ceiling and its setting-relative bounds are
    fine; no line in it fails."""
    path = tf.ROOT / "tests" / "test_quit_grace.py"
    found = [f for f in tf.quality_findings("tests/test_quit_grace.py",
                                            path.read_text(encoding="utf-8"), set())
             if f.rule == "real-time limit"]
    assert all(f.warning for f in found)
    source = path.read_text(encoding="utf-8")
    assert "CANCEL_WAIT_S + 1.0" in source  # the setting-relative form the message recommends


# ---- #324: only a commit's own tests prove it ---------------------------------------------------


def test_an_unrelated_parent_failure_is_not_proof(toy, tmp_path):
    """The fix changes only a docstring; another test fails on its first run only. It is not the
    commit's test, so its failure on the parent proves nothing."""
    marker = tmp_path / "seen"
    body = (
        "from pathlib import Path\n\n\ndef test_unrelated():\n"
        f"    first = not Path({str(marker)!r}).exists()\n"
        f"    Path({str(marker)!r}).write_text('x')\n"
        "    assert not first\n\n\ndef test_touched():\n    \"\"\"{doc}\"\"\"\n"
        "    assert len('ab') == 2\n"
    )
    _commit(toy, "chore: two tests", {"tests/test_mod.py": body.replace("{doc}", "old")})
    _commit(toy, "fix: only a docstring", {"tests/test_mod.py": body.replace("{doc}", "new")})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    reason = tf.red_first_commit(_head(toy), ["tests/test_mod.py"], scratch, toy)
    assert reason is not None
    assert isinstance(reason, (tf.PassesOnParent, tf.NotProven))


def test_a_new_test_that_fails_on_the_old_code_still_proves_the_fix(toy, tmp_path):
    _commit(toy, "fix: add subtracted", {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "tests/test_calc.py": (
            "import pytest\n\nfrom calc import add\n\n\nclass TestAdd:\n"
            "    @pytest.mark.parametrize('n', [1, 2])\n"
            "    def test_add(self, n):\n        assert add(n, n) == 2 * n\n"
        ),
    })
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert tf.red_first_commit(_head(toy), ["tests/test_calc.py"], scratch, toy) is None


def test_a_test_the_run_was_killed_in_reads_as_failed_only_after_its_timeout(tmp_path):
    """A test the run ended inside is a failure only when pytest-timeout ended the run (its
    closing banner is the run's last line); a run that ended any other way (a kill or a crash,
    which on Windows exits with the timeout's own status) was interrupted (D-GATE-1013
    amendment 2, round 2: the banner, not a duration, which a test's own timeout marker breaks)."""
    path = tmp_path / "events.jsonl"
    path.write_text(
        json.dumps(["tests/test_x.py::test_a", "running", ""]) + "\n"
        + json.dumps(["tests/test_x.py::test_a", "passed", ""]) + "\n"
        + json.dumps(["tests/test_x.py::test_b", "running", ""]) + "\n",
        encoding="utf-8",
    )
    timed_out = tf.read_events(path, timed_out=True)
    assert timed_out is not None
    assert timed_out.ids("failed") == ["tests/test_x.py::test_b"]
    assert timed_out.ids("passed") == ["tests/test_x.py::test_a"]
    assert "ended" in timed_out.tests["tests/test_x.py::test_b"][1]
    killed = tf.read_events(path, timed_out=False)
    assert killed is not None and killed.ids("interrupted") == ["tests/test_x.py::test_b"]


def test_only_the_timeouts_closing_banner_as_the_last_line_shows_a_timeout():
    """pytest-timeout's thread method writes a "Timeout" banner, the test's captured output, the
    stacks and the banner again, then exits. Only that closing banner as the last line counts: a
    test that prints the banner itself is followed by more output (amendment 2, round 2)."""
    banner = "+" * 30 + " Timeout " + "+" * 30
    assert tf.ended_by_timeout(f"..\n{banner}\nstack\n{banner}\n\n")
    assert not tf.ended_by_timeout(f"{banner}\nprinted by a test\n")
    assert not tf.ended_by_timeout("1 passed in 0.1s\n")
    assert not tf.ended_by_timeout("")


def test_a_kill_after_the_global_timeout_in_a_test_with_its_own_longer_timeout_is_not_proof(
    toy, monkeypatch
):
    """Redesign review round 1: a test marked with its own longer timeout, killed after the global
    one (os._exit(1) stands in for taskkill /F), read as timed out and the fix read ok."""
    monkeypatch.setattr(tf, "RED_FIRST_TIMEOUT_S", 2, raising=False)
    args = list(tf.RED_FIRST_PYTEST_ARGS)
    args[args.index("--timeout") + 1] = "2"
    monkeypatch.setattr(tf, "RED_FIRST_PYTEST_ARGS", tuple(args))
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "import os\nimport time\n\nimport pytest\n\nfrom calc import add\n\n\n"
        "@pytest.mark.timeout(20)\ndef test_add():\n    time.sleep(3)\n"
        "    if add(1, 2) == -1:\n        os._exit(1)  # as a forced kill after 3 s\n"
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    problems, _warnings = tf.red_first_problems(base, log=lambda _l: None, repo=toy)
    assert len(problems) == 1 and "NOT proven" in problems[0]


def test_a_running_row_in_the_final_record_is_an_interruption(tmp_path):
    """outcome.json is written only at session end and holds no times, so a row still running
    there shows no timeout: it reads as interrupted, never failed (D-GATE-1013 amendment 2)."""
    path = tmp_path / "outcome.json"
    path.write_text(json.dumps({"tests/test_x.py::test_b": ["running", ""]}), encoding="utf-8")
    outcome = tf.read_outcome(path)
    assert outcome is not None and outcome.ids("interrupted") == ["tests/test_x.py::test_b"]


def test_a_fix_whose_test_ends_the_parent_run_is_proved_by_a_pass_on_the_fix(toy, monkeypatch):
    """On 0a0fd34112's parent a new test ran into a real build until its timeout ended the whole
    pytest run, so the run left no record and red-first said not proven. The run now records
    each test as it starts and ends; the test a real timeout ended the run in counts as failed
    (D-GATE-1013; amendment 2: a real timeout, here shortened to 2 s)."""
    monkeypatch.setattr(tf, "RED_FIRST_TIMEOUT_S", 2, raising=False)
    args = list(tf.RED_FIRST_PYTEST_ARGS)
    args[args.index("--timeout") + 1] = "2"
    monkeypatch.setattr(tf, "RED_FIRST_PYTEST_ARGS", tuple(args))
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "import time\n\nfrom calc import add\n\n\ndef test_add_before():\n    assert 1\n\n\n"
        "def test_add():\n    if add(1, 2) != 3:\n        time.sleep(30)  # the timeout ends it\n"
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    logs: list[str] = []
    problems, warnings = tf.red_first_problems(base, log=logs.append, repo=toy)
    assert problems == [] and warnings == []
    assert any("ok" in line for line in logs)


def test_a_test_that_ends_the_run_on_the_fix_too_is_not_proof(toy, monkeypatch):
    """The timed-out test is a failure on the fix commit as well, never a pass (D-GATE-1013;
    amendment 2: a real timeout, shortened to 2 s, since an instant exit reads as a kill)."""
    monkeypatch.setattr(tf, "RED_FIRST_TIMEOUT_S", 2, raising=False)
    args = list(tf.RED_FIRST_PYTEST_ARGS)
    args[args.index("--timeout") + 1] = "2"
    monkeypatch.setattr(tf, "RED_FIRST_PYTEST_ARGS", tuple(args))
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "test_calc.py").write_text(
        "import time\n\n\ndef test_add():\n    time.sleep(30)\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    problems, _warnings = tf.red_first_problems(base, log=lambda _l: None, repo=toy)
    assert len(problems) == 1 and "fail on the fix" in problems[0]


def test_a_parent_run_killed_before_its_timeout_is_not_proof(toy):
    """Review round 2 of D-GATE-1013: on Windows a forced kill (taskkill /F) exits with status 1,
    as a timeout does, so a kill inside a test that passes on the parent read as a failure and
    the fix read ok. A run that ended before the timeout shows nothing (amendment 2)."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "import os\n\nfrom calc import add\n\n\ndef test_add():\n    if add(1, 2) == -1:\n"
        "        os._exit(1)  # as a forced kill on the parent run\n"
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    problems, _warnings = tf.red_first_problems(base, log=lambda _l: None, repo=toy)
    assert len(problems) == 1 and "NOT proven" in problems[0]


def test_an_interrupted_parent_run_is_not_proof(toy):
    """Review round 1 of D-GATE-1013: a Ctrl+C inside a test that passes on the parent left its
    row "running", which read as failed, and the fix read ok. An interrupt is not a failure."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    if add(1, 2) == -1:\n"
        "        raise KeyboardInterrupt  # as a Ctrl+C on the parent run\n"
        "    assert add(2, 2) == 4 or add(2, 2) == 0\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    problems, _warnings = tf.red_first_problems(base, log=lambda _l: None, repo=toy)
    assert len(problems) == 1 and "NOT proven" in problems[0]


def test_a_run_that_ended_inside_a_test_counts_only_when_pytest_exited_as_a_timeout_does():
    """A row the run ended in is a failure only with the exit status a timeout ends it with (1);
    any other status shows nothing (D-GATE-1013 amendment 1)."""
    killed = tf.RunOutcome({"tests/test_x.py::test_a": ("failed", tf.ENDED_INSIDE)})
    fixed = _run(test_a="passed")
    assert tf.red_first_verdict(1, 0, killed, fixed) is None
    for status in (2, 3, 4):
        assert isinstance(tf.red_first_verdict(status, 0, killed, fixed), (tf.NotProven, str))
        assert tf.red_first_verdict(status, 0, killed, fixed) is not None


def test_a_failed_worktree_add_raises_with_gits_stderr(toy, tmp_path, monkeypatch):
    """WinError 267: a failed `git worktree add` went unnoticed, the next command started in a
    missing folder, and git's reason was lost."""
    monkeypatch.setenv("LC_ALL", "C")  # git translates its messages (D-TEST-18904)
    with pytest.raises(RuntimeError, match="invalid reference"):
        tf._make_worktree("no-such-commit", tmp_path / "scratch", toy)


def test_pool_threads_never_run_two_worktree_commands_at_once(toy, monkeypatch):
    """`git worktree remove` of the last worktree deletes .git/worktrees under a concurrent
    `add`, which then fails ("could not create directory") or reads a half-removed entry."""
    import threading

    second_entered = threading.Event()
    guard = threading.Lock()
    active: list[str] = []
    overlapped: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        with guard:
            active.append(argv[2])
            first = len(active) == 1
            if not first:
                overlapped.append(list(active))
                second_entered.set()
        if first:
            second_entered.wait(0.5)  # gives the other thread its chance to come in
        with guard:
            active.remove(argv[2])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tf.subprocess, "run", fake_run)
    threads = [
        threading.Thread(target=tf._git, args=("worktree", op), kwargs={"cwd": toy})
        for op in ("add", "remove")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert overlapped == []


# ---- red-first: test infrastructure and relabeled commits (#290, D-GATE-29002) -------------------

_CONFTEST_60 = "def limit():\n    return 60\n"
_CONFTEST_180 = "def limit():\n    return 180\n"
_RULE_TEST = (
    "from conftest import limit\n\n"
    "def test_the_limit_is_raised():\n"
    "    assert limit() == 180\n"
)


def _quiet(_line: str) -> None:
    return None


def _commit_all(repo: Path, subject: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)


def _infra_commit(toy, subject: str, *, conftest: str = _CONFTEST_180, test: str = _RULE_TEST):
    """A commit whose only code is under tests/: a shared rule in conftest.py and the test that
    runs it. Overlaid on its parent, the commit proves nothing; the parent's conftest.py is the
    old one."""
    (toy / "tests" / "conftest.py").write_text(_CONFTEST_60, encoding="utf-8")
    _commit_all(toy, "chore: the old rule")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "conftest.py").write_text(conftest, encoding="utf-8")
    if test:
        (toy / "tests" / "test_rule.py").write_text(test, encoding="utf-8")
    _commit_all(toy, subject)
    return base


def _stage(toy, base: str):
    return tf.red_first_run(base, log=_quiet, repo=toy, workers=1)


def test_a_fix_whose_only_code_is_a_conftest_rule_is_proved_against_the_parents_conftest(toy):
    base = _infra_commit(toy, "fix: the rule lives in conftest")
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [(e["verdict"], e["mode"]) for e in result.checked] == [("ok", "infra")]
    assert result.checked[0]["infra_files"] == ["tests/conftest.py"]
    assert list(result.checked[0]["red"].values()) == ["call:AssertionError"]


def test_the_same_commit_labeled_test_is_checked_and_flagged_not_skipped(toy):
    base = _infra_commit(toy, "test: the rule lives in conftest")
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [e["mode"] for e in result.checked] == ["infra"]
    assert any(
        "labeled" in w and "tests/conftest.py" in w and "checked as a fix" in w
        for w in result.warnings
    ), result.warnings


def test_a_relabeled_infra_commit_whose_tests_already_pass_on_the_parent_fails(toy):
    always = "def test_always():\n    assert 1 + 1 == 2\n"
    base = _infra_commit(toy, "test: a conftest change, a test that proves nothing", test=always)
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "PASSES on the parent" in result.problems[0], result.problems


def test_an_infra_test_that_fails_on_the_parent_only_by_an_error_is_not_proof(toy):
    """A test that needs a fixture the commit adds to conftest.py errors on the parent: the
    commit's own infrastructure is missing there, so nothing shows the rule is wrong there."""
    needs_fixture = "def test_uses_it(brand_new_fixture):\n    assert brand_new_fixture == 1\n"
    fixture_conftest = (
        "import pytest\n\n@pytest.fixture\ndef brand_new_fixture():\n    return 1\n"
    )
    base = _infra_commit(
        toy, "test: a fixture and its test", conftest=fixture_conftest, test=needs_fixture
    )
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "not an assertion" in result.problems[0], result.problems


@pytest.mark.skipif(
    not hasattr(signal, "SIGALRM"),
    reason="no SIGALRM here; test_a_timeout_shaped_failure_record_is_not_proof_on_any_platform "
    "covers every platform",
)
def test_a_pytest_timeout_is_not_proof_a_rule_was_wrong_on_the_parent(toy):
    """Round 1 of the review: pytest-timeout reports a timeout as Failed, and the stage took it
    as red proof. The test sleeps for the conftest delay under a 0.05 s limit: on the parent
    (0.5 s) it times out, on the commit (0) it passes, and nothing was asserted."""
    (toy / "tests" / "conftest.py").write_text("DELAY = 0.5\n", encoding="utf-8")
    _commit_all(toy, "chore: the old delay")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "conftest.py").write_text("DELAY = 0\n", encoding="utf-8")
    (toy / "tests" / "test_delay.py").write_text(
        "import time\nimport pytest\nfrom conftest import DELAY\n\n"
        '@pytest.mark.timeout(0.05, method="signal")\n'
        "def test_it_is_quick():\n    time.sleep(DELAY)\n",
        encoding="utf-8",
    )
    _commit_all(toy, "fix: no delay")
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "not an assertion" in result.problems[0], result.problems


@pytest.mark.parametrize(
    "conftest, test",
    [
        ("VERSION = 2\n", "import conftest\n\ndef test_it():\n    assert conftest.VERSION == 2\n"),
        (
            "VERSION = 2\n",
            "from pathlib import Path\n\ndef test_it():\n"
            "    text = Path(__file__).with_name('conftest.py').read_text(encoding='utf-8')\n"
            "    assert 'VERSION = 2' in text\n",
        ),
    ],
    ids=["reads the constant", "greps the source text"],
)
def test_a_test_that_only_looks_at_the_rule_is_not_proof_it_works(toy, conftest, test):
    """Presence is not behavior (D-TEST-6): a test that compares the rule's text or value but
    never runs what the rule does shows it exists, not that it works."""
    (toy / "tests" / "conftest.py").write_text("VERSION = 1\n", encoding="utf-8")
    _commit_all(toy, "chore: version one")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "conftest.py").write_text(conftest, encoding="utf-8")
    (toy / "tests" / "test_version.py").write_text(test, encoding="utf-8")
    _commit_all(toy, "fix: the rule is there")
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "never run it" in result.problems[0], result.problems


def test_a_test_that_uses_a_changed_fixture_is_behavior(toy):
    conftest_60 = "import pytest\n\n@pytest.fixture\ndef limit():\n    return 60\n"
    conftest_180 = "import pytest\n\n@pytest.fixture\ndef limit():\n    return 180\n"
    (toy / "tests" / "conftest.py").write_text(conftest_60, encoding="utf-8")
    _commit_all(toy, "chore: the old fixture")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "conftest.py").write_text(conftest_180, encoding="utf-8")
    (toy / "tests" / "test_limit.py").write_text(
        "def test_limit(limit):\n    assert limit == 180\n", encoding="utf-8"
    )
    _commit_all(toy, "fix: the limit fixture")
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [e["mode"] for e in result.checked] == ["infra"]


def test_a_test_commit_that_changes_a_helper_module_under_tests_is_checked_too(toy):
    (toy / "tests" / "helper.py").write_text("def limit():\n    return 1\n", encoding="utf-8")
    _commit_all(toy, "chore: helper")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "helper.py").write_text("def limit():\n    return 2\n", encoding="utf-8")
    (toy / "tests" / "test_helper_rule.py").write_text(
        "import helper\n\ndef test_limit():\n    assert helper.limit() == 2\n", encoding="utf-8"
    )
    _commit_all(toy, "docs: only words")
    result = _stage(toy, base)
    assert result.problems == [] and [e["mode"] for e in result.checked] == ["infra"]


def test_a_helper_migration_the_old_stage_accepted_is_still_accepted(toy):
    """Round 1 of the review: a fix that adds a helper module, drops the legacy file and tests
    through the new helper met a ModuleNotFoundError on the parent, which the infra rule refused
    though the old stage proved it (the test fails on the parent plus overlay, because the
    legacy file is still there). Every verdict the old stage gave stays."""
    (toy / "tests" / "legacy.py").write_text("legacy = True\n", encoding="utf-8")
    _commit_all(toy, "chore: legacy")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "legacy.py").unlink()
    (toy / "tests" / "helper.py").write_text(
        "from pathlib import Path\n\ndef legacy_exists():\n"
        "    return Path(__file__).with_name('legacy.py').exists()\n",
        encoding="utf-8",
    )
    (toy / "tests" / "test_legacy_gone.py").write_text(
        "import helper\n\ndef test_it_is_gone():\n    assert not helper.legacy_exists()\n",
        encoding="utf-8",
    )
    _commit_all(toy, "fix: compat helper replaces the legacy file")
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [(e["verdict"], e["mode"]) for e in result.checked] == [("ok", "overlay")]


def test_a_product_fix_that_also_changes_conftest_keeps_the_overlay(toy):
    """What passes today still passes: a fix with product code is not a test-infrastructure fix,
    so its tests may use the conftest it adds."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef pair():\n    return (1, 2)\n", encoding="utf-8"
    )
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add(pair):\n    assert add(*pair) == 3\n",
        encoding="utf-8",
    )
    _commit_all(toy, "fix: add subtracted")
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [e["mode"] for e in result.checked] == ["overlay"]


def test_a_conftest_change_with_no_test_module_is_unproven_and_fails_unless_waived(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "conftest.py").write_text(_CONFTEST_180, encoding="utf-8")
    _commit_all(toy, "test: loosen the rule")
    result = _stage(toy, base)
    assert result.checked == []
    assert len(result.problems) == 1, result.problems
    assert "adds no test module" in result.problems[0], result.problems


def test_a_test_commit_that_changes_the_gates_own_rules_is_checked_as_a_fix(toy):
    """A gate fix labeled test: is checked like a fix: the code under test is outside tests/, so
    the overlay cannot fake it and the new test must fail on the parent."""
    (toy / "scripts").mkdir()
    (toy / "scripts" / "test_floor.py").write_text("RULE = 1\n", encoding="utf-8")
    _commit_all(toy, "chore: gate")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "scripts" / "test_floor.py").write_text("RULE = 2\n", encoding="utf-8")
    (toy / "tests" / "test_gate_rule.py").write_text(
        "from pathlib import Path\n\ndef test_rule():\n"
        "    root = Path(__file__).resolve().parents[1]\n"
        "    assert 'RULE = 2' in (root / 'scripts' / 'test_floor.py').read_text()\n",
        encoding="utf-8",
    )
    _commit_all(toy, "test: the gate rule")
    result = _stage(toy, base)
    assert result.problems == [] and len(result.checked) == 1, result.problems
    assert any("gate" in w and "checked as a fix" in w for w in result.warnings), result.warnings


@pytest.mark.parametrize(
    "subject",
    ["chore: tidy", "docs: wording", "Fix: x", "FIX: x", 'Revert "fix: x"', "refactor: x"],
)
def test_a_product_fix_relabeled_whatever_the_label_is_checked_as_a_fix(toy, subject):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8"
    )
    _commit_all(toy, subject)
    result = _stage(toy, base)
    assert result.problems == [] and [e["verdict"] for e in result.checked] == ["ok"]
    warned = any("product code" in w and "checked as a fix" in w for w in result.warnings)
    assert warned == (not tf.is_fix_subject(subject))


def test_a_product_change_relabeled_with_a_test_that_always_passes_fails(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "def test_always():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    _commit_all(toy, "docs: wording")
    result = _stage(toy, base)
    assert len(result.problems) == 1 and "PASSES on the parent" in result.problems[0]


def test_pytest_configuration_with_conftest_is_infra_whatever_the_label(toy):
    """A mixed commit: a conftest rule and the pytest table in pyproject.toml, labeled docs:."""
    (toy / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = ""\n', "utf-8")
    (toy / "tests" / "conftest.py").write_text(_CONFTEST_60, encoding="utf-8")
    _commit_all(toy, "chore: the old rule")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "conftest.py").write_text(_CONFTEST_180, encoding="utf-8")
    (toy / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "-q"\n', "utf-8")
    (toy / "tests" / "test_rule.py").write_text(_RULE_TEST, encoding="utf-8")
    _commit_all(toy, "docs: wording")
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [e["mode"] for e in result.checked] == ["infra"]
    assert result.checked[0]["infra_files"] == ["tests/conftest.py", "pyproject.toml"]


def test_a_pyproject_change_outside_the_pytest_table_is_not_test_infrastructure(toy):
    """It is product (a packaging file with a test), checked as a fix with the plain overlay and
    never given the infrastructure treatment."""
    (toy / "pyproject.toml").write_text('[project]\nversion = "1"\n', "utf-8")
    _commit_all(toy, "chore: project")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "pyproject.toml").write_text('[project]\nversion = "2"\n', "utf-8")
    (toy / "tests" / "test_new.py").write_text("def test_n():\n    assert 1\n", encoding="utf-8")
    _commit_all(toy, "docs: bump")
    result = _stage(toy, base)
    assert [e.get("infra_files") for e in result.checked] == [None]
    assert len(result.problems) == 1 and "PASSES on the parent" in result.problems[0]


def _merge_with_own_change(toy, path: str, text: str) -> str:
    """A merge whose conflict resolution (not either side) changes `path`; returns the base."""
    base = _git(toy, "rev-parse", "HEAD")
    _git(toy, "checkout", "-q", "-b", "side")
    (toy / "side.md").write_text("side\n", encoding="utf-8")
    _commit_all(toy, "docs: side")
    _git(toy, "checkout", "-q", "main")
    (toy / "main.md").write_text("main\n", encoding="utf-8")
    _commit_all(toy, "docs: main")
    _git(toy, "merge", "-q", "--no-ff", "--no-commit", "side")
    target = toy / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _commit_all(toy, "Merge side")
    return base


@pytest.mark.parametrize(
    "path, text",
    [
        ("tests/conftest.py", _CONFTEST_180),
        ("scripts/check.py", "X = 2\n"),
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = "-q"\n'),
    ],
)
def test_a_merge_that_changes_a_test_rule_or_the_gate_by_itself_is_unproven(toy, path, text):
    """Round 2 of the review: a conflict resolution can change what every test runs under, or
    the gate, with no commit to prove it against. It is a problem unless waived."""
    (toy / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = ""\n', "utf-8")
    (toy / "scripts").mkdir(exist_ok=True)
    (toy / "scripts" / "check.py").write_text("X = 1\n", encoding="utf-8")
    _commit_all(toy, "chore: start")
    base = _merge_with_own_change(toy, path, text)
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "Merge side" in result.problems[0] and "the merge itself changes" in result.problems[0]


def test_infra_and_gate_paths_are_told_apart_from_tests_and_product():
    assert tf.is_infra_path("tests/conftest.py") and tf.is_infra_path("tests/sub/conftest.py")
    assert tf.is_infra_path("conftest.py") and tf.is_infra_path("pytest.ini")
    assert tf.is_infra_path("tests/browser.py") and tf.is_infra_path("tests/clock_seed.py")
    assert tf.is_infra_path("tests/browser_map.toml") and tf.is_infra_path("setup.cfg")
    assert not tf.is_infra_path("tests/test_x.py") and not tf.is_infra_path("tests/other.toml")
    assert not tf.is_infra_path("kestrel/app.py") and not tf.is_infra_path("pyproject.toml")
    assert tf.is_gate_rule_path("scripts/test_floor.py")
    assert not tf.is_gate_rule_path("tests/test_test_floor.py")
    assert tf.is_test_only_path("tests/x.toml") and tf.is_test_only_path("the private decision log")
    assert tf.is_test_only_path("conftest.py")
    assert not tf.is_test_only_path("kestrel/app.py")
    assert not tf.is_test_only_path("scripts/test_floor.py")
    assert tf.is_product_path("kestrel/app.py") and tf.is_product_path("scripts/lane.py")
    assert not tf.is_product_path("docs/x.py") and not tf.is_product_path("CHANGELOG.md")
    assert not tf.is_product_path("scripts/check.py") and not tf.is_product_path("tests/x.py")
    assert tf.is_fix_subject("Fix: x") and tf.is_fix_subject("FIX(web): x")


def test_exercises_infra_tells_a_run_from_a_look():
    infra = ("tests/conftest.py",)
    look = "import conftest\n\ndef test_a():\n    assert conftest.VERSION == 2\n"
    call = "import conftest\n\ndef test_a():\n    assert conftest.rule() == 2\n"
    named = "from conftest import rule\n\ndef test_a():\n    assert rule() == 2\n"
    dotted = "from tests import conftest\n\ndef test_a():\n    assert conftest.rule()\n"
    via_local = (
        "from conftest import rule\n\ndef _go():\n    return rule()\n\n"
        "def test_a():\n    assert _go()\n"
    )
    fixture = "def test_a(some_fixture):\n    assert some_fixture\n"
    autouse = "import os\n\ndef test_a():\n    assert 'X' not in os.environ\n"
    sub = (
        "import subprocess\n\ndef test_a():\n"
        "    assert subprocess.run(['pytest']).returncode == 0\n"
    )
    ignored = "import conftest\n\ndef test_a():\n    conftest.noop()\n    assert conftest.V == 2\n"
    unread = "import conftest\n\ndef test_a(idle):\n    assert conftest.V == 2\n"
    ignored_run = (
        "import subprocess\n\ndef test_a():\n    subprocess.run(['true'])\n"
        "    assert conftest.V == 2\n"
    )
    via_name = (
        "import conftest\n\ndef test_a():\n    got = conftest.rule()\n    assert got == 2\n"
    )
    raised = (
        "import conftest\nimport pytest\n\ndef test_a():\n"
        "    with pytest.raises(ValueError):\n        conftest.rule()\n"
    )
    grep = (
        "from pathlib import Path\n\ndef test_a():\n"
        "    assert 'x' in Path('conftest.py').read_text()\n"
    )
    assert not tf.exercises_infra(look, "test_a", infra)
    assert not tf.exercises_infra(grep, "test_a", infra)
    # A test that never names the rule cannot be a mere look at it: the rule acts on every test.
    for source in (autouse, call, named, dotted, via_local, fixture, sub, via_name, raised):
        assert tf.exercises_infra(source, "test_a", infra), source
    for source in (ignored, unread, ignored_run):
        assert not tf.exercises_infra(source, "test_a", infra), source
    assert tf.exercises_infra("def broken(:\n", "test_a", infra)  # unreadable: never blocks


def test_the_report_plugin_records_how_a_test_failed(tmp_path):
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_kinds.py").write_text(
        "import pytest\n\n"
        "def test_assert():\n    assert 1 == 2\n\n"
        "def test_attr():\n    import os\n    os.no_such_thing\n\n"
        "def test_needs(missing_fixture):\n    pass\n\n"
        "def test_failed():\n    pytest.fail('x')\n\n"
        "def test_raises():\n    with pytest.raises(ValueError):\n        pass\n\n"
        "@pytest.fixture\ndef messy():\n    yield\n    raise OSError('later')\n\n"
        "def test_then_teardown(messy):\n    assert 1 == 2\n",
        encoding="utf-8",
    )
    code, outcome = tf._pytest(suite, ["test_kinds.py"])
    assert code == 1
    reasons = {n.split("::")[1]: r for n, (_k, r) in outcome.tests.items()}
    assert reasons == {
        "test_assert": "call:AssertionError",
        "test_attr": "call:AttributeError",
        "test_needs": "setup:FixtureLookupError",
        "test_failed": "call:Failed",
        "test_raises": "call:AssertionError",
        "test_then_teardown": "call:AssertionError",
    }


def test_an_error_on_the_parent_is_no_proof_even_when_the_overlay_run_sees_it(toy):
    """Review round 2: a test that imports a name from a conftest.py the commit adds fails on
    the parent with a ModuleNotFoundError, which the overlay-first run accepted."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "conftest.py").write_text("ADDED = 2\n", encoding="utf-8")
    (toy / "tests" / "test_added.py").write_text(
        "def test_it():\n    from conftest import ADDED\n    assert True\n", encoding="utf-8"
    )
    _commit_all(toy, "docs: a root conftest")
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "not an assertion" in result.problems[0], result.problems


def test_a_marker_registered_by_the_commit_is_no_proof(toy):
    """The parent cannot even collect the test (an unregistered marker under --strict-markers):
    a collection error, which shows only that the parent lacks the registration."""
    (toy / "pytest.ini").write_text("[pytest]\naddopts = --strict-markers\n", encoding="utf-8")
    _commit_all(toy, "chore: strict")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "pytest.ini").write_text(
        "[pytest]\naddopts = --strict-markers\nmarkers = probe: scratch\n", encoding="utf-8"
    )
    (toy / "tests" / "test_marked.py").write_text(
        "import pytest\n\n@pytest.mark.probe\ndef test_it():\n    assert True\n",
        encoding="utf-8",
    )
    _commit_all(toy, "docs: register a marker")
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "not an assertion" in result.problems[0], result.problems


_VERSIONED = "import pytest\nVERSION = {}\ndef noop(): pass\n@pytest.fixture\ndef idle(): pass\n"


@pytest.mark.parametrize(
    "test",
    [
        "import conftest\n\ndef test_it():\n    conftest.noop()\n"
        "    assert conftest.VERSION == 2\n",
        "import conftest\n\ndef test_it(idle):\n    assert conftest.VERSION == 2\n",
        "import conftest, subprocess, sys\n\ndef test_it():\n"
        "    subprocess.run([sys.executable, '-c', 'pass'])\n    assert conftest.VERSION == 2\n",
    ],
    ids=["a call whose result is dropped", "a fixture nobody reads", "a run nobody looks at"],
)
def test_incidental_execution_beside_a_presence_check_is_no_proof(toy, test):
    (toy / "tests" / "conftest.py").write_text(_VERSIONED.format(1), encoding="utf-8")
    _commit_all(toy, "chore: version one")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "conftest.py").write_text(_VERSIONED.format(2), encoding="utf-8")
    (toy / "tests" / "test_version.py").write_text(test, encoding="utf-8")
    _commit_all(toy, "docs: version two")
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "never run it" in result.problems[0], result.problems


def test_a_conftest_change_beside_product_code_and_no_test_is_unproven(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "conftest.py").write_text(_CONFTEST_180, encoding="utf-8")
    _commit_all(toy, "docs: both")
    result = _stage(toy, base)
    assert len(result.problems) == 1, result.problems
    assert "adds no test module" in result.problems[0], result.problems


def test_a_product_manifest_with_an_always_green_test_is_checked_as_a_fix(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "extension").mkdir()
    (toy / "extension" / "manifest.json").write_text("{}\n", encoding="utf-8")
    (toy / "tests" / "test_green.py").write_text("def test_g():\n    assert 1\n", encoding="utf-8")
    _commit_all(toy, "docs: manifest")
    result = _stage(toy, base)
    assert len(result.problems) == 1 and "PASSES on the parent" in result.problems[0]


def test_a_gate_file_renamed_away_is_still_a_gate_change_with_renames_on(toy):
    """With diff.renames on, a moved file lists only its new path; moving a gate rule file out
    of its place is a change to the gate and must still count."""
    (toy / "scripts").mkdir()
    (toy / "scripts" / "check.py").write_text("X = 1\n", encoding="utf-8")
    _commit_all(toy, "chore: check")
    base = _git(toy, "rev-parse", "HEAD")
    _git(toy, "config", "diff.renames", "true")
    (toy / "docs").mkdir()
    _git(toy, "mv", "scripts/check.py", "docs/old_check.txt")
    (toy / "tests" / "test_green.py").write_text("def test_g():\n    assert 1\n", encoding="utf-8")
    _commit_all(toy, "docs: move")
    result = _stage(toy, base)
    assert len(result.problems) == 1 and "PASSES on the parent" in result.problems[0]


# ---- red-first: every behavior-changing commit is proven (#290, D-GATE-29002) ----------

_FIXED = "def add(a, b):\n    return a + b\n"
_ADD_TEST = "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"
_ADD_ID = "tests/test_calc.py::test_add"


def _head_of(toy) -> str:
    return _git(toy, "rev-parse", "HEAD")


def _write(toy, path: str, text: str) -> None:
    target = toy / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _change(toy, subject: str, files: dict[str, str]) -> str:
    for path, text in files.items():
        _write(toy, path, text)
    _commit_all(toy, subject)
    return _head_of(toy)


@pytest.mark.parametrize(
    "subject",
    ["docs: wording", "fix: add", "chore: tidy", "test: data", "chore(release): 1.2.3",
     "fix(deps): bump"],
)
def test_a_behavior_change_without_a_test_module_is_unproven_whatever_the_label(toy, subject):
    base = _head_of(toy)
    sha = _change(toy, subject, {"calc.py": _FIXED, "tests/cases.json": "{}\n"})
    result = _stage(toy, base)
    assert result.checked == []
    assert [e["sha"] for e in result.unchecked] == [sha]
    assert len(result.problems) == 1, result.problems
    assert sha[:10] in result.problems[0] and "calc.py" in result.problems[0]
    assert "adds no test module" in result.problems[0]
    assert result.warnings == []


def test_an_unproven_commit_is_excused_only_by_a_waiver_naming_it(toy):
    base = _head_of(toy)
    sha = _change(toy, "fix: line length", {"calc.py": _FIXED})
    _waive(toy, (sha[:12], "D-TOY-1", "a lint wrap"))
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [e["sha"] for e in result.waived] == [sha]
    assert any("waived" in w and "D-TOY-1" in w for w in result.warnings), result.warnings
    (toy / "calc.py").write_text(_FIXED + "\nX = 1\n", encoding="utf-8")
    _git(toy, "commit", "-q", "-m", "chore: unnamed", "calc.py")
    other = _head_of(toy)
    result = _stage(toy, base)
    assert [e["sha"] for e in result.waived] == [sha]
    assert len(result.problems) == 1 and other[:10] in result.problems[0], result.problems


def test_a_behavior_change_beside_prose_and_a_test_is_never_silently_skipped(toy):
    """conftest.py plus a README and a test, labeled docs:, was in no list at all."""
    base = _head_of(toy)
    sha = _change(
        toy,
        "docs: wording",
        {
            "tests/conftest.py": _CONFTEST_180,
            "README.md": "words\n",
            "tests/test_green.py": "def test_g():\n    assert 1\n",
        },
    )
    result = _stage(toy, base)
    assert [e["sha"] for e in result.checked] == [sha]
    assert len(result.problems) == 1 and "PASSES on the parent" in result.problems[0]


def test_records_docs_and_prose_with_no_test_module_still_pass(toy):
    base = _head_of(toy)
    _change(toy, "docs: guide", {"docs/guide.md": "g\n"})
    _change(toy, "fix: records", {"the private decision log": "d\n", "README.md": "r\n"})
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert result.checked == [] and result.unchecked == []


_TWO = (
    "def add(a, b):\n    return a - b\n\n\n# one\n# two\n# three\n\n\n"
    "def neg(a):\n    return a\n"
)


@pytest.mark.parametrize(
    "case, novel",
    [("inherited", False), ("clean combined", False), ("added line", True), ("by hand", True)],
)
def test_a_merge_classifies_its_own_change_as_inherited_clean_combined_or_novel(toy, case, novel):
    _change(toy, "chore: two functions", {"calc.py": _TWO})
    base = _head_of(toy)
    _git(toy, "checkout", "-q", "-b", "side")
    _change(toy, "docs: side", {"calc.py": _TWO.replace("a - b", "a + b")})
    _git(toy, "checkout", "-q", "main")
    other = {
        "inherited": {"main.md": "m\n"},
        "by hand": {"calc.py": _TWO.replace("a - b", "a * b")},
    }.get(case, {"calc.py": _TWO.replace("return a\n", "return -a\n")})
    _change(toy, "docs: main", other)
    if case == "by hand":
        with pytest.raises(subprocess.CalledProcessError):
            _git(toy, "merge", "-q", "--no-ff", "--no-commit", "side")
        _write(toy, "calc.py", _TWO.replace("a - b", "b + a"))
    else:
        _git(toy, "merge", "-q", "--no-ff", "--no-commit", "side")
    if case == "added line":
        _write(toy, "calc.py", (toy / "calc.py").read_text(encoding="utf-8") + "X = 1\n")
    _commit_all(toy, "Merge side")
    merge = _head_of(toy)
    result = _stage(toy, base)
    mine = [e["why"] for e in result.unchecked if e["sha"] == merge]
    assert len(mine) == int(novel), mine
    assert all("calc.py" in why and "beyond the clean merge" in why for why in mine)


def test_a_clean_combined_merge_says_so_in_the_log(toy):
    _change(toy, "chore: two functions", {"calc.py": _TWO})
    base = _head_of(toy)
    _git(toy, "checkout", "-q", "-b", "side")
    _change(toy, "docs: side", {"calc.py": _TWO.replace("a - b", "a + b")})
    _git(toy, "checkout", "-q", "main")
    _change(toy, "docs: main", {"calc.py": _TWO.replace("return a\n", "return -a\n")})
    _git(toy, "merge", "-q", "--no-ff", "-m", "Merge side", "side")
    merge = _head_of(toy)
    logs: list[str] = []
    tf.red_first_run(base, log=logs.append, repo=toy, workers=1)
    assert any(merge[:10] in line and "clean combined" in line for line in logs), logs


def test_a_merge_resolution_of_a_non_ascii_path_is_still_seen_as_novel(toy):
    """git quotes such a name in line output; a quoted name matches no tree entry (KF-072)."""
    base = _merge_with_own_change(toy, "caf\u00e9.py", "X = 1\n")
    merge = _head_of(toy)
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked] == [merge]
    assert "caf\u00e9.py" in result.problems[0], result.problems


def test_an_octopus_merge_with_its_own_product_change_is_novel(toy):
    base = _head_of(toy)
    for branch in ("one", "two"):
        _git(toy, "checkout", "-q", "-b", branch, base)
        _change(toy, f"docs: {branch}", {f"{branch}.md": "x\n"})
    _git(toy, "checkout", "-q", "main")
    _change(toy, "docs: main", {"main.md": "m\n"})
    _git(toy, "merge", "-q", "--no-ff", "--no-commit", "one", "two")
    _write(toy, "calc.py", _FIXED)
    _commit_all(toy, "Merge two sides")
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked] == [_head_of(toy)]
    assert "calc.py" in result.problems[0], result.problems


def test_a_merge_git_cannot_redo_is_novel_not_clean(toy, monkeypatch):
    base = _merge_with_own_change(toy, "calc.py", _FIXED)
    real = tf._git

    def no_merge_tree(*args, cwd=None):
        if "merge-tree" in args:
            return subprocess.CompletedProcess(args, 129, "", "unknown option")
        return real(*args, cwd=cwd)

    monkeypatch.setattr(tf, "_git", no_merge_tree)
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked] == [_head_of(toy)]


@pytest.mark.parametrize("path", ["scripts/check.py", "tests/helper.py", "tests/browser_map.toml"])
def test_a_gate_rule_or_helper_change_with_no_test_module_is_unproven(toy, path):
    _change(toy, "chore: before", {path: "X = 1\n"})
    base = _head_of(toy)
    sha = _change(toy, "docs: wording", {path: "X = 2\n"})
    result = _stage(toy, base)
    assert result.checked == [] and result.warnings == []
    assert [e["sha"] for e in result.unchecked] == [sha]
    assert len(result.problems) == 1, result.problems
    assert path in result.problems[0] and "adds no test module" in result.problems[0]


@pytest.mark.parametrize(
    "reason, verdicts, problems",
    [("call:Failed", ["failed"], 1), ("call:AssertionError", ["ok"], 0)],
)
def test_a_timeout_shaped_failure_record_is_not_proof_on_any_platform(
    toy, monkeypatch, reason, verdicts, problems
):
    """pytest-timeout records a timeout as call:Failed. The real verdict path judges the record."""
    conftest = "import pytest\n\n@pytest.fixture\ndef limit():\n    return {}\n"
    _change(toy, "chore: the old fixture", {"tests/conftest.py": conftest.format(60)})
    base = _head_of(toy)
    test = "def test_limit(limit):\n    assert limit == 180\n"
    _change(
        toy,
        "fix: the limit",
        {"tests/conftest.py": conftest.format(180), "tests/test_limit.py": test},
    )
    nodeid = "tests/test_limit.py::test_limit"

    def recorded(worktree, files, *, ids=None, browser_path=None):
        if ids:
            return 0, tf.RunOutcome({nodeid: ("passed", "")})
        return 1, tf.RunOutcome({nodeid: ("failed", reason)})

    monkeypatch.setattr(tf, "_pytest", recorded)
    result = _stage(toy, base)
    assert [e["verdict"] for e in result.checked] == verdicts
    assert len(result.problems) == problems, result.problems
    assert all("not an assertion" in p for p in result.problems)


def test_a_conflicted_path_is_novel_even_when_it_equals_what_git_would_write(toy):
    """The marker text committed as it stands matches the redone tree, and is still unproven."""
    base = _head_of(toy)
    _git(toy, "checkout", "-q", "-b", "side")
    side = _change(toy, "docs: side", {"calc.py": "X = 1\n"})
    _git(toy, "checkout", "-q", "main")
    main = _change(toy, "docs: main", {"calc.py": "X = 2\n"})
    redo = subprocess.run(
        ["git", "merge-tree", "--write-tree", main, side],
        cwd=toy, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    marked = _git(toy, "show", redo.stdout.split()[0] + ":calc.py") + "\n"
    with pytest.raises(subprocess.CalledProcessError):
        _git(toy, "merge", "-q", "--no-ff", "--no-commit", "side")
    (toy / "calc.py").write_bytes(marked.encode("utf-8"))
    _git(toy, "-c", "core.autocrlf=false", "add", "calc.py")
    _git(toy, "commit", "-q", "-m", "Merge side")
    merge = _head_of(toy)
    assert _git(toy, "rev-parse", f"{merge}:calc.py") == _git(
        toy, "rev-parse", redo.stdout.split()[0] + ":calc.py"
    )
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked if "beyond" in e["why"]] == [merge]


# ---- red-first: named tests, origin/main, added helpers and the gate record (#290) --------------


def _red_then_fix(toy, *, test: str = _ADD_TEST, named: str = _ADD_ID, subject: str = "fix: add"):
    """A "test: red" commit, then a change of calc.py that names `named`: (base, the change)."""
    base = _head_of(toy)
    _change(toy, "test: red", {"tests/test_calc.py": test})
    lines = "".join(f"\nRed-test: {nodeid}" for nodeid in named.split())
    return base, _change(toy, f"{subject}\n{lines}", {"calc.py": _FIXED})


@pytest.mark.parametrize("subject", ["fix: add", "refactor: add", "chore: tidy"])
def test_a_behavior_change_is_proved_by_the_earlier_test_it_names(toy, subject):
    base, sha = _red_then_fix(toy, subject=subject)
    result = _stage(toy, base)
    assert result.problems == [] and result.unchecked == [], result.problems
    assert [(e["sha"], e["verdict"]) for e in result.checked] == [(sha, "ok")]
    assert result.checked[0]["proof"] == "named tests"
    assert result.checked[0]["named"] == [_ADD_ID]


def test_a_named_test_that_already_passes_convicts_and_no_waiver_excuses_it(toy):
    base, sha = _red_then_fix(toy, test="def test_add():\n    assert 1\n")
    _waive(toy, (sha[:12], "D-TOY-1", "a reason"))
    result = _stage(toy, base)
    assert len(result.problems) == 1 and result.waived == [], result.problems
    assert "RULE red-first" in result.problems[0]
    assert "on the parent not failed" in result.problems[0], result.problems
    assert [e["verdict"] for e in result.checked] == ["failed"]


def test_a_named_test_that_skips_is_not_proven_and_can_be_waived(toy):
    skipped = "import pytest\n\ndef test_add():\n    pytest.skip('not here')\n"
    base, sha = _red_then_fix(toy, test=skipped)
    result = _stage(toy, base)
    assert result.checked == [] and [e["sha"] for e in result.unchecked] == [sha]
    assert "NOT proven" in result.problems[0], result.problems
    _waive(toy, (sha[:12], "D-TOY-1", "cannot run here"))
    assert _stage(toy, base).problems == []


def test_a_fix_whose_own_tests_do_not_prove_it_may_name_the_earlier_one_that_does(toy):
    """The 488bb464 shape: the red test is in the commit before, and the fix also edits a test."""
    base = _head_of(toy)
    _change(toy, "test: red", {"tests/test_calc.py": _ADD_TEST})
    always = "def test_always():\n    assert 1 + 1 == 2\n"
    _change(toy, f"fix: add\n\nRed-test: {_ADD_ID}",
            {"calc.py": _FIXED, "tests/test_other.py": always})
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [(e["verdict"], e["proof"]) for e in result.checked] == [("ok", "named tests")]


def test_an_infrastructure_fix_is_proved_by_an_earlier_named_test_that_asserts(toy):
    _change(toy, "chore: old", {"tests/conftest.py": _CONFTEST_60})
    base = _head_of(toy)
    _change(toy, "test: red", {"tests/test_rule.py": _RULE_TEST})
    _change(toy, "fix: the limit\n\nRed-test: tests/test_rule.py::test_the_limit_is_raised",
            {"tests/conftest.py": _CONFTEST_180})
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [(e["proof"], e["infra_files"]) for e in result.checked] == [
        ("named tests", ["tests/conftest.py"])
    ]


@pytest.mark.parametrize(
    ("test", "why"),
    [
        ("def test_it():\n    import conftest\n\n    assert conftest.added()\n",
         "failed by call:AttributeError"),
        ("import conftest\n\ndef test_it():\n    assert conftest.VERSION == 2\n",
         "failed by presence-only"),
    ],
    ids=["an error", "only a look"],
)
def test_naming_an_infrastructure_test_proves_no_more_than_adding_it(toy, test, why):
    _change(toy, "chore: old", {"tests/conftest.py": "VERSION = 1\n"})
    base = _head_of(toy)
    _change(toy, "test: red", {"tests/test_rule.py": test})
    _change(toy, "fix: version two\n\nRed-test: tests/test_rule.py::test_it",
            {"tests/conftest.py": "VERSION = 2\n\ndef added():\n    return 1\n"})
    result = _stage(toy, base)
    assert [e["verdict"] for e in result.checked] == ["failed"], result.problems
    assert why in result.problems[0], result.problems


_GUARD = "def allowed(name):\n    return name != 'edge'\n"
_GUARDED_CONFTEST = (
    "import pytest\nfrom tests.guard import allowed\n\n"
    "@pytest.fixture\ndef launch():\n    return allowed\n"
)
_OPEN_CONFTEST = "import pytest\n\n@pytest.fixture\ndef launch():\n    return lambda name: True\n"


def test_a_new_helper_beside_a_conftest_edit_does_not_hide_an_honest_proof(toy):
    """The f7683a069c shape (D-GATE-29004): the new test module imports the helper the commit
    adds. Withheld with the conftest edit, it turned the assertion into an import error."""
    _change(toy, "chore: old", {"tests/conftest.py": _OPEN_CONFTEST})
    base = _head_of(toy)
    test = (
        "from tests import guard\n\n"
        "def test_the_fixture_refuses_edge(launch):\n"
        "    assert launch('edge') == guard.allowed('edge')\n"
    )
    _change(toy, "test: no real browser", {
        "tests/guard.py": _GUARD,
        "tests/conftest.py": _GUARDED_CONFTEST,
        "tests/test_guard.py": test,
    })
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [(e["mode"], e["red"]) for e in result.checked] == [
        ("infra", {"tests/test_guard.py::test_the_fixture_refuses_edge": "call:AssertionError"})
    ]


def test_an_autouse_fixture_is_proved_by_a_test_that_never_names_it(toy):
    """Nothing but the conftest differs between the two runs, so the assertion is about it."""
    auto = (
        "import os\nimport pytest\n\n@pytest.fixture(autouse=True)\ndef _clean():\n"
        "    os.environ['TOY_MODE'] = {!r}\n"
    )
    _change(toy, "chore: old", {"tests/conftest.py": auto.format("live")})
    base = _head_of(toy)
    test = "import os\n\ndef test_mode():\n    assert os.environ['TOY_MODE'] == 'test'\n"
    _change(toy, "test: every test runs in test mode",
            {"tests/conftest.py": auto.format("test"), "tests/test_mode.py": test})
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [e["mode"] for e in result.checked] == ["infra"]


def test_a_commit_already_on_origin_main_is_never_judged(toy):
    """KF-094: a rule that lands must not refuse what is already merged, whatever the base."""
    base = _head_of(toy)
    merged = _change(toy, "chore: merged long ago", {"calc.py": _FIXED})
    _git(toy, "update-ref", "refs/remotes/origin/main", merged)
    mine = _change(toy, "chore: not merged", {"calc.py": _FIXED + "\nX = 1\n"})
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked] == [mine]
    assert len(result.problems) == 1 and merged[:10] not in result.problems[0]


def test_a_merge_already_on_origin_main_is_never_judged(toy):
    base = _merge_with_own_change(toy, "calc.py", _FIXED)
    assert len(_stage(toy, base).problems) == 1
    _git(toy, "update-ref", "refs/remotes/origin/main", _head_of(toy))
    assert _stage(toy, base).problems == []


def test_the_record_names_each_checked_commit_and_how_it_was_proven(toy):
    base = _head_of(toy)
    own = _change(toy, "feat: add", {"calc.py": _FIXED, "tests/test_calc.py": _ADD_TEST})
    record = _stage(toy, base).record("abc")
    assert [
        (e["sha"], e["verdict"], e["proof"], e["mode"], e["red"]) for e in record["checked"]
    ] == [(own, "ok", "own tests", "overlay", {_ADD_ID: "call:AssertionError"})]


# ---- red-first: the red half of a later change, and code that stays the same (#290) --------------

_MAP = "[page]\nfiles = []\n"
_TWO_TESTS = (
    "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n\n"
    "def test_zero():\n    assert add(0, 5) == 5\n"
)
_ZERO_ID = "tests/test_calc.py::test_zero"


@pytest.mark.parametrize(
    "extra",
    [{"tests/browser_map.toml": _MAP}, {"tests/helper.py": "def three():\n    return 3\n"}],
    ids=["a map line", "a new helper"],
)
@pytest.mark.parametrize("subject", ["test: red", "chore: red", "fix: red"])
def test_a_red_commit_that_also_edits_infrastructure_is_proven_by_the_later_fix(
    toy, extra, subject
):
    """D-GATE-29007: the ordinary order of a page fix is a red test and its map line, then the
    fix. The label plays no part."""
    base = _head_of(toy)
    test = _ADD_TEST
    if "tests/helper.py" in extra:
        test = "from calc import add\nfrom tests import helper\n\n" \
               "def test_add():\n    assert add(1, 2) == helper.three()\n"
    red = _change(toy, subject, {"tests/test_calc.py": test, **extra})
    fix = _change(toy, f"fix: add\n\nRed-test: {_ADD_ID}", {"calc.py": _FIXED})
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    first, second = result.checked
    assert (first["sha"], first["proof"], first["green_at"]) == (red, "red commit", fix)
    assert first["red"] == {_ADD_ID: "call:AssertionError"}
    assert (second["sha"], second["proof"]) == (fix, "named tests")


def test_the_later_fix_is_found_on_a_merged_side_branch(toy):
    base = _head_of(toy)
    trunk = _git(toy, "rev-parse", "--abbrev-ref", "HEAD")
    _git(toy, "switch", "-q", "-c", "side")
    _change(toy, "test: red", {"tests/test_calc.py": _ADD_TEST, "tests/browser_map.toml": _MAP})
    _change(toy, "docs: words", {"docs/guide.md": "g\n"})
    fix = _change(toy, f"fix: add\n\nRed-test: {_ADD_ID}", {"calc.py": _FIXED})
    _git(toy, "switch", "-q", trunk)
    _change(toy, "docs: meanwhile", {"docs/other.md": "o\n"})
    _git(toy, "merge", "-q", "--no-ff", "-m", "merge: side", "side")
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [e.get("green_at") for e in result.checked] == [fix, None]


def test_a_red_commit_nothing_turns_green_is_refused(toy):
    base = _head_of(toy)
    red = _change(toy, "test: red", {"tests/test_calc.py": _ADD_TEST,
                                     "tests/browser_map.toml": _MAP})
    _change(toy, "docs: words", {"docs/guide.md": "g\n"})
    result = _stage(toy, base)
    assert [(e["sha"], e["verdict"]) for e in result.checked] == [(red, "failed")]
    assert "no later commit makes all of them pass" in result.problems[0], result.problems


def test_a_later_commit_that_turns_only_some_green_does_not_prove_the_red_one(toy):
    base = _head_of(toy)
    red = _change(toy, "test: red", {"tests/test_calc.py": _TWO_TESTS,
                                     "tests/browser_map.toml": _MAP})
    _change(toy, f"fix: half\n\nRed-test: {_ZERO_ID}",
            {"calc.py": "def add(a, b):\n    return b\n"})
    result = _stage(toy, base)
    assert [(e["sha"], e["verdict"]) for e in result.checked][0] == (red, "failed")
    assert "no later commit makes all of them pass" in result.problems[0], result.problems


def test_a_later_commit_that_edits_the_red_test_does_not_prove_it(toy):
    """Passing after the test itself was changed is not the same test passing."""
    base = _head_of(toy)
    red = _change(toy, "test: red", {"tests/test_calc.py": _ADD_TEST,
                                     "tests/browser_map.toml": _MAP})
    _change(toy, "test: easier", {"tests/test_calc.py": "def test_add():\n    assert 1\n"})
    result = _stage(toy, base)
    assert [(e["sha"], e["verdict"]) for e in result.checked] == [(red, "failed")]
    assert "pass unchanged" in result.problems[0], result.problems


@pytest.mark.parametrize(
    ("test", "how"),
    [
        ("def test_add():\n    import later\n\n    assert later.add(1, 2) == 3\n",
         "call:ModuleNotFoundError"),
        ("import later\n\ndef test_add():\n    assert later.add(1, 2) == 3\n", "error"),
        ("import pytest\nfrom calc import add\n\n@pytest.fixture\ndef three():\n"
         "    assert add(1, 2) == 3\n\ndef test_add(three):\n    assert add(1, 2) == 3\n",
         "setup:AssertionError"),
        ("import pytest\nfrom calc import add\n\ndef test_add():\n"
         "    if add(1, 2) != 3:\n        pytest.fail('Timeout >0.1s')\n    assert add(1, 2)\n",
         "call:Failed"),
    ],
    ids=["import", "collection", "setup", "timeout"],
)
def test_a_red_commit_whose_tests_fail_by_an_error_is_not_proven_by_the_fix(toy, test, how):
    base = _head_of(toy)
    red = _change(toy, "test: red", {"tests/test_calc.py": test, "tests/browser_map.toml": _MAP})
    _change(toy, "chore: later", {"calc.py": _FIXED, "later.py": _FIXED})
    result = _stage(toy, base)
    entry = next(e for e in [*result.checked, *result.unchecked] if e["sha"] == red)
    assert entry.get("proof") is None and entry.get("verdict") != "ok"
    text = "\n".join(result.problems)
    assert "not all by assertion" in text and how in text, text


def test_a_product_change_with_a_still_red_test_is_never_a_red_commit(toy):
    base = _head_of(toy)
    both = _change(toy, "test: red", {"tests/test_calc.py": _TWO_TESTS,
                                      "calc.py": "def add(a, b):\n    return b\n"})
    _change(toy, f"fix: add\n\nRed-test: {_ADD_ID}", {"calc.py": _FIXED})
    result = _stage(toy, base)
    assert [(e["sha"], e["verdict"]) for e in result.checked][0] == (both, "failed")


def test_an_infrastructure_fix_whose_test_passes_keeps_its_own_proof(toy, monkeypatch):
    _change(toy, "chore: old", {"tests/conftest.py": _CONFTEST_60})
    base = _head_of(toy)
    _change(toy, "fix: the limit", {"tests/conftest.py": _CONFTEST_180,
                                    "tests/test_rule.py": _RULE_TEST})
    monkeypatch.setattr(tf, "_line_to_head", lambda *_a: pytest.fail("searched for a later fix"))
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [(e["proof"], e["mode"]) for e in result.checked] == [("own tests", "infra")]


@pytest.mark.parametrize("green", [0, 1, 6, 12, 29])
def test_the_later_fix_is_found_in_few_runs(toy, tmp_path, monkeypatch, green):
    """The search never runs the whole range: 30 later commits, at most 10 runs."""
    red = _change(toy, "test: red", {"tests/test_calc.py": _ADD_TEST,
                                     "tests/browser_map.toml": _MAP})
    line = [f"{n:040x}" for n in range(30)]
    monkeypatch.setattr(tf, "_line_to_head", lambda *_a: line)
    monkeypatch.setattr(tf, "own_tests", lambda *_a: {_ADD_ID})
    monkeypatch.setattr(tf, "_test_sources", lambda _s: {"test_add": "same"})
    monkeypatch.setattr(tf, "_make_worktree", lambda rev, _p, _r: rev)
    runs: list[str] = []

    def fake(rev, _files, *, ids=None, browser_path=None):
        runs.append(rev)
        if rev in line and line.index(rev) >= green:
            return 0, tf.RunOutcome({_ADD_ID: ("passed", "")})
        return 1, tf.RunOutcome({_ADD_ID: ("failed", "call:AssertionError")})

    monkeypatch.setattr(tf, "_pytest", fake)
    proof, _why = tf.red_commit_proof(red, ["tests/test_calc.py"], tmp_path, toy, float("inf"))
    assert proof["green_at"] == line[green]
    assert len(runs) - 1 <= 10
    late, why = tf.red_commit_proof(red, ["tests/test_calc.py"], tmp_path, toy, 0.0)
    assert late is None and "budget ended" in why


def test_a_red_commit_runs_only_its_own_tests(toy, tmp_path, monkeypatch):
    """The other tests of its file say nothing about it, and can take many minutes."""
    old = "\n\ndef test_old():\n    assert add(5, 0) == 5\n"
    _change(toy, "test: old", {"tests/test_calc.py": "from calc import add\n" + old})
    red = _change(toy, "test: red", {"tests/test_calc.py": _ADD_TEST + old})
    fix = _change(toy, "fix: add", {"calc.py": _FIXED})
    real, asked = tf._pytest, []
    monkeypatch.setattr(tf, "_pytest", lambda *a, ids=None, **k: (
        asked.append(ids) or real(*a, ids=ids, **k)))
    proof, why = tf.red_commit_proof(red, ["tests/test_calc.py"], tmp_path, toy, float("inf"))
    assert why == "" and proof["green_at"] == fix
    assert asked == [[_ADD_ID], [_ADD_ID]]


def test_the_test_names_never_make_a_command_line_windows_refuses(toy, tmp_path, monkeypatch):
    """Windows stops at 32,767 characters, and one commit has needed 9,300."""
    names = [f"{n:03d}-{'x' * 100}" for n in range(400)]
    _change(toy, "test: many", {"tests/test_many.py": (
        "import pytest\n\n\n@pytest.mark.parametrize('name', "
        "[f'{n:03d}-' + 'x' * 100 for n in range(401)])\n"
        "def test_n(name):\n    assert name\n")})
    ids = [f"tests/test_many.py::test_n[{name}]" for name in names]
    real, longest = subprocess.run, []
    monkeypatch.setattr(tf.subprocess, "run", lambda cmd, *a, **k: (
        longest.append(len(subprocess.list2cmdline(cmd))) or real(cmd, *a, **k)))
    code, outcome = tf._pytest(toy, ["tests/test_many.py"], ids=ids)
    assert code == 0 and sorted(outcome.ids("passed")) == ids  # those named, and not the last one
    assert max(longest) < 32_767


def test_a_red_commit_with_a_name_pytest_cannot_collect_is_still_proven(toy, tmp_path):
    """A shared base class is no test of its own, and naming it would run nothing at all."""
    base = "\n\nclass Shared:\n    def test_shared(self):\n        assert add(5, 0) == 5\n"
    red = _change(toy, "test: red", {"tests/test_calc.py": _ADD_TEST + base})
    fix = _change(toy, "fix: add", {"calc.py": _FIXED})
    assert "tests/test_calc.py::Shared::test_shared" in tf.own_tests(
        red, ["tests/test_calc.py"], toy)
    proof, why = tf.red_commit_proof(red, ["tests/test_calc.py"], tmp_path, toy, float("inf"))
    assert why == "" and proof["green_at"] == fix


_SAME_BEFORE = (
    '"""The sums."""\n\nLIMIT = 1\n\n\ndef add(a, b):\n    """Add."""\n    # Plain words.\n'
    "    return a + b  # noqa: S603\n"
)


_DOC_ADD = 'def add():\n    """Add."""\n'


def _same_world(toy, before: str = _SAME_BEFORE, extra: dict[str, str] | None = None) -> str:
    _change(toy, "chore: start", {"calc.py": before, **(extra or {})})
    return _head_of(toy)


def test_a_comment_or_docstring_change_needs_no_proof_and_is_in_the_record(toy):
    """Named case 6: the same tree without docstrings is the same code (D-GATE-29006)."""
    base = _same_world(toy)
    after = _SAME_BEFORE.replace("The sums", "All the sums").replace('"""Add."""', '"""Add two."""')
    sha = _change(toy, "refactor: words", {"calc.py": after.replace("# Plain", "# D-TOY-1: plain"),
                                           "SPEC.md": "why\n"})
    result = _stage(toy, base)
    assert result.problems == [] and result.unchecked == [], result.problems
    assert [(e["sha"], e["verdict"], e["proof"]) for e in result.checked] == [
        (sha, "ok", "same code")
    ]


@pytest.mark.parametrize(
    "files",
    [
        {"calc.py": _SAME_BEFORE.replace("LIMIT = 1", "LIMIT = 2")},
        {"calc.py": _SAME_BEFORE.replace("  # noqa: S603", "")},
        {"calc.py": _SAME_BEFORE.replace("# noqa: S603", "# type: ignore")},
        {"calc.py": _SAME_BEFORE.replace("# noqa: S603", "# pyright: ignore[x]")},
        {"calc.py": "# -*- coding: utf-8 -*-\n" + _SAME_BEFORE},
        {"calc.py": "#!/usr/bin/env python\n" + _SAME_BEFORE},
        {"calc.py": _SAME_BEFORE.replace("# Plain words.", "# fmt: off")},
        {"calc.py": _SAME_BEFORE + "def broken(:\n"},
        {"calc.py": _SAME_BEFORE + "\n# more\n", "new.py": "# only a comment\n"},
        {"calc.py": _SAME_BEFORE + "\n# more\n", "pyproject.toml": "[tool.toy]\na = 1\n"},
        {"calc.py": _SAME_BEFORE + "\n# more\n", "kestrel/prompt.md": "Be kind.\n"},
        {"calc.py": _SAME_BEFORE + "\n# more\n", ".github/workflows/ci.yml": "on: push\n"},
    ],
    ids=["code", "noqa gone", "type ignore", "pyright", "coding", "shebang", "fmt", "syntax",
         "a new file", "a manifest", "a prompt", "a workflow"],
)
def test_anything_but_plain_words_is_not_the_same_code(toy, files):
    base = _same_world(toy)
    sha = _change(toy, "refactor: words", files)
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked] == [sha]
    assert result.checked == [] and len(result.problems) == 1


@pytest.mark.parametrize(
    ("before", "extra"),
    [
        ("import web\n\n@web.get('/')\ndef add():\n    \"\"\"Add.\"\"\"\n", {}),
        ("class Reply(dict):\n    \"\"\"Add.\"\"\"\n", {}),
        (_DOC_ADD, {"cli.py": "import calc\n\napp.command()(calc.add)\n"}),
        (_DOC_ADD, {"cli.py": "import calc\n\nprint(calc.add.__doc__)\n"}),
        (_DOC_ADD, {"cli.py": "from calc import add as plus\n"}),
        (_DOC_ADD, {"cli.py": "getattr(object(), 'add')\n"}),
        ('"""Add."""\nimport argparse\n\nargparse.ArgumentParser(description=__doc__)\n', {}),
        ('"""Add."""\n', {"cli.py": "import calc as c\n\nprint(c.__doc__)\n"}),
    ],
    ids=["a route", "a schema class", "a registered command", "__doc__", "a renamed import",
         "a name in a string", "argparse help", "another module's __doc__"],
)
def test_a_docstring_the_program_may_read_is_not_plain_words(toy, before, extra):
    base = _same_world(toy, before, extra)
    sha = _change(toy, "docs: words", {"calc.py": before.replace("Add.", "Add two.")})
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked] == [sha], result.checked


def test_a_renamed_or_deleted_file_a_mode_change_or_new_line_endings_are_not_the_same_code(toy):
    _git(toy, "config", "core.autocrlf", "false")
    (toy / "calc.py").write_bytes(_SAME_BEFORE.encode("utf-8"))
    (toy / "gone.py").write_bytes(b"# nothing\n")
    (toy / "old_name.py").write_bytes(b"# nothing\n")
    _commit_all(toy, "chore: start")
    _git(toy, "rm", "-q", "gone.py")
    _git(toy, "commit", "-q", "-m", "chore: gone")
    _git(toy, "mv", "old_name.py", "new_name.py")
    _git(toy, "commit", "-q", "-m", "chore: renamed")
    _git(toy, "update-index", "--chmod=+x", "calc.py")
    _git(toy, "commit", "-q", "-m", "chore: executable")
    _git(toy, "checkout", "-q", "--", ".")
    (toy / "calc.py").write_bytes(_SAME_BEFORE.replace("\n", "\r\n").encode("utf-8"))
    _git(toy, "commit", "-q", "-a", "-m", "chore: endings")
    found = {}
    for sha in _git(toy, "rev-list", "-4", "HEAD").split():
        found[tf._subject(sha, toy)] = tf.same_code(sha, tf._paths(sha, cwd=toy), toy)
    assert found == {"chore: gone": False, "chore: renamed": False, "chore: executable": False,
                     "chore: endings": False}


def test_a_refactor_with_no_red_test_needs_a_recorded_waiver(toy):
    """The owner, 2026-12-23: "Yes, need a waiver" (D-GATE-29006)."""
    base = _same_world(toy)
    refactor = _SAME_BEFORE.replace("return a + b", "total = a + b\n    return total")
    sha = _change(toy, "refactor: a name for the sum", {"calc.py": refactor})
    refused = _stage(toy, base)
    assert [e["sha"] for e in refused.unchecked] == [sha] and len(refused.problems) == 1
    _waive(toy, (sha[:12], "D-TOY-1", "a refactor: the sum has a name, nothing else changed"))
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [(e["sha"], e["decision"]) for e in result.waived] == [(sha, "D-TOY-1")]


# ---- red-first: every file under kestrel/ is product code (#290, D-GATE-29008) -------------------


@pytest.mark.parametrize(
    "path", ["kestrel/llm/prompts/triage.v1.md", "kestrel/resources/SOURCES.rst",
             "kestrel/resources/NOTICE", "kestrel/resources/words.txt", "kestrel/resources/a.log"]
)
def test_a_packaged_text_change_with_no_test_is_refused(toy, path):
    base = _head_of(toy)
    sha = _change(toy, "docs: wording", {path: "Be kind.\n"})
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked] == [sha]
    assert len(result.problems) == 1 and path in result.problems[0], result.problems


def test_a_prompt_change_is_proven_by_a_test_that_fails_on_the_parent(toy):
    prompt = "kestrel/llm/prompts/triage.v1.md"
    _change(toy, "chore: old", {prompt: "Be quick.\n"})
    base = _head_of(toy)
    test = (
        "from pathlib import Path\n\ndef test_it_is_kind():\n"
        f"    assert 'kind' in Path('{prompt}').read_text(encoding='utf-8')\n"
    )
    sha = _change(toy, "docs: wording", {prompt: "Be kind.\n", "tests/test_prompt.py": test})
    result = _stage(toy, base)
    assert result.problems == [], result.problems
    assert [(e["sha"], e["verdict"], e["proof"]) for e in result.checked] == [
        (sha, "ok", "own tests")
    ]
    _change(toy, "docs: words", {"docs/guide.md": "g\n", "SPEC.md": "s\n"})
    assert [e["sha"] for e in _stage(toy, base).checked] == [sha]


# ---- red-first review round 1: merges, the waiver, the start date (#290) ------------------------

_NEG_TEST = "from calc import neg\n\ndef test_neg():\n    assert neg(2) == -2\n"
_TWO_ADD = _TWO.replace("a - b", "a + b")
_TWO_NEG = _TWO.replace("return a\n", "return -a\n")


def _two_sides(toy, ours: dict[str, str], theirs: dict[str, str]) -> str:
    """`ours` committed on main and `theirs` on side, and the merge of side started: the base."""
    base = _head_of(toy)
    _git(toy, "checkout", "-q", "-b", "side")
    _change(toy, "docs: side", theirs)
    _git(toy, "checkout", "-q", "main")
    _change(toy, "docs: main", ours)
    with contextlib.suppress(subprocess.CalledProcessError):
        _git(toy, "merge", "-q", "--no-ff", "--no-commit", "side")
    return base


def _merge_verdict(toy, base: str) -> list[str]:
    """Why the merge at HEAD is refused, or []."""
    assert len(_git(toy, "rev-list", "--parents", "-n1", "HEAD").split()) == 3
    return [e["why"] for e in _stage(toy, base).unchecked if e["sha"] == _head_of(toy)]


@pytest.mark.parametrize("how", ["-s ours", "restored files", "the test alone"])
def test_a_merge_that_drops_one_sides_fix_or_test_is_refused_unless_waived(toy, how):
    """Each dropped file equals the other parent's, so a combined diff shows nothing."""
    _change(toy, "chore: two functions", {"calc.py": _TWO})
    fix = {"calc.py": _TWO_NEG, "tests/test_neg.py": _NEG_TEST}
    base = _two_sides(toy, {"calc.py": _TWO_ADD}, fix)
    if how == "-s ours":
        _git(toy, "merge", "--abort")
        _git(toy, "merge", "-q", "-s", "ours", "-m", "Merge side", "side")
    else:
        if how == "restored files":
            _write(toy, "calc.py", _TWO_ADD)
        _git(toy, "rm", "-q", "-f", "tests/test_neg.py")
        _commit_all(toy, "Merge side")
    combined = _git(toy, "diff-tree", "--cc", "--no-commit-id", "--name-only", "-r", "HEAD")
    assert combined == ("calc.py" if how == "the test alone" else "")
    why = _merge_verdict(toy, base)
    assert len(why) == 1 and "beyond the clean merge" in why[0], why
    assert "tests/test_neg.py" in why[0]
    assert ("calc.py" in why[0].split()[4]) == (how != "the test alone"), why
    _waive(toy, (_head_of(toy)[:12], "D-TOY-1", "side is withdrawn"))
    result = _stage(toy, base)
    assert _head_of(toy) in [e["sha"] for e in result.waived]


@pytest.mark.parametrize("keep", ["--ours", "--theirs"])
def test_a_conflict_resolved_by_taking_one_side_is_refused(toy, keep):
    _change(toy, "chore: before", {"tests/test_calc.py": _ADD_TEST})
    base = _two_sides(
        toy,
        {"calc.py": _FIXED, "tests/test_calc.py": _ADD_TEST + "    assert add(2, 2) == 4\n"},
        {"calc.py": _FIXED.replace("a + b", "(a or 0) + b"),
         "tests/test_calc.py": _ADD_TEST + "    assert add(None, 5) == 5\n"},
    )
    _git(toy, "checkout", keep, "calc.py", "tests/test_calc.py")
    _commit_all(toy, "Merge side")
    why = _merge_verdict(toy, base)
    assert len(why) == 1 and "calc.py" in why[0] and "tests/test_calc.py" in why[0], why


@pytest.mark.parametrize(
    "path", ["tests/conftest.py", "scripts/check.py", "tests/browser_map.toml", "tests/helper.py"]
)
def test_gits_own_merge_of_a_rule_file_both_sides_changed_is_no_change_of_its_own(toy, path):
    text = "A = 1\n" + "\n" * 9 + "B = 1\n"
    _change(toy, "chore: before", {path: text})
    base = _two_sides(
        toy, {path: text.replace("A = 1", "A = 2")}, {path: text.replace("B = 1", "B = 2")}
    )
    _commit_all(toy, "Merge side")
    assert _merge_verdict(toy, base) == []


@pytest.mark.parametrize("union", [True, False])
def test_a_merge_of_the_log_files_is_not_a_change(toy, union):
    files = ["CHANGELOG.md", "the private decision log", "working.log"]
    attributes = "".join(f"{f} merge=union\n" for f in files) if union else "# none\n"
    _change(toy, "chore: logs", {**dict.fromkeys(files, "start\n"), ".gitattributes": attributes})
    base = _two_sides(
        toy, dict.fromkeys(files, "start\nours\n"), dict.fromkeys(files, "start\ntheirs\n")
    )
    for name in files:
        _write(toy, name, "start\ntheirs\nours\n")
    _commit_all(toy, "Merge side")
    assert _merge_verdict(toy, base) == []


_ONE_MORE = "\n\ndef one(a):\n    return a + 1\n"
_TWO_MORE = "\n\ndef two(a):\n    return a + 2\n"


@pytest.mark.parametrize(
    "case, refused",
    [("both, ours first", False), ("both, theirs first", False), ("one side", True),
     ("both and a line", True)],
)
@pytest.mark.parametrize("path", ["calc.py", "tests/browser_map.toml"])
def test_a_conflict_where_each_side_added_lines_is_judged_by_what_was_kept(
    toy, path, case, refused
):
    _change(toy, "chore: before", {path: _FIXED})
    base = _two_sides(toy, {path: _FIXED + _ONE_MORE}, {path: _FIXED + _TWO_MORE})
    kept = {
        "both, ours first": _ONE_MORE + _TWO_MORE, "both, theirs first": _TWO_MORE + _ONE_MORE,
        "one side": _ONE_MORE, "both and a line": _ONE_MORE + _TWO_MORE + "X = 1\n",
    }[case]
    _write(toy, path, _FIXED + kept)
    _commit_all(toy, "Merge side")
    assert len(_merge_verdict(toy, base)) == int(refused)


def test_keeping_both_versions_of_one_changed_line_is_still_a_choice(toy):
    """The second return never runs, so one side's fix is lost although its line is there."""
    base = _two_sides(
        toy, {"calc.py": _FIXED}, {"calc.py": _FIXED.replace("a + b", "b + a")}
    )
    _write(toy, "calc.py", _FIXED + "    return b + a\n")
    _commit_all(toy, "Merge side")
    assert len(_merge_verdict(toy, base)) == 1


@pytest.mark.parametrize("kept", ["neither", "deleted", "changed"])
def test_a_conflict_without_markers_is_a_choice(toy, kept):
    """One side deleted the file and the other changed it: git writes no marker."""
    base = _head_of(toy)
    _git(toy, "checkout", "-q", "-b", "side")
    _change(toy, "docs: side", {"calc.py": _FIXED})
    _git(toy, "checkout", "-q", "main")
    _git(toy, "rm", "-q", "calc.py")
    _commit_all(toy, "docs: main")
    with pytest.raises(subprocess.CalledProcessError):
        _git(toy, "merge", "-q", "--no-ff", "--no-commit", "side")
    if kept == "deleted":
        _git(toy, "rm", "-q", "calc.py")
    else:
        _write(toy, "calc.py", _FIXED if kept == "changed" else "X = 1\n")
    _commit_all(toy, "Merge side")
    assert len(_merge_verdict(toy, base)) == 1


@pytest.mark.parametrize("dropped", [False, True])
def test_a_conflicted_test_file_must_keep_both_sides_tests(toy, dropped):
    one = "\ndef test_one():\n    assert add(1, 0) == 1\n"
    two = "\ndef test_two():\n    assert add(2, 0) == 2\n"
    _change(toy, "chore: before", {"calc.py": _FIXED, "tests/test_calc.py": _ADD_TEST})
    base = _two_sides(
        toy, {"tests/test_calc.py": _ADD_TEST + one}, {"tests/test_calc.py": _ADD_TEST + two}
    )
    _write(toy, "tests/test_calc.py", _ADD_TEST + ("" if dropped else two + "\n# both\n") + one)
    _commit_all(toy, "Merge side")
    assert len(_merge_verdict(toy, base)) == int(dropped)


@pytest.mark.parametrize("dropped", [False, True])
def test_a_dropped_assertion_is_seen_although_the_same_line_stands_elsewhere(toy, dropped):
    same = "    assert add(1, 2) == 3\n"
    before = _ADD_TEST + "\ndef test_more():\n    assert add(0, 0) == 0\n"
    _change(toy, "chore: before", {"calc.py": _FIXED, "tests/test_calc.py": before})
    base = _two_sides(
        toy, {"tests/test_calc.py": before + "    assert add(1, 1) == 2\n" + same},
        {"tests/test_calc.py": before + "    assert add(4, 4) == 8\n" + same},
    )
    _write(toy, "tests/test_calc.py", before + "    assert add(1, 1) == 2\n"
           "    assert add(4, 4) == 8\n" + ("" if dropped else same))
    _commit_all(toy, "Merge side")
    assert len(_merge_verdict(toy, base)) == int(dropped)


def test_a_clean_merge_is_refused_with_the_git_version_when_git_cannot_redo_it(toy, monkeypatch):
    base = _two_sides(toy, {"main.md": "m\n"}, {"side.md": "s\n"})
    _commit_all(toy, "Merge side")
    assert _merge_verdict(toy, base) == []
    real = tf._git

    def old_git(*args, cwd=None):
        if "merge-tree" in args:
            return subprocess.CompletedProcess(args, 129, "", "usage: git merge-tree")
        return real(*args, cwd=cwd)

    monkeypatch.setattr(tf, "_git", old_git)
    why = _merge_verdict(toy, base)
    assert len(why) == 1 and "git 2.38 or newer" in why[0], why


_SPLIT = "def _sub(a, b):\n    return a - b\n\n\ndef add(a, b):\n    return _sub(a, b)\n"
_KEEPS = "from calc import add\n\ndef test_keeps():\n    assert add(5, 2) == 3\n"


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize(
    "subject, covered", [("refactor: split add", True), ("fix: split add", False),
                         ("Fix(calc): split add", False)],
)
def test_a_waiver_covers_a_test_that_passes_on_the_parent_unless_the_commit_is_a_fix(
    toy, subject, covered, named
):
    if named:
        _change(toy, "docs: a test of today's behavior", {"tests/test_keeps.py": _KEEPS})
        subject += "\n\nRed-test: tests/test_keeps.py::test_keeps"
    base = _head_of(toy)
    files = {"calc.py": _SPLIT} if named else {"calc.py": _SPLIT, "tests/test_keeps.py": _KEEPS}
    sha = _change(toy, subject, files)
    before = _stage(toy, base)
    assert len(before.problems) == 1 and before.waived == [], before.problems
    _waive(toy, (sha[:12], "D-TOY-1", "a refactor"))
    result = _stage(toy, base)
    assert (result.problems == []) == covered, result.problems
    assert [e["sha"] for e in result.waived] == ([sha] if covered else [])


def test_a_waiver_does_not_cover_a_test_that_fails_on_its_own_commit(toy):
    base = _head_of(toy)
    broken = _ADD_TEST.replace("== 3", "== 4")
    sha = _change(toy, "refactor: add", {"calc.py": _FIXED, "tests/test_calc.py": broken})
    _waive(toy, (sha[:12], "D-TOY-1", "a refactor"))
    result = _stage(toy, base)
    assert len(result.problems) == 1 and result.waived == []


_DATES = pytest.mark.parametrize(
    "date, judged",
    [
        ("2026-12-23T23:59:59Z", False),
        ("2026-12-24T00:00:00Z", True),
        ("2026-12-24T05:29:59+05:30", False),
        ("2026-12-24T05:30:00+05:30", True),
        ("2026-12-23T18:59:59-05:00", False),
        ("2026-12-23T19:00:00-05:00", True),
    ],
)


def _dated(toy, date: str) -> str:
    _git(toy, "commit", "-q", "--amend", "--no-edit", "--date", date)
    return _head_of(toy)


@_DATES
def test_the_new_rule_starts_at_one_moment_in_every_time_zone(toy, date, judged):
    base = _head_of(toy)
    _change(toy, "chore: tidy", {"calc.py": _FIXED})
    sha = _dated(toy, date)
    result = _stage(toy, base)
    assert [e["sha"] for e in result.unchecked] == ([sha] if judged else [])
    assert result.checked == [] and (result.problems == []) == (not judged)


@_DATES
def test_a_merge_is_judged_from_the_same_moment(toy, date, judged):
    base = _merge_with_own_change(toy, "calc.py", _FIXED)
    sha = _dated(toy, date)
    assert [e["sha"] for e in _stage(toy, base).unchecked] == ([sha] if judged else [])


def test_an_old_commit_stays_under_the_earlier_rule_after_a_rebase(toy):
    base = _head_of(toy)
    _git(toy, "checkout", "-q", "-b", "side")
    _change(toy, "chore: tidy", {"calc.py": _FIXED})
    old = _dated(toy, "2026-12-20T10:00:00Z")
    _git(toy, "checkout", "-q", "main")
    _change(toy, "docs: main", {"main.md": "m\n"})
    _git(toy, "checkout", "-q", "side")
    _git(toy, "rebase", "-q", "main")
    assert _head_of(toy) != old
    assert int(_git(toy, "show", "-s", "--format=%ct")) > int(
        _git(toy, "show", "-s", "--format=%at"))
    result = _stage(toy, base)
    assert result.problems == [] and result.unchecked == []


def test_the_earlier_rule_checks_a_fix_on_its_own_tests_and_reads_nothing_else(toy):
    """As before the start: only a lowercase fix: with a test module, no named test, no waiver."""
    old = "2026-12-20T10:00:00Z"
    base = _head_of(toy)
    _change(toy, "test: red", {"tests/test_calc.py": _ADD_TEST})
    _dated(toy, old)
    _change(toy, f"fix: add\n\nRed-test: {_ADD_ID}", {"calc.py": _FIXED})
    _dated(toy, old)
    _change(toy, "Fix: more", {"tests/test_more.py": _KEEPS.replace("== 3", "== 7")})
    _dated(toy, old)
    _change(toy, "fix: a limit", {"tests/conftest.py": _CONFTEST_180, "tests/test_rule.py":
                                  _RULE_TEST})
    limit = _dated(toy, old)
    result = _stage(toy, base)
    assert [(e["sha"], e["verdict"]) for e in result.checked] == [(limit, "failed")]
    assert "infra_files" not in result.checked[0]
    assert result.unchecked == [] and result.warnings == []
