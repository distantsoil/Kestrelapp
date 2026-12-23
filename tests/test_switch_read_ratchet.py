"""Direct reads of the online switch and tick are counted by ratchet (#230 step 0, D-ARCH-5).

tests/contracts/owners.toml [switch_reads.sites] records, per file, every read of
hosted_mode.active, .enabled, .acknowledged_at or .acknowledgement_current outside the
HostedMode class (design memo 1.3 and 2.5). #230
step 2 gives consent one owner; until then a fresh count by scripts/inventory.py must equal the
record exactly, so a new direct read fails by name and a removed one asks for the record to be
lowered.
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("inventory_under_test_switch",
                                                  ROOT / "scripts" / "inventory.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    spec.loader.exec_module(module)
    return module


inv = _load()


def _owners(sites: str = "") -> dict:
    return tomllib.loads(f"[switch_reads]\nowner = 'x'\n[switch_reads.sites]\n{sites}")


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in {"kestrel/__init__.py": "", **files}.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def test_switch_reads_match_the_record():
    problems = inv.owner_problems("switch_reads", inv.load_toml("owners.toml"))
    assert not problems, "\n".join(problems)


def test_the_record_is_what_a_fresh_count_prints():
    fresh = tomllib.loads(inv.record_text("switch_reads"))
    assert (inv.load_toml("owners.toml")["switch_reads"]["sites"]
            == fresh["switch_reads"]["sites"])


def test_the_record_names_todays_owner_and_the_planned_one():
    """Memo part 3: the rule lives in services/setup_state.py until step 4 moves it down."""
    rec = inv.load_toml("owners.toml")["switch_reads"]
    assert rec["owner"].startswith("kestrel/services/setup_state.py")
    assert "kestrel/llm/consent.py" in rec["planned"] and "step 4" in rec["planned"]


def test_a_new_direct_read_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/analytics/__init__.py": "",
                            "kestrel/analytics/scratch.py":
                            "def online(settings):\n"
                            "    return settings.llm.hosted_mode.active\n"})
    assert inv.owner_problems("switch_reads", _owners(), root) == [
        "switch_reads: kestrel/analytics/scratch.py has 1, the record allows 0. Sites: "
        "kestrel/analytics/scratch.py:2 in online: hosted_mode.active"]


@pytest.mark.parametrize("text", [
    "def f(s):\n    hm = s.llm.hosted_mode\n    return hm.acknowledgement_current\n",
    "def f(s):\n    if (hm := s.llm.hosted_mode).active:\n        return 1\n",
    "def f(s):\n    hm = s.llm.hosted_mode\n    def g():\n        return hm.active\n    return g\n",
    "x = settings.llm.hosted_mode.acknowledgement_current\n",
    "def f(s):\n    return s.llm.hosted_mode.enabled\n",
    "def f(s):\n    hosted = s.llm.hosted_mode\n    return hosted.acknowledged_at\n",
])
def test_each_spelling_of_a_read_counts(tmp_path, text):
    root = _tree(tmp_path, {"kestrel/m.py": text})
    assert inv.per_file(inv.switch_read_sites(root)) == {"kestrel/m.py": 1}


def test_what_is_not_a_direct_read_does_not_count(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py":
                            "class HostedMode:\n"
                            "    @property\n"
                            "    def active(self):\n"
                            "        return self.enabled and self.acknowledgement_current\n"
                            "def f(s, job):\n"
                            "    s.llm.hosted_mode.active = True\n"
                            "    hm = s.llm.hosted_mode\n"
                            "    s.llm.hosted_mode.enabled = False\n"
                            "    return job.active, s.llm.hosted_mode.free_only\n"
                            "def g(hm):\n"
                            "    return hm.active\n"})
    assert inv.switch_read_sites(root) == []


def test_lowering_the_record_without_the_code_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "a = s.hosted_mode.active\n"
                                            "b = s.hosted_mode.active\n"})
    problems = inv.owner_problems("switch_reads", _owners('"kestrel/m.py" = 1\n'), root)
    assert len(problems) == 1
    assert problems[0].startswith("switch_reads: kestrel/m.py has 2, the record allows 1.")


def test_lowering_the_code_without_the_record_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "a = s.hosted_mode.active\n"})
    assert inv.owner_problems("switch_reads", _owners('"kestrel/m.py" = 2\n'), root) == [
        "switch_reads: kestrel/m.py has 1, the record says 2. Lower the record to 1."]


# ---- #230 step 3: every read left is listed with its reason ---------------------------------
def _listed(listed: str, sites: str = "") -> dict:
    return tomllib.loads(f"[switch_reads]\nowner = 'x'\n[switch_reads.sites]\n{sites}\n"
                         f"[switch_reads.listed]\n{listed}")


def test_every_read_left_in_the_tree_is_listed_with_a_reason():
    listed = inv.load_toml("owners.toml")["switch_reads"]["listed"]
    assert listed and all(str(why).strip() for why in listed.values())
    assert not inv.listed_problems("switch_reads", listed, inv.switch_read_sites())


def test_a_read_in_a_function_nobody_listed_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/web/__init__.py": "",
                            "kestrel/web/scratch.py":
                            "def page(settings):\n"
                            "    return settings.llm.hosted_mode.acknowledgement_current\n"})
    record = _listed('"kestrel/web/other.py::shown" = "display"\n',
                     '"kestrel/web/scratch.py" = 1\n')
    assert inv.owner_problems("switch_reads", record, root) == [
        "switch_reads: kestrel/web/scratch.py:2 in page: hosted_mode.acknowledgement_current is "
        "not listed; ask the owner's predicates (kestrel.llm.consent.switched_on, tick_current) "
        "or list "
        '"kestrel/web/scratch.py::page" in [switch_reads.listed] with the reason it stays.',
        "switch_reads: kestrel/web/other.py::shown is listed but has no read; remove it."]


def test_a_listed_read_needs_a_reason(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "def f(s):\n    return s.hosted_mode.enabled\n"})
    record = _listed('"kestrel/m.py::f" = " "\n', '"kestrel/m.py" = 1\n')
    assert inv.owner_problems("switch_reads", record, root) == [
        "switch_reads: kestrel/m.py::f is listed with no reason."]


def test_a_listed_read_with_a_reason_passes(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "def f(s):\n    return s.hosted_mode.enabled\n"})
    record = _listed('"kestrel/m.py::f" = "display: a row"\n', '"kestrel/m.py" = 1\n')
    assert inv.owner_problems("switch_reads", record, root) == []


def test_a_record_without_the_listed_table_fails_the_check(tmp_path):
    """The listed check runs only when the table is there, so the whole check names its absence
    (a re-record once dropped it and every read passed unlisted)."""
    import shutil

    contracts = tmp_path / "contracts"
    shutil.copytree(inv.CONTRACTS, contracts)
    owners = contracts / "owners.toml"
    text = owners.read_text(encoding="utf-8")
    start = text.index("[switch_reads.listed]")
    end = text.index("\n[consent_checks]")
    owners.write_text(text[:start] + text[end:], encoding="utf-8")
    assert "switch_reads: [switch_reads.listed] is missing from the record." in inv.all_problems(
        contracts=contracts)
