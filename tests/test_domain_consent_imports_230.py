"""Domain callers use the consent owner for the names it owns (#230 step 9b)."""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

from tests.test_llm_consent_owner_230 import MOVED

ROOT = Path(__file__).resolve().parents[1]
# The domain layer of tests/contracts/layers.toml.
DOMAIN = ("analytics", "bench", "docs", "evals", "intelligence", "interview", "learning",
          "negotiation", "research")
DOMAIN_FILES = sorted(
    str(path.relative_to(ROOT).as_posix())
    for package in DOMAIN
    for path in (ROOT / "kestrel" / package).rglob("*.py")
)
DELEGATES = {module: set(names) for module, names in MOVED.items()}


def violations(source: str, path: str) -> list[str]:
    """Each import of an owned name from a module that only re-exports it, and each use of an
    owned name through such a module imported whole (`setup_state.may_send`)."""
    tree = ast.parse(source, filename=path)
    package = ".".join(Path(path).parts[:-1])
    found: list[str] = []
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for name in node.names:
                whole = f"{module}.{name.name}"
                if whole in DELEGATES:
                    aliases[name.asname or name.name] = whole
                elif name.name in DELEGATES.get(module, ()) or (
                    name.name == "*" and module in DELEGATES
                ):
                    found.append(f"{path}:{node.lineno}: {module}.{name.name}")
        elif isinstance(node, ast.Import):
            for name in node.names:
                if name.name in DELEGATES and name.asname:
                    aliases[name.asname] = name.name
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if isinstance(node.value, ast.Name) and node.value.id in aliases:
            module = aliases[node.value.id]
        else:
            module = ast.unparse(node.value)
        if node.attr in DELEGATES.get(module, ()):
            found.append(f"{path}:{node.lineno}: {module}.{node.attr}")
    return found


def test_the_domain_files_are_found() -> None:
    assert "kestrel/research/org_summary.py" in DOMAIN_FILES
    assert "kestrel/bench/check.py" in DOMAIN_FILES


@pytest.mark.parametrize("path", DOMAIN_FILES)
def test_domain_consent_imports_use_the_owner(path: str) -> None:
    found = violations((ROOT / path).read_text(encoding="utf-8"), path)
    assert not found, "\n".join(found)


@pytest.mark.parametrize(
    "line",
    [
        "from kestrel.services.online_consent import tier_goes_online",
        "from kestrel.services.setup_state import online_send_held",
        "from kestrel.pipeline._shared import settings_with_override",
        "from kestrel.services.online_consent import *",
        "from kestrel.services import setup_state\nsetup_state.may_send(None, 'inference')",
        "from kestrel.services import online_consent as oc\noc.held_for_consent(1, 2, 3)",
        "import kestrel.services.setup_state\nkestrel.services.setup_state.state_of(None)",
    ],
)
def test_each_way_of_reaching_a_delegate_is_caught(line: str) -> None:
    assert violations(line, "kestrel/research/invented.py")


@pytest.mark.parametrize(
    "line",
    [
        "from kestrel.llm.consent import tier_goes_online",
        "from kestrel.services.online_consent import merge_approvals",
        "from kestrel.services import setup_state\nsetup_state.assess(None)",
    ],
)
def test_the_owner_and_names_it_does_not_hold_pass(line: str) -> None:
    assert not violations(line, "kestrel/research/invented.py")
