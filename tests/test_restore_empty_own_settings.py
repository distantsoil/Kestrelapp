"""A restore onto a settings file of this computer's that holds nothing (D-PRIV-39103).

Invariant: a restore never turns online use on and never loosens Confidential mode; what cannot
be read is held and the person is told. A settings file with nothing in it (cut short by a sync
or a full disk) says nothing about what it held, so it is treated as one nobody can read: it is
saved, replaced, Confidential mode counts as on and online models go off. Cloud-safe: crafted
archives over a migrated SQLite file, no network."""

from __future__ import annotations

import pytest

from kestrel.services import backup as bk
from kestrel.services.backup_preview import preview_backup
from tests import test_notice_owed_368 as n
from tests import test_restore_damaged_settings as d
from tests.test_hosted_mode import _db_settings
from tests.test_restore_damaged_settings import _no_settings_file_left  # noqa: F401 (a fixture)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

EMPTY = {"nothing": b"", "newline": b"\n", "spaces": b"  \n\t\n", "comment": b"# settings\n",
         "marker": b"---\n", "null": b"~\n", "bom": b"\xef\xbb\xbf"}


@d.TICKED
@pytest.mark.parametrize("with_file", [False, True])
@pytest.mark.parametrize("kind", sorted(EMPTY))
def test_an_empty_own_file_is_replaced_and_nothing_gets_looser(tmp_path, kind, with_file, ticked):
    archive = d._crafted(
        tmp_path, {"max_posting_age_days": 31}, d._shipped() if with_file else None)
    live = d._live_yml()
    live.write_bytes(EMPTY[kind])
    n._accepted()
    preview_backup(archive)
    result = d._restore(archive, ticked)
    settings = _db_settings()
    assert settings.max_posting_age_days == 31
    assert settings.confidential_mode is True
    assert not settings.llm.hosted_mode.enabled and not settings.llm.hosted_mode.active
    assert live.with_name("settings.yml.bak").read_bytes() == EMPTY[kind]
    assert live.read_bytes().strip()  # and a file the app reads is in its place
    notes = " ".join(result.notes())
    assert bk.OWN_FILE_REPLACED in notes and "Online models are off. To turn them on," in notes


def test_an_empty_own_file_where_online_models_were_never_on_says_only_what_happened(tmp_path):
    archive = d._crafted(tmp_path, {"max_posting_age_days": 31}, d._shipped())
    d._live_yml().write_bytes(b"")
    result = d._restore(archive)
    notes = " ".join(result.notes())
    assert bk.OWN_FILE_REPLACED in notes and "Online models are off." not in notes
    assert _db_settings().confidential_mode is True


def test_a_file_with_one_setting_in_it_is_read_as_before(tmp_path):
    """Not empty: the line it has is kept and nothing is held."""
    archive = d._crafted(tmp_path, {"max_posting_age_days": 31})
    live = d._live_yml()
    live.write_text("confidential_mode: false\n", encoding="utf-8")
    n._accepted()
    result = d._restore(archive)
    settings = _db_settings()
    assert settings.confidential_mode is False and settings.llm.hosted_mode.enabled
    assert bk.OWN_FILE_REPLACED not in result.notes()
    assert not live.with_name("settings.yml.bak").exists()
