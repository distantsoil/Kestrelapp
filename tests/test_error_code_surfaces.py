"""#174 batch D: every surface that shows a DAT or IMP error's sentence shows its code under it.

The code comes from the same exception as the sentence (kestrel.errors.error_code, KF-038), so a
page never shows a code that disagrees with its words. Offline: TestClient on the real app with a
throwaway data home, typer's runner for the command line; no browser, no model, no network.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from kestrel import error_codes
from kestrel.errors import UserFacingError, error_code
from kestrel.web.errors import CODE_HEADER, code_headers, code_html
from tests.test_hosted_mode import _fresh_app

PLANTED = "planted-text-that-must-not-show"


# ------------------------------------------------------------------------------ the helpers
def test_error_code_is_the_kind_of_errors_registered_code_and_nothing_else():
    from kestrel.services.backup import DatabaseRefused, InvalidBackupError

    assert error_code(InvalidBackupError(PLANTED)) == "DAT-001"
    assert error_code(DatabaseRefused("link")) == "DAT-002"
    assert error_code(UserFacingError(PLANTED)) is None  # the base shows no code
    assert error_code(ValueError("DAT-001")) is None  # never read from an exception's text
    assert error_code(OSError("DAT-001")) is None


def test_an_unregistered_code_shows_nothing(monkeypatch):
    class Odd(UserFacingError):
        code = "DAT-999"

    assert error_codes.lookup("DAT-999") is None
    assert error_code(Odd(PLANTED)) is None


def test_the_code_line_and_header_say_the_code_or_nothing():
    assert code_html("DAT-002") == (
        '<a class="k-err-code k-code-link" data-testid="error-code" href="/help#dat-002">'
        "Code DAT-002</a>"
    )
    assert code_html(None) == ""
    assert code_headers("DAT-002") == {CODE_HEADER: "DAT-002"}
    assert code_headers(None) == {}


# ------------------------------------------------------------------------------ IMP kinds
IMP_KINDS = {
    "kestrel.docs.convert:UnsupportedFormat": "IMP-001",
    "kestrel.docs.convert:FileTooLarge": "IMP-002",
    "kestrel.docs.convert:NoExtractableText": "IMP-003",
    "kestrel.docs.convert:ConvertError": "IMP-004",
    "kestrel.docs.imports:ImportRejected": "IMP-005",
    "kestrel.docs.imports:ImportTrackRefused": "IMP-006",
    "kestrel.docs.imports:ProofPointsNotSaved": "IMP-007",
    "kestrel.services.backup:InvalidProfileError": "IMP-008",
    "kestrel.services.xlsx_text:SpreadsheetError": "IMP-009",
    "kestrel.research.connections:ConnectionsFileError": "IMP-010",
    "kestrel.services.profile_photo:PhotoError": "IMP-011",
}


@pytest.mark.parametrize("qualified, code", sorted(IMP_KINDS.items()))
def test_each_import_error_kind_carries_its_approved_code(qualified, code):
    import importlib

    module, name = qualified.split(":")
    cls = getattr(importlib.import_module(module), name)
    assert cls.code == code
    assert error_codes.get(code).area == "IMP"


# ------------------------------------------------------------------------------ DAT surfaces
def _refuse_backup(monkeypatch):
    from kestrel.services import backup as bs

    def refuse(*_a, **_k):
        raise bs.DatabaseRefused("link")

    monkeypatch.setattr(bs, "create_backup_to_temp", refuse)


def test_backup_download_refusal_shows_dat_002_under_the_sentence(monkeypatch):
    _refuse_backup(monkeypatch)
    r = _fresh_app().get("/backup/download")
    assert r.status_code == 409
    assert "Could not build the backup:" in r.text
    assert r.text.index("Could not build the backup:") < r.text.index(code_html("DAT-002"))


def test_settings_backup_refusal_names_dat_002(monkeypatch):
    _refuse_backup(monkeypatch)
    r = _fresh_app().get("/settings/data/backup")
    assert r.status_code == 409
    assert r.headers[CODE_HEADER] == "DAT-002"
    assert r.text.startswith("Could not build the backup:")
    assert r.text.endswith("\nCode DAT-002")


def test_unreadable_database_details_show_dat_008_never_dat_002(monkeypatch, tmp_path):
    """#174 review: DAT-002 says the data file is a link, not a plain file or has a second name.
    When its details could not be read at all, that is not proven, so DAT-002 never shows; the
    approved code for it is DAT-008 (W6, item 115)."""
    from kestrel import paths
    from kestrel.services import backup as bs

    def unreadable(_path):
        raise PermissionError(13, "Permission denied", PLANTED)

    db = tmp_path / "kestrel.db"
    db.write_bytes(b"")
    monkeypatch.setattr(paths.os, "lstat", unreadable)
    with pytest.raises(bs.DatabaseRefused) as caught:
        bs._refuse_a_linked_database(db)
    assert error_code(caught.value) == "DAT-008"
    assert bs.database_refused_reason(caught.value).startswith(paths.DATABASE_UNCHECKED)


def test_settings_backup_with_unreadable_database_details_shows_dat_008(monkeypatch):
    from kestrel import paths
    from kestrel.services import backup as bs

    def refuse(*_a, **_k):
        bs._refuse_a_linked_database(paths.db_path())

    monkeypatch.setattr(paths, "database_refusal", lambda _db: paths.DATABASE_UNCHECKED)
    monkeypatch.setattr(bs, "create_backup_to_temp", refuse)
    r = _fresh_app().get("/settings/data/backup")
    assert r.status_code == 409 and r.text.startswith("Could not build the backup:")
    assert r.headers[CODE_HEADER] == "DAT-008" and r.text.endswith("\nCode DAT-008")
    assert "DAT-002" not in r.text


def test_settings_backup_os_failure_names_no_code(monkeypatch):
    from kestrel.services import backup as bs

    def boom(*_a, **_k):
        raise PermissionError(13, "Permission denied", PLANTED)

    monkeypatch.setattr(bs, "create_backup_to_temp", boom)
    r = _fresh_app().get("/settings/data/backup")
    assert r.status_code == 500
    assert CODE_HEADER not in r.headers and "Code " not in r.text


def test_training_with_an_unusable_key_answers_dat_005(monkeypatch):
    from kestrel.learning import reranker, signing

    async def refuse(*_a, **_k):
        raise signing.SigningKeyUnavailable(PLANTED)

    monkeypatch.setattr(reranker, "train_reranker", refuse)
    r = _fresh_app().post("/api/learning/train")
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "DAT-005" and PLANTED not in body["reason"]


def _refuse_save(monkeypatch, exc):
    from kestrel.services import profile_edit as pe

    def refuse(*_a, **_k):
        raise exc

    monkeypatch.setattr(pe, "save_section", refuse)


def test_a_refused_profile_save_carries_dat_006_with_its_sentence(monkeypatch):
    from kestrel.services import profile_edit as pe

    _refuse_save(monkeypatch, pe.ProfileEditError("That date is not valid."))
    r = _fresh_app().post("/profile/employment/about", data={"first_name": "Pat"})
    event = json.loads(r.headers["HX-Trigger"])["pf-save-refused"]
    assert event == {"message": "That date is not valid.", "code": "DAT-006"}


def test_a_profile_save_that_fails_on_disk_carries_no_code(monkeypatch):
    _refuse_save(monkeypatch, PermissionError(13, "Permission denied", PLANTED))
    r = _fresh_app().post("/profile/employment/about", data={"first_name": "Pat"})
    event = json.loads(r.headers["HX-Trigger"])["pf-save-refused"]
    assert "code" not in event and PLANTED not in event["message"]


def test_a_refused_start_fresh_names_dat_006(monkeypatch):
    from kestrel.services import profile_edit as pe

    def refuse():
        raise pe.ProfileEditError(pe.FRESH_NOT_NEEDED)

    monkeypatch.setattr(pe, "start_fresh", refuse)
    r = _fresh_app().post("/profile/start-fresh")
    assert r.status_code == 409 and r.headers[CODE_HEADER] == "DAT-006"


@pytest.mark.parametrize("kind", ["NoEarlierVersion", "EarlierVersionUnreadable"])
def test_an_undo_with_nothing_to_go_back_to_names_dat_007(monkeypatch, kind):
    from kestrel.services import profile_edit as pe

    monkeypatch.setattr(pe, "undo_token", lambda: "0123456789abcdef")

    def refuse():
        raise getattr(pe, kind)(PLANTED)

    monkeypatch.setattr(pe, "restore_backup", refuse)
    r = _fresh_app().post("/profile/undo", data={"token": "0123456789abcdef"})
    assert r.status_code == 409 and r.headers[CODE_HEADER] == "DAT-007"


@pytest.mark.parametrize("path", ["/proof-points/narrative", "/proof-points/apply"])
def test_a_refused_proof_points_save_shows_dat_006(monkeypatch, path):
    from kestrel.services import profile_edit as pe
    from kestrel.services import proof_refresh as pr

    _refuse_save(monkeypatch, pe.ProfileEditError("That date is not valid."))
    monkeypatch.setattr(pr, "apply_rows", lambda points, plan, approved: (points, 1))
    r = _fresh_app().post(path, data={"track": "employment", "narrative": "x", "row": ["a"]})
    assert "That date is not valid." in r.text
    assert r.text.index("That date is not valid.") < r.text.index(code_html("DAT-006"))


def test_a_refused_shortest_project_save_shows_dat_006(monkeypatch):
    from kestrel.services import profile_edit as pe

    _refuse_save(monkeypatch, pe.ProfileEditError("That date is not valid."))
    r = _fresh_app().post("/settings/roles/number",
                          data={"track": "consulting", "key": "short", "value": "3"})
    assert "Could not save that: That date is not valid." in r.text
    assert code_html("DAT-006") in r.text


def test_a_refused_weeks_undo_answers_dat_006(monkeypatch):
    from kestrel.services import profile_edit as pe
    from kestrel.web.pages import settings_roles

    _refuse_save(monkeypatch, pe.ProfileEditError(PLANTED))
    monkeypatch.setattr(settings_roles, "load_profile", lambda track: None)
    r = _fresh_app().post("/settings/roles/weeks/undo?prev=14&now=None")
    assert r.json()["code"] == "DAT-006" and PLANTED not in r.text


def test_the_wizard_shows_dat_006_under_a_refused_about_you_save(monkeypatch):
    from kestrel.services import profile_edit as pe

    _refuse_save(monkeypatch, pe.ProfileEditError("That date is not valid."))
    r = _fresh_app().post("/onboarding/save/about",
                          data={"first_name": "Pat", "track": ["employment"]},
                          headers={"HX-Request": "true"})
    assert "That date is not valid." in r.text
    assert r.text.index("That date is not valid.") < r.text.index(code_html("DAT-006"))


# ------------------------------------------------------------------------------ command line
def test_the_backup_command_prints_dat_002_under_the_sentence(monkeypatch):
    from kestrel import cli
    from kestrel.services import backup as bs

    def refuse(*_a, **_k):
        raise bs.DatabaseRefused("link")

    monkeypatch.setattr(bs, "create_backup", refuse)
    r = CliRunner().invoke(cli.app, ["backup"])
    assert r.exit_code == 1
    lines = r.output.strip().splitlines()
    assert lines[-2].startswith("Could not build the backup:") and lines[-1] == "Code DAT-002"


def test_the_restore_command_prints_dat_001_under_the_refusal(monkeypatch):
    from kestrel import cli
    from kestrel.services import backup as bs

    def refuse(_path):
        raise bs.InvalidBackupError("That file is not a Kestrel backup.")

    monkeypatch.setattr(cli, "_app_is_running", lambda: False)
    monkeypatch.setattr(bs, "restore_backup", refuse)
    r = CliRunner().invoke(cli.app, ["restore", "nothing.zip"])
    assert r.exit_code == 1
    lines = r.output.strip().splitlines()
    assert lines[-2] == "Restore refused: That file is not a Kestrel backup."
    assert lines[-1] == "Code DAT-001"


# ------------------------------------------------------------------------------ IMP surfaces
def _code_follows(text: str, sentence: str, code: str) -> None:
    """`sentence` is on the page and the code line comes after it."""
    assert sentence in text
    assert text.index(sentence) < text.index(code_html(code)), text


@pytest.mark.parametrize("name, size, code", [
    ("notes.xyz", 5, "IMP-001"),
    ("resume.txt", 10 * 1024 * 1024 + 1, "IMP-002"),
], ids=["unsupported", "too-large"])
def test_a_refused_upload_shows_its_import_code(name, size, code):
    r = _fresh_app().post("/api/documents/import/read",
                          files={"file": (name, b"x" * size, "text/plain")})
    assert 'data-testid="import-error"' in r.text
    assert code_html(code) in r.text


def test_an_unreadable_file_that_is_no_conversion_error_shows_no_code(monkeypatch):
    from kestrel.docs import convert

    def crash(*_a, **_k):
        raise RuntimeError(PLANTED)

    monkeypatch.setattr(convert, "convert_to_markdown", crash)
    r = _fresh_app().post("/api/documents/import/read",
                          files={"file": ("resume.txt", b"hello", "text/plain")})
    assert 'data-testid="import-error"' in r.text and "k-err-code" not in r.text


def _refuse_accept(monkeypatch, exc):
    from types import SimpleNamespace

    from kestrel.docs import imports
    from kestrel.llm import schemas

    monkeypatch.setattr(schemas.P7ResumeImport, "model_validate_json",
                        classmethod(lambda cls, _s: SimpleNamespace(proof_points=[])))

    async def refuse(*_a, **_k):
        raise exc

    monkeypatch.setattr(imports, "accept_import", refuse)
    return _fresh_app().post("/api/documents/import/accept",
                             data={"text": "x", "proposal_json": "{}"})


def test_a_rejected_import_shows_imp_005(monkeypatch):
    from kestrel.docs.imports import ImportRejected

    r = _refuse_accept(monkeypatch, ImportRejected(PLANTED))
    assert code_html("IMP-005") in r.text and PLANTED not in r.text


def test_an_import_for_an_unknown_track_shows_imp_006(monkeypatch):
    from kestrel.docs.imports import ImportTrackRefused

    r = _refuse_accept(monkeypatch, ImportTrackRefused(PLANTED))
    assert code_html("IMP-006") in r.text and PLANTED not in r.text


def test_proof_points_not_saved_shows_imp_007_under_its_sentence(monkeypatch):
    from kestrel.docs.imports import ProofPointsNotSaved

    r = _refuse_accept(monkeypatch, ProofPointsNotSaved(7, "permission was denied"))
    _code_follows(r.text, "could not be added to your profile", "IMP-007")
    assert r.text.index(code_html("IMP-007")) < r.text.index("Open the resume")


def test_a_refused_profile_file_shows_imp_008():
    r = _fresh_app().post("/backup/import-profile",
                          files={"profile_file": ("profile.yml", b"a: [", "application/yaml")})
    assert 'class="warnbox"' in r.text
    assert code_html("IMP-008") in r.text


def test_an_unreadable_spreadsheet_shows_imp_009_under_the_sentence(monkeypatch):
    from kestrel.services import xlsx_text

    def refuse(_data):
        raise xlsx_text.SpreadsheetError("Kestrel could not read this spreadsheet.")

    monkeypatch.setattr(xlsx_text, "looks_like_xlsx", lambda _data: True)
    monkeypatch.setattr(xlsx_text, "to_csv", refuse)
    r = _fresh_app().post("/settings/data/applied/read",
                          files={"file": ("apps.xlsx", b"PK", "application/octet-stream")})
    assert 'data-testid="st-imp-error"' in r.text
    _code_follows(r.text, "Kestrel could not read this spreadsheet.", "IMP-009")


def test_an_unreadable_connections_file_shows_imp_010_under_the_sentence():
    r = _fresh_app().post("/settings/data/contacts/read",
                          files={"file": ("c.csv", b"just,some\nother,columns\n", "text/csv")})
    assert 'data-testid="st-ct-error"' in r.text
    assert code_html("IMP-010") in r.text


def test_a_refused_photo_shows_imp_011_on_profile_and_in_settings():
    files = {"photo": ("me.png", b"not a picture", "image/png")}
    client = _fresh_app()
    r = client.post("/profile/photo", files=files)
    assert 'data-testid="photo-problem"' in r.text and code_html("IMP-011") in r.text
    said = client.post("/settings/prefs/avatar/photo", files=files).json()
    assert said["ok"] is False and said["code"] == "IMP-011"


# ------------------------------------------------------------------------------ flash notices
def test_a_failure_notice_carries_the_code_of_the_error_it_reports():
    from kestrel.services import reset
    from kestrel.web import flash

    assert flash.flash_code("reset_busy") == reset.ResetBusy.code == "DAT-003"
    assert flash.flash_code("reset_backup_failed") == reset.ResetBackupFailed.code == "DAT-004"
    assert flash.flash_code("reset_unfinished") == reset.SetupUnfinished.code == "DAT-011"
    assert flash.flash_code("reset_unfinished_files") == reset.SetupUnfinished.code
    coded = {k for k in flash.FLASH_MESSAGES if flash.flash_code(k)}
    assert coded == {"reset_busy", "reset_backup_failed", "reset_unfinished",
                     "reset_unfinished_files"}
    assert flash.flash_code("not-a-notice") is None and flash.flash_code(None) is None


@pytest.mark.parametrize("path", ["/settings", "/settings/system"])
def test_a_failure_notice_shows_its_code_under_the_sentence(path):
    from kestrel.web.flash import FLASH_MESSAGES

    r = _fresh_app().get(f"{path}?msg=reset_busy")
    _code_follows(r.text, FLASH_MESSAGES["reset_busy"], "DAT-003")
    r = _fresh_app().get(f"{path}?msg=reset_confirm_needed")
    assert FLASH_MESSAGES["reset_confirm_needed"] in r.text and "k-err-code" not in r.text
