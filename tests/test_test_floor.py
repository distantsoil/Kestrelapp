"""D-TEST-8 anti-gaming checks (scripts/test_floor.py), each fed the broken input it exists to
catch: a test file that lost asserts, a gate file changed without a decision, tests written to
pass, and a fix commit whose tests also pass on the old code."""

from __future__ import annotations

import importlib.util
import json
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
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert result.checked == []
    assert len(result.problems) == 1 and "NOT proven" in result.problems[0]


def test_non_fix_commits_and_fixes_without_tests_are_not_checked(toy):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(toy, "commit", "-q", "-am", "fix: no test")
    (toy / "tests" / "test_new.py").write_text("def test_n():\n    assert 1\n", encoding="utf-8")
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "test: more")
    problems, warnings = tf.red_first_problems(base, log=lambda _l: None, repo=toy)
    assert problems == [] and warnings == []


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


def test_a_failed_worktree_add_raises_with_gits_stderr(toy, tmp_path):
    """WinError 267: a failed `git worktree add` went unnoticed, the next command started in a
    missing folder, and git's reason was lost."""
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
