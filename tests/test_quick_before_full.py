"""The full gate starts only after a quick pass on the same commit, with a clean tree.

Every git test uses a throwaway repository; the gate itself is a stand-in that prints a chosen
last line and returns a chosen code. Nothing here touches the network.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
QUICK = "Quick checks passed; run the full check before pushing."
FAST = "Fast checks passed; run the full check before pushing."
RULE = "RULE quick before full: "
STOPPED = "Not ready to push: the full gate did not start ({n} precondition problem(s) above)."
NO_RECORD = (RULE + "no quick record; run python scripts/check.py --quick (or python "
             "scripts/gate.py quick) on this commit first (a fast or full run does not count)")
KEYS = {"version", "tier", "sha_start", "sha_end", "dirty_start", "dirty_end", "exit",
        "last_line", "passed", "started", "ended", "platform"}


@pytest.fixture(autouse=True)
def _no_caller_worker_settings(monkeypatch):
    """Worker settings exported by the caller do not reach these tests."""
    for name in ("KESTREL_BROWSER_WORKERS", "KESTREL_TEST_WORKERS", "KESTREL_KEEP_GOING"):
        monkeypatch.delenv(name, raising=False)


def _load_check():
    spec = importlib.util.spec_from_file_location("check_quick_before_full",
                                                  ROOT / "scripts" / "check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = _load_check()
PREREQUISITES = check.__dict__.get("prerequisite_problems")

SETTINGS = ("KESTREL_FROZEN_AT", "KESTREL_CLOCK_RATE", "KESTREL_BROWSER_WORKERS")
SETTING_RULE = "RULE full gate settings: "


@pytest.fixture(autouse=True)
def _no_inherited_settings(monkeypatch):
    """A stress run sets the clock settings; each test here sets the ones it asserts on."""
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _prerequisites_met(monkeypatch):
    """Whether this machine has Node and the bundled model is not what these tests are about."""
    monkeypatch.setattr(check, "prerequisite_problems", lambda: [], raising=False)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"touch {name}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "topic")
    _commit(work, ".gitignore", ".gate/\n")
    _commit(work, "a.txt", "one\n")
    return work


class _Gate:
    """Stands in for check.main: prints a last line, returns a code, counts its calls."""

    def __init__(self, line: str = QUICK, code: int = 0, during=None) -> None:
        self.line, self.code, self.during, self.calls = line, code, during, []

    def __call__(self, argv=None) -> int:
        self.calls.append(argv)
        if self.during:
            self.during()
        print("working")
        print(self.line)
        return self.code


def _stub(monkeypatch, **kw) -> _Gate:
    gate = _Gate(**kw)
    monkeypatch.setattr(check, "main", gate)
    return gate


def _record(repo: Path) -> dict:
    return json.loads((repo / ".gate" / "check-quick.json").read_text(encoding="utf-8"))


def _write(repo: Path, **over) -> None:
    """A hand-written passing record for the repository's HEAD, with chosen fields changed."""
    head = _git(repo, "rev-parse", "HEAD")
    record = {"version": 1, "tier": "quick", "sha_start": head, "sha_end": head,
              "dirty_start": [], "dirty_end": [], "exit": 0, "last_line": QUICK, "passed": True,
              "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T00:00:01Z",
              "platform": sys.platform, **over}
    (repo / ".gate").mkdir(exist_ok=True)
    (repo / ".gate" / "check-quick.json").write_text(json.dumps(record), encoding="utf-8")


def _full(repo: Path, monkeypatch, capsys) -> tuple[int, list, list[str]]:
    """Run the full tier: (exit code, calls that started the gate, printed lines)."""
    gate = _stub(monkeypatch)
    capsys.readouterr()
    code = check._cli([], root=repo)
    return code, gate.calls, capsys.readouterr().out.splitlines()


def _stopped(*problems: str) -> tuple[int, list, list[str]]:
    """What _full gives when exactly these problems stop the gate before it starts."""
    return 1, [], [*problems, STOPPED.format(n=len(problems))]


def test_quick_tier_runs_the_security_noqa_guard():
    assert check.QUICK_TESTS == ["tests/test_packaging.py", "tests/test_notices.py",
                                 "tests/test_ruff_security.py"]


def test_quick_cli_writes_a_passing_record(repo, monkeypatch):
    gate = _stub(monkeypatch)
    head = _git(repo, "rev-parse", "HEAD")
    assert check._cli(["--quick"], root=repo) == 0
    assert gate.calls == [["--quick"]]
    record = _record(repo)
    assert set(record) == KEYS
    for key in ("started", "ended"):
        assert datetime.fromisoformat(record.pop(key)).utcoffset().total_seconds() == 0
    assert record == {"version": 1, "tier": "quick", "sha_start": head, "sha_end": head,
                      "dirty_start": [], "dirty_end": [], "exit": 0, "last_line": QUICK,
                      "passed": True, "platform": sys.platform}
    assert [p.name for p in (repo / ".gate").iterdir()] == ["check-quick.json"]


def test_a_failed_quick_overwrites_a_pass(repo, monkeypatch):
    _write(repo)
    _stub(monkeypatch, line="Not ready to push: fix the failure above first.", code=1)
    assert check._cli(["--quick"], root=repo) == 1
    record = _record(repo)
    assert (record["passed"], record["exit"]) == (False, 1)
    assert record["last_line"] == "Not ready to push: fix the failure above first."


def test_a_quick_run_that_crashes_overwrites_a_pass(repo, monkeypatch):
    _write(repo)

    def boom() -> None:
        raise RuntimeError("invented crash")

    _stub(monkeypatch, during=boom)
    real = sys.stdout
    with pytest.raises(RuntimeError):
        check._cli(["--quick"], root=repo)
    assert sys.stdout is real
    assert (_record(repo)["passed"], _record(repo)["exit"]) == (False, 1)


@pytest.mark.parametrize("line, code", [("something else", 0), (QUICK, 1)])
def test_a_quick_record_passes_only_on_the_words_and_exit_zero(repo, monkeypatch, line, code):
    _stub(monkeypatch, line=line, code=code)
    assert check._cli(["--quick"], root=repo) == code
    assert _record(repo)["passed"] is False


def test_a_record_that_cannot_be_written_never_changes_the_exit_code(repo, monkeypatch, capsys):
    (repo / ".gate").write_text("a file where the folder goes\n", encoding="utf-8")
    _stub(monkeypatch)
    assert check._cli(["--quick"], root=repo) == 0
    assert "note: the quick record was not written (" in capsys.readouterr().out


def test_the_record_wrapper_keeps_the_output_safe_for_a_narrow_encoding(repo, monkeypatch):
    """The wrapper hides the real stream from the gate, so the stream is made safe first."""
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))
    _stub(monkeypatch, during=lambda: print("snow ☃", flush=True))
    assert check._cli(["--quick"], root=repo) == 0
    sys.stdout.flush()
    assert b"snow \\u2603" in raw.getvalue()


def test_full_refuses_without_a_quick_record(repo, monkeypatch, capsys):
    assert _full(repo, monkeypatch, capsys) == _stopped(NO_RECORD)


@pytest.mark.parametrize("text", ["", "not json", "[]", '{"version": 2, "tier": "quick"}',
                                  '{"version": 1, "tier": "fast"}'])
def test_full_refuses_a_record_that_is_not_a_quick_record(repo, monkeypatch, capsys, text):
    (repo / ".gate").mkdir()
    (repo / ".gate" / "check-quick.json").write_text(text, encoding="utf-8")
    assert _full(repo, monkeypatch, capsys) == _stopped(NO_RECORD)


def test_full_refuses_a_fast_record_in_place_of_quick(repo, monkeypatch, capsys):
    _stub(monkeypatch, line=FAST)
    assert check._cli(["--fast"], root=repo) == 0
    assert not (repo / ".gate" / "check-quick.json").exists()
    (repo / ".gate").mkdir()
    (repo / ".gate" / "fast.json").write_text(
        json.dumps({"tier": "fast", "passed": True, "sha": _git(repo, "rev-parse", "HEAD")}),
        encoding="utf-8")
    assert _full(repo, monkeypatch, capsys) == _stopped(NO_RECORD)


@pytest.mark.parametrize("flags", [["--stress"], []])
def test_no_other_tier_writes_the_record(repo, monkeypatch, flags):
    _write(repo)
    before = (repo / ".gate" / "check-quick.json").read_bytes()
    _stub(monkeypatch, line="Ready to push.", code=1)
    assert check._cli(flags, root=repo) == 1
    assert (repo / ".gate" / "check-quick.json").read_bytes() == before


def test_full_refuses_a_record_for_another_commit(repo, monkeypatch, capsys):
    _write(repo)
    old = _git(repo, "rev-parse", "HEAD")
    new = _commit(repo, "a.txt", "two\n")
    assert _full(repo, monkeypatch, capsys) == _stopped(
             f"{RULE}the quick run was on {old[:10]}, HEAD is {new[:10]}; run it again on this "
             "commit")


def test_full_refuses_a_record_whose_head_moved(repo, monkeypatch, capsys):
    _stub(monkeypatch, during=lambda: _commit(repo, "a.txt", "two\n"))
    old = _git(repo, "rev-parse", "HEAD")
    assert check._cli(["--quick"], root=repo) == 0
    new = _git(repo, "rev-parse", "HEAD")
    assert _full(repo, monkeypatch, capsys) == _stopped(
             f"{RULE}a commit was made while the quick run ran; run it again",
             f"{RULE}the quick run was on {old[:10]}, HEAD is {new[:10]}; run it again on this "
             "commit")


@pytest.mark.parametrize("when", ["start", "end"])
def test_full_refuses_a_record_from_a_dirty_tree(repo, monkeypatch, capsys, when):
    extra = repo / "new.txt"
    if when == "start":
        extra.write_text("x\n", encoding="utf-8")
        _stub(monkeypatch, during=extra.unlink)
    else:
        _stub(monkeypatch, during=lambda: extra.write_text("x\n", encoding="utf-8"))
    assert check._cli(["--quick"], root=repo) == 0
    extra.unlink(missing_ok=True)
    assert _full(repo, monkeypatch, capsys) == _stopped(
             f"{RULE}the quick run saw uncommitted changes (new.txt); commit and run it again")


def test_full_refuses_when_the_tree_is_dirty_now(repo, monkeypatch, capsys):
    _write(repo)
    for n in range(7):
        (repo / f"n{n}.txt").write_text("x\n", encoding="utf-8")
    assert _full(repo, monkeypatch, capsys) == _stopped(
             f"{RULE}the tree has uncommitted changes (n0.txt, n1.txt, n2.txt, n3.txt, n4.txt); "
             "commit them and run the quick check again")


@pytest.mark.parametrize("over, shown", [
    ({"last_line": "something else"}, "something else"),   # exit 0 with other words
    ({"exit": 1}, QUICK),                                  # the words with exit 1
    ({"passed": False}, QUICK),
])
def test_full_refuses_a_record_that_did_not_pass(repo, monkeypatch, capsys, over, shown):
    _write(repo, **over)
    assert _full(repo, monkeypatch, capsys) == _stopped(
             f"{RULE}the last quick run did not pass (last line: {shown!r})")


def test_full_starts_after_a_matching_quick_record(repo, monkeypatch):
    _stub(monkeypatch)
    assert check._cli(["--quick"], root=repo) == 0
    gate = _stub(monkeypatch, line="Ready to push.")
    assert check._cli([], root=repo) == 0
    assert gate.calls == [[]]


def test_a_tree_without_the_gate_runner_lists_every_changed_path(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(check, "__file__", str(tmp_path / "check.py"))
    assert check._tree_changes(repo) == []
    (repo / "with space.txt").write_text("x\n", encoding="utf-8")
    assert check._tree_changes(repo) == ["with space.txt"]


def test_the_script_entry_goes_through_the_precondition():
    tail = ast.parse((ROOT / "scripts" / "check.py").read_text(encoding="utf-8")).body[-1]
    assert ast.unparse(tail) == ("if __name__ == '__main__':\n    raise SystemExit(_cli())")


def test_the_hook_runs_quick_before_full():
    text = (ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8")
    commands = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    unset = (r"""for name in $(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p'); """
             'do unset "$name"; done')
    uv = "uv run --extra dev python"
    assert commands == [
        unset,
        "refs=",
        "[ -t 0 ] || refs=$(cat)",
        f"{uv} scripts/check.py --quick || exit 1",
        "if [ ! -f scripts/gate.py ] || [ ! -f scripts/push_gated.py ]; then",
        f"  exec {uv} scripts/check.py",
        "fi",
        f"printf '%s\\n' \"$refs\" | {uv} scripts/push_gated.py --hook-full && exit 0",
        "rm -f .gate/full.json",
        f"{uv} scripts/gate.py full && exit 0",
        f"printf '%s\\n' \"$refs\" | {uv} scripts/push_gated.py --hook-debt",
    ]
    assert "git push --no-verify" in text


def test_main_writes_no_record(monkeypatch):
    def forbidden(*_a, **_kw):
        raise AssertionError("check.main wrote a quick record")

    monkeypatch.setattr(check, "_write_quick_record", forbidden, raising=False)
    monkeypatch.setattr(check, "_plan_diff_guards", lambda: ([], {}, []))
    monkeypatch.setattr(check, "_run", lambda *a: True)
    monkeypatch.setattr(check, "_static_gates", lambda: True)
    monkeypatch.setattr(check, "_export_lint", lambda *a: True)
    monkeypatch.setattr(check, "_run_pytest", lambda cmd, **_kw: (True, []))
    monkeypatch.setattr(check.sys, "argv", ["check.py", "--quick"])
    assert check.main() == 0


def test_no_script_calls_check_main():
    calls = [path.name for path in (ROOT / "scripts").glob("*.py")
             for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
             if isinstance(node, ast.Call) and ast.unparse(node.func) == "check.main"]
    assert calls == []


def test_gate_folder_is_ignored():
    assert ".gate/" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("name", SETTINGS)
def test_the_full_gate_does_not_start_with_an_inherited_setting(repo, monkeypatch, capsys, name):
    _write(repo)
    monkeypatch.setenv(name, "1")
    code, calls, lines = _full(repo, monkeypatch, capsys)
    assert (code, calls, len(lines)) == (1, [], 2)
    assert lines[0].startswith(f"{SETTING_RULE}{name} is set")
    assert lines[1] == STOPPED.format(n=1)


@pytest.mark.parametrize("value", ["", "invented-value-4417"])
def test_the_verifier_names_each_inherited_setting_and_not_its_value(value):
    problems = check.inherited_setting_problems(dict.fromkeys(SETTINGS, value))
    assert [p.split(" is set")[0] for p in problems] == [SETTING_RULE + n for n in SETTINGS]
    assert [name for name, p in zip(SETTINGS, problems, strict=True)
            if f"env -u {name}" in p] == list(SETTINGS)
    assert "invented-value-4417" not in "".join(problems)
    assert check.inherited_setting_problems({"KESTREL_DIFF_BASE": "1"}) == []


def test_verify_full_starts_nothing_and_says_so(repo, monkeypatch, capsys):
    _write(repo)
    before = (repo / ".gate" / "check-quick.json").read_bytes()
    gate = _stub(monkeypatch)
    assert check._cli(["--verify-full"], root=repo) == 0
    assert capsys.readouterr().out.splitlines() == ["Full gate may start."]
    assert gate.calls == []
    assert (repo / ".gate" / "check-quick.json").read_bytes() == before
    assert [p.name for p in (repo / ".gate").iterdir()] == ["check-quick.json"]


def test_verify_full_refuses_what_the_full_gate_refuses(repo, monkeypatch, capsys):
    gate = _stub(monkeypatch)
    assert check._cli(["--verify-full"], root=repo) == 1
    assert capsys.readouterr().out.splitlines() == [
        NO_RECORD,
        "Not ready to push: the full gate may not start (1 precondition problem(s) above)."]
    assert gate.calls == []


@pytest.mark.parametrize("tier", ["--quick", "--fast", "--stress"])
def test_verify_full_is_refused_with_a_tier(repo, monkeypatch, capsys, tier):
    gate = _stub(monkeypatch)
    with pytest.raises(SystemExit) as stopped:
        check._cli(["--verify-full", tier], root=repo)
    assert (stopped.value.code, gate.calls) == (2, [])
    assert "--verify-full takes no tier" in capsys.readouterr().err


NODE_PROBLEM = ("RULE full gate prerequisites: Node.js is not on PATH, so the script tests would "
                "be skipped; install it from https://nodejs.org and launch again")
MODEL_PROBLEM = ("RULE full gate prerequisites: the bundled embedding model is missing "
                 "(model.onnx), so its offline test would be skipped; run uv run python "
                 "scripts/fetch_embed_model.py and launch again")


@pytest.mark.parametrize("node, missing, problems", [
    ("node", [], []),
    (None, [], [NODE_PROBLEM]),
    ("node", ["model.onnx"], [MODEL_PROBLEM]),
    (None, ["model.onnx"], [NODE_PROBLEM, MODEL_PROBLEM]),
])
def test_each_missing_prerequisite_is_named_with_its_fix(monkeypatch, node, missing, problems):
    monkeypatch.setattr(check.shutil, "which", lambda name: node)
    monkeypatch.setattr(check, "_missing_model_files", lambda: missing)
    assert PREREQUISITES() == problems


def test_the_full_gate_does_not_start_without_a_prerequisite(repo, monkeypatch, capsys):
    _write(repo)
    monkeypatch.setattr(check, "prerequisite_problems", lambda: [NODE_PROBLEM])
    assert _full(repo, monkeypatch, capsys) == _stopped(NODE_PROBLEM)


def test_quick_does_not_ask_for_the_prerequisites(repo, monkeypatch):
    monkeypatch.setattr(check, "prerequisite_problems", lambda: pytest.fail("asked"))
    _stub(monkeypatch)
    assert check._cli(["--quick"], root=repo) == 0
