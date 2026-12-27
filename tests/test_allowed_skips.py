"""scripts/allowed_skips.py and tests/allowed_skips.txt (#328, D-GATE-37701): the full gate passes
only when every test that did not run is on the list for this system, with the same reason."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "allowed_skips.py"

REPORT = (
    '<testsuites><testsuite>'
    '<testcase classname="tests.test_a" name="test_ran"/>'
    '<testcase classname="tests.test_a" name="test_one[x]"><skipped type="pytest.skip" '
    'message="needs a\n  tool">tests/test_a.py:3: needs a tool</skipped></testcase>'
    '<testcase classname="tests.test_a.TestB" name="test_two"><skipped type="pytest.xfail" '
    'message="known"/></testcase>'
    '<testcase classname="" name="tests.test_c"><skipped type="pytest.skip" message="whole file"/>'
    '</testcase>'
    '<testcase classname="tests.test_d_browser" name="test_live"><skipped type="pytest.skip" '
    'message="launches a real browser; set KESTREL_LIVE_BROWSER=1"/></testcase>'
    '<testcase classname="tests.test_e" name="test_live"><skipped type="pytest.skip" '
    'message="set KESTREL_LIVE_BROWSER=1"/></testcase>'
    '</testsuite></testsuites>'
)
SKIPPED = {
    ("tests/test_a.py::test_one", "needs a tool"),
    ("tests/test_a.py::TestB::test_two", "known"),
    ("tests/test_c.py", "whole file"),
    ("tests/test_e.py::test_live", "set KESTREL_LIVE_BROWSER=1"),
}


def _module(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    assert path.is_file(), f"scripts/{name}.py is missing"
    spec = importlib.util.spec_from_file_location(f"{name}_for_skips", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _world(tmp_path, monkeypatch, entries) -> tuple:
    """(the script, a report, the list), the list holding `entries` as (system, test, reason)."""
    mod = _module("allowed_skips")
    report = tmp_path / "suite.xml"
    report.write_text(REPORT, encoding="utf-8")
    listed = tmp_path / "allowed.txt"
    listed.write_text("# why\n" + "".join(f"{s} | {t} | {r}\n" for s, t, r in sorted(entries)),
                      encoding="utf-8")
    monkeypatch.setattr(mod, "LIST", listed)
    return mod, report, listed


def test_every_skip_is_read_and_a_browser_test_the_browser_stage_runs_is_left_out(
        tmp_path, monkeypatch):
    mod, report, _listed = _world(tmp_path, monkeypatch, [])
    skipped, ran = mod.read_report(report)
    assert skipped == SKIPPED
    assert "tests/test_a.py::test_ran" in ran


@pytest.mark.parametrize("how", ["listed", "new", "reason changed", "other system", "no report",
                                 "broken report"])
def test_the_gate_step_passes_only_when_every_skip_is_listed(tmp_path, monkeypatch, capsys, how):
    here, other = sys.platform, "linux" if sys.platform != "linux" else "darwin"
    entries = {(here, *pair) for pair in SKIPPED}
    one = (here, "tests/test_a.py::test_one", "needs a tool")
    if how != "listed":
        entries.discard(one)
    if how == "reason changed":
        entries.add((*one[:2], "another reason"))
    if how == "other system":
        entries.add((other, *one[1:]))
    if how.endswith("report"):
        entries.add(one)
    mod, report, listed = _world(tmp_path, monkeypatch, entries)
    if how == "no report":
        report.unlink()
    if how == "broken report":
        report.write_text("<testsuites>", encoding="utf-8")
    check = _module("check")
    monkeypatch.setattr(check.allowed_skips, "LIST", listed)
    assert check._skips_allowed(report) is (how == "listed")
    out = capsys.readouterr().out
    assert ("Not ready to push" in out) is (how != "listed")
    named = how in ("new", "reason changed", "other system")
    assert ("tests/test_a.py::test_one | needs a tool" in out) is named
    assert ("scripts/allowed_skips.py --write" in out) is named


@pytest.mark.parametrize("has_list", [False, True])
def test_a_system_with_no_list_is_told_how_to_make_one(tmp_path, monkeypatch, capsys, has_list):
    """No full gate has run on Linux, so its first one stops at every skip (docs/DEVELOPERS.md)."""
    entries = {("invented", "tests/test_a.py::test_one", "needs a tool")}
    if has_list:
        entries.add((sys.platform, "tests/test_z.py::test_z", "another tool"))
    _mod, report, listed = _world(tmp_path, monkeypatch, entries)
    check = _module("check")
    monkeypatch.setattr(check.allowed_skips, "LIST", listed)
    assert check._skips_allowed(report) is False
    out = capsys.readouterr().out
    assert (f"has no lines for {sys.platform} yet" in out) is not has_list
    assert ("no full gate has finished there since the list was made" in out) is not has_list
    assert ('"Tests the full gate may skip" in docs/DEVELOPERS.md' in out) is not has_list
    guide = (ROOT / "docs" / "DEVELOPERS.md").read_text(encoding="utf-8")
    assert "### Tests the full gate may skip\n" in guide


def test_the_command_prints_the_difference_and_writes_it_only_when_asked(
        tmp_path, monkeypatch, capsys):
    here = sys.platform
    kept = {(here, *pair) for pair in SKIPPED if "test_two" in pair[0] or "test_e" in pair[0]}
    old = (here, "tests/test_a.py::test_one", "an old reason")
    ran = (here, "tests/test_a.py::test_ran", "needs a tool this machine has")
    other = ("invented", "tests/test_a.py::test_one", "an old reason")
    mod, report, listed = _world(tmp_path, monkeypatch, {*kept, old, ran, other})
    before = listed.read_text(encoding="utf-8")
    assert mod.main([str(report)]) == 1
    out = capsys.readouterr().out
    assert "+ tests/test_a.py::test_one | needs a tool" in out
    assert "- tests/test_a.py::test_one | an old reason" in out
    assert "+ tests/test_c.py | whole file" in out
    assert listed.read_text(encoding="utf-8") == before

    assert mod.main(["--write", str(report)]) == 0
    assert "names tests/allowed_skips.txt and a decision ID" in capsys.readouterr().out
    assert mod.read_list() == {*((here, *pair) for pair in SKIPPED), ran, other}
    assert listed.read_text(encoding="utf-8").startswith("# why\n")
    assert mod.main([str(report)]) == 0


def test_the_list_is_sorted_and_names_only_tests_that_exist():
    mod = _module("allowed_skips")
    lines = [ln for ln in mod.LIST.read_text(encoding="utf-8").splitlines()
             if ln and not ln.startswith("#")]
    assert lines == sorted(set(lines)) and lines
    assert {s for s, _t, _r in mod.read_list()} >= {"darwin", "win32"}
    tests = {test for _system, test, _reason in mod.read_list()}
    files = {test.split("::")[0] for test in tests}
    source = {f: (ROOT / f).read_text(encoding="utf-8") for f in files if (ROOT / f).is_file()}
    assert sorted(files - set(source)) == []
    assert [t for t in sorted(tests - files)
            if f"def {t.split('::')[-1]}(" not in source[t.split("::")[0]]] == []
    # A reason that names a folder of this machine never matches on another one.
    assert [r for _s, _t, r in mod.read_list() if ":\\" in r or "/var/" in r or not r] == []


def test_the_guide_names_every_test_that_only_a_switch_turns_on():
    """The tests no full gate runs, each with its command, are in docs/DEVELOPERS.md: a listed
    skip whose reason names a KESTREL_ switch, and nothing else."""
    guide = (ROOT / "docs" / "DEVELOPERS.md").read_text(encoding="utf-8")
    section = guide.partition("### Tests no full gate runs\n")[2].partition("\n## ")[0]
    rows = [ln.split(" | ") for ln in section.splitlines() if ln.startswith("| `tests/")]
    named = {test.strip("|` "): command for test, command in rows}
    switched = {}
    for _system, test, reason in _module("allowed_skips").read_list():
        if switch := re.search(r"\bset (KESTREL_[A-Z_]+)", reason):
            switched[test] = switch[1]
    assert sorted(named) == sorted(switched) and switched
    assert [t for t, switch in switched.items()
            if f"{switch}=" not in named[t] or t.split("::")[0] not in named[t]] == []
