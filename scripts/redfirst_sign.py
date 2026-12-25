"""Signed red-first records, so the full gate can trust a proof computed earlier (D-GATE-997).

    python scripts/redfirst_sign.py precheck [--browser] [--base REF] [SHA ...]
    python scripts/redfirst_sign.py verify [--base REF]
    python scripts/redfirst_sign.py fetch REMOTE
    python scripts/redfirst_sign.py hook

One record per `fix:` commit holds what the red-first run (scripts/test_floor.py) used and
found: the commit, its parent, a digest of the clone's origin URL, the blob of every changed
file under tests/, the pytest arguments, a digest of the environment, each attempt's per-test
outcomes and the verdict. It is signed with HMAC-SHA256 under a key that stays on this machine
(~/.kestrel/gate.key, never in the repository), and kept twice: in .gate/redfirst/<sha>.json and
as a git note on the commit under refs/notes/kestrel-redfirst.

The full gate re-derives every one of those facts from git and from the running code, and takes
a record as proof only when the signature verifies, every fact matches and the verdict is "ok".
A missing, stale, edited or failed record is never a failure and never a pass: the commit is run
again, exactly as before records existed. A record can only save time.

The threat is accidents (D-PROC-12): the HMAC stops a hand-edited, copied or other-machine
record. It does not stop someone who holds the key, and is not meant to.

`precheck` proves the fix commits on base..HEAD that have no valid record (browser commits only
with --browser). `verify` reads and reports, and writes nothing. `fetch` copies the records
other clones pushed (scripts/push_gated.py pushes this clone's notes beside a private branch).
`hook` is the post-commit precheck, off unless `git config kestrel.redfirstPrecheck true`: it
proves the new commit in the background when it is a fix: commit whose tests need no browser,
one at a time.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RECORD_VERSION = 4  # 2: origin and ambient settings; 3: whole environment; 4: named tests
# Bump when the meaning of a verdict changes without an edit to this file or test_floor.py
# (their bytes are folded into the logic version already).
RED_FIRST_LOGIC_VERSION = 1
NOTES_REF = "refs/notes/kestrel-redfirst"
# Where push_gated.py puts this clone's notes on the remote (one ref per branch, so builders on
# different branches never race for one ref), and where `fetch` brings other clones' copies.
REMOTE_NOTES_PREFIX = "refs/notes/kestrel-redfirst-branches/"
FETCHED_NOTES_PREFIX = "refs/notes/kestrel-redfirst-fetched/"
CACHE_DIR = Path(".gate") / "redfirst"
KEY_FILE = Path.home() / ".kestrel" / "gate.key"
MAX_RECORD_BYTES = 1_000_000
# Names the gate sets per run (its run id, a report path, pytest's current test). They are not
# on the run's allowlist (test_floor.RED_FIRST_PASS_THROUGH), so the run never sees them.
AMBIENT_SKIP = frozenset({"KESTREL_GATE_RUN_ID", "KESTREL_RED_FIRST_REPORT", "PYTEST_CURRENT_TEST"})
# POSIX modes say who may read the key; on Windows a mode says nothing about the file's ACL, so
# the check is off there (the key sits in the user's profile; accidents only, D-PROC-12).
KEY_MODE_CHECK = os.name != "nt"
SIG = re.compile(r"[0-9a-f]{64}")
HOOK_SETTING = "kestrel.redfirstPrecheck"
HOOK_LOCK = "kestrel-redfirst-precheck.lock"
HOOK_LOG = "hook.log"
SHA = re.compile(r"[0-9a-f]{40}")
REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
VERDICTS = ("ok", "failed", "not_proven")
# Fixed reasons a record is refused; nothing read from the record itself is ever printed.
REFUSALS = (
    "unreadable",
    "signature",
    "version",
    "origin",
    "logic",
    "commit",
    "parent",
    "tests",
    "named tests",
    "corrections",
    "command",
    "environment",
    "verdict",
)
_NOTES_LOCK = threading.Lock()


def _git(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
        errors="replace",
    )


def canonical(record: dict) -> bytes:
    """The signed bytes: the record without its signature, keys sorted, no spaces, ASCII."""
    body = {k: v for k, v in record.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def logic_version() -> str:
    """RED_FIRST_LOGIC_VERSION plus a digest of the code that decides a verdict and checks a
    record, so an edit to either refuses every record made before it."""
    digest = hashlib.sha256(str(RED_FIRST_LOGIC_VERSION).encode())
    here = Path(__file__).resolve().parent
    for name in ("test_floor.py", "redfirst_sign.py"):
        try:
            digest.update((here / name).read_bytes())
        except OSError:
            digest.update(b"missing:" + name.encode())
    return f"{RED_FIRST_LOGIC_VERSION}:{digest.hexdigest()[:32]}"


def child_digest(env: dict[str, str]) -> str:
    """A digest of the red-first run's whole environment (test_floor.red_first_child_env, with
    stand-ins for the run's own folders): names and values, so a record made under any other
    environment is refused. Only the digest is kept: values are never written down."""
    body = json.dumps(env, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(body.encode()).hexdigest()[:32]


@functools.lru_cache(maxsize=1)
def packages_digest() -> str:
    """Every installed distribution and its version, as one digest: a record made under other
    packages (a uv.lock change, a pytest upgrade) is refused."""
    from importlib import metadata  # noqa: PLC0415  (only the gate needs it)

    names = sorted(
        f"{(d.metadata['Name'] or '').lower()}=={d.version}" for d in metadata.distributions()
    )
    return hashlib.sha256("\n".join(names).encode()).hexdigest()[:32]


def read_key(path: Path, *, create: bool) -> bytes | None:
    """The machine key, or None when there is none (and `create` is false) or it is not one.
    Created with 32 random bytes and mode 0600 on first use; a read path never creates it."""
    try:
        text = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        if not create:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:  # another process made it first: read theirs
            return read_key(path, create=False)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(secrets.token_hex(32) + "\n")
        return read_key(path, create=False)
    except (OSError, UnicodeDecodeError):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        return None
    if key_mode_problem(path):
        return None
    return bytes.fromhex(text)


def key_mode_problem(path: Path) -> str | None:
    """Why the key file may not be used, or None. A key others can read or write could sign a
    record anyone made, so it is refused (POSIX only; KEY_MODE_CHECK)."""
    if not KEY_MODE_CHECK:
        return None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        return None
    if mode & 0o077:
        return (
            f"the red-first key file is readable or writable by others (mode {mode:04o}); no "
            f"record is used or kept until it is 0600 (chmod 600 {path})"
        )
    return None


def sign(record: dict, key: bytes) -> dict:
    out = {k: v for k, v in record.items() if k != "sig"}
    out["sig"] = hmac.new(key, canonical(out), hashlib.sha256).hexdigest()
    return out


def signature_ok(record: dict, key: bytes | None) -> bool:
    sig = record.get("sig")
    # A signature is exactly 64 lowercase hex characters; anything else (non-ASCII included,
    # which compare_digest would raise on) is refused before any comparison.
    if key is None or not isinstance(sig, str) or not SIG.fullmatch(sig):
        return False
    want = hmac.new(key, canonical(record), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, want)


@dataclass(frozen=True)
class Facts:
    """What a record must agree with, derived now from git and the running code."""

    sha: str
    parent: str
    tests: dict[str, str]
    argv: list[str]
    env: dict[str, str]
    logic: str
    origin: str = ""
    named: list[str] = field(default_factory=list)  # the commit's Red-test: ids
    corrections: list[str] = field(default_factory=list)  # a later commit's, in their place


def refusals(record: object, facts: Facts, key: bytes | None) -> list[str]:
    """Every fixed reason (REFUSALS) the record is not proof for these facts; empty when it is.
    The signature is checked first: an unsigned or edited record is refused on that alone."""
    if not isinstance(record, dict) or not isinstance(record.get("sig"), str):
        return ["unreadable"]
    if not signature_ok(record, key):
        return ["signature"]
    checks = (
        ("version", record.get("v") == RECORD_VERSION),
        ("origin", record.get("origin") == facts.origin),
        ("logic", record.get("logic") == facts.logic),
        ("commit", record.get("sha") == facts.sha),
        ("parent", record.get("parent") == facts.parent),
        ("tests", record.get("tests") == facts.tests),
        ("named tests", record.get("named", []) == facts.named),
        ("corrections", record.get("corrections", []) == facts.corrections),
        ("command", record.get("argv") == facts.argv),
        ("environment", record.get("env") == facts.env),
        ("verdict", record.get("verdict") == "ok"),
    )
    return [name for name, ok in checks if not ok]


def _parse(raw: str) -> object:
    """A stored record's JSON, or None. Callers check the size before reading (one cap each)."""
    try:
        return json.loads(raw)
    except ValueError:
        return None


class Store:
    """Records for one repository, under one key file."""

    version = RECORD_VERSION

    def __init__(self, repo: Path, key_file: Path | None = None) -> None:
        self.repo = Path(repo)
        self.key_file = key_file or KEY_FILE
        self._key: bytes | None = None
        self.key_note = ""

    # ---- facts --------------------------------------------------------------------------------

    def tree_paths(self, sha: str, files: list[str]) -> dict[str, str]:
        """path -> blob sha at `sha`, for each of `files`."""
        out: dict[str, str] = {}
        proc = _git(self.repo, "ls-tree", "-r", "-z", sha, "--", *files)
        for entry in proc.stdout.split("\0"):
            meta, _tab, path = entry.partition("\t")
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob":
                out[path] = parts[2]
        return out

    def facts(
        self,
        sha: str,
        files: list[str],
        argv: list[str],
        env: dict[str, str],
        named: list[str] | None = None,
        corrections: list[str] | None = None,
    ) -> Facts:
        """`files`: the commit's own files under tests/; `named` and `corrections`: the tests its
        Red-test: lines name and what replaced them, whose files count as tests too."""
        named, corrections = list(named or []), list(corrections or [])
        paths = dict.fromkeys([*files, *(n.split("::")[0] for n in named + corrections)])
        full = _git(self.repo, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}").stdout.strip()
        parent = _git(self.repo, "rev-parse", "--verify", "-q", f"{full}^").stdout.strip()
        return Facts(
            full,
            parent,
            self.tree_paths(full, list(paths)),
            list(argv),
            dict(env),
            logic_version(),
            self.origin(),
            named,
            corrections,
        )

    def origin(self) -> str:
        """A digest of this clone's origin URL ("" with none): a record replayed into a
        repository of another origin is refused. The URL itself is never written down."""
        url = _git(self.repo, "config", "--get", "remote.origin.url").stdout.strip()
        return hashlib.sha256(url.encode()).hexdigest()[:32] if url else ""

    # ---- reading (writes nothing) -------------------------------------------------------------

    def key(self, *, create: bool = False) -> bytes | None:
        if self._key is None:
            self._key = read_key(self.key_file, create=create)
            self.key_note = key_mode_problem(self.key_file) or ""
        return self._key

    def _cache_file(self, sha: str) -> Path | None:
        return self.repo / CACHE_DIR / f"{sha}.json" if SHA.fullmatch(sha) else None

    def _note(self, ref: str, sha: str) -> str | None:
        listed = _git(self.repo, "notes", f"--ref={ref}", "list", sha)
        blob = listed.stdout.strip()
        if listed.returncode != 0 or not SHA.fullmatch(blob):
            return None
        size = _git(self.repo, "cat-file", "-s", blob).stdout.strip()
        if not size.isdigit() or int(size) > MAX_RECORD_BYTES:
            return ""
        return _git(self.repo, "cat-file", "blob", blob).stdout

    def candidates(self, sha: str) -> list[object]:
        """Every stored record for `sha`: the cache file, this clone's note, fetched notes."""
        found: list[object] = []
        cache = self._cache_file(sha)
        if cache is not None and cache.is_file() and not cache.is_symlink():
            try:
                if cache.stat().st_size <= MAX_RECORD_BYTES:
                    found.append(_parse(cache.read_text(encoding="utf-8")))
                else:
                    found.append(None)
            except (OSError, UnicodeDecodeError):
                found.append(None)
        fetched = _git(
            self.repo, "for-each-ref", "--format=%(refname)", FETCHED_NOTES_PREFIX
        ).stdout.split()
        for ref in [NOTES_REF, *fetched]:
            raw = self._note(ref, sha)
            if raw is not None:
                found.append(_parse(raw))
        return found

    def lookup(self, facts: Facts) -> tuple[dict | None, list[str]]:
        """(the first stored record that is proof for these facts, the refusal reasons of every
        other stored record). (None, []) means no record at all."""
        key = self.key(create=False)
        seen: list[str] = []
        for record in self.candidates(facts.sha):
            why = refusals(record, facts, key)
            if not why:
                return record, seen  # type: ignore[return-value]
            seen.extend(why[:1])
        return None, list(dict.fromkeys(seen))  # the cache and the note are one record twice

    # ---- writing ------------------------------------------------------------------------------

    def save(self, record: dict) -> list[str]:
        """Sign and keep a record (cache file and note). Returns what could not be written; a
        record that cannot be kept never changes a verdict."""
        sha = str(record.get("sha", ""))
        cache = self._cache_file(sha)
        key = self.key(create=True)
        if cache is None or key is None:
            return ["no commit or no key"]
        signed = sign(record, key)
        text = json.dumps(signed, sort_keys=True, indent=1) + "\n"
        problems: list[str] = []
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_name(f".{cache.name}.{os.getpid()}.{threading.get_ident()}")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, cache)
        except OSError as exc:
            problems.append(f"cache ({type(exc).__name__})")
        with _NOTES_LOCK:
            for attempt in range(3):  # another process may hold the notes ref for a moment
                proc = _git(
                    self.repo,
                    "-c",
                    "user.name=kestrel red-first",
                    "-c",
                    "user.email=red-first@kestrel.invalid",
                    "notes",
                    f"--ref={NOTES_REF}",
                    "add",
                    "-f",
                    "-F",
                    "-",
                    sha,
                    stdin=text,
                )
                if proc.returncode == 0:
                    break
                time.sleep(0.2 * (attempt + 1))
            else:
                problems.append("note")
        return problems


def default_store(repo: Path) -> Store:
    return Store(repo, KEY_FILE)


# ---- command line --------------------------------------------------------------------------


def _test_floor():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import test_floor  # noqa: PLC0415  (test_floor imports this module lazily too)

    return test_floor


def _base(repo: Path, given: str | None) -> str | None:
    if given:
        return given
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import diff_gate  # noqa: PLC0415

    base, _note = diff_gate.diff_base()
    return base


def precheck(repo: Path, base: str, *, browser: bool, only: set[str] | None, log=print) -> int:
    tf = _test_floor()
    result = tf.red_first_run(
        base, log=log, repo=repo, records=default_store(repo), only=only, check_browser=browser
    )
    counts = result.records
    log(
        f"red-first precheck: {counts['verified']} already proved by a record, "
        f"{counts['recomputed']} run now, {len(result.problems)} problem(s)"
    )
    for line in result.problems:
        log(line)
    return 0 if not result.problems else 1


def verify(repo: Path, base: str, log=print) -> int:
    """Report which commits a record already proves. Reads only."""
    tf = _test_floor()
    store = default_store(repo)
    mine = tf._branch_range(base, repo)
    revs = tf._git("rev-list", "--no-merges", "--reverse", *mine, cwd=repo).stdout
    proved = 0
    commits = tf._fix_commits(revs.split(), repo, lambda _line: None)
    for commit in commits:
        sha = commit.sha
        facts = store.facts(
            sha,
            commit.files,
            tf.RED_FIRST_PYTEST_ARGS,
            tf.red_first_env(tf.head_browser_path(repo) if commit.browser else None),
            list(commit.named),
            tf.named_corrections(commit, repo),
        )
        record, refused = store.lookup(facts)
        if record is not None:
            proved += 1
            log(f"    {sha[:10]} proved by a record")
        else:
            why = f"refused: {', '.join(dict.fromkeys(refused))}" if refused else "no record"
            log(f"    {sha[:10]} not proved ({why})")
    log(f"red-first records: {proved} of {len(commits)} fix commit(s) proved")
    return 0


def fetch(repo: Path, remote: str, log=print) -> int:
    remotes = _git(repo, "remote").stdout.split()
    if not REMOTE.fullmatch(remote) or remote not in remotes:
        log("red-first fetch: not a remote of this clone")
        return 2
    spec = f"+{REMOTE_NOTES_PREFIX}*:{FETCHED_NOTES_PREFIX}*"
    proc = _git(repo, "fetch", "--no-tags", remote, spec)
    log(
        "red-first fetch: done"
        if proc.returncode == 0
        else f"red-first fetch: git fetch ended with exit {proc.returncode}"
    )
    return proc.returncode


def _hook_enabled(repo: Path) -> bool:
    proc = _git(repo, "config", "--bool", "--get", HOOK_SETTING)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def hook_wanted(repo: Path) -> str | None:
    """The commit the post-commit precheck should prove, or None: the setting is off, HEAD is
    not a commit the stage runs tests for, or a test it changes or names needs a browser (those
    run only on demand,
    `precheck --browser`, so commit time never starts a browser)."""
    if not _hook_enabled(repo):
        return None
    tf = _test_floor()
    head = _git(repo, "rev-parse", "--verify", "-q", "HEAD").stdout.strip()
    if not SHA.fullmatch(head):
        return None
    commits = tf._fix_commits([head], repo, lambda _line: None)
    if not commits or commits[0].browser:
        return None
    return head


def _hook_lock(repo: Path) -> Path | None:
    """Take the one-at-a-time lock (a folder in the git common dir with the owner's pid), or
    None when a live precheck holds it. A dead owner's lock is taken over."""
    common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    if not common:
        return None
    lock = Path(common) / HOOK_LOCK
    tf = _test_floor()
    for _attempt in range(2):
        try:
            lock.mkdir()
        except FileExistsError:
            pid = tf._owner_pid(lock)
            if pid is None or tf._pid_alive(pid):
                return None  # live, or an owner we cannot read: leave it
            (lock / tf.RED_FIRST_OWNER).unlink(missing_ok=True)
            try:
                lock.rmdir()
            except OSError:
                return None
            continue
        (lock / tf.RED_FIRST_OWNER).write_text(str(os.getpid()), encoding="utf-8")
        return lock
    return None


def hook(repo: Path) -> int:
    # Git exports GIT_DIR, GIT_INDEX_FILE and the like to a hook; the worktrees and tests the
    # run makes would see them, and the gate never has them. Drop them so the runs match.
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        del os.environ[name]
    head = hook_wanted(repo)
    if head is None:
        return 0
    lock = _hook_lock(repo)
    if lock is None:
        return 0  # one precheck at a time; the gate proves whatever this one skips
    tf = _test_floor()
    log_path = repo / CACHE_DIR / HOOK_LOG
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8") as fh:  # the last run only: bounded

            def log(line: str) -> None:
                fh.write(line + "\n")
                fh.flush()

            return precheck(repo, f"{head}^", browser=False, only={head}, log=log)
    finally:
        (lock / tf.RED_FIRST_OWNER).unlink(missing_ok=True)
        try:
            lock.rmdir()
        except OSError:
            pass


def main(argv: list[str] | None = None, *, repo: Path = ROOT) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="what", required=True)
    pre = sub.add_parser("precheck")
    pre.add_argument("--browser", action="store_true", help="also prove browser commits")
    pre.add_argument("--base")
    pre.add_argument("shas", nargs="*")
    ver = sub.add_parser("verify")
    ver.add_argument("--base")
    fet = sub.add_parser("fetch")
    fet.add_argument("remote")
    sub.add_parser("hook")
    args = p.parse_args(argv)
    if args.what == "verify":
        sys.dont_write_bytecode = True  # a read path leaves no bytecode behind either
    if args.what == "hook":
        return hook(repo)
    if args.what == "fetch":
        return fetch(repo, args.remote)
    base = _base(repo, args.base)
    if base is None:
        print("red-first: no base to compare with; give --base or fetch origin main")
        return 2
    if args.what == "verify":
        return verify(repo, base)
    only = None
    if args.shas:
        only = set()
        for given in args.shas:
            full = _git(repo, "rev-parse", "--verify", "-q", f"{given}^{{commit}}").stdout.strip()
            if not SHA.fullmatch(full):
                print("red-first precheck: not a commit of this clone")
                return 2
            only.add(full)
    return precheck(repo, base, browser=args.browser, only=only)


if __name__ == "__main__":
    raise SystemExit(main())
