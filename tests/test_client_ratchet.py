"""HTTP clients are counted by ratchet (#230 step 0, D-ARCH-4).

tests/contracts/owners.toml [clients.sites] records, per file, every call that builds an httpx
client or sends through httpx's one-shot functions. #230 step 1 moves model requests behind one
doorway; until then a fresh count by scripts/inventory.py must equal the record exactly, so a
new client anywhere fails by name and a removed one asks for the record to be lowered.
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("inventory_under_test_clients",
                                                  ROOT / "scripts" / "inventory.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    spec.loader.exec_module(module)
    return module


inv = _load()


def _owners(sites: str = "") -> dict:
    return tomllib.loads(f"[clients]\nowner = 'x'\n[clients.sites]\n{sites}")


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in {"kestrel/__init__.py": "", **files}.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def test_http_clients_match_the_record():
    problems = inv.owner_problems("clients", inv.load_toml("owners.toml"))
    assert not problems, "\n".join(problems)


def test_the_record_is_what_a_fresh_count_prints():
    fresh = tomllib.loads(inv.record_text("clients"))
    assert inv.load_toml("owners.toml")["clients"]["sites"] == fresh["clients"]["sites"]


def test_the_record_names_todays_owner_and_the_planned_one():
    """Memo part 3: the doorway arrives in step 5, so today's owner is recorded as none."""
    rec = inv.load_toml("owners.toml")["clients"]
    assert rec["owner"].startswith("none")
    assert "kestrel/llm/egress.py" in rec["planned"] and "step 5" in rec["planned"]


def test_a_new_client_in_analytics_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/analytics/__init__.py": "",
                            "kestrel/analytics/scratch.py":
                            "import httpx\n\n\nasync def fetch():\n"
                            "    async with httpx.AsyncClient() as http:\n"
                            "        return http\n"})
    assert inv.owner_problems("clients", _owners(), root) == [
        "clients: kestrel/analytics/scratch.py has 1, the record allows 0. Sites: "
        "kestrel/analytics/scratch.py:5 in fetch: httpx.AsyncClient() builds a client"]


@pytest.mark.parametrize("text", [
    "import httpx as hx\nc = hx.Client()\n",
    "from httpx import AsyncClient as AC\nc = AC()\n",
    "import httpx\nr = httpx.get('http://127.0.0.1')\n",
    "def f():\n    return AsyncClient()\nfrom httpx import AsyncClient\n",
])
def test_each_spelling_of_a_client_counts(tmp_path, text):
    root = _tree(tmp_path, {"kestrel/m.py": text})
    assert inv.per_file(inv.client_sites(root)) == {"kestrel/m.py": 1}


def test_names_that_only_look_like_clients_do_not_count(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "from fastapi.testclient import TestClient\n"
                                            "c = TestClient(1)\nx = other.AsyncClient()\n"
                                            "import httpx\nt = httpx.Timeout(1)\n"})
    assert inv.client_sites(root) == []


def test_lowering_the_record_without_the_code_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "import httpx\na = httpx.Client()\n"
                                            "b = httpx.AsyncClient()\n"})
    problems = inv.owner_problems("clients", _owners('"kestrel/m.py" = 1\n'), root)
    assert len(problems) == 1
    assert problems[0].startswith("clients: kestrel/m.py has 2, the record allows 1.")


def test_lowering_the_code_without_the_record_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "import httpx\na = httpx.Client()\n"})
    assert inv.owner_problems("clients", _owners('"kestrel/m.py" = 2\n'), root) == [
        "clients: kestrel/m.py has 1, the record says 2. Lower the record to 1."]
    root2 = _tree(tmp_path / "two", {"kestrel/m.py": ""})
    assert inv.owner_problems("clients", _owners('"kestrel/m.py" = 1\n'), root2) == [
        "clients: kestrel/m.py has 0, the record says 1. Lower the record to 0 (remove the "
        "line)."]
