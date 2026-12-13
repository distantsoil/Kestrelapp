"""Two boards the owner ruled out stay out: The Muse (2026-12-03, its terms bar bots
and AI use of its content) and Remote OK (2026-12-04, "Drop Remote OK, like The Muse"). A future
contributor who adds either as an adapter, a source kind or an outbound address fails here.
Offline: reads the code and the registries only."""

from __future__ import annotations

from pathlib import Path

import pytest

from kestrel.db import enums
from kestrel.ingest.adapters import known_kinds
from kestrel.ingest.catalog import source_catalog

ROOT = Path(__file__).resolve().parents[1]
DROPPED = {
    "The Muse": ("themuse", "the_muse", "muse"),
    "Remote OK": ("remoteok", "remote_ok", "remote-ok"),
}
HOSTS = ("themuse.com", "remoteok.com")
SUFFIXES = {".py", ".js", ".html", ".yml", ".yaml", ".json", ".toml", ".txt"}


@pytest.mark.parametrize("board,names", DROPPED.items())
def test_a_dropped_board_is_not_a_source_kind_or_an_adapter(board, names):
    kinds = set(enums.SOURCE_KINDS) | set(known_kinds()) | {e.kind for e in source_catalog()}
    assert not kinds & set(names), f"{board} is a source kind again"
    modules = {p.stem for p in (ROOT / "kestrel" / "ingest" / "adapters").glob("*.py")}
    assert not modules & set(names), f"{board} has an adapter module again"


def test_no_dropped_board_address_is_in_the_shipped_code_or_the_scripts():
    found = []
    files = [*sorted((ROOT / "kestrel").rglob("*")), *sorted((ROOT / "scripts").rglob("*"))]
    for path in files:
        if not path.is_file() or path.suffix.lower() not in SUFFIXES or "__pycache__" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8").lower()
        except UnicodeDecodeError:
            continue
        found += [f"{host} in {path.relative_to(ROOT)}" for host in HOSTS if host in text]
    assert found == []
