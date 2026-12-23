"""Consent checks, consent writes, LLMClient builds and outbound kinds are counted by ratchet
(#230 step 0, D-ARCH-6 to D-ARCH-8).

tests/contracts/owners.toml records, per file: every call to a consent rule or send gate
(design memo 1.3), every write of a consent row by family (switch, run card, steps, key),
every LLMClient(...) construction, and the kind of every HTTP client site. A fresh count by
scripts/inventory.py must equal the record exactly, so a new site fails by name, a removed one
asks for the record to be lowered, and a record lowered without the code fails.
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("inventory_under_test_consent",
                                                  ROOT / "scripts" / "inventory.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    spec.loader.exec_module(module)
    return module


inv = _load()
OWNERS = inv.load_toml("owners.toml")
FAMILIES = [f"consent_writes.{f}" for f in inv.WRITE_FAMILIES]


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in {"kestrel/__init__.py": "", **files}.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


# ---- the real tree against the record --------------------------------------------------------


@pytest.mark.parametrize("kind", ["llm_clients", "consent_checks", *FAMILIES, "outbound"])
def test_each_ratchet_matches_the_record(kind):
    problems = inv.owner_problems(kind, OWNERS)
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("kind", ["llm_clients", "consent_checks", *FAMILIES])
def test_the_record_is_what_a_fresh_count_prints(kind):
    fresh = tomllib.loads(inv.record_text(kind))
    assert inv._sites_table(OWNERS, kind) == inv._sites_table(fresh, kind)


def test_the_outbound_totals_are_what_a_fresh_count_prints():
    fresh = tomllib.loads(inv.record_text("outbound"))
    assert OWNERS["outbound"]["counts"] == fresh["outbound"]["counts"]


@pytest.mark.parametrize("kind, owner", [
    ("llm_clients", "none"),
    ("consent_checks", "kestrel/services/setup_state.py"),
    ("consent_writes.switch", "kestrel/llm/consent.py turn_on"),
    ("consent_writes.run_card", "kestrel/services/setup_state.py set_run_mode"),
    ("consent_writes.steps", "kestrel/llm/consent.py assign_step"),
    ("consent_writes.key", "kestrel/llm/consent.py save_key"),
    ("outbound", "none"),
])
def test_each_record_names_todays_owner_and_a_planned_step(kind, owner):
    table = OWNERS
    for part in kind.split("."):
        table = table[part]
    assert table["owner"].startswith(owner)
    assert "step" in table["planned"]


def test_every_ratchet_in_the_record_is_checked():
    """A table added to owners.toml with no check would be a ratchet nobody holds."""
    tables = {k for k, v in OWNERS.items() if "sites" in v}
    tables |= {f"consent_writes.{k}" for k in OWNERS["consent_writes"]}
    tables.discard("consent_writes")
    assert tables == {*inv.COUNTED, "outbound"}


# ---- consent checks, on an invented tree -----------------------------------------------------


def test_a_new_consent_check_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/analytics/__init__.py": "",
                            "kestrel/analytics/scratch.py":
                            "from kestrel.services import setup_state\n\n\n"
                            "def held(s):\n    return setup_state.online_send_held(s)\n"})
    assert inv.owner_problems("consent_checks", {}, root) == [
        "consent_checks: kestrel/analytics/scratch.py has 1, the record allows 0. Sites: "
        "kestrel/analytics/scratch.py:5 in held: online_send_held()"]


def test_a_definition_is_not_a_check(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "def online_send_held(s):\n    return s\n"})
    assert inv.consent_check_sites(root) == []


# ---- consent writes, on an invented tree -----------------------------------------------------


@pytest.mark.parametrize("text, family", [
    ('async def f(s):\n    await _set(s, "llm.hosted_mode.enabled", True)\n', "switch"),
    ('def f():\n    return {"llm.hosted_mode.acknowledged_at": 1}\n', "switch"),
    ("def f(rows):\n    rows[MODE_KEY] = 'hosted'\n", "run_card"),
    ("def f(s):\n    s.add(Setting(key=CHOICE_KEY, value='local'))\n", "run_card"),
    ('async def f(s, t):\n    await _put(s, f"llm.tiers.{t}.model", "m")\n', "steps"),
    ('async def f(s, t):\n    await _put(s, f"{_prefix(t)}.{t}.model", "m")\n', "steps"),
    ('async def f(s, t):\n    p = "llm.hosted_tiers"\n    await _unset(s, f"{p}.{t}.model")\n',
     "steps"),
    ('def f(s, t):\n    key = f"llm.tiers.{t}.model"\n    s.add(Setting(key=key, value=1))\n',
     "steps"),
    ('async def f(s, n):\n    await s.execute(delete(Setting).where('
     'Setting.key == f"llm.backends.{n}"))\n', "steps"),
    ('def f(b):\n    for k, v in (("llm.tiers.frontier.backend", b),):\n        pass\n', "steps"),
    ('def f(env):\n    write_secret(env, "OPENROUTER_API_KEY", "x")\n', "key"),
])
def test_each_way_a_consent_row_is_written_counts(tmp_path, text, family):
    root = _tree(tmp_path, {"kestrel/m.py": text})
    sites = inv.consent_write_sites(root)
    assert [s.detail.split(":")[0] for s in sites] == [family]


@pytest.mark.parametrize("text", [
    'async def f(s):\n    return await s.get(Setting, "llm.hosted_mode.enabled")\n',
    'KEYS = ("llm.hosted_mode.enabled", "llm.hosted_mode.acknowledged_at")\n',
    'def f(rows):\n    return rows.get("llm.mode")\n',
    'async def f(s):\n    await _set(s, "llm.hosted_mode.free_only", True)\n',
    'async def f(s):\n    await _set(s, "ui.theme", "dark")\n',
])
def test_reads_and_other_rows_are_not_consent_writes(tmp_path, text):
    root = _tree(tmp_path, {"kestrel/m.py": text})
    assert inv.consent_write_sites(root) == []


def test_a_new_switch_writer_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/web/__init__.py": "",
                            "kestrel/web/scratch.py":
                            'async def on(s):\n    await _set(s, "llm.hosted_mode.enabled", '
                            'True)\n'})
    assert inv.owner_problems("consent_writes.switch", {}, root) == [
        "consent_writes.switch: kestrel/web/scratch.py has 1, the record allows 0. Sites: "
        "kestrel/web/scratch.py:2 in on: switch: _set()"]


def test_lowering_a_writer_record_without_the_code_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": 'async def f(s):\n'
                                            '    await _set(s, "llm.mode", "local")\n'})
    rec = tomllib.loads('[consent_writes.run_card.sites]\n"kestrel/m.py" = 0\n')
    assert inv.owner_problems("consent_writes.run_card", rec, root)[0].startswith(
        "consent_writes.run_card: kestrel/m.py has 1, the record allows 0.")


# ---- the write counts are exact (#230 step 0, Codex round 2) ---------------------------------


def test_a_trial_dict_handed_to_a_check_is_not_a_write(tmp_path):
    # A dict built only to ask a rule "would this be refused?" is never stored.
    root = _tree(tmp_path, {"kestrel/m.py":
                            "def f(settings, rows, choice):\n"
                            "    return choice_refusal(settings, {**rows, CHOICE_KEY: choice})\n"})
    assert inv.consent_write_sites(root) == []


def test_a_dict_handed_to_a_writer_still_counts(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py":
                            "def f(s, choice):\n"
                            "    s.execute(insert(Setting).values({CHOICE_KEY: choice}))\n"})
    assert [s.detail for s in inv.consent_write_sites(root)] == ["run_card: {key: value}"]


def test_a_delete_that_filters_with_in_counts_each_key(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py":
                            "async def f(s, t):\n"
                            "    await s.execute(delete(Setting).where(Setting.key.in_(\n"
                            '        [f"llm.tiers.{t}.backend", f"llm.tiers.{t}.model"])))\n'})
    assert [s.detail for s in inv.consent_write_sites(root)] == ["steps: delete()"] * 2


def test_a_conditional_key_counts_under_every_family_it_names(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py":
                            "async def f(s, hosted):\n"
                            '    await _set(s, "llm.hosted_mode.enabled" if hosted else '
                            '"llm.mode", False)\n'})
    assert sorted(s.detail for s in inv.consent_write_sites(root)) == [
        "run_card: _set()", "switch: _set()"]


def test_a_local_name_bound_to_a_conditional_key_keeps_both_families(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py":
                            "async def f(s, hosted):\n"
                            '    key = "llm.hosted_mode.enabled" if hosted else MODE_KEY\n'
                            "    await _set(s, key, False)\n"})
    assert sorted(s.detail for s in inv.consent_write_sites(root)) == [
        "run_card: _set()", "switch: _set()"]


def _line_of(path: str, needle: str) -> int:
    lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
    found = [i for i, text in enumerate(lines, 1) if needle in text]
    assert len(found) == 1, (path, needle, found)
    return found[0]


def test_the_real_trial_dict_and_tier_reset_are_counted_exactly(tmp_path):
    sites = inv.consent_write_sites(ROOT)
    trial = _line_of("kestrel/web/pages/settings_computer.py",
                     "choice_refusal(settings, {**rows, consent.CHOICE_KEY: choice})")
    assert [s for s in sites if (s.path, s.line) == (
        "kestrel/web/pages/settings_computer.py", trial)] == []
    # The tier reset as lan_servers.reset_tier wrote it until #230 step 8b moved it to the owner
    # (D-ARCH-20): the statement is kept here word for word, on an invented tree.
    old_reset = (
        "async def reset_tier(session, tier):\n"
        "    await session.execute(delete(Setting).where(Setting.key.in_(\n"
        '        [f"llm.tiers.{tier}.backend", f"llm.tiers.{tier}.model"])))\n')
    root = _tree(tmp_path, {"kestrel/services/__init__.py": "",
                            "kestrel/services/lan_servers.py": old_reset})
    assert [(s.path, s.line, s.detail) for s in inv.consent_write_sites(root)] == [
        ("kestrel/services/lan_servers.py", 2, "steps: delete()")] * 2


# ---- LLMClient builds, on an invented tree ---------------------------------------------------


def test_a_new_llm_client_build_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/web/__init__.py": "",
                            "kestrel/web/scratch.py":
                            "from kestrel.llm.client import LLMClient\n\n\n"
                            "def make(s, h):\n    return LLMClient(s, http=h)\n"})
    assert inv.owner_problems("llm_clients", {}, root) == [
        "llm_clients: kestrel/web/scratch.py has 1, the record allows 0. Sites: "
        "kestrel/web/scratch.py:5 in make: LLMClient(...)"]


def test_lowering_the_llm_client_record_without_the_code_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/m.py": "a = LLMClient(1)\nb = client.LLMClient(2)\n"})
    rec = tomllib.loads('[llm_clients.sites]\n"kestrel/m.py" = 1\n')
    assert inv.owner_problems("llm_clients", rec, root)[0].startswith(
        "llm_clients: kestrel/m.py has 2, the record allows 1.")


# ---- outbound kinds, on an invented tree -----------------------------------------------------

CLIENT = "import httpx\n\n\nasync def fetch():\n    return httpx.AsyncClient()\n"


def _kinds(sites: str, counts: str) -> dict:
    return tomllib.loads(f"[outbound.sites]\n{sites}\n[outbound.counts]\n{counts}")


def test_an_unclassified_client_fails_by_name(tmp_path):
    root = _tree(tmp_path, {"kestrel/analytics/__init__.py": "",
                            "kestrel/analytics/scratch.py": CLIENT})
    assert inv.owner_problems("outbound", _kinds("", ""), root) == [
        "outbound: kestrel/analytics/scratch.py:5 in fetch: httpx.AsyncClient() builds a client "
        'has no kind; add "kestrel/analytics/scratch.py::fetch" to [outbound.sites] as one of '
        "model, local, source, local-self, other."]


def test_a_classified_client_counts_by_kind(tmp_path):
    root = _tree(tmp_path, {"kestrel/a.py": CLIENT})
    rec = _kinds('"kestrel/a.py::fetch" = "other"', '"other" = 1')
    assert inv.owner_problems("outbound", rec, root) == []
    lowered = _kinds('"kestrel/a.py::fetch" = "other"', '"other" = 0')
    assert inv.owner_problems("outbound", lowered, root)[0].startswith(
        "outbound other: 1 sites, the record allows 0.")
    raised = _kinds('"kestrel/a.py::fetch" = "other"', '"other" = 2')
    assert inv.owner_problems("outbound", raised, root) == [
        "outbound other: 1 sites, the record says 2. Lower the record to 1."]


def test_a_stale_or_unknown_kind_fails(tmp_path):
    root = _tree(tmp_path, {"kestrel/a.py": CLIENT})
    rec = _kinds('"kestrel/a.py::fetch" = "elsewhere"\n"kestrel/gone.py::f" = "model"', "")
    assert inv.owner_problems("outbound", rec, root) == [
        "outbound: kestrel/gone.py::f is classified but has no client site; remove it.",
        "outbound: kestrel/a.py::fetch has kind 'elsewhere', not one of model, local, source, "
        "local-self, other."]


def test_model_requests_are_the_kind_the_doorway_will_own():
    """Memo 1.2: inference and provider reads are model; Ollama and LAN calls are local; job
    sources are source; Kestrel's own port is local-self."""
    kinds = OWNERS["outbound"]["sites"]
    assert kinds["kestrel/llm/providers.py::verify_key"] == "model"
    assert kinds["kestrel/services/hosted_balance.py::_fetch"] == "model"
    assert kinds["kestrel/llm/egress.py::send_sync"] == "local"  # OllamaClient.chat (5b)
    assert kinds["kestrel/services/lan_servers.py::test_connection"] == "local"
    assert kinds["kestrel/ingest/http.py::HttpClient.__init__"] == "source"
    assert kinds["kestrel/web/serve.py::_health_ok"] == "local-self"
