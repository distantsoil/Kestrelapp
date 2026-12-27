"""#163 A5 (outcome half, design F9, F11, F12; texts M6, M7a, M7b, M8c approved 2026-12-18): when a
restore or a reset has changed the data and a later setup step fails, Kestrel says so, in the
approved words, with code DAT-011. It never says the change did not happen, and never that it all
went well.

Restore: the answer shows M6 (plus the file detail when files failed too) and carries the new draft
epoch when the epoch moved, so the tab that ran it drops drafts typed against the replaced data.
Reset: Settings > System shows M7a, or M7b when files also stayed; never the onboarding as if it
worked. A refusal before the change keeps today's words.

The restore and reset harness is the one in tests/test_maintenance_owner.py: every slow step is a
fake. Offline, invented text only."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import test_maintenance_owner as owner_tests
from tests.test_maintenance_owner import (
    _drive,
    _fake_reset_steps,
    _fake_restore_steps,
    _settle,
    _start,
    _Upload,
)

maint = owner_tests.maint  # the fixture: every precondition these tests assert on

M6 = ("Your data was restored, but Kestrel could not finish refreshing it. Restart Kestrel to "
      "try again.")
M7A = ("Your data was cleared, but Kestrel could not finish setting up again. Restart Kestrel. "
       "Your backup is in the Kestrel-backups folder beside your data folder.")
M7B = ("Kestrel cleared the database, but some files or setup steps could not be finished. "
       "Restart Kestrel. Your backup is in the Kestrel-backups folder beside your data folder.")
M8C = ("Data changed, but setup needs attention",
       "The database change finished. Some files or setup steps could not be finished.",
       "Restart Kestrel. Your earlier data was saved before anything changed; the message where "
       "you started the change says where.")

# The restore's put-back steps: (the attribute that is replaced, where it lives).
RESTORE_STEPS = ["reset_cache", "ensure_tunnel_key", "_forget_caches", "_seed_shipped_sources",
                 "_seed_shipped_layouts", "_load_enabled_tracks", "new_epoch"]
RESET_STEPS = ["seed_config", "_forget_caches", "_seed_shipped_sources", "_seed_shipped_layouts",
               "_load_enabled_tracks"]


class _Invented(Exception):
    """A failure no real step raises."""


def _owner_of(state, recorded: str):
    from kestrel import paths
    from kestrel.services import import_draft
    from kestrel.services import reset as reset_mod
    from kestrel.web import auth as auth_mod

    return {
        "reset_cache": auth_mod,
        "ensure_tunnel_key": auth_mod,
        "_forget_caches": reset_mod,
        "seed_config": paths,
        "new_epoch": import_draft,
    }.get(recorded, state.app)


def _fail(state, monkeypatch, recorded: str) -> _Invented:
    boom = _Invented(f"invented failure text of {recorded}")

    def failing(*_a, **_kw):
        state.calls.append(recorded)
        raise boom

    monkeypatch.setattr(_owner_of(state, recorded), recorded, failing)
    return boom


def _result(parts_failed=()):
    """What a restore that wrote the database returns: the copy saved before it, no notes."""
    return SimpleNamespace(
        parts_failed=list(parts_failed),
        pre_restore_backup=Path("invented-folder") / "kestrel.db.pre-restore-1",
        notes=lambda: ["Invented first note."] if parts_failed else [],
        summary_lines=lambda: ["Invented summary line."],
    )


def _restore_result(state, monkeypatch, parts_failed=()):
    from kestrel.services import backup as backup_mod

    async def restore_while_running(*_a, **_kw):
        state.calls.append("restore_while_running")
        await asyncio.sleep(0)
        return _result(parts_failed)

    monkeypatch.setattr(backup_mod, "restore_while_running", restore_while_running)


class _FromSettings:
    """The restore as Settings > Your data sends it."""

    async def form(self):
        return {"backup_file": _Upload(), "from_settings": "1"}


async def _restore(state, from_settings: bool):
    from kestrel.web.pages import settings as settings_page

    start = (lambda: settings_page.restore_from_upload(_FromSettings())) if from_settings \
        else _start("restore")
    task, _k = await _drive(start)
    await _settle(state, 1000)
    assert task.exception() is None, f"the restore ended with {task.exception()!r}"
    return task.result()


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def _code_line() -> str:
    from kestrel.web.errors import code_html

    return code_html("DAT-011")


# ------------------------------------------------------------------------------------- restore
@pytest.mark.parametrize("step", RESTORE_STEPS)
async def test_a_restore_whose_setup_step_fails_says_m6_and_never_complete(step, maint,
                                                                            monkeypatch):
    _fake_restore_steps(maint, monkeypatch, refuse_at_wait=False)
    _fail(maint, monkeypatch, step)

    r = await _restore(maint, from_settings=False)

    body = r.body.decode()
    assert M6 in body, body
    assert "Restore complete" not in body and "Restore partly complete" not in body
    assert _code_line() in body


async def test_a_restore_from_settings_says_m6_names_the_earlier_copy_and_moves_the_tab(
    maint, monkeypatch
):
    _fake_restore_steps(maint, monkeypatch, refuse_at_wait=False)
    _restore_result(maint, monkeypatch)
    _fail(maint, monkeypatch, "_seed_shipped_sources")

    r = await _restore(maint, from_settings=True)

    body = r.body.decode()
    said = f"{M6} Earlier data saved as kestrel.db.pre-restore-1."
    assert 'data-testid="st-restored"' in body and "st-note--bad" in body
    assert _text(body) == f"{said} Code DAT-011", _text(body)
    assert _code_line() in body
    trigger = json.loads(r.headers["HX-Trigger"])
    # The epoch moved (its step ran), so the answer carries it to the tab (reviewer note on A5).
    assert trigger["kestrel-data-epoch"] == "e-1"
    assert trigger["k-toast"] == {"message": said, "timeout": 9000, "tone": "warn"}


async def test_a_restore_whose_epoch_step_failed_names_no_epoch(maint, monkeypatch):
    _fake_restore_steps(maint, monkeypatch, refuse_at_wait=False)
    _restore_result(maint, monkeypatch)
    _fail(maint, monkeypatch, "new_epoch")

    r = await _restore(maint, from_settings=True)

    assert _text(r.body.decode()).startswith(M6)
    assert "kestrel-data-epoch" not in json.loads(r.headers["HX-Trigger"])


async def test_a_restore_with_failed_files_and_a_failed_step_says_both_in_one_line(
    maint, monkeypatch
):
    """F12: M6 plus the file detail (the kept M9 sentence), one warning tone, one backup label."""
    _fake_restore_steps(maint, monkeypatch, refuse_at_wait=False)
    _restore_result(maint, monkeypatch, parts_failed=["config"])
    _fail(maint, monkeypatch, "_load_enabled_tracks")

    r = await _restore(maint, from_settings=True)

    body = r.body.decode()
    assert _text(body) == (
        f"{M6} Restored the database from invented-backup.zip, but the config could not be "
        "restored. Restore the same backup again to try them once more. Earlier data saved as "
        "kestrel.db.pre-restore-1. Code DAT-011"
    ), _text(body)
    assert body.count("st-note--bad") == 1 and body.count("Earlier data saved as") == 1


async def test_a_clean_restore_keeps_todays_words_and_no_code(maint, monkeypatch):
    _fake_restore_steps(maint, monkeypatch, refuse_at_wait=False)
    _restore_result(maint, monkeypatch)

    r = await _restore(maint, from_settings=True)

    body = r.body.decode()
    assert _text(body) == ("Restored from invented-backup.zip. Earlier data saved as "
                           "kestrel.db.pre-restore-1.")
    assert "st-note--good" in body and "DAT-011" not in body
    assert json.loads(r.headers["HX-Trigger"])["kestrel-data-epoch"] == "e-1"


async def test_a_restore_refused_before_the_change_keeps_todays_words(maint, monkeypatch):
    _fake_restore_steps(maint, monkeypatch, refuse_at_wait=True)

    r = await _restore(maint, from_settings=True)

    assert _text(r.body.decode()) == (
        "Kestrel is in the middle of a run, so nothing was restored. Try again in a minute.")


# --------------------------------------------------------------------------------------- reset
@pytest.mark.parametrize("step", RESET_STEPS)
async def test_a_reset_whose_setup_step_fails_ends_unfinished_naming_its_cause(step, maint,
                                                                             monkeypatch):
    from kestrel.services import reset as reset_mod

    _fake_reset_steps(maint, monkeypatch, refuse_at_wait=False)
    boom = _fail(maint, monkeypatch, step)

    task, _k = await _drive(_start("reset"))
    await _settle(maint, 1000)

    exc = task.exception()
    assert isinstance(exc, reset_mod.SetupUnfinished), repr(exc)
    assert exc.__cause__ is boom and exc.files_failed is False
    assert exc.code == "DAT-011"


async def test_a_reset_with_files_kept_and_a_failed_step_marks_files_failed(maint, monkeypatch):
    from kestrel.services import reset as reset_mod

    _fake_reset_steps(maint, monkeypatch, refuse_at_wait=False)
    monkeypatch.setattr(reset_mod, "_clear_files",
                        lambda _keep: ([], [], ["data/documents"]))
    _fail(maint, monkeypatch, "_seed_shipped_layouts")

    task, _k = await _drive(_start("reset"))
    await _settle(maint, 1000)

    exc = task.exception()
    assert isinstance(exc, reset_mod.SetupUnfinished) and exc.files_failed is True


async def test_a_reset_whose_file_clearing_raised_and_a_step_failed_marks_files_failed(
    maint, monkeypatch
):
    from kestrel.services import reset as reset_mod

    _fake_reset_steps(maint, monkeypatch, refuse_at_wait=False)

    def clearing_raises(_keep):
        raise _Invented("invented clearing failure")

    monkeypatch.setattr(reset_mod, "_clear_files", clearing_raises)
    _fail(maint, monkeypatch, "_seed_shipped_sources")

    task, _k = await _drive(_start("reset"))
    await _settle(maint, 1000)

    exc = task.exception()
    assert isinstance(exc, reset_mod.SetupUnfinished) and exc.files_failed is True


# ------------------------------------------------------------------- reset, Settings > System
def _epoch(text: str) -> str:
    m = re.search(r'data-k-epoch="([^"]+)"', text)
    assert m, "the page carries no epoch"
    return m.group(1)


def _post_reset(c):
    return c.post("/onboarding/restart", data={"choice": "clear", "confirm": "RESET",
                                               "keep_keys": "on"}, follow_redirects=False)


def _shows(c, location: str, sentence: str) -> None:
    from kestrel.web.errors import code_html

    page = c.get(location).text
    assert sentence in page
    after = page[page.index(sentence):]
    assert code_html("DAT-011") in after[:600], "the code does not follow the sentence"


@pytest.mark.usefixtures("_isolate_data_home")
@pytest.mark.parametrize(("files_failed", "key", "sentence"),
                         [(False, "reset_unfinished", M7A), (True, "reset_unfinished_files", M7B)])
def test_a_reset_whose_setup_failed_stays_on_settings_system(files_failed, key, sentence,
                                                             monkeypatch):
    from test_onboarding import _app as onboarding_app

    from kestrel.services import reset as reset_mod

    async def unfinished(*_a, **_k):
        exc = reset_mod.SetupUnfinished()
        exc.files_failed = files_failed
        raise exc

    monkeypatch.setattr(reset_mod, "reset_in_app", unfinished)
    c = onboarding_app()
    before = _epoch(c.get("/documents").text)
    r = _post_reset(c)
    assert r.status_code == 303
    assert r.headers["location"] == f"/settings?msg={key}#system"
    # The data changed, so drafts typed against it are stale.
    assert _epoch(c.get("/documents").text) != before
    _shows(c, r.headers["location"], sentence)


@pytest.mark.usefixtures("_isolate_data_home")
@pytest.mark.parametrize(("failed", "key", "sentence"),
                         [([], "reset_unfinished", M7A),
                          (["an-invented-file.pdf"], "reset_unfinished_files", M7B)])
def test_a_reset_whose_onboarding_restart_failed_never_opens_onboarding(failed, key, sentence,
                                                                        monkeypatch):
    """F11: the data was cleared, the onboarding could not be restarted: say so on Settings >
    System, never redirect to the onboarding as if it worked."""
    from test_onboarding import _app as onboarding_app

    from kestrel.services import onboarding as ob
    from kestrel.services import reset as reset_mod

    async def cleared(*_a, **_k):
        return SimpleNamespace(failed=list(failed))

    async def restart_fails(_s):
        raise _Invented("invented restart failure")

    monkeypatch.setattr(reset_mod, "reset_in_app", cleared)
    monkeypatch.setattr(ob, "restart", restart_fails)
    c = onboarding_app()
    before = _epoch(c.get("/documents").text)
    r = _post_reset(c)
    assert r.status_code == 303
    assert r.headers["location"] == f"/settings?msg={key}#system"
    assert _epoch(c.get("/documents").text) != before
    _shows(c, r.headers["location"], sentence)


# ------------------------------------------------------------------------------ the words
def test_dat_011_is_registered_with_the_approved_words():
    from kestrel import error_codes

    entry = error_codes.get("DAT-011")
    assert (entry.title, entry.meaning, entry.fix) == M8C
    assert entry.area == "DAT"


def test_the_reset_notices_are_the_approved_words_with_dat_011():
    from kestrel.services import reset as reset_mod
    from kestrel.web import flash

    assert flash.FLASH_MESSAGES["reset_unfinished"] == M7A
    assert flash.FLASH_MESSAGES["reset_unfinished_files"] == M7B
    assert flash.flash_code("reset_unfinished") == reset_mod.SetupUnfinished.code == "DAT-011"
    assert flash.flash_code("reset_unfinished_files") == "DAT-011"


def test_no_new_word_holds_an_em_dash():
    for text in (M6, M7A, M7B, *M8C):
        assert "—" not in text and "–" not in text


def _settings_flash_class(c, key: str) -> str:
    m = re.search(r'<p class="([^"]+)" role="status" data-testid="flash">',
                  c.get(f"/settings?msg={key}").text)
    assert m, "Settings shows no flash line"
    return m.group(1)


@pytest.mark.usefixtures("_isolate_data_home")
@pytest.mark.parametrize("key", ["reset_unfinished", "reset_unfinished_files", "reset_busy"])
def test_a_coded_failure_notice_on_settings_is_in_the_warning_tone(key):
    """Owner, 2026-12-18: a notice that carries an error code is a failure, so its Settings line
    uses the warning tone, never the good one."""
    from test_onboarding import _app as onboarding_app

    assert _settings_flash_class(onboarding_app(), key).split() == ["st-note", "st-note--bad"]


@pytest.mark.usefixtures("_isolate_data_home")
def test_an_uncoded_notice_on_settings_keeps_its_tone():
    from test_onboarding import _app as onboarding_app

    assert _settings_flash_class(onboarding_app(), "reset_confirm_needed").split() == [
        "st-note", "st-note--good"]
