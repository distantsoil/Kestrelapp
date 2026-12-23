"""Web callers use the consent owner for the names it owns (#230 step 9c)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_domain_consent_imports_230 import violations

ROOT = Path(__file__).resolve().parents[1]
# The interfaces layer of tests/contracts/layers.toml: web, and the two small packages beside it.
INTERFACES = sorted(
    str(path.relative_to(ROOT).as_posix())
    for path in [
        *(ROOT / "kestrel" / "web").rglob("*.py"),
        *(ROOT / "kestrel" / "mcp").rglob("*.py"),
        *ROOT.joinpath("kestrel").glob("ui_events*.py"),
    ]
)


def test_the_web_files_are_found() -> None:
    assert "kestrel/web/pages/rescore.py" in INTERFACES
    assert "kestrel/web/hosted_flow.py" in INTERFACES
    assert "kestrel/mcp/server.py" in INTERFACES


@pytest.mark.parametrize("path", INTERFACES)
def test_web_consent_imports_use_the_owner(path: str) -> None:
    found = violations((ROOT / path).read_text(encoding="utf-8"), path)
    assert not found, "\n".join(found)


@pytest.mark.parametrize(
    "line",
    [
        "from kestrel.services import setup_state as ss\nss.CHOICE_KEY",
        "from kestrel.services import hosted_models as hm\nhm.context_budget(1)",
        "from kestrel.services import online_consent as oc\noc.approval_for(1, 2)",
    ],
)
def test_the_aliases_the_web_uses_are_caught(line: str) -> None:
    assert violations(line, "kestrel/web/pages/invented.py")
