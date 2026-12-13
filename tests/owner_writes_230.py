"""Shared helper for the #230 step 8 owner tests (8a switch; 8b and 8c reuse it).

A family's consent rows are written only inside kestrel/llm/consent.py. The count is the
step 0 inventory's (scripts/inventory.py consent_write_sites), so this adds no second counter.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWNER_FILE = "kestrel/llm/consent.py"


def load_inventory():
    spec = importlib.util.spec_from_file_location("inventory_under_test_owner230",
                                                  ROOT / "scripts" / "inventory.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in {"kestrel/__init__.py": "", **files}.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def writers_outside_owner(inv, family: str, root: Path = ROOT, *,
                          exempt_functions: frozenset[str] = frozenset()) -> list[str]:
    """file:line in function, for each write of the family that is not in the owner file."""
    return [f"{s.path}:{s.line} in {s.function}"
            for s in inv.consent_write_sites(root, family)
            if s.path != OWNER_FILE and s.function.split(".")[0] not in exempt_functions]
