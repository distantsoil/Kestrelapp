"""Making a backup when settings.yml holds a date that cannot exist (D-DATA-39104).

`a: 2026-13-45` is YAML that reads as a date and then fails as one, with an error that is not a
YAML error. A backup takes such a file as it is, like any other file it cannot read, and never
fails over it. The pages and the download are not tested here: with a settings file nobody can
read, every request stops where the settings are loaded, before any route. Cloud-safe: no
network."""

from __future__ import annotations

import zipfile

import pytest

from kestrel.services import backup as bk
from tests import test_notice_owed_368 as n
from tests import test_restore_damaged_settings as d
from tests.test_restore_damaged_settings import _no_settings_file_left  # noqa: F401 (a fixture)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

DATES = ["a: 2026-13-45\n", "a: 2026-02-30\n", "a: 2026-01-01 25:61:00\n",
         "llm:\n  when: 0000-00-00\n"]


@pytest.mark.parametrize("text", DATES)
def test_a_backup_is_made_with_an_impossible_date_in_the_settings_file(tmp_path, text):
    n._fresh_db()
    d._live_yml().write_bytes(text.encode("utf-8"))  # exact bytes, also on Windows
    left_out: list[str] = []
    archive = bk.create_backup(tmp_path, left_out=left_out)
    with zipfile.ZipFile(archive) as z:
        assert z.read("config/settings.yml").decode("utf-8") == text
    assert left_out == []


@pytest.mark.parametrize("text", DATES)
def test_such_a_file_that_names_a_setting_of_this_computer_only_is_left_out_and_said(
        tmp_path, text):
    n._fresh_db()
    d._live_yml().write_text(text + "ui:\n  support_details: true\n", encoding="utf-8")
    left_out: list[str] = []
    archive = bk.create_backup(tmp_path, left_out=left_out)
    with zipfile.ZipFile(archive) as z:
        assert "config/settings.yml" not in z.namelist()
        assert bk.SETTINGS_LEFT_OUT in z.read(bk.LEFT_OUT_NOTE).decode("utf-8")
    assert left_out == [f"config/settings.yml: {bk.SETTINGS_LEFT_OUT}."]


@pytest.mark.parametrize("text", DATES)
def test_a_profile_with_an_impossible_date_is_refused_in_words(text):
    """The same error from the same parser, where a profile is imported."""
    with pytest.raises(bk.InvalidProfileError):
        bk.import_profile(text.encode("utf-8"))
