"""A restore or Clear everything that is killed part way ends whole at the next start
(D-DATA-40111).

Invariant: after any stop, no data of the person or of the backup is lost, and the database and
the files shown belong together; a restore never brings in or creates consent.

Every stop here is a real one: a child process with a throwaway data folder of its own kills
itself (SIGKILL; TerminateProcess on Windows) right after a named step, and another child is the
next start (`unfinished.open_database()`, which every way to start Kestrel runs first). No
network."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Each test starts several real processes, on a loaded machine too (KF-085).
pytestmark = pytest.mark.timeout(300)

REPO = Path(__file__).resolve().parents[1]
CHILD_S = 120  # a child that hangs fails its test, not the run
APPLY = {"mine": 4.4, "theirs": 4.1}
DOCS = ("documents/documents/7_letter.pdf", "documents/prep_packs/3_prep_pack.pdf")
STEP_ROW = "llm.tiers.extra.timeout_s"  # needs the server and model only the backup's file names


# --------------------------------------------------------------------- what the children run
def _die() -> None:
    os.kill(os.getpid(), getattr(signal, "SIGKILL", 9))
    time.sleep(60)  # never reached: the process is gone


def _after(owner, name: str, then=_die) -> None:
    """Let OWNER.NAME do its whole work, then stop the process."""
    real = getattr(owner, name)

    def wrapped(*args, **kwargs):
        out = real(*args, **kwargs)
        then()
        return out

    setattr(owner, name, wrapped)


def _after_file(file_name: str, then=_die) -> None:
    """Stop once a file named FILE_NAME has been put in place, however it is put there."""
    import shutil

    for owner, name in ((os, "replace"), (shutil, "copy2")):
        real = getattr(owner, name)

        def wrapped(src, dst, *args, _real=real, **kwargs):
            out = _real(src, dst, *args, **kwargs)
            if Path(dst).name == file_name:
                then()
            return out

        setattr(owner, name, wrapped)


def _refuse(file_name: str, exc: OSError) -> None:
    """Every write onto FILE_NAME fails with EXC: a file another program has open, a full disk."""
    import shutil

    for owner, name in ((os, "replace"), (shutil, "copy2")):
        real = getattr(owner, name)

        def wrapped(src, dst, *args, _real=real, **kwargs):
            if Path(dst).name == file_name:
                raise exc
            return _real(src, dst, *args, **kwargs)

        setattr(owner, name, wrapped)


def _half_copy(file_name: str, then) -> None:
    """FILE_NAME cannot be moved onto, and a copy over it ends half way with THEN."""
    import shutil

    real_replace, real_copy = os.replace, shutil.copy2

    def replace(src, dst, **kwargs):
        if Path(dst).name == file_name:
            raise PermissionError(13, "in use")
        real_replace(src, dst, **kwargs)

    def copy2(src, dst, **kwargs):
        if Path(dst).name != file_name:
            return real_copy(src, dst, **kwargs)
        Path(dst).write_bytes(Path(src).read_bytes()[:8])
        then()

    os.replace, shutil.copy2 = replace, copy2


def _disk_full() -> None:
    raise OSError(28, "invented")


_HELD: list = []


def _hold(file_name: str) -> None:
    """Really hold this computer's FILE_NAME open for the rest of the process, as a viewer does."""
    from kestrel import paths

    found = [p for p in paths.data_home().rglob(file_name) if "staged" not in p.parts]
    assert found
    _HELD.extend(p.open("rb") for p in found)


def _rows_of(sql: str, args: tuple = ()) -> list:
    from kestrel import paths

    con = sqlite3.connect(str(paths.db_path()), timeout=30)
    try:
        with con:
            return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _put(key: str, value: object) -> None:
    _rows_of("INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, 'x')",
             (key, json.dumps(value)))


def child_prepare(who: str) -> None:
    """A computer whose database, settings, profile and documents all say WHO."""
    import yaml

    from kestrel import paths
    from kestrel.services import unfinished

    unfinished.open_database()
    paths.seed_config()
    _rows_of("INSERT INTO org (name, normalized_name, first_seen_at, last_seen_at) "
             "VALUES (?, ?, 'x', 'x')", (who, who))
    cfg = paths.config_dir()
    tree = yaml.safe_load((paths.packaged_config() / "settings.yml").read_text(encoding="utf-8"))
    tree.setdefault("thresholds", {})["apply"] = APPLY[who]
    if who == "theirs":
        tree["llm"]["tiers"]["extra"] = {"backend": "local", "model": "invented:1b"}
        _put(STEP_ROW, 77)
        _put("llm.hosted_mode.enabled", True)
        _put("llm.hosted_mode.acknowledged_at", "2026-01-01T00:00:00Z")
        tree["llm"]["hosted_mode"] = {**(tree["llm"].get("hosted_mode") or {}), "enabled": True,
                                      "acknowledged_at": "2026-01-01T00:00:00Z"}
    (cfg / "settings.yml").write_text(yaml.safe_dump(tree), encoding="utf-8")
    (cfg / "profile.yml").write_text(f"employment:\n  headline: {who}\n", encoding="utf-8")
    for rel in DOCS:
        path = paths.data_dir() / rel.removeprefix("documents/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"%PDF {who}".encode())
    paths.dotenv_path().write_text("INVENTED=1\n", encoding="utf-8")


def child_backup(out: str) -> None:
    from kestrel.services.backup import create_backup

    print(create_backup(out))


def child_restore(archive: str, step: str = "", ticked: str = "") -> None:
    from kestrel.services import backup as bk
    from kestrel.services import install_history

    if step.startswith("file:"):
        _after_file(step.removeprefix("file:"))
    elif step.startswith("half:"):
        _half_copy(step.removeprefix("half:"), _die)
    elif step.startswith("hold:"):
        _hold(step.removeprefix("hold:"))
    elif step.startswith("refuse:"):
        _refuse(step.removeprefix("refuse:"), PermissionError(13, "in use"))
    elif step == "note_restore":
        _after(install_history, step)
    elif step:
        _after(bk, step)
    bk.restore_backup(archive, restore_local_settings=bool(ticked))


def child_clear(step: str, keep_keys: str) -> None:
    import asyncio

    from kestrel import paths
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import reset

    if step == "_empty_tables":
        real = reset._empty_tables

        async def emptied(*args, **kwargs):
            await real(*args, **kwargs)
            _die()

        reset._empty_tables = emptied
    elif step == "before the rewrite":
        async def killed(*args, **kwargs):
            _die()

        reset._rewrite_database = killed
    elif step == "one file":
        real_unlink = Path.unlink

        def unlink(self, *args, **kwargs):
            real_unlink(self, *args, **kwargs)
            if self.parent == paths.config_dir():
                _die()

        Path.unlink = unlink
    elif step == "seed_config":
        _after(paths, step)
    elif step:
        _after(reset, step)
    asyncio.run(reset.reset_in_app(get_sessionmaker(), keep_keys=bool(keep_keys)))


def child_cli_clear(step: str, keep_keys: str) -> None:
    """The command line's clear, killed once the entry STEP of the data home is gone."""
    import shutil

    from kestrel.services import reset

    real = shutil.rmtree

    def rmtree(path, *args, **kwargs):
        real(path, *args, **kwargs)
        if Path(path).name == step:
            _die()

    shutil.rmtree = rmtree
    reset.reset_everything(keep_keys=bool(keep_keys))


def child_online() -> None:
    """This computer's own choices: online models on and accepted, confidential mode on."""
    _put("llm.hosted_mode.enabled", True)
    _put("llm.hosted_mode.acknowledged_at", "2026-02-02T00:00:00Z")
    _put("confidential_mode", True)


def child_start(refuse: str = "", error: str = "") -> None:
    """The next start, and what it leaves, as one JSON line."""
    from kestrel.services import unfinished

    if error == "held":
        _hold(refuse)
    elif error == "half":
        _half_copy(refuse, _disk_full)
    elif refuse:
        import errno

        code = errno.ENOSPC if error == "full" else errno.EACCES
        _refuse(refuse, OSError(code, "invented"))
    unfinished.open_database()
    print(json.dumps(_state()))


def child_cli(*args: str) -> None:
    """One command of the command line, as the installed `kestrel` runs it."""
    from kestrel.cli import app

    app(list(args))  # exits with the command's own code


def child_state() -> None:
    """What is there now, with no start before it."""
    print(json.dumps(_state()))


def child_paused_start(reached: str, go_on: str) -> None:
    """A start that stands still in the middle of putting the profile back."""
    def wait() -> None:
        Path(reached).touch()
        while not Path(go_on).exists():
            time.sleep(0.05)

    _after_file("profile.yml", then=wait)
    child_start()


def child_stuck_start(folder: str) -> None:
    """A start that can delete nothing in FOLDER: another program holds it open."""
    import shutil

    real_unlink, real_rmtree = Path.unlink, shutil.rmtree

    def unlink(self, *args, **kwargs):
        if folder in self.parts:
            raise PermissionError(13, "in use")
        real_unlink(self, *args, **kwargs)

    def rmtree(path, *args, **kwargs):
        if Path(path).name != folder:
            real_rmtree(path, *args, **kwargs)

    Path.unlink, shutil.rmtree = unlink, rmtree
    child_start()


def _state() -> dict:
    from kestrel import config, paths
    from kestrel.services.setting_overrides import overrides_from_rows

    def text(path: Path) -> str | None:
        return path.read_text(encoding="utf-8") if path.is_file() else None

    # SQLite gives a plain number in this column back as one, not as text.
    rows = {k: json.loads(v) if isinstance(v, str) else v
            for k, v in _rows_of("SELECT key, value FROM setting")}
    try:
        settings = config.load_settings(db_overrides=overrides_from_rows(rows.items()))
        apply = settings.thresholds.apply
        mode = settings.llm.hosted_mode
        consent = [mode.enabled, mode.acknowledged_at]
        own = [*settings.model_dump(include={"confidential_mode"}).values(),
               mode.model_dump(mode="json"), settings.mcp.model_dump(mode="json")]
    except ValueError as exc:
        apply = consent = own = f"does not load: {type(exc).__name__}"
    profile = text(paths.config_dir() / "profile.yml")
    return {
        "database": [r[0] for r in _rows_of("SELECT name FROM org")],
        "apply": apply,
        "profile": profile.split()[-1] if profile else None,
        "documents": [text(paths.data_dir() / d.removeprefix("documents/")) for d in DOCS],
        "consent": consent,
        "own": [own, {k: v for k, v in sorted(rows.items())
                      if k.startswith(("llm.hosted", "llm.backends", "mcp", "confidential"))},
                text(paths.dotenv_path())],
        "step": rows.get(STEP_ROW),
        "keys": paths.dotenv_path().is_file(),
        "said": rows.get("ui.stopped_notice"),
        "unfinished": sorted(k for k in rows if k.endswith(".unfinished")),
        "history": len(_rows_of("SELECT 1 FROM install_history WHERE kind = 'restored'")),
        "left": sorted(p.name for p in paths.data_dir().iterdir() if "restore-" in p.name
                       and ".pre-restore-" not in p.name),
        "saved": sorted(p.name for p in paths.config_dir().iterdir() if ".bak" in p.name),
    }


# ------------------------------------------------------------------------------ the parent
class Computer:
    """One throwaway data folder, and the child processes that use it."""

    def __init__(self, home: Path):
        self.home = home

    def popen(self, action: str, *args: str) -> subprocess.Popen:
        code = ("import sys; from tests import test_restore_stopped as t; "
                "getattr(t, 'child_' + sys.argv[1])(*sys.argv[2:])")
        env = {**os.environ, "KESTREL_DATA_HOME": str(self.home), "PYTHONUTF8": "1"}
        return subprocess.Popen(
            [sys.executable, "-c", code, action, *args], cwd=REPO, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")

    def run(self, action: str, *args: str, killed: bool = False) -> str:
        child = self.popen(action, *args)
        return self.end(child, killed=killed)

    @staticmethod
    def end(child: subprocess.Popen, killed: bool = False) -> str:
        try:
            out, err = child.communicate(timeout=CHILD_S)
        finally:
            child.kill()  # this test's own child, and only when it did not end
        gone = child.returncode in (-9, 9)
        assert gone if killed else child.returncode == 0, (child.returncode, out, err[-3000:])
        return out.strip().splitlines()[-1] if out.strip() else ""

    def start(self, *args: str) -> dict:
        return json.loads(self.run("start", *args))

    def config(self, name: str) -> Path:
        return self.home / "config" / name


@pytest.fixture(scope="module")
def archive(tmp_path_factory) -> str:
    """A backup of another computer's data."""
    other = Computer(tmp_path_factory.mktemp("other") / "home")
    other.run("prepare", "theirs")
    return other.run("backup", str(tmp_path_factory.mktemp("out")))


@pytest.fixture
def here(tmp_path) -> Computer:
    computer = Computer(tmp_path / "home")
    computer.run("prepare", "mine")
    return computer


def _whole(state: dict, who: str) -> None:
    """Database, settings, profile and documents all say WHO, and nothing is left half done."""
    assert (state["database"], state["apply"], state["profile"], state["documents"]) == (
        [who], APPLY[who], who, [f"%PDF {who}"] * 2), state
    assert state["unfinished"] == [] and state["left"] == [], state
    assert state["consent"] == [False, None], state  # never the backup's


BEFORE_THE_DATABASE = ("_stage_backup", "_import_rows", "_backup_current_db")
FROM_THE_DATABASE_ON = (
    "_write_into_live", "file:settings.yml", "file:profile.yml", "_restore_config_files",
    "file:7_letter.pdf", "_restore_documents", "note_restore",
)


@pytest.mark.parametrize("step", BEFORE_THE_DATABASE)
def test_a_restore_killed_before_the_database_leaves_the_earlier_data(here, archive, step):
    here.run("restore", archive, step, killed=True)
    state = here.start()
    _whole(state, "mine")
    assert state["said"] == "kept" and state["history"] == 0


@pytest.mark.parametrize("step", FROM_THE_DATABASE_ON)
def test_a_restore_killed_from_the_database_on_is_finished(here, archive, step):
    here.run("restore", archive, step, killed=True)
    state = here.start()
    _whole(state, "theirs")
    assert state["said"] == "restored" and state["history"] >= 1
    assert here.start() == state  # the start after that changes nothing


@pytest.fixture(scope="module", params=["", "ticked"])
def not_stopped(request, tmp_path_factory, archive) -> tuple[str, list]:
    """This computer's choices after a restore that was not stopped, box ticked or not."""
    computer = Computer(tmp_path_factory.mktemp("whole") / "home")
    computer.run("prepare", "mine")
    computer.run("online")
    computer.run("restore", archive, "", request.param)
    own = computer.start()["own"]
    assert own[0][1]["acknowledged_at"] == "2026-02-02T00:00:00Z" and own[0][0] is True, own
    return request.param, own


@pytest.mark.parametrize("step", FROM_THE_DATABASE_ON)
def test_this_computers_choices_are_those_of_a_restore_that_was_not_stopped(
        here, archive, not_stopped, step):
    """Consent, the online section, keys and approvals, after a stop at every point."""
    ticked, own = not_stopped
    here.run("online")
    here.run("restore", archive, step, ticked, killed=True)
    assert here.start()["own"] == own


@pytest.mark.parametrize("file_name", ["settings.yml", "profile.yml"])
def test_a_file_the_restore_refused_is_never_put_in_place_later(here, archive, file_name):
    """Its live path led out of the config folder at the restore, and is a plain file since."""
    live, outside = here.config(file_name), here.home / "elsewhere.yml"
    live.rename(outside)
    try:
        live.symlink_to(outside)
    except OSError as exc:  # Windows without the right to make links
        pytest.skip(f"no links here: {type(exc).__name__}")
    here.run("restore", archive, "_write_into_live", killed=True)
    live.unlink()
    outside.rename(live)
    state = here.start()
    assert state["consent"] == [False, None], state
    kept = {"settings.yml": state["apply"] == APPLY["mine"],
            "profile.yml": state["profile"] == "mine"}
    assert kept[file_name], state


def test_settings_changed_while_they_waited_are_kept(here, archive):
    """The prepared file holds this computer's choices as they were; the newer ones stay."""
    here.run("restore", archive, "_write_into_live", killed=True)
    assert here.start("settings.yml", "open")["said"] == "waiting"
    live = here.config("settings.yml")
    live.write_text(live.read_text(encoding="utf-8").replace("4.4", "4.3"), encoding="utf-8")
    state = here.start()
    assert state["apply"] == 4.3 and state["consent"] == [False, None], state
    assert state["said"] == "partly" and state["left"] == [] and state["unfinished"] == []


@pytest.mark.parametrize("damage", ["folder", "plan", "profile", "profile changed", "mark"])
def test_a_restore_that_cannot_be_finished_says_so_once_and_ends(here, archive, damage):
    import shutil

    here.run("restore", archive, "_write_into_live", killed=True)
    (folder,) = [p for p in (here.home / "data").glob("restore-*") if p.is_dir()]
    profile = folder / "staged" / "config" / "profile.yml"
    if damage == "folder":
        shutil.rmtree(folder)
    elif damage == "plan":
        (folder / "plan.json").write_text("{", encoding="utf-8")
    elif damage == "profile":
        profile.unlink()
    elif damage == "profile changed":
        profile.write_text("employment:\n  headline: other\n", encoding="utf-8")
    else:
        con = sqlite3.connect(str(here.home / "data" / "kestrel.db"))
        with con:
            con.execute("UPDATE setting SET value = '7' WHERE key = 'restore.unfinished'")
        con.close()
    state = here.start()
    assert state["left"] == [] and state["unfinished"] == [], state
    expected = ("restored", "theirs") if damage == "plan" else ("partly", "mine")
    assert (state["said"], state["profile"]) == expected, state
    assert state["database"] == ["theirs"]
    assert here.start() == state


def test_a_read_only_file_is_replaced(here, archive):
    for file_name in ("settings.yml", "profile.yml"):
        here.config(file_name).chmod(0o444)
    here.run("restore", archive, "_write_into_live", killed=True)
    state = here.start()
    _whole(state, "theirs")
    assert state["said"] == "restored"


@pytest.mark.parametrize("file_name", ["profile.yml", "7_letter.pdf"])
def test_a_file_really_held_open_is_replaced_as_a_copy_did(here, archive, file_name):
    """Windows refuses to move a file onto one that is open, and lets a copy write over it."""
    here.run("restore", archive, f"hold:{file_name}")
    state = here.start()
    _whole(state, "theirs")
    assert state["said"] is None and state["saved"] == []


def test_a_file_really_held_open_is_replaced_at_the_next_start(here, archive):
    here.run("restore", archive, "_write_into_live", killed=True)
    state = here.start("7_letter.pdf", "held")
    _whole(state, "theirs")
    assert state["said"] == "restored"


@pytest.mark.parametrize("file_name", ["profile.yml", "7_letter.pdf"])
def test_a_copy_over_an_open_file_that_is_killed_half_way_is_finished(here, archive, file_name):
    """The part of a document it left is not taken for one made since."""
    here.run("restore", archive, f"half:{file_name}", killed=True)
    state = here.start()
    _whole(state, "theirs")
    assert state["said"] == "restored"


def test_a_copy_over_an_open_file_that_fails_half_way_puts_it_back(here, archive):
    here.run("restore", archive, "_write_into_live", killed=True)
    state = here.start("7_letter.pdf", "half")
    assert state["said"] == "waiting" and state["documents"][0] == "%PDF mine", state
    _whole(here.start(), "theirs")


def test_a_step_that_needs_the_backups_file_loads_after_a_kill(here, archive):
    """D-DATA-39108: the row limits a step only the backup's settings.yml names."""
    here.run("restore", archive, "_write_into_live", "ticked", killed=True)
    state = here.start()
    _whole(state, "theirs")
    assert state["step"] == 77


def test_a_restore_that_is_not_stopped_says_nothing_and_leaves_nothing(here, archive):
    here.run("restore", archive, "")
    state = here.start()
    _whole(state, "theirs")
    assert state["said"] is None and state["history"] == 1 and state["saved"] == []


def test_a_restore_that_named_a_part_as_not_restored_is_not_tried_again(here, archive):
    """The person was told, and may have changed the file since: the next start leaves it."""
    here.run("restore", archive, "refuse:profile.yml")
    state = here.start()
    assert state["database"] == ["theirs"] and state["profile"] == "mine"
    assert state["said"] is None and state["left"] == [] and state["unfinished"] == []


def test_a_start_with_no_stopped_work_changes_nothing(here):
    state = here.start()
    _whole(state, "mine")
    assert state["said"] is None and state["saved"] == []


@pytest.mark.parametrize("file_name,error", [
    ("settings.yml", "open"), ("profile.yml", "open"), ("7_letter.pdf", "open"),
    ("settings.yml", "full"), ("profile.yml", "full"), ("7_letter.pdf", "full"),
])
def test_a_file_that_cannot_be_replaced_waits_for_the_next_start(here, archive, file_name, error):
    here.run("restore", archive, "_write_into_live", "ticked", killed=True)
    first = here.start(file_name, error)
    assert first["said"] == "waiting" and first["consent"] == [False, None], first
    assert first["database"] == ["theirs"] and len(first["left"]) == 1, first
    folder = {"7_letter.pdf": here.home / "data" / "documents"}.get(
        file_name, here.home / "config")
    assert (folder / file_name).is_file()  # this computer's own
    staged = list((here.home / "data" / first["left"][0]).rglob(file_name))
    assert len(staged) == 1 and staged[0].stat().st_size  # and the backup's
    second = here.start()
    _whole(second, "theirs")
    assert second["said"] == "restored"


def test_a_change_made_while_a_file_waited_is_saved_beside_it(here, archive):
    here.run("restore", archive, "_write_into_live", killed=True)
    assert here.start("profile.yml", "open")["said"] == "waiting"
    here.config("profile.yml").write_text("employment:\n  headline: newer\n", encoding="utf-8")
    state = here.start()
    _whole(state, "theirs")
    assert "newer" in here.config("profile.yml.bak").read_text(encoding="utf-8")


def test_a_document_made_again_while_it_waited_is_kept(here, archive):
    here.run("restore", archive, "_write_into_live", killed=True)
    assert here.start("7_letter.pdf", "open")["said"] == "waiting"
    letter = here.home / "data" / "documents" / "7_letter.pdf"
    letter.write_bytes(b"%PDF made again")
    later = time.time() + 5
    os.utime(letter, (later, later))
    state = here.start()
    assert state["documents"] == ["%PDF made again", "%PDF theirs"], state
    assert state["left"] == [] and state["unfinished"] == []


def test_a_whole_restore_ends_one_that_was_still_waiting(here, archive):
    """The later restore replaces the earlier one, whose folder then holds nothing that is owed."""
    here.run("restore", archive, "_write_into_live", killed=True)
    assert here.start("profile.yml", "open")["said"] == "waiting"
    here.run("restore", archive, "refuse:profile.yml")
    state = here.start()
    assert state["said"] is None and state["left"] == [] and state["unfinished"] == [], state


def test_a_clear_ends_a_restore_that_was_still_waiting(here, archive):
    here.run("restore", archive, "_write_into_live", killed=True)
    assert here.start("profile.yml", "open")["said"] == "waiting"
    here.run("clear", "", "keep")
    state = here.start()
    assert state["database"] == [] and state["profile"] is None, state
    assert state["said"] is None and state["left"] == [] and state["unfinished"] == [], state


def test_another_restores_folder_is_never_installed(here, archive):
    """The database names one folder; what a different one holds belongs to other data."""
    here.run("restore", archive, "_write_into_live", killed=True)
    old = here.home / "data" / "restore-20991231T000000000000Z"
    (old / "staged" / "config").mkdir(parents=True)
    (old / "staged" / "config" / "profile.yml").write_text(
        "employment:\n  headline: other\n", encoding="utf-8")
    note = {"source": "other", "other_short": "", "backup_at": "", "backup_version": "",
            "settings": 1, "documents": 0}
    (old / "plan.json").write_text(json.dumps(note), encoding="utf-8")
    state = json.loads(here.run("stuck_start", old.name))
    assert state["profile"] == "theirs" and state["unfinished"] == [], state
    _whole(here.start(), "theirs")


def test_a_second_start_waits_for_the_first_to_finish(here, archive, tmp_path):
    here.run("restore", archive, "_write_into_live", killed=True)
    reached, go_on = tmp_path / "reached", tmp_path / "go-on"
    first = here.popen("paused_start", str(reached), str(go_on))
    try:
        end = time.monotonic() + CHILD_S
        while not reached.exists() and first.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        assert reached.exists(), "the first start never put the profile back"
        second = here.popen("start")
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                second.wait(timeout=5)  # it is waiting, not repairing at the same time
        finally:
            go_on.touch()
        states = [json.loads(here.end(child)) for child in (first, second)]
    finally:
        go_on.touch()
        first.kill()
    for state in states:
        _whole(state, "theirs")
    assert "mine" in here.config("profile.yml.bak").read_text(encoding="utf-8")
    assert states[1]["saved"].count("profile.yml.bak.1") == 0  # saved once, not twice


def test_a_backup_cannot_bring_in_the_marks_of_a_stopped_restore(here, archive, tmp_path):
    """Hostile input: the rows a stopped restore leaves are never taken from a backup."""
    import zipfile

    work = tmp_path / "work"
    with zipfile.ZipFile(archive) as z:
        z.extractall(work)
    con = sqlite3.connect(str(work / "kestrel.db"))
    with con:
        for key, value in (("reset.unfinished", {"keep_keys": False}),
                           ("restore.unfinished", "restore-20260101T000000000000Z"),
                           ("ui.stopped_notice", "restored")):
            con.execute("INSERT INTO setting (key, value, updated_at) VALUES (?, ?, 'x')",
                        (key, json.dumps(value)))
    con.close()
    crafted = tmp_path / "crafted.zip"
    with zipfile.ZipFile(crafted, "w") as z:
        for f in sorted(work.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(work).as_posix())
    here.run("restore", str(crafted), "")
    state = here.start()
    _whole(state, "theirs")
    assert state["said"] is None and state["keys"] is True


# --------------------------------------------------------------------------- Clear everything
CLEAR_STEPS = ("_empty_tables", "one file", "_clear_files", "seed_config", "before the rewrite")


@pytest.mark.parametrize("keep_keys", ["keep", ""])
@pytest.mark.parametrize("step", CLEAR_STEPS)
def test_a_clear_that_is_killed_is_finished(here, step, keep_keys):
    here.run("clear", step, keep_keys, killed=True)
    state = here.start()
    assert state["database"] == [] and state["profile"] is None, state
    assert state["documents"] == [None, None] and state["unfinished"] == [], state
    assert state["keys"] is bool(keep_keys)
    assert state["apply"] != APPLY["mine"]


@pytest.mark.parametrize("step", CLEAR_STEPS[:2])
def test_a_clear_that_was_finished_at_the_start_says_so(here, step):
    here.run("clear", step, "keep", killed=True)
    assert here.start()["said"] == "reset_finished"


def _old_text_after_a_clear_killed_before_the_rewrite(here, start) -> tuple[dict, list[str]]:
    """What START gives, and the database files that still hold the deleted row's text."""
    mark = "Invented Lantern Works of Old"
    con = sqlite3.connect(str(here.home / "data" / "kestrel.db"))
    with con:
        con.execute("INSERT INTO org (name, normalized_name, first_seen_at, last_seen_at) "
                    "VALUES (?, 'old', 'x', 'x')", (mark,))
    con.close()

    def holding() -> list[str]:
        return sorted(p.name for p in (here.home / "data").glob("kestrel.db*")
                      if mark.encode() in p.read_bytes())

    here.run("clear", "before the rewrite", "keep", killed=True)
    assert holding()  # the precondition: the rows are gone and their text is not
    return start(), holding()


def test_a_clear_killed_before_the_rewrite_leaves_no_old_text(here):
    """The rows' text stays in the file until it is rewritten (D-SEC-39638), so a clear that was
    stopped is not finished before that."""
    state, holding = _old_text_after_a_clear_killed_before_the_rewrite(here, here.start)
    assert (state["said"], state["unfinished"], holding) == ("reset_finished", [], [])


def test_a_stopped_clear_whose_database_cannot_be_rewritten_does_not_say_all_is_gone(here):
    def start() -> dict:
        reader = sqlite3.connect(str(here.home / "data" / "kestrel.db"))
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM setting").fetchone()
            return here.start()
        finally:
            reader.close()

    state, _holding = _old_text_after_a_clear_killed_before_the_rewrite(here, start)
    assert state["said"] == "reset_files_in_use" and state["database"] == []


def test_a_clear_killed_before_the_rows_went_leaves_everything(here):
    here.run("clear", "backup_dir", "keep", killed=True)
    state = here.start()
    _whole(state, "mine")
    assert state["said"] is None and state["keys"] is True


def test_what_was_made_after_a_clear_is_never_cleared_again(here):
    here.run("clear", "", "keep")
    here.config("profile.yml").write_text("employment:\n  headline: newer\n", encoding="utf-8")
    state = here.start()
    assert state["profile"] == "newer" and state["said"] is None


def test_a_mark_left_behind_never_clears_an_app_that_went_on(here):
    """If the mark could not be removed after a clear, the app went on and set up its sources:
    what the person made since stays."""
    here.run("clear", "", "keep")
    con = sqlite3.connect(str(here.home / "data" / "kestrel.db"))
    with con:
        assert con.execute("SELECT count(*) FROM source").fetchone()[0]
        con.execute("INSERT INTO setting (key, value, updated_at) VALUES "
                    "('reset.unfinished', '{\"keep_keys\": false}', 'x')")
    con.close()
    here.config("profile.yml").write_text("employment:\n  headline: newer\n", encoding="utf-8")
    state = here.start()
    assert state["profile"] == "newer" and state["keys"] is True
    assert state["said"] is None and state["unfinished"] == []


@pytest.mark.parametrize("keep_keys", ["keep", ""])
@pytest.mark.parametrize("step", ["data", "config"])
def test_the_command_lines_clear_that_is_killed_is_finished(here, step, keep_keys):
    here.run("cli_clear", step, keep_keys, killed=True)
    state = here.start()
    assert state["database"] == [] and state["profile"] is None, state
    assert state["documents"] == [None, None] and state["apply"] != APPLY["mine"], state
    assert state["keys"] is bool(keep_keys) and state["said"] == "reset_finished", state
    here.config("profile.yml").write_text("employment:\n  headline: newer\n", encoding="utf-8")
    assert here.start()["profile"] == "newer"


def test_the_command_lines_clear_that_is_not_stopped_leaves_nothing_to_say(here):
    here.run("cli_clear", "", "")
    assert [p.name for p in here.home.iterdir() if p.name != "logs"] == []
    state = here.start()
    assert state["said"] is None and state["profile"] is None and state["keys"] is False


def test_a_clear_marker_left_behind_never_clears_an_app_that_went_on(here):
    marker = here.home / "reset.unfinished"
    marker.write_text('{"keep_keys": false}', encoding="utf-8")
    os.utime(marker, (1, 1))  # the database here was written since
    state = here.start()
    _whole(state, "mine")
    assert state["said"] is None and state["keys"] is True and not marker.exists()


# --------------------------------------------------------------------------- what the page says
def _client(monkeypatch, said: str | None, first_run: bool = False):
    import asyncio

    from fastapi.testclient import TestClient

    from kestrel import paths
    from kestrel.db.engine import forget_engine, reset_engine
    from kestrel.services import unfinished
    from kestrel.web.app import build_app
    from kestrel.web.pages import setup as setup_page

    asyncio.run(reset_engine())
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    (paths.config_dir() / "profile.yml").unlink(missing_ok=True)
    unfinished.open_database()
    forget_engine()
    if said is not None:
        _put("ui.stopped_notice", said)
    monkeypatch.setattr(setup_page, "FIRST_RUN_REDIRECT", first_run)
    return TestClient(build_app(worker=False), follow_redirects=False)


SAID = {
    "restored": "A restore was interrupted. Kestrel has now finished it, so this is the backup's "
                "data.",
    "kept": "A restore was interrupted before it changed anything. Your data is as it was.",
    "waiting": "A restore was interrupted and some files could not be replaced yet. Restart "
               "Kestrel to finish it.",
    "partly": "A restore was interrupted and could not be finished. The database is the backup's, "
              "but some files may still be the ones from before it. Restore the backup again.",
    "reset_finished": "Clearing your data was interrupted. Kestrel has now finished it.",
    "reset_files_in_use": "Kestrel was reset, but some files were in use and stayed. Close them "
                          "and they can be deleted by hand.",
}


@pytest.mark.usefixtures("_isolate_data_home")
@pytest.mark.parametrize("said", sorted(SAID))
def test_today_says_which_data_this_is_until_it_is_closed(monkeypatch, said):
    import html

    c = _client(monkeypatch, said)
    shown = html.unescape(c.get("/announcements").text)
    assert SAID[said] in shown and 'data-announcement-id="stopped-work"' in shown
    assert SAID[said] in html.unescape(c.get("/announcements").text)  # looking closes nothing
    assert c.post("/announcements/stopped-work/dismiss").text == ""
    assert SAID[said] not in html.unescape(c.get("/announcements").text)
    _put("ui.stopped_notice", said)  # the next stop is said again
    assert SAID[said] in html.unescape(c.get("/announcements").text)


@pytest.mark.usefixtures("_isolate_data_home")
@pytest.mark.parametrize("said", [None, "an unknown word", 7])
def test_today_says_nothing_for_no_word_or_an_unknown_one(monkeypatch, said):
    assert _client(monkeypatch, said).get("/announcements").text.strip() == ""


@pytest.mark.usefixtures("_isolate_data_home")
@pytest.mark.parametrize("said,where", [
    ("reset_finished", "/onboarding?msg=reset_finished"),
    ("reset_files_in_use", "/onboarding?msg=reset_files_in_use"),
    ("kept", "/onboarding"), (None, "/onboarding"),
])
def test_after_a_finished_clear_the_setup_says_so(monkeypatch, said, where):
    c = _client(monkeypatch, said, first_run=True)
    r = c.get("/")
    assert (r.status_code, r.headers["location"]) == (303, where)
    page = c.get(where).text
    assert [s for s in SAID.values() if s in page] == ([SAID[said]] if "msg" in where else [])


# --------------------------------------------------- a command that is the first thing run
@pytest.mark.parametrize("action,step", [("clear", "_clear_files"), ("cli_clear", "config")])
def test_a_key_stored_after_a_clear_that_was_killed_stays(here, action, step):
    """The clear still owed is ended before the key is written, never after it."""
    here.run(action, step, "", killed=True)
    here.run("cli", "provider", "set-key", "frontier", "--key", "invented-new-key")
    state = here.start()
    assert state["database"] == [] and state["profile"] is None, state
    env = here.home / ".env"
    assert env.is_file() and "invented-new-key" in env.read_text(encoding="utf-8")
    assert "INVENTED=1" not in env.read_text(encoding="utf-8")


@pytest.mark.parametrize("step", ["_write_into_live", "_restore_config_files"])
def test_a_backup_made_after_a_restore_that_was_killed_is_of_one_computer(
        here, archive, step, tmp_path):
    here.run("restore", archive, step, killed=True)
    here.run("cli", "backup", "--out", str(tmp_path / "made"))
    third = Computer(tmp_path / "third")
    third.run("prepare", "mine")
    (made,) = (tmp_path / "made").glob("*.zip")
    third.run("restore", str(made))
    state = third.start()
    _whole(state, "theirs")
    assert state["said"] is None, state


def test_a_choice_made_after_a_clear_that_was_killed_does_not_keep_the_old_files(here):
    here.run("cli_clear", "data", "", killed=True)
    here.run("cli", "provider", "use", "frontier", "invented/model")
    state = here.start()
    assert state["profile"] is None and state["keys"] is False, state
    assert state["said"] == "reset_finished", state


@pytest.mark.parametrize("command", [("db", "current"), ("provider", "status"), ("version",)])
def test_any_command_ends_a_restore_that_was_killed_before_it_reads(here, archive, command):
    here.run("restore", archive, "_write_into_live", killed=True)
    here.run("cli", *command)
    state = json.loads(here.run("state"))
    _whole(state, "theirs")
    assert state["said"] == "restored", state


def test_every_start_opens_the_database_through_the_step_that_ends_an_earlier_stop():
    """A new command that upgrades the live database itself would read half-restored data."""
    from kestrel.services import unfinished

    root = Path(unfinished.__file__).resolve().parents[1]
    calls = [f.relative_to(root).as_posix() for f in root.rglob("*.py")
             if "migrate.run_migrations()" in f.read_text(encoding="utf-8")]
    assert calls == ["services/unfinished.py"]
