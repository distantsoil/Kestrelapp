"""Settings held under a name with a dot in it survive a restore (D-DATA-39107).

A model's name is free text (`maker/model-3.1`), and so is a header's. The restore walks the
connection settings as dotted paths, so a mapping keyed by such names is one value to it: it is
kept or replaced whole, never split at the dots in a name. Cloud-safe: no network."""

from __future__ import annotations

import pytest

from tests import test_notice_owed_368 as n
from tests import test_restore_damaged_settings as d
from tests.test_hosted_mode import _db_settings
from tests.test_restore_damaged_settings import _no_settings_file_left  # noqa: F401 (a fixture)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

CAPS = {
    "maker/model-3.1": {"json_mode": "schema", "context_length": 31000, "params": ["reasoning"]},
    "other.maker/v2.5.1-mini": {"json_mode": "json_object", "context_length": 25100},
    "plain-model": {"json_mode": "prompt", "context_length": 9000},
}
HEADERS = {"X-Invented.Name": "one", "X-Plain": "two"}


def _caps() -> dict:
    return {name: caps.context_length
            for name, caps in _db_settings().llm.hosted_model_caps.items()}


WANTED = {name: caps["context_length"] for name, caps in CAPS.items()}


@pytest.mark.parametrize("row", ["llm.hosted_model_caps", "llm"])
def test_this_computers_model_records_survive_a_restore(tmp_path, row):
    archive = d._crafted(tmp_path, {"max_posting_age_days": 31})
    n._put(row, CAPS if row != "llm" else {"hosted_model_caps": CAPS})
    for _ in range(2):  # and again over its own result
        d._restore(archive)
        assert _caps() == WANTED


@pytest.mark.parametrize("row", ["llm.hosted_model_caps", "llm"])
def test_a_backups_model_records_arrive_whole_when_its_settings_are_restored(tmp_path, row):
    value = CAPS if row != "llm" else {"hosted_model_caps": CAPS}
    archive = d._crafted(tmp_path, {row: value})
    n._put("llm.hosted_model_caps", {"mine.only-1.0": {"context_length": 5}})
    d._restore(archive, ticked=True)
    assert _caps() == WANTED
    n._fresh_db()
    n._put("llm.hosted_model_caps", {"mine.only-1.0": {"context_length": 5}})
    d._restore(archive)  # unticked: this computer's stay
    assert _caps() == {"mine.only-1.0": 5}


def test_a_header_name_with_a_dot_survives_a_restore(tmp_path):
    archive = d._crafted(tmp_path, {"max_posting_age_days": 31})
    n._put("llm.backends.frontier.extra_headers", HEADERS)
    d._restore(archive)
    got = _db_settings().llm.backends["frontier"].extra_headers  # with the shipped file's own
    assert {name: got.get(name) for name in HEADERS} == HEADERS
    assert not [name for name in got if name not in HEADERS and "Invented" in name]  # none split
