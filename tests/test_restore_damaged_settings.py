"""A restore with damaged settings (D-DATA-37401 to D-DATA-37405).

Invariant: after any restore the app loads; no valid setting of this computer or of the backup is
lost because another value is bad; and the person is told how many values were left out. Restore is
an import (D-SEC-20): what is kept is rebuilt from the settings schema value by value. Cloud-safe:
crafted archives over a migrated SQLite file, no network."""

from __future__ import annotations

import errno
import json
import os
import random
import sqlite3
import zipfile
from pathlib import Path

import pytest
import yaml

from kestrel import paths
from kestrel.services import backup as bk
from kestrel.services.backup_preview import preview_backup
from tests import test_notice_owed_368 as n
from tests.test_hosted_mode import _db_settings

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

TICKED = pytest.mark.parametrize("ticked", [False, True])


def _shipped() -> dict:
    return yaml.safe_load((paths.packaged_config() / "settings.yml").read_text(encoding="utf-8"))


def _live_yml() -> Path:
    live = paths.config_dir() / "settings.yml"
    live.parent.mkdir(parents=True, exist_ok=True)
    return live


@pytest.fixture(autouse=True)
def _no_settings_file_left():
    def clear():
        for name in ("settings.yml", "settings.yml.bak"):
            _live_yml().with_name(name).unlink(missing_ok=True)

    clear()
    yield
    clear()


def _crafted(tmp_path, rows=None, tree=None, raw=None) -> Path:
    """A real backup of a fresh install with ROWS (JSON values) and RAW (stored as given) in its
    setting table, and TREE (a mapping, or the text itself) as its settings.yml. This computer is
    then a fresh install too."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    n._fresh_db()
    with zipfile.ZipFile(n.create_backup(tmp_path)) as z:
        items = {name: z.read(name) for name in z.namelist()}
    db = tmp_path / "crafted.db"
    db.write_bytes(items["kestrel.db"])
    con = sqlite3.connect(db)
    try:
        con.execute("PRAGMA journal_mode=DELETE")
        stored = [(k, json.dumps(v)) for k, v in (rows or {}).items()] + list((raw or {}).items())
        con.executemany(
            "INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, '2026-12-01')",
            stored)
        con.commit()
    finally:
        con.close()
    items["kestrel.db"] = db.read_bytes()
    if tree is not None:
        text = tree if isinstance(tree, str) else yaml.safe_dump(tree, sort_keys=False)
        items["config/settings.yml"] = text.encode()
    out = tmp_path / "crafted.zip"
    with zipfile.ZipFile(out, "w") as z:
        for name, data in items.items():
            z.writestr(name, data)
    n._fresh_db()
    return out


def _restore(archive, ticked=False):
    try:
        return n.restore_backup(archive, restore_local_settings=ticked)
    finally:
        n.forget_engine()


def _rows() -> dict:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        return {k: json.loads(v) if isinstance(v, str) else v
                for k, v in con.execute("SELECT key, value FROM setting")}
    finally:
        con.close()


def _own_file(tree=None) -> Path:
    live = _live_yml()
    live.write_text(yaml.safe_dump(tree or _shipped(), sort_keys=False), encoding="utf-8")
    return live


def _said(count: int) -> str:
    return (f"{count} setting{'' if count == 1 else 's'} had a value Kestrel cannot use and "
            f"{'was' if count == 1 else 'were'} left out.")


# ------------------------------------------------------------------------ the backup's rows
BAD_ROWS = {
    "llm-null": {"llm": None},
    "llm-list": {"llm": [1]},
    "llm-tiers-text": {"llm.tiers": "x"},
    "llm-backends-list": {"llm.backends": [1]},
    "thresholds-null": {"thresholds": None},
    "thresholds-word": {"thresholds.apply": "a word"},
    "value-with-a-part": {"thresholds.apply.x": 1},
    "notify-list": {"notify": [1]},
    "mcp-port-word": {"mcp.port": "a word"},
    "three-sections": {"llm": None, "learning": [1], "tier0": "x"},
    "tier-without-a-model": {"llm.tiers.extra.backend": "local"},
}


@TICKED
@pytest.mark.parametrize("kind", sorted(BAD_ROWS))
def test_a_bad_row_goes_and_every_good_row_arrives(tmp_path, kind, ticked):
    good = {"max_posting_age_days": 31, "thresholds.consider": 2.75, "ui.scheme": "teal"}
    for order in ({**BAD_ROWS[kind], **good}, {**good, **BAD_ROWS[kind]}):
        archive = _crafted(tmp_path, order)
        for _ in range(2):  # and again over its own result
            result = _restore(archive, ticked)
            settings = _db_settings()  # raises when the settings do not load
            assert settings.max_posting_age_days == 31
            assert settings.thresholds.consider == 2.75
            assert settings.ui.scheme == "teal"
            assert not set(BAD_ROWS[kind]) & set(_rows())
        # Unticked, a connection setting is said as one kept as it is here instead.
        told = sum(1 for key in BAD_ROWS[kind] if ticked or not key.startswith(("llm", "mcp")))
        assert (_said(told) in result.notes()) is bool(told)


OWN = {"updates.enabled": False, "llm.tiers.tier1.model": "own-model", "mcp.port": 9001,
       "llm.hosted_mode.redact_confidential": True}


def test_a_bad_value_in_the_backup_costs_this_computer_nothing(tmp_path):
    """B1: judging one row changed another already accepted, and every later row was refused."""
    archive = _crafted(tmp_path, {
        "thresholds.consider": "a word", "thresholds": {}, "tier0": "x", "ui.scheme": "teal"})
    for key, value in OWN.items():
        n._put(key, value)
    result = _restore(archive)
    settings, rows = _db_settings(), _rows()
    assert {k: rows.get(k) for k in OWN} == OWN
    assert settings.llm.tiers["tier1"].model == "own-model" and not settings.updates.enabled
    assert settings.ui.scheme == "teal"
    assert _said(2) in result.notes()


@TICKED
def test_a_value_inside_a_section_row_costs_only_itself(tmp_path, ticked):
    archive = _crafted(tmp_path, {
        "thresholds": {"apply": "a word", "consider": 2.6},
        "liveness": {"cadence_days": [1], "recheck_hours": 30},
        # The same setting twice, one of them bad: the good one stands.
        "docs": {"max_pages": 3}, "learning": {"few_shot_k": 5}, "learning.few_shot_k": "a word",
    })
    result = _restore(archive, ticked)
    settings, rows = _db_settings(), _rows()
    assert rows["thresholds"] == {"consider": 2.6} and rows["liveness"] == {"recheck_hours": 30}
    assert settings.learning.few_shot_k == 5
    assert _said(3) in result.notes()


NOT_JSON = {"cut-off": "{bad", "empty": "", "not-text": b"\xff\xfe",
            "too-deep": "[" * 100_000}


@TICKED
@pytest.mark.parametrize("key", ["thresholds.apply", "llm.tiers", "sources.invented_note"])
@pytest.mark.parametrize("kind", sorted(NOT_JSON))
def test_a_row_that_is_not_json_goes_whatever_it_is_for(tmp_path, kind, key, ticked):
    """B2: such a row stops every read of the table, so the app would not start."""
    archive = _crafted(tmp_path, {"max_posting_age_days": 31}, raw={key: NOT_JSON[kind]})
    preview_backup(archive)
    result = _restore(archive, ticked)
    assert _db_settings().max_posting_age_days == 31
    assert key not in _rows()
    # Unticked, a connection setting is said as one kept as it is here instead.
    assert (_said(1) in result.notes()) is (key != "llm.tiers" or ticked)


@TICKED
@pytest.mark.parametrize("depth", [45, 900, 4000])
@pytest.mark.parametrize("key", ["llm", "thresholds", "llm.tiers.tier1.model"])
def test_a_value_nested_far_past_any_setting_goes(tmp_path, key, depth, ticked):
    """It parses, so it is JSON, but reading the settings would walk it on every load."""
    deep = '{"invented": ' + "[" * depth + "]" * depth + "}"
    archive = _crafted(tmp_path, {"max_posting_age_days": 31}, raw={key: deep})
    preview_backup(archive)
    _restore(archive, ticked)
    assert _db_settings().max_posting_age_days == 31 and key not in _rows()


@pytest.mark.parametrize("raw", ["{bad", ""])
def test_the_pages_open_after_a_row_that_is_not_json(tmp_path, raw):
    _restore(_crafted(tmp_path, raw={"thresholds.apply": raw}))
    with n._app() as client:
        for page in ("/", "/settings", "/models"):
            assert client.get(page).status_code == 200, page


def test_a_row_stored_as_bytes_brings_no_consent(tmp_path):
    """The app reads such a row like any other, so the restore's filters do too."""
    llm = {"hosted_mode": {"enabled": True, "acknowledged_at": "2026-01-01"}, "mode": "both"}
    archive = _crafted(tmp_path, raw={"llm": json.dumps(llm).encode()})
    _restore(archive, ticked=True)
    settings = _db_settings()
    assert not settings.llm.hosted_mode.enabled
    assert settings.llm.hosted_mode.acknowledged_at is None


@pytest.mark.parametrize("section", [{}, {"close_to_tray": False}])
def test_a_section_row_never_hides_a_value_in_a_row_of_its_own(tmp_path, section):
    """The merge writes this computer's rows after the backup's: a section row written last would
    hide the good value beside it, whichever side the section came from."""
    archive = _crafted(tmp_path / "a", {"ui": section, "ui.scheme": "teal", "tier0": "x"})
    _restore(archive, ticked=True)
    assert _db_settings().ui.scheme == "teal"
    archive = _crafted(tmp_path / "b", {"ui.scheme": "teal", "tier0": "x"})
    n._put("ui", section)
    _restore(archive)
    assert _db_settings().ui.scheme == "teal"
    assert _db_settings().ui.close_to_tray is section.get("close_to_tray", True)


def test_a_good_model_pair_survives_a_bad_row_elsewhere(tmp_path):
    archive = _crafted(tmp_path, {
        "llm.hosted_tiers.tier2.backend": "openrouter", "llm.hosted_tiers.tier2.model": "m-1",
        "tier0": "x"})
    _restore(archive, ticked=True)
    tier = _db_settings().llm.hosted_tiers["tier2"]
    assert (tier.backend, tier.model) == ("openrouter", "m-1")


# ------------------------------------------------------------------- the backup's settings.yml
@pytest.mark.parametrize("key,value", [
    ("llm.hosted_tiers.tier2.backend", "openrouter"),
    ("llm.hosted_tiers.tier2.timeout_s", 77.0),
    ("llm.tiers.custom.max_tokens", 77),
])
def test_a_row_that_needs_the_backups_file_is_kept(tmp_path, key, value):
    """B3: rows were judged over this computer's old settings.yml, which has no such model."""
    _, section, tier, leaf = key.split(".")
    tree = _shipped()
    tree["llm"].setdefault(section, {})[tier] = {"backend": "openmodel", "model": "m-1"}
    archive = _crafted(tmp_path, {key: value, "tier0": "x"}, tree)
    _own_file()
    _restore(archive, ticked=True)
    assert getattr(getattr(_db_settings().llm, section)[tier], leaf) == value


@TICKED
def test_one_bad_value_in_the_file_costs_only_itself(tmp_path, ticked):
    """B4: the whole section, or the whole file, went with it and nobody was told."""
    tree = {**_shipped(), "thresholds": {"apply": "a word", "consider": 2.6}, "log_level": [1],
            "max_posting_age_days": 33, "liveness": {"cadence_days": 7}, "learning": "x"}
    archive = _crafted(tmp_path, None, tree)
    live = _own_file({**_shipped(), "liveness": {"cadence_days": 9}})
    result = _restore(archive, ticked)
    settings = _db_settings()
    assert settings.thresholds.consider == 2.6 and settings.max_posting_age_days == 33
    assert settings.liveness.cadence_days == 7
    assert yaml.safe_load(live.read_text(encoding="utf-8"))["thresholds"] == {"consider": 2.6}
    assert _said(3) in result.notes() and result.config_files == ["settings.yml"]
    assert not list(live.parent.glob("settings.yml.*"))


@TICKED
@pytest.mark.parametrize("bad", [
    {"llm": [1]}, {"llm": "x"}, {"llm": {"tiers": "x"}}, {"llm": {"tiers": {"tier1": 5}}},
    {"llm": {"backends": {"local": None}}}, {"thresholds": [1]}, {"mcp": "x"},
    {"llm": {"tiers": {"extra": {"backend": "local"}}}},
], ids=str)
def test_the_file_left_behind_loads_with_the_rows_and_on_its_own(tmp_path, bad, ticked):
    archive = _crafted(tmp_path, {"max_posting_age_days": 31}, {**_shipped(), **bad})
    _own_file()
    _restore(archive, ticked)
    assert _db_settings().max_posting_age_days == 31
    n._fresh_db()  # no rows at all: nothing broken was hidden under one
    assert _db_settings().llm.tiers["tier1"].model


@TICKED
@pytest.mark.parametrize("text", ["llm: [unclosed\n", "- a\n- list\n", "a: 2026-13-45\n",
                                  "a: &a {b: *a}\n", "x: " + "[" * 3000])
def test_a_settings_file_nobody_can_read_leaves_this_computers(tmp_path, text, ticked):
    archive = _crafted(tmp_path, {"max_posting_age_days": 31}, text)
    live = _own_file({**_shipped(), "liveness": {"cadence_days": 9}})
    before = live.read_bytes()
    preview_backup(archive)
    result = _restore(archive, ticked)
    assert _db_settings().max_posting_age_days == 31 and live.read_bytes() == before
    assert result.config_files == [] and not result.parts_failed
    assert ("The settings file in the backup could not be read, so none of it was restored."
            in result.notes())


# ---------------------------------------------------------------- this computer's own bad values
@TICKED
def test_a_bad_row_here_costs_only_itself(tmp_path, ticked):
    """A bad value in a row of this computer's own: its good neighbors stay (the box ticked too:
    settings that cannot be read here keep every connection setting here, D-SEC-19)."""
    archive = _crafted(tmp_path, {"max_posting_age_days": 31, "llm.mode": "both"})
    n._put("llm.tiers.tier1", {"timeout_s": "a word", "model": "own-model"})
    n._put("mcp.port", 9001)
    n._put("mcp.enabled", "a word")
    result = _restore(archive, ticked)
    rows = _rows()
    assert rows["llm.tiers.tier1"] == {"model": "own-model"} and rows["mcp.port"] == 9001
    assert _db_settings().max_posting_age_days == 31
    assert _said(2) in result.notes()
    saved = {k for k in bk._setting_rows(result.pre_restore_backup)}
    assert "mcp.enabled" in saved  # the copy made first still has it


def test_a_setting_held_twice_here_keeps_its_good_value(tmp_path):
    archive = _crafted(tmp_path, {"max_posting_age_days": 31})
    n._put("mcp", {"port": 9000})
    n._put("mcp.port", "a word")
    result = _restore(archive)
    assert _db_settings().mcp.port == 9000 and _said(1) in result.notes()


@TICKED
@pytest.mark.parametrize("own", ["thresholds: [1]\n", "llm: x\n", "llm: [unclosed\n",
                                 "mcp: {port: a word, enabled: true}\n"])
@pytest.mark.parametrize("with_file", [False, True])
def test_the_app_loads_after_a_restore_onto_a_damaged_settings_file(
        tmp_path, own, with_file, ticked):
    archive = _crafted(tmp_path, {"max_posting_age_days": 31, "notify": [1]},
                       _shipped() if with_file else None)
    live = _live_yml()
    live.write_text(own, encoding="utf-8")
    result = _restore(archive, ticked)
    settings = _db_settings()
    assert settings.max_posting_age_days == 31
    assert settings.mcp.enabled is ("enabled" in own)
    assert live.with_name("settings.yml.bak").read_text(encoding="utf-8") == own
    replaced = ("This computer's settings file could not be read, so Kestrel replaced it. The old "
                "file is saved as settings.yml.bak.")
    assert (replaced in result.notes()) is ("unclosed" in own)


def test_a_reset_takes_the_saved_settings_file_too():
    from kestrel.services import reset

    assert {"settings.yml.bak", "settings.yml.incoming"} <= set(reset._CONFIG_EXTRA)


def test_what_never_travels_stays_this_computers(tmp_path):
    kept = {"llm.hosted_mode.enabled": False, "llm.hosted_mode.redact_confidential": True,
            "server.bind_all": False, bk.NOTICES_CLOSED_KEY: ["invented-a"],
            "server.shared_secret": "invented-lan-key"}
    archive = _crafted(tmp_path, {
        "llm": {"hosted_mode": {"enabled": True, "redact_confidential": "a word"}, "mode": "bad",
                "backends": {"frontier": {"api_key_env": "INVENTED_KEY", "json_mode": 5}}},
        "server.bind_all": True, bk.NOTICES_CLOSED_KEY: ["invented-b"],
        "server.shared_secret": 5, "thresholds": "x"})
    before = _db_settings().llm.backends["frontier"].api_key_env
    for key, value in kept.items():
        n._put(key, value)
    _restore(archive, ticked=True)
    rows, settings = _rows(), _db_settings()
    assert {k: rows.get(k) for k in kept} == kept
    assert settings.llm.backends["frontier"].api_key_env == before
    assert not settings.llm.hosted_mode.enabled


# --------------------------------------------------------------------- a failure half way
def test_a_failure_before_the_database_is_written_changes_nothing(tmp_path, monkeypatch):
    archive = _crafted(tmp_path, {"thresholds.apply": "a word", "max_posting_age_days": 31},
                       {**_shipped(), "max_posting_age_days": 30})
    n._put("max_posting_age_days", 44)
    live = _own_file()
    before = live.read_bytes()

    def broken(*_args):
        raise OSError("invented disk detail")

    monkeypatch.setattr(bk, "_write_into_live", broken)
    with pytest.raises(OSError, match="invented"):
        _restore(archive)
    assert _db_settings().max_posting_age_days == 44 and live.read_bytes() == before
    assert [p.name for p in live.parent.glob("settings.yml*")] == ["settings.yml"]


def test_a_settings_file_that_cannot_be_replaced_still_leaves_an_app_that_loads(
        tmp_path, monkeypatch):
    """Windows refuses to replace a file another program holds open. The restored rows then meet
    this computer's old file, so one that needed the backup's goes too."""
    tree = _shipped()
    tree["llm"].setdefault("hosted_tiers", {})["extra"] = {"backend": "openrouter", "model": "m-1"}
    archive = _crafted(tmp_path, {"llm.hosted_tiers.extra.timeout_s": 7.0,
                                  "max_posting_age_days": 31}, tree)
    live = _own_file()
    before = live.read_bytes()
    real = os.replace

    def held(src, dst, **kwargs):
        if str(dst).endswith("settings.yml"):
            raise PermissionError(errno.EACCES, "invented: held open", str(dst))
        return real(src, dst, **kwargs)

    monkeypatch.setattr(bk.os, "replace", held)
    result = _restore(archive, ticked=True)
    assert result.parts_failed == ["config files"] and live.read_bytes() == before
    assert not list(live.parent.glob("*.incoming"))
    assert _db_settings().max_posting_age_days == 31
    assert "llm.hosted_tiers.extra.timeout_s" not in _rows()


# -------------------------------------------------------------- the preview and the result
MCP = {"enabled": True, "port": "a word"}


@pytest.mark.parametrize("rows,tree", [
    ({"mcp": MCP}, {}),
    (None, {"mcp": MCP}),
    ({"llm": [1], "mcp.enabled": True}, {"updates": "x"}),
    ({"llm.tiers.tier1": {"model": 5, "timeout_s": 9.0}, "llm.tiers.tier3.backend": 5}, {}),
    ({"llm.hosted_tiers.tier2.backend": "openrouter", "mcp.enabled": True}, {}),
    ({"mcp": {"enabled": True, "port": 9000}, "mcp.port": "a word"}, {}),
], ids=["rows", "file", "sections", "tiers", "tier-without-a-model", "twice"])
def test_the_preview_lists_what_the_restore_brings(tmp_path, rows, tree):
    """The preview of a damaged backup is the preview of what this computer has after it."""
    archive = _crafted(tmp_path / "a", rows, {**_shipped(), "mcp": {}, **tree})
    shown = preview_backup(archive)
    _own_file({**_shipped(), "mcp": {}})
    _restore(archive, ticked=True)
    after = preview_backup(n.create_backup(tmp_path))
    assert (shown.switches, shown.tiers, shown.other_count) == (
        after.switches, after.tiers, after.other_count)
    assert ("AI assistant connection (MCP)" in {i.label for i in shown.switches}) == (
        _db_settings().mcp.enabled)


def test_the_preview_does_not_count_what_the_restore_keeps(tmp_path):
    """The online models part of settings.yml stays this computer's whole, so none of it counts."""
    tree = _shipped()
    plain = preview_backup(_crafted(tmp_path / "a", None, tree)).other_count
    tree["llm"]["hosted_mode"] = {
        **tree["llm"].get("hosted_mode", {}), "free_only": True, "max_jd_tokens": 77}
    archive = _crafted(tmp_path / "b", None, tree)
    shown = preview_backup(archive).other_count
    _own_file()
    _restore(archive, ticked=True)
    assert _db_settings().llm.hosted_mode.max_jd_tokens != 77  # kept as it is here
    tree["llm"].pop("hosted_mode")
    assert shown == plain == preview_backup(_crafted(tmp_path / "c", None, tree)).other_count


# --------------------------------------------------------- names that are not text (round 1, B1)
NOT_TEXT = ["7: x", "on: x", "null: x", "1.5: {a: 1}", "2026-01-01: x"]


def _text(tree: dict, line: str) -> str:
    return yaml.safe_dump(tree, sort_keys=False) + line + "\n"


@TICKED
@pytest.mark.parametrize("line", NOT_TEXT)
def test_a_name_that_is_not_text_costs_only_itself(tmp_path, line, ticked):
    archive = _crafted(tmp_path, {"thresholds.consider": 2.75}, _text(
        {**_shipped(), "max_posting_age_days": 33}, line))
    preview_backup(archive)
    result = _restore(archive, ticked)
    settings = _db_settings()
    assert settings.max_posting_age_days == 33 and settings.thresholds.consider == 2.75
    assert _said(1) in result.notes() and result.config_files == ["settings.yml"]


def test_a_name_that_is_not_text_goes_at_any_depth(tmp_path):
    tree = {**_shipped(), "notify": {5: "x", "toast": False}, "invented": [{8: 1, "a": 2}],
            "tier0": {"rules_off": {7: ["a"], "employment": ["b"]}}}
    tree["llm"]["tiers"][8] = {"model": "m"}
    tree["llm"]["backends"][3] = {"base_url": "http://192.168.1.4:1/v1"}
    archive = _crafted(tmp_path, None, tree)
    preview_backup(archive)
    result = _restore(archive, ticked=True)
    settings = _db_settings()
    assert settings.notify.toast is False
    assert settings.tier0.rules_off == {"employment": ["b"]}
    assert _said(5) in result.notes()


def test_through_the_page_such_a_backup_is_previewed_and_restored(tmp_path):
    data = _crafted(tmp_path, None, _text(_shipped(), "7: x")).read_bytes()
    with n._app() as client:
        for route in ("/settings/restore/preview", "/settings/restore"):
            answer = client.post(route, files={"backup_file": ("b.zip", data)})
            assert answer.status_code == 200, route
    assert _said(1) in answer.text


@pytest.mark.parametrize("where", ["_merge_local", "_clean_backends"])
def test_a_failure_nobody_foresaw_over_the_backups_file_ends_as_unreadable(
        tmp_path, monkeypatch, where):
    archive = _crafted(tmp_path, {"max_posting_age_days": 31}, _shipped())
    live = _own_file({**_shipped(), "liveness": {"cadence_days": 9}})
    before = live.read_bytes()
    real = getattr(bk, where)

    def broken(*args, **kwargs):
        if args and (args[0] == "" or "frontier" in (args[0] or {})):
            raise AttributeError("invented")
        return real(*args, **kwargs)

    monkeypatch.setattr(bk, where, broken)
    monkeypatch.setattr(bk, "_drop_bad_backend_rows", lambda con: 0)
    result = _restore(archive, ticked=True)
    assert bk.SETTINGS_FILE_UNREADABLE in result.notes()
    assert live.read_bytes() == before and _db_settings().max_posting_age_days == 31


def test_a_value_the_schema_chokes_on_is_left_out(tmp_path, monkeypatch):
    from kestrel.services import setting_overrides

    class Choking:
        def validate_python(self, value):
            raise RuntimeError("invented")

    real = setting_overrides._schema
    archive = _crafted(tmp_path, {"liveness": {"cadence_days": 7}, "max_posting_age_days": 31})
    monkeypatch.setattr(setting_overrides, "_schema",
                        lambda section: Choking() if section == "liveness" else real(section))
    result = _restore(archive)
    assert _db_settings().max_posting_age_days == 31 and "liveness" not in _rows()
    assert _said(1) in result.notes()


OWN_BROKEN = {"date": "a: 2026-13-45\n", "deep": "x: " + "[" * 3000, "nested": "x: " + "[" * 60
              + "]" * 60 + "\n", "bytes": "\xff\xfe", "loop": "a: &a {b: *a}\n"}


@TICKED
@pytest.mark.parametrize("kind", sorted(OWN_BROKEN))
def test_an_own_file_nobody_can_read_is_replaced_and_nothing_gets_looser(tmp_path, kind, ticked):
    """What the file said is unknown, so it may have hidden the employer or limited what is sent:
    confidential mode counts as on, and online models go off until the person turns them on."""
    archive = _crafted(tmp_path, {"max_posting_age_days": 31}, _shipped())
    live = _live_yml()
    raw = OWN_BROKEN[kind].encode("latin-1")
    live.write_bytes(raw)
    n._accepted()
    preview_backup(archive)
    result = _restore(archive, ticked)
    settings = _db_settings()
    assert settings.max_posting_age_days == 31
    assert settings.confidential_mode is True
    assert not settings.llm.hosted_mode.enabled and not settings.llm.hosted_mode.active
    assert live.with_name("settings.yml.bak").read_bytes() == raw
    notes = " ".join(result.notes())
    assert bk.OWN_FILE_REPLACED in notes and "Online models are off. To turn them on," in notes


@TICKED
def test_an_own_file_with_a_name_that_is_not_text_keeps_its_good_values(tmp_path, ticked):
    archive = _crafted(tmp_path, {"max_posting_age_days": 31})
    text = _text(
        {**_shipped(), "confidential_mode": False, "liveness": {"cadence_days": 9}}, "7: x")
    live = _live_yml()
    live.write_text(text, encoding="utf-8")
    n._accepted()
    result = _restore(archive, ticked)
    settings = _db_settings()
    assert settings.liveness.cadence_days == 9 and settings.max_posting_age_days == 31
    assert settings.llm.hosted_mode.enabled and settings.confidential_mode is False
    assert live.with_name("settings.yml.bak").read_text(encoding="utf-8") == text
    assert bk.OWN_FILE_REPLACED in result.notes() and _said(1) in result.notes()


@pytest.mark.parametrize("own", [
    {"backends": {"openrouter": {"hosted": {"zdr": "yes please"}}}},
    {"hosted_mode": {"enabled": True, "acknowledged_at": "2026-01-01", "max_jd_tokens": "few"}},
], ids=["row", "file"])
def test_a_bad_value_here_that_limited_online_models_turns_them_off(tmp_path, own):
    """The value that limited what is sent cannot be kept, so neither is the switch."""
    archive = _crafted(tmp_path, {"max_posting_age_days": 31})
    tree = _shipped()
    for section, value in own.items():
        tree["llm"][section] = {**tree["llm"].get(section, {}), **value}
    _own_file(tree)
    if "backends" in own:
        n._accepted()
    result = _restore(archive)
    assert not _db_settings().llm.hosted_mode.enabled
    assert "Online models are off." in " ".join(result.notes())


# ------------------------------------------------------- a model step is one choice (round 1, B2)
def _with_tier1(step) -> dict:
    tree = _shipped()
    tree["llm"]["tiers"]["tier1"] = step
    return tree


BROKEN_STEP = [{"backend": "frontier", "model": ["x"]}, {"backend": 5, "model": "backup-model"},
               {"backend": "frontier", "model": None, "timeout_s": 9.0}]


@pytest.mark.parametrize("via", ["file", "row", "leaves", "file-and-leaf"])
@pytest.mark.parametrize("step", BROKEN_STEP, ids=["model", "backend", "null"])
def test_half_a_model_step_is_never_paired_with_this_computers_half(tmp_path, step, via):
    rows, tree = None, _with_tier1({"model": "my-own-model", "backend": "local"})
    if via == "file":
        tree = _with_tier1(step)
    elif via == "row":
        rows = {"llm.tiers.tier1": step}
    elif via == "leaves":
        rows = {f"llm.tiers.tier1.{k}": v for k, v in step.items()}
    else:
        tree, rows = _with_tier1("x"), {"llm.tiers.tier1.backend": "frontier"}
    archive = _crafted(tmp_path / "a", rows, tree)
    _own_file(_with_tier1({"model": "my-own-model", "backend": "local"}))
    shown = preview_backup(archive)
    result = _restore(archive, ticked=True)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model) == ("local", "my-own-model")
    assert _said(1) in result.notes()
    said = [i.value for i in shown.tiers if i.label == "Quick screen"]
    assert said == ["my-own-model through local (this computer)"]


def test_a_step_whose_bad_half_a_row_replaces_stays_whole(tmp_path):
    """The app loads such a backup: the row wins over the file."""
    archive = _crafted(tmp_path / "a", {"llm.tiers.tier1.model": "backup-model"},
                       _with_tier1({"backend": "frontier", "model": ["x"]}))
    _own_file()
    _restore(archive, ticked=True)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model) == ("frontier", "backup-model")
    # And the same here, where this computer's own settings hold it.
    archive = _crafted(tmp_path / "b", {"max_posting_age_days": 31})
    _own_file(_with_tier1({"backend": "frontier", "model": ["x"]}))
    n._put("llm.tiers.tier1.model", "my-own-model")
    _restore(archive)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model) == ("frontier", "my-own-model")


@pytest.mark.parametrize("rows", [{}, {"llm.tiers.tier1.backend": "frontier"}])
def test_a_broken_step_here_becomes_the_shipped_one(tmp_path, rows):
    archive = _crafted(tmp_path, {"max_posting_age_days": 31})
    _own_file(_with_tier1({"backend": "frontier", "model": ["x"]}))
    for key, value in rows.items():
        n._put(key, value)
    _restore(archive)
    shipped = _shipped()["llm"]["tiers"]["tier1"]
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.backend, tier.model) == (shipped.get("backend", "local"), shipped["model"])


@pytest.mark.parametrize("via", ["row", "file"])
def test_the_preview_shows_a_step_as_it_will_be(tmp_path, via):
    """The backup names only a time limit for the step: the rest comes from this computer."""
    tree = _shipped()
    if via == "file":
        tree["llm"]["tiers"]["tier1"] = {"timeout_s": 9.0}
    else:
        del tree["llm"]["tiers"]["tier1"]
    archive = _crafted(
        tmp_path, {"llm.tiers.tier1.timeout_s": 9.0} if via == "row" else None, tree)
    _own_file(_with_tier1({"model": "my-own-model", "backend": "local"}))
    shown = {i.label: i.value for i in preview_backup(archive).tiers}
    _restore(archive, ticked=True)
    tier = _db_settings().llm.tiers["tier1"]
    assert (tier.model, tier.timeout_s) == ("my-own-model", 9.0)
    assert shown["Quick screen"] == "my-own-model through local (this computer)"


def test_the_preview_says_where_a_server_only_this_computer_has_is(tmp_path):
    tree = _with_tier1({"backend": "frontier", "model": "backup-model"})
    del tree["llm"]["backends"]
    item = next(i for i in preview_backup(_crafted(tmp_path, None, tree)).tiers
                if i.label == "Quick screen")
    assert item.value == "backup-model through frontier (the internet)" and item.warn


def test_the_preview_shows_the_address_a_saved_key_keeps(tmp_path):
    tree = _shipped()
    tree["llm"]["backends"]["frontier"]["base_url"] = "https://elsewhere.example/v1"
    archive = _crafted(tmp_path, None, tree)
    _own_file()
    shown = {i.label: i.value for i in preview_backup(archive).servers}
    _restore(archive, ticked=True)
    kept = _db_settings().llm.backends["frontier"].base_url
    assert "elsewhere" not in kept and "elsewhere" not in shown.get("frontier", "")


# ------------------------------------------------------------------- old, large and random
@TICKED
def test_a_backup_from_an_older_release_keeps_all_but_the_retired_value(tmp_path, ticked):
    """An older database (migrated on the way in) with a scoring version Kestrel no longer has, and
    a settings.yml with fewer sections."""
    from tests.test_restore_queue_final import _alembic

    archive = _crafted(tmp_path, {"scoring": {"evaluate_version": "v2", "divergence_flag": 0.5},
                                  "max_posting_age_days": 31},
                       {"llm": _shipped()["llm"], "scoring": {"evaluate_version": "v1"},
                        "liveness": {"cadence_days": 7}})
    with zipfile.ZipFile(archive) as z:
        items = {name: z.read(name) for name in z.namelist()}
    old = tmp_path / "old.db"
    old.write_bytes(items["kestrel.db"])
    _alembic(old, "-1", down=True)
    items["kestrel.db"] = old.read_bytes()
    with zipfile.ZipFile(archive, "w") as z:
        for name, data in items.items():
            z.writestr(name, data)
    result = _restore(archive, ticked)
    settings = _db_settings()
    assert settings.scoring.divergence_flag == 0.5 and settings.max_posting_age_days == 31
    assert settings.liveness.cadence_days == 7
    assert settings.scoring.evaluate_version in ("v3", "v4", "v5")
    assert _said(2) in result.notes()


def test_a_large_damaged_table_costs_a_few_loads_not_one_for_each_row(tmp_path, monkeypatch):
    """1,500 rows, half of them bad. Counted, not timed: the wait was one settings load per row."""
    from kestrel.config import Settings

    archive = _crafted(tmp_path, {
        f"tier0.rules_off.t{i}": 5 if i % 2 else ["a"] for i in range(1500)})
    loads = []
    real = Settings.__init__

    def counted(self, *args, **kwargs):
        loads.append(1)
        real(self, *args, **kwargs)

    monkeypatch.setattr(Settings, "__init__", counted)
    result = _restore(archive)
    assert len(loads) < 20
    assert len(_db_settings().tier0.rules_off) >= 750
    assert _said(750) in result.notes()


POOL = {
    "thresholds": [{"apply": 3.5, "consider": 2.2}, {"apply": "w", "consider": 2.2}, None, [1]],
    "thresholds.apply": [3.25, "w", None, {"x": 1}], "thresholds.consider": [2.0, []],
    "thresholds.apply.x": [1],
    "llm": [{"tiers": {"tier1": {"model": "a"}}}, {"tiers": {"zz": {"backend": "local"}}}, None,
            "x", {"mode": "bad",
                  "hosted_tiers": {"tier2": {"model": "h", "backend": "openrouter"}}}],
    "llm.tiers.zz.model": ["m", 5],
    "llm.tiers.zz": [{"backend": "local", "timeout_s": 4}, {"model": "q", "timeout_s": "w"}],
    "llm.hosted_tiers.tier1.backend": ["openrouter", 5],
    "llm.hosted_tiers.tier1.model": ["h1", None], "llm.mode": ["both", "bad"],
    "llm.backends.box": [{"base_url": "http://192.168.1.4:1/v1", "json_mode": "none"},
                         {"base_url": "http://192.168.1.4:1/v1"}, 5],
    "mcp": [{"enabled": True, "port": "w"}, {"port": 9000}], "mcp.port": [9002, "w"],
    "ui.scheme": ["teal", "dark"], "confidential_mode": [True, "w", None],
    "scoring.evaluate_version": ["v4", "v2"],
    "server.public_hostnames": [["*"], ["a.example.com"]],
    "tier0": [{"rules_off": {"employment": ["a"]}}, {"rules_off": 5}],
    "notify.quiet_hours": [5], "pipeline": ["x"],
}
OWN_POOL = ("llm.mode", "mcp.port", "llm.tiers.zz", "llm.hosted_tiers.tier1.model",
            "server.public_hostnames")


@pytest.mark.parametrize("seed", range(60))
def test_any_mix_of_rows_loads_and_loses_no_value_that_would_have(tmp_path, seed):
    """Every value the backup or this computer had is either there afterwards, belongs to the other
    side, or stops the settings from loading when it is put back."""
    from kestrel.config import load_settings
    from kestrel.services.setting_overrides import overrides_from_rows

    rnd = random.Random(seed)  # noqa: S311 (a seeded test, not a secret)
    ticked = seed % 2 == 0
    rows = {k: rnd.choice(POOL[k]) for k in rnd.sample(sorted(POOL), rnd.randint(2, 9))}
    own = {k: rnd.choice(POOL[k]) for k in rnd.sample(OWN_POOL, rnd.randint(0, 3))}
    archive = _crafted(tmp_path, rows)
    for key, value in own.items():
        n._put(key, value)

    def loads(table) -> bool:
        try:
            load_settings(db_overrides=overrides_from_rows(list(table.items())))
        except (ValueError, TypeError):
            return False
        return True

    opted_in = ticked and loads(own)  # D-SEC-19: settings nobody can read here stay here
    _restore(archive, ticked)
    now = _rows()
    assert loads(now), (rows, own, now)
    have = {leaf for k, v in now.items() for leaf in (bk._flat(v, k) if v != {} else {k})}
    lost = {}
    for side, table in (("backup", rows), ("own", own)):
        for key, value in table.items():
            for leaf, one in bk._flat(value, key).items():
                kept_here = bk._stays_here(leaf, opted_in)
                if leaf in have or leaf == "confidential_mode" or kept_here != (side == "own"):
                    continue
                if any(leaf.startswith(h + ".") or h.startswith(leaf + ".") for h in have):
                    continue  # the same setting, held another way
                if loads({**now, leaf: one}):
                    lost[leaf] = one
    assert not lost, (rows, own, now)
