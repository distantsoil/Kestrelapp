"""A model step a backup names the server of and not the model (D-DATA-39106).

A step's server and its model are one choice (D-DATA-37406). A backup whose settings, file and
rows together, name the server of a step and no model for it would pair that server with this
computer's model: a local model's name with an online server. Such a step stays as it is here,
whole. A backup that names neither (a time limit only) still adds to this computer's step, and one
that names only a model keeps this computer's server, as before. Cloud-safe: no network."""

from __future__ import annotations

import pytest

from kestrel.services.backup_preview import preview_backup
from tests import test_restore_damaged_settings as d
from tests.test_hosted_mode import _db_settings
from tests.test_restore_damaged_settings import _no_settings_file_left  # noqa: F401 (a fixture)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

MINE = {"model": "my-own-model", "backend": "local"}


def _without_tier1() -> dict:
    tree = d._shipped()
    del tree["llm"]["tiers"]["tier1"]
    return tree


@pytest.mark.parametrize("rows", [
    {"llm.tiers.tier1": 5, "llm.tiers.tier1.backend": "frontier"},
    {"llm.tiers.tier1.backend": "frontier"},
    {"llm.tiers.tier1": {"backend": "frontier", "timeout_s": 9.0}},
    {"llm.tiers": {"tier1": {"backend": "frontier"}}},
    {"llm.tiers.tier1": {"backend": "frontier", "model": ""}},
], ids=["damaged-and-leaf", "leaf", "row", "section", "empty-model"])
def test_a_server_named_without_its_model_is_not_paired_with_this_computers_model(tmp_path, rows):
    archive = d._crafted(tmp_path, rows, _without_tier1())
    d._own_file(d._with_tier1(dict(MINE)))
    shown = preview_backup(archive)
    d._restore(archive, ticked=True)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model) == ("local", "my-own-model")
    said = [i.value for i in shown.tiers if i.label == "Quick screen"]
    assert said == ["my-own-model through local (this computer)"]


def test_a_server_named_in_the_file_without_its_model_is_not_paired_either(tmp_path):
    archive = d._crafted(tmp_path, None, d._with_tier1({"backend": "frontier"}))
    d._own_file(d._with_tier1(dict(MINE)))
    d._restore(archive, ticked=True)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model) == ("local", "my-own-model")


def test_a_step_named_whole_across_the_file_and_a_row_is_restored(tmp_path):
    """The usual shape: the file names the server, a row the model the person picked."""
    archive = d._crafted(tmp_path, {"llm.tiers.tier1.model": "backup-model"},
                         d._with_tier1({"backend": "frontier", "model": "older-model"}))
    d._own_file(d._with_tier1(dict(MINE)))
    d._restore(archive, ticked=True)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model) == ("frontier", "backup-model")


def test_a_backup_with_no_settings_file_is_judged_by_its_rows_alone(tmp_path):
    archive = d._crafted(tmp_path, {"llm.tiers.tier1.backend": "frontier"})
    d._own_file(d._with_tier1(dict(MINE)))
    d._restore(archive, ticked=True)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model) == ("local", "my-own-model")


def test_a_time_limit_alone_still_joins_this_computers_step(tmp_path):
    archive = d._crafted(tmp_path, {"llm.tiers.tier1.timeout_s": 9.0}, _without_tier1())
    d._own_file(d._with_tier1(dict(MINE)))
    d._restore(archive, ticked=True)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model, tier.timeout_s) == ("local", "my-own-model", 9.0)
