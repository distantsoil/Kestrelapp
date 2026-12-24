"""Inherited red-first debt (scripts/test_floor.py, D-GATE-1001): one baseline and a frozen list
of the commits before it that are not proven; nothing new joins it, and a full gate that carries
it never reads as a pass.

Every repository here is invented and lives in a temporary folder, and every manifest is built in
the test and passed in. No network.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import test_floor as tf  # noqa: E402  (scripts/ is not a package)

BROKEN = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
ADDS = "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
PASSES = "def test_{name}():\n    assert len('ab') == 2\n"


@pytest.fixture(autouse=True)
def _no_caller_worker_settings(monkeypatch):
    """Worker settings exported by the caller do not reach these tests."""
    for name in ("KESTREL_BROWSER_WORKERS", "KESTREL_TEST_WORKERS", "KESTREL_KEEP_GOING"):
        monkeypatch.delenv(name, raising=False)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        env={**os.environ, "GIT_AUTHOR_DATE": "2027-01-04T12:00:00Z"},  # after NEW_RULE_START
    ).stdout.strip()


def _commit(repo: Path, message: str, files: dict[str, str]) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _manifest(baseline: str, inherited: list[tuple[str, str]], **over) -> SimpleNamespace:
    return SimpleNamespace(**{
        "BASELINE": baseline, "INHERITED": tuple(inherited), "PLATFORM": "darwin",
        "WINDOWS_PROOF": "ab" * 20, "DIGEST": "invented-digest",
        "DEBT_LINE": "Full gate not passed: invented debt.", "manifest_problems": list, **over,
    })


@pytest.fixture
def world(tmp_path):
    """main; then on `topic` one old fix: that proves nothing, then the baseline."""
    repo = tmp_path / "toy"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    main = _commit(repo, "chore: start", {
        "INSTRUCTIONS.md": "private\n", "calc.py": BROKEN, ".gitignore": ".gate/\n",
        "tests/test_old.py": PASSES.format(name="old"),
    })
    _git(repo, "switch", "-q", "-c", "topic")
    debt = _commit(repo, "fix: an old fix that proves nothing",
                   {"tests/test_debt.py": PASSES.format(name="debt")})
    baseline = _commit(repo, "chore: the baseline", {"note.md": "here\n"})
    return SimpleNamespace(repo=repo, main=main, debt=debt, baseline=baseline,
                           manifest=_manifest(baseline, [(debt, "passes_on_parent")]))


def _run(world, manifest=None, platform="darwin", **kwargs):
    log: list[str] = []
    result = tf.red_first_run(
        world.main, log=log.append, repo=world.repo, workers=1,
        manifest=manifest or world.manifest, platform=platform, **kwargs,
    )
    return result, log


def _stub_verdicts(monkeypatch, reasons: dict):
    """red_first_commit returns a fixed reason per sha (ok for the rest); records each call."""
    called: list[str] = []

    def fake(sha, files, scratch, repo=None, attempts=None):
        called.append(sha)
        return reasons.get(sha)

    monkeypatch.setattr(tf, "red_first_commit", fake)
    return called


def _red_then_fix(world, test: str = ADDS, named: str = "tests/test_new.py::test_add",
                  product: dict | None = None) -> str:
    _commit(world.repo, "test: the red test", {"tests/test_new.py": test})
    message = "fix: add subtracted" + (f"\n\nRed-test: {named}" if named else "")
    return _commit(world.repo, message, product or {"calc.py": FIXED})


# ---- the manifest ------------------------------------------------------------------------------


def test_an_edited_manifest_is_refused():
    real = tf.debt_manifest()
    if tf.public_export_note() is not None:
        pytest.skip("the public tree carries no debt manifest")
    assert real is not None
    assert real.manifest_problems() == []
    assert "scripts/red_first_debt.py" in tf.PROTECTED_PATHS
    entries = tuple((f"{n:040x}", "not_proven") for n in range(real.COUNT))
    merged = tuple((f"{n + 1000:040x}", real.MERGED_CLASS) for n in range(real.MERGED_COUNT))
    invented = _manifest("c" * 40, entries, MERGED_BEFORE_RULE=merged)
    invented.DIGEST = real.canonical_digest(invented)
    assert real.manifest_problems(invented) == []
    for field, value in (
        ("INHERITED", entries[:-1]),
        ("INHERITED", (*entries[:-1], entries[0])),
        ("INHERITED", (*entries[:-1], ("e" * 40, "not_proven"))),
        ("INHERITED", (*entries[:-1], (entries[-1][0], "ok"))),
        ("BASELINE", "d" * 40),
        ("PLATFORM", "win32"),
    ):
        edited = SimpleNamespace(**{**vars(invented), field: value})
        found = real.manifest_problems(edited)
        assert len(found) == 1 and "the debt manifest was changed" in found[0], (field, found)


def test_an_edited_manifest_stops_the_gate_before_any_test(world, monkeypatch):
    called = _stub_verdicts(monkeypatch, {})
    world.manifest.manifest_problems = lambda: ["RULE inherited debt: the manifest was changed"]
    result, _log = _run(world)
    assert result.problems == ["RULE inherited debt: the manifest was changed"]
    assert called == []


# ---- when the rule applies ----------------------------------------------------------------------


def test_a_branch_without_manifest_commits_is_unchanged(world, monkeypatch):
    elsewhere = _manifest("f" * 40, [("e" * 40, "not_proven")])
    assert tf.debt_state(world.repo, elsewhere) == []
    assert tf.debt_history_problems(world.repo, elsewhere) == []
    _stub_verdicts(monkeypatch, {})
    result, log = _run(world, manifest=elsewhere)
    record = result.record("x")
    assert result.problems == [] and result.warnings == []
    assert "debt" not in record
    assert [sorted(e) for e in record["checked"]] == [
        ["kind", "proof", "seconds", "sha", "subject", "verdict"]]
    assert not [line for line in log if "inherited" in line]


def test_the_rule_is_off_once_main_has_the_commits_and_on_the_public_tree(world):
    assert tf.debt_state(world.repo, world.manifest) == [world.debt]
    (world.repo / "INSTRUCTIONS.md").unlink()
    assert tf.debt_state(world.repo, world.manifest) == []
    _git(world.repo, "checkout", "-q", "INSTRUCTIONS.md")
    _git(world.repo, "branch", "-f", "main", world.baseline)
    assert tf.debt_state(world.repo, world.manifest) == []


def test_stress_base_does_not_switch_the_rule_off(world, monkeypatch):
    monkeypatch.setenv("KESTREL_DIFF_BASE", world.baseline)
    assert tf.debt_state(world.repo, world.manifest) == [world.debt]


# ---- history, before any test -------------------------------------------------------------------


def _merge_branch(world, start: str, name: str) -> str:
    _git(world.repo, "switch", "-q", "-c", name, start)
    stray = _commit(world.repo, f"feat: work on {name}", {f"{name}.txt": "x\n"})
    _git(world.repo, "switch", "-q", "topic")
    _git(world.repo, "merge", "-q", "--no-ff", "-m", f"merge: {name}", name)
    return stray


def _gate_tier(world, monkeypatch, tier: str):
    """check.py main() on the toy repository: real static and history checks, every test stage
    recorded and not run."""
    spec = importlib.util.spec_from_file_location("check_for_debt", ROOT / "scripts" / "check.py")
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    ran: list[str] = []
    monkeypatch.delenv("KESTREL_KEEP_GOING", raising=False)
    monkeypatch.setattr(check.sys, "argv", ["check.py", *([f"--{tier}"] if tier else [])])
    monkeypatch.setattr(check, "test_floor", tf)  # the one instance the stubs patch
    monkeypatch.setattr(tf, "ROOT", world.repo)
    monkeypatch.setattr(tf, "debt_manifest", lambda: world.manifest)
    monkeypatch.setattr(check.diff_gate, "ROOT", world.repo)
    monkeypatch.setattr(check.diff_gate, "diff_base", lambda *a: (world.main, "note"))
    monkeypatch.setattr(check.diff_gate, "git_changes", lambda base: ([], {}))
    monkeypatch.setattr(check.static_checks, "type_check_changed", lambda names: [])
    monkeypatch.setattr(check.static_checks, "lint_changed", lambda lines: [])
    monkeypatch.setattr(check.error_code_base, "problems", lambda base: [])
    monkeypatch.setattr(check, "_plan_diff_guards", lambda: ([], {}, []))
    monkeypatch.setattr(check, "_run", lambda *a: True)
    monkeypatch.setattr(check, "_export_lint", lambda *a: True)
    monkeypatch.setattr(check, "_stress_gate", lambda *a: ran.append("stress") or True)
    monkeypatch.setattr(check, "_run_pytest",
                        lambda cmd, **kw: (ran.append("pytest") or True, []))
    return check, ran


@pytest.mark.parametrize("tier", ["quick", "fast", "stress", ""])
def test_a_merged_unrebased_branch_fails_before_tests(world, monkeypatch, capsys, tier):
    stray = _merge_branch(world, world.debt, "held")
    check, ran = _gate_tier(world, monkeypatch, tier)
    assert check.main() == 1
    out = capsys.readouterr().out
    assert "1 commit(s) after the baseline do not descend from it" in out
    assert stray[:7] in out
    assert "passed; run the full check" not in out and "Ready to push." not in out
    assert ran == []


def test_a_merged_main_based_branch_fails_before_tests(world):
    stray = _merge_branch(world, world.main, "mainbased")
    found = tf.debt_history_problems(world.repo, world.manifest)
    assert len(found) == 1 and stray[:7] in found[0]
    assert "unrebased history merged in" in found[0]


def test_the_same_branch_rebased_onto_the_baseline_passes_history(world):
    _commit(world.repo, "feat: rebased work", {"rebased.txt": "x\n"})
    assert tf.debt_history_problems(world.repo, world.manifest) == []


def test_a_branch_without_the_baseline_fails(world):
    _git(world.repo, "switch", "-q", "-c", "held", world.debt)
    found = tf.debt_history_problems(world.repo, world.manifest)
    assert len(found) == 1
    assert f"the baseline {world.baseline[:10]} is not an ancestor of HEAD (1 manifest" in found[0]


@pytest.mark.parametrize("tier", ["quick", "fast", "stress"])
def test_light_tiers_keep_their_pass_lines_in_debt_mode(world, monkeypatch, capsys, tier):
    world.manifest.PLATFORM = "another-machine"  # these tiers never read it
    check, ran = _gate_tier(world, monkeypatch, tier)
    assert check.main() == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == check.PASS_LINES[tier]
    assert ran


# ---- the inherited set is exact -----------------------------------------------------------------


def test_the_baseline_itself_matches_the_manifest(world):
    result, _log = _run(world)
    assert result.problems == [] and result.waived == []
    assert result.record("x")["debt"] == {
        "baseline": world.baseline, "digest": "invented-digest", "platform": "darwin",
        "inherited": [[world.debt, "passes_on_parent"]], "new_commits": [], "new_failures": [],
        "history": "ok", "merged_before_rule": [],
    }
    assert [e["class"] for e in result.checked] == ["passes_on_parent"]


def test_one_more_failure_than_the_manifest_fails(world):
    _git(world.repo, "switch", "-q", "-c", "longer", world.debt)
    extra = _commit(world.repo, "fix: one more that proves nothing",
                    {"tests/test_extra.py": PASSES.format(name="extra")})
    world.manifest.BASELINE = _commit(world.repo, "chore: the baseline", {"note.md": "x\n"})
    result, _log = _run(world)
    assert result.problems == [
        f"RULE inherited debt: {extra[:10]} fix: one more that proves nothing: expected ok, "
        "got passes_on_parent"]


def test_a_changed_class_fails(world):
    changed = _manifest(world.baseline, [(world.debt, "fails_on_fix")])
    result, _log = _run(world, manifest=changed)
    assert len(result.problems) == 1
    assert f"{world.debt[:10]} " in result.problems[0]
    assert result.problems[0].endswith("expected fails_on_fix, got passes_on_parent")


def test_a_manifest_sha_off_by_one_character_fails(world, monkeypatch):
    other = _commit(world.repo, "chore: nothing", {"n.txt": "x\n"})
    wrong = world.debt[:-1] + ("0" if world.debt[-1] != "0" else "1")
    manifest = _manifest(world.baseline, [(world.debt, "passes_on_parent"),
                                          (wrong, "passes_on_parent")])
    _stub_verdicts(monkeypatch, {world.debt: tf.PassesOnParent("x")})
    result, _log = _run(world, manifest=manifest)
    assert len(result.problems) == 1
    assert result.problems[0].startswith(f"RULE inherited debt: {wrong[:10]} ")
    assert result.problems[0].endswith("expected passes_on_parent, got not in range")
    assert other


def test_a_missing_manifest_commit_fails(world, monkeypatch):
    _stub_verdicts(monkeypatch, {})  # the listed commit is now ok
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert result.problems[0].endswith("expected passes_on_parent, got ok")


@pytest.mark.parametrize(("attempts", "kind"), [(1, "not_proven"), (2, "disagreed")])
def test_a_skip_outside_the_manifest_fails(world, monkeypatch, attempts, kind):
    def fake(sha, files, scratch, repo=None, runs=None):
        runs.extend([{"verdict": "x"}] * attempts)
        return tf.NotProven("not proven: skipped")

    monkeypatch.setattr(tf, "red_first_commit", fake)
    listed, _log = _run(world, manifest=_manifest(world.baseline, [(world.debt, "not_proven")]))
    assert (listed.problems == []) is (kind == "not_proven")
    unlisted, _log = _run(world)
    assert len(unlisted.problems) == 1
    assert unlisted.problems[0].endswith(f"expected passes_on_parent, got {kind}")
    assert [e["class"] for e in unlisted.unchecked] == [kind]


def test_each_run_result_has_one_class():
    assert tf.red_first_class({"reason": None}) == "ok"
    assert tf.red_first_class({"reason": tf.FailsOnFix("x")}) == "fails_on_fix"
    assert tf.red_first_class({"reason": tf.PassesOnParent("x")}) == "passes_on_parent"
    assert tf.red_first_class({"not_run": True}) == "not_run"
    assert tf.red_first_class({"reason": "pytest ended with status 4"}) == "failed_other"


def test_a_commit_not_run_is_a_problem(world):
    result, _log = _run(world, budget=-1.0)
    assert len(result.problems) == 1
    assert result.problems[0].endswith("expected passes_on_parent, got not_run")


def test_a_waiver_fails(world):
    waivers = world.repo / tf.RED_FIRST_WAIVERS
    waivers.parent.mkdir(parents=True)
    waivers.write_text(
        f'[[waiver]]\ncommit = "{world.debt[:12]}"\ndecision = "D-X-1"\nreason = "later"\n',
        encoding="utf-8")
    result, _log = _run(world)
    assert result.problems == [
        "RULE inherited debt: a waiver cannot stand beside the debt manifest"]
    assert result.waived == []


def test_a_stored_ok_record_does_not_satisfy_a_manifest_entry(world, monkeypatch):
    class Store:
        key_note = ""
        version = 1

        def key(self, create=False):
            return None

        def facts(self, sha, files, argv, env):
            return SimpleNamespace(sha=sha)

        def lookup(self, facts):
            return {"verdict": "ok"}, []

    monkeypatch.setattr(tf, "red_first_env", lambda *a, **k: {})
    called = _stub_verdicts(monkeypatch, {world.debt: tf.PassesOnParent("x")})
    result, _log = _run(world, records=Store())
    assert called == [world.debt]
    assert result.problems == [] and result.records["verified"] == 0


# ---- a fix after the baseline -------------------------------------------------------------------


def test_a_new_fix_proven_by_its_named_test_passes(world):
    fix = _red_then_fix(world)
    result, _log = _run(world)
    assert result.problems == []
    debt = result.record("x")["debt"]
    assert debt["new_commits"] == [fix] and debt["new_failures"] == []
    assert debt["inherited"] == [[world.debt, "passes_on_parent"]]


def test_a_tests_and_docs_fix_fails(world):
    _commit(world.repo, "test: the red test", {"tests/test_new.py": (
        "from pathlib import Path\n\n\ndef test_add():\n"
        "    assert Path(__file__).with_name('flag.txt').exists()\n")})
    fix = _commit(world.repo, "fix: words\n\nRed-test: tests/test_new.py::test_add",
                  {"tests/flag.txt": "on\n", "NOTES.md": "x\n", "docs/a.txt": "x\n",
                   "working.log": "x\n"})
    result, _log = _run(world)
    assert result.problems == [
        f"RULE inherited debt: {fix[:10]} is a fix: that changes only tests and docs; that "
        "cannot satisfy red-first"]
    assert result.record("x")["debt"]["new_failures"] == result.problems


def test_a_new_fix_without_red_test_fails(world):
    fix = _red_then_fix(world, named="")
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert fix[:10] in result.problems[0] and "no `Red-test:" in result.problems[0]


def test_a_named_test_green_on_the_parent_fails(world):
    _red_then_fix(world, test=PASSES.format(name="add"))
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "on the parent not failed: tests/test_new.py::test_add (passed)" in result.problems[0]


@pytest.mark.parametrize(("test", "named", "why"), [
    ("import pytest\n\n\n@pytest.mark.skip(reason='x')\ndef test_add():\n    assert 0\n",
     "tests/test_new.py::test_add", "(skipped)"),
    (ADDS, "tests/test_new.py::test_gone", "(not collected)"),
    ("import pytest\n\n\n@pytest.fixture\ndef broken():\n    raise RuntimeError('x')\n\n\n"
     "def test_add(broken):\n    assert 0\n", "tests/test_new.py::test_add", "(error)"),
])
def test_a_named_test_skipped_fails(world, test, named, why):
    _red_then_fix(world, test=test, named=named)
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert f"on the parent not failed: {named} {why}" in result.problems[0]


def test_a_named_test_still_failing_on_the_fix_fails(world):
    _red_then_fix(world, product={"calc.py": BROKEN + "\n# touched\n"})
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "on the fix not passed" in result.problems[0]


def test_a_fix_editing_its_named_test_fails(world):
    _red_then_fix(world, product={"calc.py": FIXED, "tests/test_new.py": ADDS + "\n# x\n"})
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "changes its own named test file tests/test_new.py" in result.problems[0]


def test_a_named_test_that_does_not_precede_the_fix_fails(world):
    _commit(world.repo, "fix: both at once\n\nRed-test: tests/test_new.py::test_add",
            {"calc.py": FIXED, "tests/test_new.py": ADDS})
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "does not precede the fix" in result.problems[0]


def test_an_unrelated_parent_failure_never_proves_a_new_fix(world, tmp_path):
    marker = tmp_path / "seen"
    test = (
        "from pathlib import Path\n\n\ndef test_flaky():\n"
        f"    first = not Path({str(marker)!r}).exists()\n"
        f"    Path({str(marker)!r}).write_text('x')\n"
        "    assert not first\n\n\ndef test_add():\n    assert len('ab') == 2\n"
    )
    _red_then_fix(world, test=test)
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "tests/test_new.py::test_add (passed)" in result.problems[0]


def test_two_attempts_that_disagree_are_a_problem(world, tmp_path):
    marker = tmp_path / "seen"
    test = (
        "from pathlib import Path\n\n\ndef test_add():\n"
        f"    marker = Path({str(marker)!r})\n"
        "    runs = len(marker.read_text()) if marker.exists() else 0\n"
        "    marker.write_text('x' * (runs + 1))\n"
        "    assert runs != 0\n"
    )
    _red_then_fix(world, test=test)
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "the two attempts disagree" in result.problems[0]


# ---- a later commit narrows a pushed fix's named tests (D-GATE-1011) ----------------------------

GUARDED = (
    "import pytest\n\nfrom calc import add\n\n\n"
    "@pytest.mark.parametrize('case', ['guard', 'new one'])\n"
    "def test_add(case):\n"
    "    if case == 'guard':\n"
    "        assert add(2, 0) == 2  # already true before the fix\n"
    "    else:\n"
    "        assert add(1, 2) == 3\n"
)
NEW_CASE = "tests/test_new.py::test_add[new one]"


def _correct(world, fix: str, *lines: str) -> str:
    body = "\n".join(f"Red-test-correction: {line}" for line in lines)
    return _commit(world.repo, f"chore: narrow a fix's named tests\n\n{body}",
                   {"note.md": f"{len(lines)}\n"})


def test_a_named_test_with_a_guard_case_fails_without_a_correction(world):
    _red_then_fix(world, test=GUARDED)
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "tests/test_new.py::test_add (failed, passed)" in result.problems[0]


def test_a_correction_proves_the_fix_by_its_new_cases_alone(world):
    fix = _red_then_fix(world, test=GUARDED)
    _correct(world, fix, f"{fix[:12]} {NEW_CASE}")
    result, log = _run(world)
    assert result.problems == []
    assert result.record("x")["debt"]["new_failures"] == []
    assert any(fix[:10] in line and "corrected" in line for line in log)


def test_a_correction_naming_the_guard_case_still_fails(world):
    fix = _red_then_fix(world, test=GUARDED)
    _correct(world, fix, f"{fix} tests/test_new.py::test_add[guard]")
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "on the parent not failed: tests/test_new.py::test_add[guard] (passed)" in (
        result.problems[0])


def test_a_correction_never_names_a_test_the_fix_did_not_name(world):
    other = GUARDED + "\n\ndef test_other():\n    assert add(1, 2) == 3\n"
    fix = _red_then_fix(world, test=other)
    _correct(world, fix, f"{fix[:12]} tests/test_new.py::test_other")
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "widens" in result.problems[0]
    assert "tests/test_new.py::test_other" in result.problems[0]


def test_a_correction_never_excuses_a_fix_without_red_test(world):
    fix = _red_then_fix(world, test=GUARDED, named="")
    _correct(world, fix, f"{fix[:12]} {NEW_CASE}")
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "no `Red-test:" in result.problems[0]


def test_a_correction_with_a_short_sha_corrects_nothing(world):
    fix = _red_then_fix(world, test=GUARDED)
    _correct(world, fix, f"{fix[:9]} {NEW_CASE}")
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert "tests/test_new.py::test_add (failed, passed)" in result.problems[0]


def test_a_correction_for_another_commit_corrects_nothing(world):
    fix = _red_then_fix(world, test=GUARDED)
    _correct(world, fix, f"{world.baseline[:12]} {NEW_CASE}")
    result, _log = _run(world)
    assert len(result.problems) == 1
    assert fix[:10] in result.problems[0]
    assert "tests/test_new.py::test_add (failed, passed)" in result.problems[0]


# ---- the exact list is checked only where it was measured ---------------------------------------


@pytest.mark.parametrize("platform", ["win32", "linux", "cygwin", ""])
def test_debt_mode_off_the_mac_fails_closed(world, monkeypatch, capsys, platform):
    called = _stub_verdicts(monkeypatch, {})
    expected = tf.debt_platform_problems(platform, world.manifest)
    assert len(expected) == 1
    assert f"this full gate runs on {platform}," in expected[0]
    assert expected[0].endswith(f"--red-first-only {world.manifest.WINDOWS_PROOF}")
    assert tf.debt_platform_problems("darwin", world.manifest) == []
    result, _log = _run(world, platform=platform)
    assert result.problems == expected and called == []
    debt = result.record("x")["debt"]
    assert debt["platform"] == platform and debt["inherited"] == []

    check, _ran = _gate_tier(world, monkeypatch, "")
    real_run = check.test_floor.red_first_run
    monkeypatch.setattr(check.test_floor, "red_first_run",
                        lambda base, **kw: real_run(base, repo=world.repo,
                                                    manifest=world.manifest, platform=platform))
    monkeypatch.setattr(check.test_floor, "gate_records", lambda repo: None)
    monkeypatch.setattr(check, "RED_FIRST_RECORD", world.repo / ".gate" / "red-first.json")
    monkeypatch.setattr(check, "FAILFAST_RECORD", world.repo / ".gate" / "failfast.json")
    monkeypatch.setattr(check, "_full_stages",
                        lambda *a: ([("S11 red-first", check._red_first_gate)], []))
    monkeypatch.setattr(check, "_required_stages", lambda *a: ["S11 red-first"])
    assert check.main() == 1
    out = capsys.readouterr().out
    assert expected[0] in out and world.manifest.DEBT_LINE not in out
    assert "Ready to push." not in out
    assert out.strip().splitlines()[-1].startswith("Not ready to push: 1 red-first problem(s)")
    assert called == []


def test_a_branch_without_manifest_commits_never_checks_the_platform(world, monkeypatch):
    def never(*a, **k):
        raise AssertionError("the platform was checked")

    monkeypatch.setattr(tf, "debt_platform_problems", never)
    _stub_verdicts(monkeypatch, {})
    elsewhere = _manifest("f" * 40, [("e" * 40, "not_proven")])
    outputs = []
    for platform in ("darwin", "win32"):
        result, log = _run(world, manifest=elsewhere, platform=platform)
        outputs.append((result.problems, result.warnings,
                        [line.split(" [")[0] for line in log], "debt" in result.record("x")))
    assert outputs[0] == outputs[1]
    assert outputs[0][3] is False


# ---- the one run on Windows ---------------------------------------------------------------------


def _never_records(monkeypatch):
    def never(*a, **k):
        raise AssertionError("a signed record was used")

    monkeypatch.setattr(tf, "gate_records", never)


def test_red_first_only_is_ok_only_on_win32_with_its_own_tests(world, monkeypatch, capsys):
    _never_records(monkeypatch)
    fix = _commit(world.repo, "fix: add subtracted", {"calc.py": FIXED, "tests/test_new.py": ADDS})
    _stub_verdicts(monkeypatch, {})
    assert tf.red_first_only(fix, repo=world.repo, platform="win32") == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == (
        f"Red-first only: {fix[:10]} ok on win32 (1 own tests); recorded in "
        ".gate/red-first-windows.json.")
    record = json.loads((world.repo / ".gate" / "red-first-windows.json").read_text("utf-8"))
    assert (record["sha"], record["head"], record["platform"], record["class"]) == (
        fix, fix, "win32", "ok")
    assert record["own_tests"] == ["tests/test_new.py::test_add"]
    assert record["logic"] and record["started"] and record["ended"]
    assert tf.red_first_only(fix[:12], repo=world.repo, platform="darwin") == 1
    assert capsys.readouterr().out.strip().splitlines()[-1] == (
        f"Red-first only: {fix[:10]} ok on darwin; not proven.")


def test_red_first_only_skipped_tests_are_not_proven(world, monkeypatch, capsys):
    _never_records(monkeypatch)
    only_windows = (
        "import os\n\nimport pytest\n\nfrom calc import add\n\n"
        "pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows only')\n\n\n"
        "def test_add():\n    assert add(1, 2) == 3\n"
    )
    fix = _commit(world.repo, "fix: add subtracted",
                  {"calc.py": FIXED, "tests/test_new.py": only_windows})
    kind = "ok" if os.name == "nt" else "not_proven"
    assert tf.red_first_only(fix, repo=world.repo, platform="darwin") == 1
    assert capsys.readouterr().out.strip().splitlines()[-1] == (
        f"Red-first only: {fix[:10]} {kind} on darwin; not proven.")


def test_red_first_only_refuses_a_commit_not_in_head(world, monkeypatch, capsys):
    called = _stub_verdicts(monkeypatch, {})
    _git(world.repo, "switch", "-q", "-c", "side", world.main)
    side = _commit(world.repo, "fix: elsewhere", {"tests/test_side.py": ADDS})
    _git(world.repo, "switch", "-q", "topic")
    for sha in (side, world.baseline, "", "HEAD", "zz\n" * 400):
        assert tf.red_first_only(sha, repo=world.repo, platform="win32") == 1
        assert capsys.readouterr().out == (
            "Red-first only: refused; name the sha of a fix: commit that is on HEAD.\n")
    assert called == []
    assert not (world.repo / ".gate").exists()


def test_the_command_line_reaches_red_first_only(monkeypatch):
    seen = []
    monkeypatch.setattr(tf, "red_first_only", lambda sha: seen.append(sha) or 7)
    assert tf.main(["--red-first-only", "abc1234"]) == 7
    assert tf.main(["--red-first-only"]) == 7
    assert seen == ["abc1234", ""]


def test_a_correction_on_a_merged_side_branch_that_does_not_descend_from_the_fix_is_ignored(
        world):
    """`fix..HEAD` alone would include a side branch cut before the fix and merged after it;
    only the fix's descendants may correct it (D-GATE-1011, review round 1)."""
    fix = _red_then_fix(world, test=GUARDED)
    _git(world.repo, "switch", "-q", "-c", "side", world.baseline)
    _correct(world, fix, f"{fix[:12]} {NEW_CASE}")
    _git(world.repo, "switch", "-q", "topic")
    _git(world.repo, "merge", "-q", "--no-ff", "--no-edit", "side")
    assert tf.red_test_corrections(fix, world.repo) == []
    _correct(world, fix, f"{fix[:12]} {NEW_CASE}", f"{fix} {NEW_CASE}")  # one descends
    assert tf.red_test_corrections(fix, world.repo) == [NEW_CASE]


# ---- fix: commits merged before the Red-test rule (D-GATE-1001 amendment 2, D-GATE-2086) --------
#
# Invariant: no fix: commit after the baseline passes red-first without either its own proven
# Red-test or a listing in the frozen manifest, and the manifest cannot change without the digest
# check failing.


def _listing(world, *shas: str) -> SimpleNamespace:
    return _manifest(world.baseline, [(world.debt, "passes_on_parent")],
                     MERGED_BEFORE_RULE=tuple((sha, "merged_before_rule") for sha in shas))


def test_a_listed_fix_merged_before_the_rule_is_not_a_new_failure(world):
    fix = _red_then_fix(world, named="")
    result, log = _run(world, manifest=_listing(world, fix))
    assert result.problems == []
    debt = result.record("x")["debt"]
    assert debt["merged_before_rule"] == [fix]
    assert debt["new_commits"] == [] and debt["new_failures"] == []
    assert debt["inherited"] == [[world.debt, "passes_on_parent"]]
    assert any("merged before the Red-test rule: 1 listed, 1 in range" in line for line in log)


def test_an_unlisted_fix_without_red_test_is_still_a_new_failure(world):
    listed = _red_then_fix(world, named="")
    _commit(world.repo, "test: another red test", {"tests/test_other.py": ADDS})
    unlisted = _commit(world.repo, "fix: another fix without a named test",
                       {"calc.py": FIXED + "\n"})
    result, _log = _run(world, manifest=_listing(world, listed))
    assert result.problems == [
        f"RULE inherited debt: {unlisted[:10]} is a fix: with no "
        "`Red-test: tests/<file>.py::<test>` line"]
    debt = result.record("x")["debt"]
    assert debt["merged_before_rule"] == [listed]
    assert debt["new_commits"] == [unlisted] and debt["new_failures"] == result.problems
    # Without the listing, the listed one is a new failure too.
    alone, _log = _run(world, manifest=_listing(world))
    assert len(alone.problems) == 2
    assert any(listed[:10] in line for line in alone.problems)


def test_an_edited_merged_before_rule_list_is_refused():
    real = tf.debt_manifest()
    if tf.public_export_note() is not None:
        pytest.skip("the public tree carries no debt manifest")
    assert real is not None
    entries = tuple((f"{n:040x}", "not_proven") for n in range(real.COUNT))
    merged = tuple((f"{n + 1000:040x}", real.MERGED_CLASS) for n in range(real.MERGED_COUNT))
    invented = _manifest("c" * 40, entries, MERGED_BEFORE_RULE=merged)
    invented.DIGEST = real.canonical_digest(invented)
    assert real.manifest_problems(invented) == []
    for field, value in (
        ("MERGED_BEFORE_RULE", merged[:-1]),  # removed
        ("MERGED_BEFORE_RULE", (*merged, ("e" * 40, real.MERGED_CLASS))),  # added
        ("MERGED_BEFORE_RULE", (*merged[:-1], ("e" * 40, real.MERGED_CLASS))),  # swapped
        ("MERGED_BEFORE_RULE", (*merged[:-1], (merged[-1][0], "not_proven"))),  # class
        ("MERGED_BEFORE_RULE", (*merged[:-1], entries[0])),  # an inherited one moved
        ("MERGED_BEFORE_RULE", (*merged[:-1], merged[0])),  # listed twice
        ("INHERITED", (*entries[:-1], (entries[-1][0], real.MERGED_CLASS))),  # class
    ):
        edited = SimpleNamespace(**{**vars(invented), field: value})
        found = real.manifest_problems(edited)
        assert len(found) == 1 and "the debt manifest was changed" in found[0], (field, found)
    # The same list with its digest left alone: the digest alone catches it.
    same_size = (*merged[:-1], ("e" * 40, real.MERGED_CLASS))
    edited = SimpleNamespace(**{**vars(invented), "MERGED_BEFORE_RULE": same_size})
    assert real.manifest_problems(edited) == [
        "RULE inherited debt: the debt manifest was changed (the digest does not match)"]
    missing = SimpleNamespace(**{k: v for k, v in vars(invented).items()
                                 if k != "MERGED_BEFORE_RULE"})
    assert real.manifest_problems(missing) == [
        "RULE inherited debt: the debt manifest was changed (no MERGED_BEFORE_RULE list)"]


@pytest.mark.parametrize("which", ["not on HEAD", "not a fix: commit", "not after the baseline"])
def test_a_listed_commit_off_head_or_not_a_fix_is_refused(world, monkeypatch, which):
    called = _stub_verdicts(monkeypatch, {})
    if which == "not on HEAD":
        _git(world.repo, "switch", "-q", "-c", "side", world.baseline)
        sha = _commit(world.repo, "fix: elsewhere", {"calc.py": FIXED})
        _git(world.repo, "switch", "-q", "topic")
    elif which == "not a fix: commit":
        sha = _commit(world.repo, "chore: not a fix", {"calc.py": FIXED})
    else:
        sha = world.debt
    result, _log = _run(world, manifest=_listing(world, sha))
    assert result.problems == [
        f"RULE inherited debt: the merged-before-rule commit {sha[:10]} is {which}; the list "
        "cannot excuse it (D-GATE-2086)"]
    assert result.record("x")["debt"]["history"] == "failed"
    assert called == []


def test_the_real_manifest_resolves_here_and_its_digest_matches():
    real = tf.debt_manifest()
    if tf.public_export_note() is not None:
        pytest.skip("the public tree carries no debt manifest")
    assert real is not None
    assert real.manifest_problems() == []
    assert real.canonical_digest(real) == real.DIGEST
    assert len(real.MERGED_BEFORE_RULE) == real.MERGED_COUNT == 13
    assert len(real.INHERITED) == real.COUNT == 15
    for sha, _kind in (*real.INHERITED, *real.MERGED_BEFORE_RULE):
        assert _git(ROOT, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}") == sha
    assert tf.merged_before_rule_problems(ROOT, real) == []
    for sha, kind in real.MERGED_BEFORE_RULE:
        assert kind == "merged_before_rule"
        assert tf.is_fix_subject(_git(ROOT, "show", "-s", "--format=%s", sha))
    assert real.DEBT_LINE == (
        f"Full gate not passed: accepted inherited debt: {real.COUNT}; merged before the "
        f"Red-test rule: {real.MERGED_COUNT}; new failures: 0.")
