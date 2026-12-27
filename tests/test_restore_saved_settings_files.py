"""The settings files a restore saved before replacing them (D-DATA-39105).

Invariant: a restore never loses the settings it replaced. The newest one is settings.yml.bak, as
the person is told; one saved by an earlier restore moves to settings.yml.bak.1, .2 and so on
instead of being written over. A reset removes them all. Cloud-safe: no network."""

from __future__ import annotations

import pytest

from kestrel import paths
from kestrel.services import backup as bk
from tests import test_restore_damaged_settings as d
from tests.test_restore_damaged_settings import _no_settings_file_left  # noqa: F401 (a fixture)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

FIRST, SECOND, THIRD = "llm: [first\n", "llm: [second\n", "llm: [third\n"


def _saved() -> dict[str, str]:
    return {f.name: f.read_text(encoding="utf-8")
            for f in paths.config_dir().glob("settings.yml.bak*")}


def test_a_second_damaged_restore_keeps_the_first_saved_file(tmp_path):
    archive = d._crafted(tmp_path, {"max_posting_age_days": 31}, d._shipped())
    live = d._live_yml()
    for text in (FIRST, SECOND, THIRD):
        live.write_text(text, encoding="utf-8")
        result = d._restore(archive)
        assert bk.OWN_FILE_REPLACED in result.notes()
    assert _saved() == {"settings.yml.bak": THIRD, "settings.yml.bak.1": FIRST,
                        "settings.yml.bak.2": SECOND}


def test_the_same_damaged_file_restored_over_twice_is_saved_once(tmp_path):
    archive = d._crafted(tmp_path, {"max_posting_age_days": 31}, d._shipped())
    live = d._live_yml()
    for _ in range(2):
        live.write_text(FIRST, encoding="utf-8")
        d._restore(archive)
    assert _saved() == {"settings.yml.bak": FIRST}


def test_a_saved_file_is_never_put_in_a_backup(tmp_path):
    import zipfile

    archive = d._crafted(tmp_path / "a", {"max_posting_age_days": 31}, d._shipped())
    live = d._live_yml()
    for text in (FIRST, SECOND):
        live.write_text(text, encoding="utf-8")
        d._restore(archive)
    with zipfile.ZipFile(bk.create_backup(tmp_path / "b")) as z:
        assert [name for name in z.namelist() if ".bak" in name] == []


def test_a_reset_takes_every_saved_settings_file(tmp_path):
    from kestrel.services import reset

    archive = d._crafted(tmp_path, {"max_posting_age_days": 31}, d._shipped())
    live = d._live_yml()
    for text in (FIRST, SECOND):
        live.write_text(text, encoding="utf-8")
        d._restore(archive)
    assert len(_saved()) == 2
    reset._clear_files(keep_keys=True)
    assert _saved() == {}
