"""The layer map holds by ratchet (#230 step 0, D-ARCH-1 to D-ARCH-3).

tests/contracts/layers.toml places every group under kestrel (a subpackage or a top-level
module) in one of ten layers and records, per file, the imports that point up the map, the
imports of kestrel.web from below it, the groups that import each other and the web files that
run their own queries. A fresh count by scripts/inventory.py must equal the record exactly: a
rise names the new site, a fall asks for the record to be lowered, and a record lowered without
the code fails as a rise. The tree-building tests prove each of those against an invented tree.
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("inventory_under_test_layers",
                                                  ROOT / "scripts" / "inventory.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    spec.loader.exec_module(module)
    return module


inv = _load()
RECORD = inv.load_toml("layers.toml")


# ---- the real tree against the record --------------------------------------------------------


def test_every_group_sits_in_exactly_one_layer():
    assert inv.layer_problems(RECORD, parts=()) == []


def test_upward_imports_match_the_record():
    problems = inv.layer_problems(RECORD, parts=("upward",))
    assert not problems, "\n".join(problems)


def test_imports_of_web_from_below_match_the_record():
    problems = inv.layer_problems(RECORD, parts=("web_from_below",))
    assert not problems, "\n".join(problems)


def test_mutually_importing_groups_match_the_record():
    problems = inv.layer_problems(RECORD, parts=("mutual",))
    assert not problems, "\n".join(problems)


def test_web_files_with_their_own_queries_match_the_record():
    problems = inv.layer_problems(RECORD, parts=("web_own_queries",))
    assert not problems, "\n".join(problems)


def test_the_record_is_what_a_fresh_count_prints():
    """The recorded tables equal the tables `inventory.py record layers` prints, so the comment
    totals in the file are true as well."""
    fresh = tomllib.loads(inv.record_text("layers"))
    for key in ("upward", "web_from_below", "mutual", "web_own_queries"):
        assert RECORD.get(key) == fresh.get(key), key


def test_layer_order_is_the_ten_layers_lowest_first():
    assert RECORD["layers"]["order"] == [
        "util", "db", "llm", "rules", "ingest", "pipeline", "domain", "services",
        "interfaces", "shells"]


# ---- the mechanism, on an invented tree ------------------------------------------------------

MAP = """
[layers]
order = ["util", "db", "llm", "rules", "ingest", "pipeline", "domain", "services",
         "interfaces", "shells"]
[groups]
util = ["config"]
rules = ["rules"]
domain = ["analytics"]
interfaces = ["web"]
"""


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in {"kestrel/__init__.py": "", "kestrel/config.py": "",
                       "kestrel/rules/__init__.py": "", "kestrel/analytics/__init__.py": "",
                       "kestrel/web/__init__.py": "", "kestrel/web/fit.py": "",
                       **files}.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def _record(extra: str = "") -> dict:
    return tomllib.loads(MAP + extra)


def test_a_rules_module_importing_web_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/rules/scratch.py": "from kestrel.web import fit\n"})
    problems = inv.layer_problems(_record(), root)
    assert any(p.startswith("upward rules>interfaces: kestrel/rules/scratch.py has 1")
               and "kestrel/rules/scratch.py:1 in <module>: imports kestrel.web" in p
               for p in problems), problems
    assert any(p.startswith("kestrel.web from below: kestrel/rules/scratch.py has 1")
               for p in problems), problems


def test_a_relative_and_a_function_level_import_both_count(tmp_path):
    root = _tree(tmp_path, {"kestrel/analytics/a.py":
                            "from ..web import fit\n\ndef f():\n    import kestrel.web.fit\n"})
    fresh = inv.layers_fresh(_record(), root)
    assert fresh["upward"] == {"domain>interfaces": {"kestrel/analytics/a.py": 2}}


def test_each_name_of_one_from_import_counts(tmp_path):
    """Design memo 1.4 counts each imported module: adding a second module to an upward
    from-import raises the count; more names from one module stay one import of it."""
    one = _tree(tmp_path / "one", {"kestrel/analytics/a.py":
                                   "from kestrel.web import fit\n"})
    two = _tree(tmp_path / "two", {"kestrel/analytics/a.py":
                                   "from kestrel.web import fit, queries\n",
                                   "kestrel/web/queries.py": ""})
    assert inv.layers_fresh(_record(), one)["upward"] == {
        "domain>interfaces": {"kestrel/analytics/a.py": 1}}
    assert inv.layers_fresh(_record(), two)["upward"] == {
        "domain>interfaces": {"kestrel/analytics/a.py": 2}}
    names = _tree(tmp_path / "names", {"kestrel/analytics/a.py":
                                       "from kestrel.web.fit import A, B, C\n"})
    assert inv.layers_fresh(_record(), names)["upward"] == {
        "domain>interfaces": {"kestrel/analytics/a.py": 1}}


def test_a_downward_import_does_not_count(tmp_path):
    root = _tree(tmp_path, {"kestrel/web/page.py": "from kestrel.rules import x\n"
                                                   "from kestrel import config\n"})
    assert inv.layers_fresh(_record(), root)["upward"] == {}


def test_lowering_the_record_without_the_code_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/rules/scratch.py": "from kestrel.web import fit\n"
                                                        "import kestrel.web\n"})
    rec = _record('[upward."rules>interfaces"]\n"kestrel/rules/scratch.py" = 1\n'
                  '[web_from_below]\n"kestrel/rules/scratch.py" = 2\n')
    problems = inv.layer_problems(rec, root)
    assert problems == [
        "upward rules>interfaces: kestrel/rules/scratch.py has 2, the record allows 1. Sites: "
        "kestrel/rules/scratch.py:1 in <module>: imports kestrel.web.fit; "
        "kestrel/rules/scratch.py:2 in <module>: imports kestrel.web"]


def test_lowering_the_code_without_the_record_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/rules/scratch.py": "from kestrel.web import fit\n"})
    rec = _record('[upward."rules>interfaces"]\n"kestrel/rules/scratch.py" = 2\n'
                  '[web_from_below]\n"kestrel/rules/scratch.py" = 1\n')
    assert inv.layer_problems(rec, root) == [
        "upward rules>interfaces: kestrel/rules/scratch.py has 1, the record says 2. "
        "Lower the record to 1."]


def test_a_matching_record_passes(tmp_path):
    root = _tree(tmp_path, {"kestrel/rules/scratch.py": "from kestrel.web import fit\n"})
    rec = _record('[upward."rules>interfaces"]\n"kestrel/rules/scratch.py" = 1\n'
                  '[web_from_below]\n"kestrel/rules/scratch.py" = 1\n')
    assert inv.layer_problems(rec, root) == []


def test_a_new_group_with_no_layer_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/brandnew/__init__.py": ""})
    assert inv.layer_problems(_record(), root) == [
        "layers: brandnew is in no layer; add it to [groups] in layers.toml."]


def test_a_group_in_two_layers_fails(tmp_path):
    root = _tree(tmp_path, {})
    rec = tomllib.loads(MAP.replace('rules = ["rules"]', 'rules = ["rules", "web"]'))
    assert "layers: web is in more than one layer." in inv.layer_problems(rec, root)


def test_a_new_mutual_pair_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/web/a.py": "from kestrel.analytics import b\n",
                            "kestrel/analytics/b.py": "def f():\n    from kestrel.web import a\n"})
    rec = _record('[upward."domain>interfaces"]\n"kestrel/analytics/b.py" = 1\n'
                  '[web_from_below]\n"kestrel/analytics/b.py" = 1\n')
    assert inv.layer_problems(rec, root) == [
        "mutual imports: analytics<>web is new; the record does not list it."]
    rec_gone = _record('[mutual]\npairs = ["analytics<>web"]\n')
    root2 = _tree(tmp_path / "two", {})
    assert inv.layer_problems(rec_gone, root2) == [
        "mutual imports: analytics<>web is in the record but no longer found; remove it."]


def test_a_new_web_file_with_its_own_query_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/web/page.py": "async def f(s):\n    await s.execute(1)\n",
                            "kestrel/web/queries.py": "from sqlalchemy import select\n"})
    assert inv.layer_problems(_record(), root) == [
        "web files with their own queries: kestrel/web/page.py is new; the record does not "
        "list it."]


@pytest.mark.parametrize("text", ["import sqlalchemy as sa\n",
                                  "from sqlalchemy.orm import Session\n",
                                  "def f(s):\n    return s.scalars(1)\n"])
def test_each_query_sign_counts(tmp_path, text):
    root = _tree(tmp_path, {"kestrel/web/page.py": text})
    assert inv.layers_fresh(_record(), root)["web_own_queries"]["files"] == [
        "kestrel/web/page.py"]


# It walks the whole tree for every inventory; a loaded machine can take it past the 60 s
# default (KF-085).
@pytest.mark.timeout(240)
def test_the_check_command_ends_with_its_pass_line(capsys):
    assert inv.main(["check"]) == 0
    assert capsys.readouterr().out.rstrip().splitlines()[-1] == inv.MATCH_LINE
