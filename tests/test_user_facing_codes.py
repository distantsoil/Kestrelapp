"""Every user-facing error carries a registered code, or says why it does not yet (#174 task D,
SPEC-INTERFACES 2.7: "Task D gives `UserFacingError` a `code: str | None`, set by each subclass").

The subclasses are found by reading the source (every class under kestrel/ whose bases reach
UserFacingError by name), not by importing the whole package, so a new subclass anywhere is seen
even when nothing imports it. Each one either sets `code` to a live registered code or is listed
in UNCODED with the reason it shows no code yet. A listed class that gains a code, or disappears,
must leave the list, so the list never outlives the work it waits for.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from kestrel import error_codes
from kestrel.errors import UserFacingError

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "kestrel"

# "module:Class" -> why it shows no code yet. Each batch of #174 removes its own entries.
# The DAT errors left this list in batch D2 (DAT-001 to DAT-007), the IMP errors in D3.
UNCODED: dict[str, str] = {
    # The three consent-owner classes wait for #230 step 9 (call sites retargeted); their
    # codes ONL-007, ONL-002 and ONL-009 are registered (W6, item 115), not yet set on the class.
    "kestrel.config:HostedModeError": "ONL-007, set after #230 step 9 retargets its call sites",
    "kestrel.llm.credit:OutOfCredit": "ONL-002, set after #230 step 9 retargets its call sites",
    "kestrel.llm.providers:SecretWriteError": (
        "ONL-009, set after #230 step 9 retargets its call sites"),
}


def _module_name(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    return ".".join(rel.parts)


def _base_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def user_facing_classes() -> set[str]:
    """Every "module:Class" under kestrel/ whose bases reach UserFacingError, by name, to a fixed
    point (a subclass of a subclass counts)."""
    defs: list[tuple[str, str, set[str]]] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        module = _module_name(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases = {b for b in (_base_name(x) for x in node.bases) if b}
                defs.append((module, node.name, bases))
    names = {"UserFacingError"}
    found: set[str] = set()
    changed = True
    while changed:
        changed = False
        for module, name, bases in defs:
            if bases & names and f"{module}:{name}" not in found:
                found.add(f"{module}:{name}")
                names.add(name)
                changed = True
    return found


def _load(qualified: str) -> type:
    module, name = qualified.split(":")
    return getattr(importlib.import_module(module), name)


def test_the_base_shows_no_code():
    assert UserFacingError.code is None


def test_the_source_scan_finds_the_known_subclasses():
    found = user_facing_classes()
    # A subclass of a subclass, and one in the errors module itself, are both seen.
    assert "kestrel.docs.convert:NoExtractableText" in found
    assert "kestrel.errors:RobotsDisallowed" in found
    assert "kestrel.errors:UserFacingError" not in found


@pytest.mark.parametrize("qualified", sorted(user_facing_classes()))
def test_every_user_facing_error_has_a_live_code_or_a_listed_reason(qualified):
    cls = _load(qualified)
    assert issubclass(cls, UserFacingError), qualified
    # Uncoded exactly when listed: no code and not listed, or a code and still listed, fails.
    assert (cls.code is None) == (qualified in UNCODED), (
        f"{qualified}: code {cls.code!r}, listed in UNCODED: {qualified in UNCODED}"
    )
    # A code is a live registered one, never a retired or unknown one (get raises KeyError).
    assert cls.code is None or error_codes.get(cls.code).code == cls.code, qualified


@pytest.mark.parametrize("qualified", sorted(user_facing_classes()))
def test_every_coded_class_names_its_own_code(qualified):
    """A class shows the code of its own kind, set in its own body, never one inherited from a
    parent kind (NoExtractableText losing IMP-003 would otherwise show IMP-004, the parent's).
    A listed class may inherit None, the base's "no code yet"."""
    cls = _load(qualified)
    assert qualified in UNCODED or "code" in vars(cls), (
        f"{qualified} inherits code {cls.code!r}: set its own")


def test_every_listed_class_still_exists_and_still_has_no_code():
    found = user_facing_classes()
    for qualified, reason in UNCODED.items():
        assert qualified in found, f"{qualified} is no longer a user-facing error"
        assert _load(qualified).code is None, f"{qualified} has a code now: remove it"
        assert reason.strip(), qualified


# The seven classes coded by W6 (item 115, owner-approved 2026-12-04): class -> its own code.
W6_CODES: dict[str, str] = {
    "kestrel.services.hosted_models:ModelListError": "ONL-008",
    "kestrel.llm.inprocess_embed:EmbedModelMissing": "MDL-008",
    "kestrel.services.setup_state:ActionBusy": "MDL-009",
    "kestrel.services.lan_access:LanAccessError": "NET-017",
    "kestrel.services.backup:DatabaseUnchecked": "DAT-008",
    "kestrel.errors:RobotsDisallowed": "SRC-005",
    "kestrel.ingest.base:SourceConfigError": "SRC-001",
}


@pytest.mark.parametrize("qualified,code", sorted(W6_CODES.items()))
def test_each_w6_class_shows_its_approved_code_set_in_its_own_body(qualified, code):
    cls = _load(qualified)
    assert "code" in vars(cls), qualified
    assert cls.code == code
    assert qualified not in UNCODED
