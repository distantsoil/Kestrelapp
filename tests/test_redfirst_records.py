"""Signed red-first records and the retry-once rule (scripts/redfirst_sign.py and
scripts/test_floor.py; D-GATE-997 to D-GATE-999).

A record may only save time: a forged, stale, other-machine or failed record means the commit
is run again, and a retry may turn a conviction into "not proven" but never into a pass. Every
test uses a scratch repository and a key file under the temporary folder; nothing here reads or
writes the machine key, and nothing leaves the temporary folder.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tf = _load("test_floor")
rs = _load("redfirst_sign")

ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_AUTHOR_DATE": "2027-01-04T12:00:00Z",  # after NEW_RULE_START, whatever the clock
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env={**os.environ, **ENV},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


@pytest.fixture
def toy(tmp_path):
    repo = tmp_path / "toy"
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text(".gate/\n", encoding="utf-8")
    (repo / "INSTRUCTIONS.md").write_text("private\n", encoding="utf-8")  # a private tree
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests" / "test_old.py").write_text("def test_old():\n    assert 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "chore: start")
    return repo


@pytest.fixture
def store(toy, tmp_path):
    return rs.Store(toy, tmp_path / "keys" / "gate.key")


def _fix(toy: Path, body: str = "assert add(1, 2) == 3", name: str = "test_calc.py") -> str:
    """A fix: commit that repairs add() and adds a test; returns the base before it."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / name).write_text(
        f"from calc import add\n\n\ndef test_add():\n    {body}\n", encoding="utf-8"
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    return base


def _facts(store, toy: Path, sha: str | None = None):
    sha = sha or _git(toy, "rev-parse", "HEAD")
    return store.facts(
        sha, ["tests/test_calc.py"], list(tf.RED_FIRST_PYTEST_ARGS), tf.red_first_env(None)
    )


def _record(facts, verdict: str = "ok") -> dict:
    return {
        "v": rs.RECORD_VERSION,
        "origin": getattr(facts, "origin", ""),
        "logic": facts.logic,
        "sha": facts.sha,
        "parent": facts.parent,
        "tests": facts.tests,
        "argv": facts.argv,
        "env": facts.env,
        "verdict": verdict,
        "reason": "",
        "attempts": [],
        "seconds": 1.0,
    }


def _cache(toy: Path, sha: str) -> Path:
    return toy / ".gate" / "redfirst" / f"{sha}.json"


# ---- 1 to 5: a record is proof only when it verifies against facts derived now ------------------


def test_a_saved_ok_record_is_proof_for_exactly_its_facts(toy, store):
    _fix(toy)
    facts = _facts(store, toy)
    assert store.save(_record(facts)) == []
    record, refused = store.lookup(facts)
    assert record is not None and refused == []
    assert record["sha"] == facts.sha
    # Kept twice: the cache file and a git note on the commit.
    assert _cache(toy, facts.sha).is_file()
    note = json.loads(_git(toy, "notes", f"--ref={rs.NOTES_REF}", "show", facts.sha))
    assert note == json.loads(_cache(toy, facts.sha).read_text(encoding="utf-8"))


def test_a_record_edited_by_one_byte_is_refused_by_its_signature(toy, store):
    _fix(toy)
    facts = _facts(store, toy)
    store.save(_record(facts, verdict="failed"))
    _git(toy, "notes", f"--ref={rs.NOTES_REF}", "remove", facts.sha)
    path = _cache(toy, facts.sha)
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace('"failed"', '"ok"'), encoding="utf-8")  # the forger's edit
    assert store.lookup(facts) == (None, ["signature"])
    assert rs.refusals(json.loads(path.read_text(encoding="utf-8")), facts, store.key()) == [
        "signature"
    ]


def test_a_record_for_an_amended_commit_is_refused_and_the_commit_runs_again(toy, store):
    base = _fix(toy)
    old = _facts(store, toy)
    store.save(_record(old))
    _git(toy, "commit", "-q", "--amend", "-m", "fix: add subtracted (amended)")
    new = _facts(store, toy)
    assert new.sha != old.sha
    # The old record copied to the new name still names the old commit and parent facts.
    _cache(toy, new.sha).write_text(
        _cache(toy, old.sha).read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert store.lookup(new) == (None, ["commit"])
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert result.records == {"verified": 0, "recomputed": 1, "refused": 1}
    assert [e["verdict"] for e in result.checked] == ["ok"]
    assert "source" not in result.checked[0]  # it ran; no record stood in for it


def test_a_record_whose_test_blob_changed_is_refused(toy, store):
    _fix(toy)
    facts = _facts(store, toy)
    stale = _record(facts)
    stale["tests"] = {"tests/test_calc.py": "0" * 40}
    store.save(stale)
    assert store.lookup(facts) == (None, ["tests"])


def test_a_record_signed_under_an_older_logic_version_is_refused(toy, store, monkeypatch):
    _fix(toy)
    store.save(_record(_facts(store, toy)))
    monkeypatch.setattr(rs, "RED_FIRST_LOGIC_VERSION", rs.RED_FIRST_LOGIC_VERSION + 1)
    assert store.lookup(_facts(store, toy)) == (None, ["logic"])


def test_a_record_signed_by_another_key_is_refused(toy, store, tmp_path):
    _fix(toy)
    facts = _facts(store, toy)
    rs.Store(toy, tmp_path / "other" / "gate.key").save(_record(facts))
    assert store.lookup(facts) == (None, ["signature"])


@pytest.mark.parametrize(
    "field, value, why",
    [
        ("argv", ["-m", "pytest"], "command"),
        ("env", {"python": "elsewhere"}, "environment"),
        ("parent", "1" * 40, "parent"),
        ("v", 0, "version"),
    ],
)
def test_a_record_that_differs_in_any_signed_fact_is_refused(toy, store, field, value, why):
    _fix(toy)
    facts = _facts(store, toy)
    record = _record(facts)
    record[field] = value
    store.save(record)
    assert store.lookup(facts) == (None, [why])


def test_a_valid_record_past_the_size_cap_is_refused_unread(toy, store):
    _fix(toy)
    facts = _facts(store, toy)
    store.save(_record(facts))
    _git(toy, "notes", f"--ref={rs.NOTES_REF}", "remove", facts.sha)
    path = _cache(toy, facts.sha)
    padded = path.read_text(encoding="utf-8") + " " * rs.MAX_RECORD_BYTES  # still valid JSON
    path.write_text(padded, encoding="utf-8")
    assert store.lookup(facts) == (None, ["unreadable"])


def test_a_valid_note_past_the_size_cap_is_refused_unread(toy, store, tmp_path):
    _fix(toy)
    facts = _facts(store, toy)
    store.save(_record(facts))
    path = _cache(toy, facts.sha)
    padded = tmp_path / "padded.json"
    # Leading spaces: git notes strips trailing whitespace, and JSON allows both.
    padded.write_text(
        " " * rs.MAX_RECORD_BYTES + path.read_text(encoding="utf-8"), encoding="utf-8"
    )
    path.unlink()
    _git(toy, "notes", f"--ref={rs.NOTES_REF}", "add", "-f", "-F", str(padded), facts.sha)
    assert store.lookup(facts) == (None, ["unreadable"])


@pytest.mark.parametrize(
    "content",
    ["not json", "[1, 2]", "{}", "\u00e9\n\x00"],
    ids=["text", "list", "unsigned", "control"],
)
def test_an_unreadable_cache_file_is_refused_with_a_fixed_reason(toy, store, content):
    _fix(toy)
    facts = _facts(store, toy)
    path = _cache(toy, facts.sha)
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert store.lookup(facts) == (None, ["unreadable"])


# ---- 6 and 7: a missing or not-ok record is never a pass ---------------------------------------


def test_a_missing_record_runs_the_commit_and_a_failure_still_fails(toy, store):
    base = _fix(toy, body="assert add")  # passes on the parent: no proof
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert result.records == {"verified": 0, "recomputed": 1, "refused": 0}
    assert len(result.problems) == 1 and "PASSES on the parent" in result.problems[0]
    # Its failed record is kept, and a failed record is never proof: the next run runs it again.
    sha = _git(toy, "rev-parse", "HEAD")
    kept = json.loads(_cache(toy, sha).read_text(encoding="utf-8"))
    assert kept["verdict"] == "failed" and len(kept["attempts"]) == 2
    again = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert again.records == {"verified": 0, "recomputed": 1, "refused": 1}
    assert len(again.problems) == 1


@pytest.mark.parametrize("verdict", ["failed", "not_proven"])
def test_a_record_whose_verdict_is_not_ok_is_never_proof(toy, store, verdict):
    _fix(toy)
    facts = _facts(store, toy)
    store.save(_record(facts, verdict=verdict))
    assert store.lookup(facts) == (None, ["verdict"])


def test_a_waiver_never_excuses_a_convicted_commit_even_with_records(toy, store):
    base = _fix(toy, body="assert add")
    sha = _git(toy, "rev-parse", "HEAD")
    (toy / "the private decision log").write_text("D-TOY-1 (invented) ok\n", encoding="utf-8")
    waivers = toy / "docs" / "handoff" / "red-first-waivers.toml"
    waivers.parent.mkdir(parents=True)
    waivers.write_text(
        f'[[waiver]]\ncommit = "{sha[:12]}"\ndecision = "D-TOY-1"\nreason = "invented"\n',
        encoding="utf-8",
    )
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert result.waived == []
    assert len(result.problems) == 1 and sha[:10] in result.problems[0]


def test_a_second_gate_run_trusts_the_first_runs_record_and_runs_nothing(toy, store, monkeypatch):
    base = _fix(toy)
    first = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert first.problems == [] and first.records["recomputed"] == 1

    def no_run(*_a, **_k):
        raise AssertionError("a verified commit was run again")

    monkeypatch.setattr(tf, "_pytest", no_run)
    second = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert second.problems == []
    assert second.records == {"verified": 1, "recomputed": 0, "refused": 0}
    assert [(e["verdict"], e["source"]) for e in second.checked] == [("ok", "record")]
    assert second.record("x")["records"] == second.records


def test_without_a_store_no_record_is_read_or_written(toy, monkeypatch):
    base = _fix(toy)
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    assert result.problems == [] and not (toy / ".gate").exists()
    assert result.records == {"verified": 0, "recomputed": 0, "refused": 0}


# ---- 8 to 12: retry once before convicting (D-GATE-998, the D-REL-64 follow-up) ----------------


def _scripted(monkeypatch, runs: list[tuple[int, dict[str, str]]]) -> list[list[str] | None]:
    """Stand in for pytest: each call returns the next (exit, {test: outcome}); returns the ids
    each call was given."""
    calls: list[list[str] | None] = []

    def fake(worktree, files, *, ids=None, browser_path=None):
        calls.append(ids)
        code, tests = runs[len(calls) - 1]
        return code, tf.RunOutcome({k: (v, "") for k, v in tests.items()})

    monkeypatch.setattr(tf, "_pytest", fake)
    return calls


T = "tests/test_calc.py::test_add"


def _commit_check(toy, tmp_path) -> tuple[str | None, list[dict]]:
    sha = _git(toy, "rev-parse", "HEAD")
    attempts: list[dict] = []
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    reason = tf.red_first_commit(sha, ["tests/test_calc.py"], scratch, toy, attempts)
    return reason, attempts


def test_a_failure_on_the_fix_that_passes_on_the_retry_is_not_proven_never_ok(
    toy, tmp_path, monkeypatch
):
    _fix(toy)
    calls = _scripted(
        monkeypatch,
        [(1, {T: "failed"}), (1, {T: "failed"}), (1, {T: "failed"}), (0, {T: "passed"})],
    )
    reason, attempts = _commit_check(toy, tmp_path)
    assert isinstance(reason, tf.NotProven), reason
    assert "disagree" in reason
    assert len(calls) == 4
    assert [a["verdict"] for a in attempts] == ["failed", "ok"]


def test_two_identical_convictions_still_convict(toy, tmp_path, monkeypatch):
    _fix(toy)
    _scripted(monkeypatch, [(1, {T: "failed"}), (1, {T: "failed"})] * 2)
    reason, attempts = _commit_check(toy, tmp_path)
    assert isinstance(reason, tf.FailsOnFix) and not isinstance(reason, tf.NotProven)
    assert [a["kind"] for a in attempts] == ["fails_on_fix", "fails_on_fix"]


def test_two_different_convictions_are_not_proven(toy, tmp_path, monkeypatch):
    _fix(toy)
    _scripted(monkeypatch, [(1, {T: "failed"}), (1, {T: "failed"}), (0, {T: "passed"})])
    reason, attempts = _commit_check(toy, tmp_path)
    assert isinstance(reason, tf.NotProven)
    assert [a["kind"] for a in attempts] == ["fails_on_fix", "passes_on_parent"]


def test_an_ok_on_the_first_attempt_runs_no_retry(toy, tmp_path, monkeypatch):
    _fix(toy)
    calls = _scripted(monkeypatch, [(1, {T: "failed"}), (0, {T: "passed"})])
    reason, attempts = _commit_check(toy, tmp_path)
    assert reason is None and len(calls) == 2 and len(attempts) == 1


def test_a_skip_is_not_retried(toy, tmp_path, monkeypatch):
    _fix(toy)
    calls = _scripted(monkeypatch, [(0, {T: "skipped"})])
    reason, attempts = _commit_check(toy, tmp_path)
    assert isinstance(reason, tf.NotProven) and len(calls) == 1 and len(attempts) == 1


def test_a_status_that_is_not_a_test_failure_is_not_retried(toy, tmp_path, monkeypatch):
    _fix(toy)
    calls = _scripted(monkeypatch, [(3, {})])
    reason, _attempts = _commit_check(toy, tmp_path)
    assert "status 3" in reason and not isinstance(reason, tf.Conviction) and len(calls) == 1


def test_the_problem_names_the_tests_that_fail_on_the_fix_commit():
    parent = tf.RunOutcome({T: ("failed", ""), "tests/test_calc.py::test_b": ("failed", "")})
    fix = tf.RunOutcome({T: ("passed", ""), "tests/test_calc.py::test_b": ("failed", "")})
    reason = tf.red_first_verdict(1, 1, parent, fix)
    assert "failing on the fix commit: tests/test_calc.py::test_b)" in reason
    assert T + "," not in reason
    assert "left no per-test record" in tf.red_first_verdict(1, 1, parent, None)


def test_a_retried_conviction_reaches_the_gate_as_not_checked_and_waivable(toy, store, monkeypatch):
    base = _fix(toy)
    sha = _git(toy, "rev-parse", "HEAD")
    _scripted(
        monkeypatch,
        [(1, {T: "failed"}), (1, {T: "failed"}), (1, {T: "failed"}), (0, {T: "passed"})],
    )
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert result.checked == [] and [e["sha"] for e in result.unchecked] == [sha]
    assert len(result.problems) == 1 and "NOT proven" in result.problems[0]
    kept = json.loads(_cache(toy, sha).read_text(encoding="utf-8"))
    assert kept["verdict"] == "not_proven"


# ---- read paths write nothing; the hook ---------------------------------------------------------


def _snapshot(toy: Path) -> tuple:
    refs = _git(toy, "for-each-ref", "--format=%(refname) %(objectname)")
    index = (toy / ".git" / "index").stat().st_mtime_ns
    status = _git(toy, "--no-optional-locks", "status", "--porcelain", "--ignored")
    return status, refs, index


def test_verify_reads_only(toy, tmp_path, monkeypatch, capsys):
    base = _fix(toy)
    key = tmp_path / "keys" / "gate.key"
    monkeypatch.setattr(rs, "KEY_FILE", key)
    before = _snapshot(toy)
    assert rs.main(["verify", "--base", base], repo=toy) == 0
    assert "0 of 1 fix commit(s) proved" in capsys.readouterr().out
    assert _snapshot(toy) == before
    assert not key.exists() and not (toy / ".gate").exists()


def test_the_hook_is_off_unless_the_clone_turns_it_on(toy):
    _fix(toy)
    assert rs.hook_wanted(toy) is None
    _git(toy, "config", rs.HOOK_SETTING, "true")
    assert rs.hook_wanted(toy) == _git(toy, "rev-parse", "HEAD")


def test_a_commit_proven_by_tests_it_names_has_a_record_to_make_and_verify(
    toy, tmp_path, monkeypatch, capsys
):
    """Named tests keep a record too (D-GATE-29009), so the hook and verify count the commit."""
    monkeypatch.setattr(rs, "KEY_FILE", tmp_path / "keys" / "gate.key")
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(toy, "commit", "-aqm", "fix: add\n\nRed-test: tests/test_old.py::test_old")
    _git(toy, "config", rs.HOOK_SETTING, "true")
    assert rs.hook_wanted(toy) == _git(toy, "rev-parse", "HEAD")
    assert rs.main(["verify", "--base", base], repo=toy) == 0
    assert "0 of 1 fix commit(s) proved" in capsys.readouterr().out


def test_the_hook_never_starts_a_browser_precheck(toy):
    _fix(toy, name="test_calc_browser.py")
    _git(toy, "config", rs.HOOK_SETTING, "true")
    assert rs.hook_wanted(toy) is None
    assert rs.hook(toy) == 0 and not (toy / ".gate").exists()


def test_the_hook_runs_one_precheck_at_a_time(toy, monkeypatch):
    _fix(toy)
    _git(toy, "config", rs.HOOK_SETTING, "true")
    held = rs._hook_lock(toy)
    assert held is not None
    assert rs._hook_lock(toy) is None  # this process is alive: the second is refused
    ran: list[str] = []
    monkeypatch.setattr(rs, "precheck", lambda *a, **k: ran.append("ran") or 0)
    assert rs.hook(toy) == 0 and ran == []
    # A dead owner's lock is taken over, and released after.
    (held / tf.RED_FIRST_OWNER).write_text(str(2**22 + 12345), encoding="utf-8")
    assert rs.hook(toy) == 0 and ran == ["ran"]
    assert not held.exists()


def test_the_hook_proves_the_new_commit_and_keeps_its_record(toy, tmp_path, monkeypatch):
    _fix(toy)
    sha = _git(toy, "rev-parse", "HEAD")
    monkeypatch.setattr(rs, "KEY_FILE", tmp_path / "keys" / "gate.key")
    _git(toy, "config", rs.HOOK_SETTING, "true")
    assert rs.hook(toy) == 0
    kept = json.loads(_cache(toy, sha).read_text(encoding="utf-8"))
    assert kept["verdict"] == "ok" and kept["sha"] == sha
    assert "1 run now" in (toy / ".gate" / "redfirst" / rs.HOOK_LOG).read_text(encoding="utf-8")


def test_the_signer_itself_never_pushes():
    """Records leave the clone only beside a private branch, through scripts/push_gated.py."""
    source = (ROOT / "scripts" / "redfirst_sign.py").read_text(encoding="utf-8")
    assert '"push"' not in source
    hook = (ROOT / ".githooks" / "post-commit").read_text(encoding="utf-8")
    assert " push" not in hook and "kestrel.redfirstPrecheck" in hook


def test_a_precheck_never_changes_the_gates_browser_switch(toy, tmp_path, monkeypatch):
    """A precheck without --browser once set test_floor.RED_FIRST_CHECK_BROWSER to False for the
    whole process, so a later red-first run there skipped every browser commit."""
    _fix(toy)
    monkeypatch.setattr(rs, "KEY_FILE", tmp_path / "keys" / "gate.key")
    before = tf.RED_FIRST_CHECK_BROWSER
    assert rs.precheck(toy, "HEAD^", browser=False, only=None, log=lambda _l: None) == 0
    assert tf.RED_FIRST_CHECK_BROWSER is before is True


def test_a_precheck_without_browser_leaves_a_browser_commit_unrun(toy, tmp_path, monkeypatch):
    _fix(toy, name="test_calc_browser.py")
    monkeypatch.setattr(rs, "KEY_FILE", tmp_path / "keys" / "gate.key")
    lines: list[str] = []
    assert rs.precheck(toy, "HEAD^", browser=False, only=None, log=lines.append) == 1
    assert any("browser commits are switched off" in line for line in lines)
    assert not (toy / ".gate" / "redfirst").exists()


# ---- review round 1 (Codex): replay, ambient pytest settings, signature shape, key mode ---------


def test_a_record_replayed_into_a_repository_of_another_origin_is_refused(toy, store):
    base = _fix(toy)
    _git(toy, "remote", "add", "origin", "https://example.invalid/one.git")
    facts = _facts(store, toy)
    store.save(_record(facts))
    _git(toy, "remote", "set-url", "origin", "https://example.invalid/two.git")
    assert store.lookup(_facts(store, toy)) == (None, ["origin"])
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert result.records == {"verified": 0, "recomputed": 1, "refused": 1}


def test_a_record_made_under_another_passed_through_variable_is_refused(toy, store, monkeypatch):
    """Review round 3: the digest covers exactly the environment the run receives, so a
    machine fact the run is given (TZ is passed through) refuses a record made under another."""
    _fix(toy)
    monkeypatch.setenv("TZ", "UTC")
    store.save(_record(_facts(store, toy)))
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    assert store.lookup(_facts(store, toy)) == (None, ["environment"])


def test_a_pytest_setting_in_the_gates_environment_never_reaches_the_run(monkeypatch):
    """PYTEST_DISABLE_PLUGIN_AUTOLOAD and the like are not on the allowlist: the run never sees
    them, so they cannot change a verdict the record does not bind."""
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("LANG", "xx_XX.probe")
    env = tf.red_first_child_env(None, live=False)
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in env
    assert env["LANG"] == "C.UTF-8"


def test_the_gates_own_run_id_does_not_make_a_record_stale(toy, store, monkeypatch):
    _fix(toy)
    monkeypatch.setenv("KESTREL_GATE_RUN_ID", "first-run")
    store.save(_record(_facts(store, toy)))
    monkeypatch.setenv("KESTREL_GATE_RUN_ID", "second-run")
    record, refused = store.lookup(_facts(store, toy))
    assert record is not None and refused == []


@pytest.mark.parametrize(
    "sig", ["é" * 64, "A" * 64, "0" * 63, ""], ids=["unicode", "upper", "short", "empty"]
)
def test_a_signature_of_the_wrong_shape_is_refused_and_the_commit_recomputed(toy, store, sig):
    base = _fix(toy)
    facts = _facts(store, toy)
    store.save(_record(facts))
    _git(toy, "notes", f"--ref={rs.NOTES_REF}", "remove", facts.sha)
    path = _cache(toy, facts.sha)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["sig"] = sig
    path.write_text(json.dumps(record), encoding="utf-8")
    assert store.lookup(facts) == (None, ["signature"])
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert result.records == {"verified": 0, "recomputed": 1, "refused": 1}
    assert result.problems == []


# What a key file with mode 0644 does, keyed on the module's own platform switch
# (rs.KEY_MODE_CHECK): POSIX modes refuse it and nothing is used or kept; on Windows a mode says
# nothing about the ACL (chmod 0o644 changes nothing on NTFS), the check is off by design and
# the key is used: the documented gap (D-GATE-997 amendment, review round 1). Fields: (a record
# stands, refusals), key note prefix, (verified, recomputed), a note line logged, save result.
WIDE_KEY_OUTCOME = {
    True: (
        (False, ["signature"]),
        "the red-first key file is readable or writable by others",
        (0, 1),
        True,
        ["no commit or no key"],
    ),
    False: ((True, []), "", (1, 0), False, []),
}


def test_a_key_readable_by_others_is_refused_and_no_record_is_used_or_kept(toy, tmp_path):
    base = _fix(toy)
    key = tmp_path / "keys" / "gate.key"
    good = rs.Store(toy, key)
    good.save(_record(_facts(good, toy)))
    key.chmod(0o644)
    wide = rs.Store(toy, key)
    record, refused = wide.lookup(_facts(wide, toy))
    note = wide.key_note
    lines: list[str] = []
    result = tf.red_first_run(base, log=lines.append, repo=toy, workers=1, records=wide)
    observed = (
        (record is not None, refused),
        note[: len(WIDE_KEY_OUTCOME[True][1])],
        (result.records["verified"], result.records["recomputed"]),
        any("readable or writable by others" in line for line in lines),
        wide.save(_record(_facts(wide, toy))),
    )
    assert observed == WIDE_KEY_OUTCOME[rs.KEY_MODE_CHECK]
    # The Windows row is the documented gap, not an accident: the module says the check is POSIX
    # only, and it is off exactly where POSIX modes do not exist.
    assert "POSIX only" in (rs.key_mode_problem.__doc__ or "")
    assert rs.KEY_MODE_CHECK is (os.name != "nt")


def test_the_key_mode_is_checked_wherever_posix_modes_exist():
    """On Windows a file mode says nothing about its ACL, so the check is off there; the key
    lives in the user's profile and the threat model is accidents (D-PROC-12)."""
    assert rs.KEY_MODE_CHECK is (os.name != "nt")


def test_the_hook_drops_the_git_variables_git_exports_to_hooks(toy, tmp_path, monkeypatch):
    """Git runs a hook with GIT_INDEX_FILE and the like set; the gate never has them, and the
    worktrees the run makes would use the hook's index. The hook drops them first."""
    _fix(toy)
    sha = _git(toy, "rev-parse", "HEAD")
    monkeypatch.setattr(rs, "KEY_FILE", tmp_path / "keys" / "gate.key")
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)  # restored after the test
    _git(toy, "config", rs.HOOK_SETTING, "true")
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "hook-index"))
    assert rs.hook(toy) == 0
    assert "GIT_INDEX_FILE" not in os.environ
    kept = json.loads(_cache(toy, sha).read_text(encoding="utf-8"))
    assert kept["verdict"] == "ok"


def test_a_variable_left_out_of_the_digest_never_reaches_the_run(toy, store, monkeypatch):
    """Grok round 2: the gate's run id was left out of the environment digest but still passed
    to the red-first pytest run, so a test could depend on it while a record made under one run
    id stood under another. Every variable the digest leaves out is removed from the run."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "import os\n\nfrom calc import add\n\n"
        f"SEEN = {{n: os.environ.get(n) for n in {sorted(rs.AMBIENT_SKIP)!r}}}\n\n\n"
        "def test_add():\n    assert add(1, 2) == 3\n"
        "    assert SEEN == dict.fromkeys(SEEN)\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    for name in rs.AMBIENT_SKIP:
        monkeypatch.setenv(name, "magic")
    result = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    assert result.problems == [], result.problems
    assert [e["verdict"] for e in result.checked] == ["ok"]


# ---- review round 3: the digest covers exactly the environment the run receives ---------------


def _lang_fix(toy: Path) -> str:
    """A fix: commit whose new test fails when the run sees LANG=probe-b (the reviewer's probe)."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (toy / "tests" / "test_calc.py").write_text(
        "import os\n\nfrom calc import add\n\n\n"
        "def test_add():\n    assert add(1, 2) == 3\n"
        "    assert os.environ.get('LANG') != 'probe-b'\n",
        encoding="utf-8",
    )
    _git(toy, "add", "-A")
    _git(toy, "commit", "-q", "-m", "fix: add subtracted")
    return base


def test_a_cached_verdict_matches_a_fresh_run_when_an_ambient_variable_changes(
    toy, store, monkeypatch
):
    base = _lang_fix(toy)
    monkeypatch.setenv("LANG", "probe-a")
    first = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    monkeypatch.setenv("LANG", "probe-b")
    cached = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1, records=store)
    fresh = tf.red_first_run(base, log=lambda _l: None, repo=toy, workers=1)
    verdicts = [[e["verdict"] for e in r.checked] for r in (first, cached, fresh)]
    assert verdicts == [["ok"], ["ok"], ["ok"]], verdicts
    assert [r.problems for r in (first, cached, fresh)] == [[], [], []]


def test_the_run_receives_exactly_the_environment_the_record_digests(toy, monkeypatch):
    _fix(toy)
    sha = _git(toy, "rev-parse", "HEAD")
    monkeypatch.setenv("SOME_UNLISTED_VARIABLE", "never passed on")
    seen: list[tuple[dict, str]] = []
    real_run = tf.subprocess.run

    def record(cmd, *args, **kwargs):
        if list(cmd[1:3]) == ["-m", "pytest"]:
            seen.append((dict(kwargs["env"]), str(kwargs["cwd"])))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tf.subprocess, "run", record)
    scratch = toy.parent / "scratch"
    scratch.mkdir()
    assert tf.red_first_commit(sha, ["tests/test_calc.py"], scratch, toy) is None
    template = tf.red_first_child_env(None, live=False)
    assert len(seen) == 2  # the parent run and the fix run
    for env, cwd in seen:
        assert tf.normalized_child_env(env, cwd) == template
        assert "SOME_UNLISTED_VARIABLE" not in env
    assert tf.red_first_env(None)["child"] == rs.child_digest(template)


def test_the_runs_home_and_temporary_folders_are_its_own(toy, monkeypatch):
    _fix(toy)
    sha = _git(toy, "rev-parse", "HEAD")
    seen: list[dict] = []
    real_run = tf.subprocess.run

    def record(cmd, *args, **kwargs):
        if list(cmd[1:3]) == ["-m", "pytest"]:
            seen.append(dict(kwargs["env"]))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tf.subprocess, "run", record)
    scratch = toy.parent / "scratch"
    scratch.mkdir()
    tf.red_first_commit(sha, ["tests/test_calc.py"], scratch, toy)
    assert seen
    for env in seen:
        work = env["PYTHONPATH"].split(os.pathsep)[1]
        assert env["HOME"] == os.path.join(work, "home")
        assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == os.path.join(work, "tmp")
        assert env["HOME"] != os.path.expanduser("~")
        assert not Path(work).exists()  # removed after the run


def test_the_runs_path_finds_powershell_where_the_gate_found_it(monkeypatch, tmp_path):
    """A Windows test that runs PowerShell 7 asks `shutil.which("pwsh")`; the run's rebuilt PATH
    held only Python, git and the system folders, so 0a0fd341's signing tests failed on its
    parent and on the fix alike and red-first read that as fails_on_fix (D-GATE-1012)."""
    shell_dir = tmp_path / "Invented Shell 7"
    found = {"git": None, "pwsh": str(shell_dir / "pwsh.exe")}
    monkeypatch.setattr(tf.shutil, "which", lambda name, *a, **k: found.get(name))
    assert str(shell_dir) in tf._scrubbed_path().split(os.pathsep)


def test_the_runs_path_on_windows_keeps_windows_powershell(monkeypatch, tmp_path):
    """Windows PowerShell 5.1 lives under System32, not in System32 itself (D-GATE-1012)."""
    root = str(tmp_path / "InventedWindows")
    monkeypatch.setenv("SYSTEMROOT", root)
    monkeypatch.setattr(tf.shutil, "which", lambda name, *a, **k: None)
    dirs = tf._scrubbed_path(nt=True).split(os.pathsep)
    assert os.path.join(root, "System32", "WindowsPowerShell", "v1.0") in dirs
    assert os.path.join(root, "System32") in dirs


# ---- records of tests a commit names (D-GATE-29009) ---------------------------------------------

_CASES = (
    "import pytest\nfrom calc import add\n\n\n"
    "@pytest.mark.parametrize(\"n\", [1, 2])\ndef test_add(n):\n    assert add(1, n) == 1 + n\n"
)


def _named_fix(toy: Path) -> tuple[str, str, str]:
    """A red test commit, then a fix that names it: (the base, the red commit, the fix)."""
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "tests" / "test_calc.py").write_text(_CASES, encoding="utf-8")
    (toy / "tests" / "helper.py").write_text("X = 1\n", encoding="utf-8")  # so it is judged
    _git(toy, "add", "-A")
    _git(toy, "commit", "-qm", "test: red")
    red = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(toy, "commit", "-qam", "fix: add\n\nRed-test: tests/test_calc.py::test_add")
    return base, red, _git(toy, "rev-parse", "HEAD")


def _run(toy, store, base, only=None):
    return tf.red_first_run(
        base, log=lambda _line: None, repo=toy, records=store, workers=1, only=only
    )


def test_a_second_run_reuses_the_record_of_named_tests_and_never_a_red_commits(toy, store):
    base, red, fix = _named_fix(toy)
    first = _run(toy, store, base)
    assert first.problems == [] and first.records["verified"] == 0
    assert _cache(toy, fix).is_file() and not _cache(toy, red).exists()
    again = _run(toy, store, base)
    assert again.problems == []
    entries = {e["sha"]: e for e in again.checked}
    assert entries[fix]["source"] == "record" and entries[fix]["proof"] == "named tests"
    assert entries[fix]["named"] == ["tests/test_calc.py::test_add"]
    assert "source" not in entries[red] and entries[red]["proof"] == "red commit"
    assert again.records == {"verified": 1, "recomputed": 1, "refused": 0}


def test_a_correction_made_later_is_not_covered_by_the_earlier_record(toy, store):
    base, _red, fix = _named_fix(toy)
    _run(toy, store, base, only={fix})
    (toy / "notes.md").write_text("n\n", encoding="utf-8")
    _git(toy, "add", "-A")
    case = "tests/test_calc.py::test_add[2]"
    _git(toy, "commit", "-qm", f"docs: note\n\nRed-test-correction: {fix[:12]} {case}")
    result = _run(toy, store, base, only={fix})
    assert result.records == {"verified": 0, "recomputed": 1, "refused": 1}
    assert result.problems == [] and result.checked[0]["named"] == [case]
    assert _run(toy, store, base, only={fix}).records["verified"] == 1


@pytest.mark.parametrize(
    "key, value, reason",
    [
        ("sha", "a" * 40, "commit"),
        ("parent", "b" * 40, "parent"),
        ("named", ["tests/test_calc.py::test_add[1]"], "named tests"),
        ("named", [], "named tests"),
        ("corrections", ["tests/test_calc.py::test_add[1]"], "corrections"),
        ("tests", {"tests/test_calc.py": "c" * 40}, "tests"),
        ("logic", "1:other", "logic"),
        ("env", {"python": "other"}, "environment"),
    ],
)
def test_a_record_of_named_tests_that_differs_on_one_key_is_ignored(
    toy, store, key, value, reason
):
    base, _red, fix = _named_fix(toy)
    _run(toy, store, base, only={fix})
    kept = json.loads(_cache(toy, fix).read_text(encoding="utf-8"))
    assert kept["verdict"] == "ok" and kept["named"] == ["tests/test_calc.py::test_add"]
    store.save({**kept, key: value} if key != "sha" else kept)
    if key == "sha":  # a record of another commit, put where this one's belongs
        moved = rs.sign({**kept, "sha": value}, store.key())
        _cache(toy, fix).write_text(json.dumps(moved), encoding="utf-8")
        _git(toy, "notes", f"--ref={rs.NOTES_REF}", "remove", fix)
    lines: list[str] = []
    result = tf.red_first_run(
        base, log=lines.append, repo=toy, records=store, workers=1, only={fix}
    )
    assert result.records == {"verified": 0, "recomputed": 1, "refused": 1}
    assert reason in rs.REFUSALS and any(f"refused ({reason})" in line for line in lines), lines
    assert result.problems == [] and "source" not in result.checked[0]


def test_a_failed_proof_by_named_tests_is_never_reused(toy, store):
    base = _git(toy, "rev-parse", "HEAD")
    (toy / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(toy, "commit", "-aqm", "fix: add\n\nRed-test: tests/test_old.py::test_old")
    for _attempt in range(2):
        result = _run(toy, store, base)
        assert len(result.problems) == 1 and result.records["verified"] == 0
