"""Pipeline and queue callers use the consent owner for the names it owns."""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

from tests.test_llm_consent_owner_230 import MOVED

ROOT = Path(__file__).resolve().parents[1]
PIPELINE_AND_QUEUE = (
    "kestrel/ingest/runner.py",
    "kestrel/ingest/scheduler.py",
    "kestrel/pipeline/_shared.py",
    "kestrel/pipeline/deadletter.py",
    "kestrel/pipeline/embed.py",
    "kestrel/pipeline/lane.py",
    "kestrel/pipeline/reranker_gate.py",
    "kestrel/pipeline/tier1.py",
    "kestrel/pipeline/tier2.py",
    "kestrel/pipeline/tier3.py",
    "kestrel/pipeline/worker.py",
    "kestrel/queue/queue.py",
    "kestrel/queue/rescore.py",
)
DELEGATES = {
    module: set(names)
    for module, names in MOVED.items()
    if module != "kestrel.services.hosted_models"
}


@pytest.mark.parametrize("path", PIPELINE_AND_QUEUE)
def test_pipeline_consent_imports_use_the_owner(path: str) -> None:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)
    package = ".".join(Path(path).parts[:-1])
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for name in node.names:
                if (
                    name.name in DELEGATES.get(module, ())
                    or (name.name == "*" and module in DELEGATES)
                    or f"{module}.{name.name}" in DELEGATES
                ):
                    violations.append(f"{path}:{node.lineno}: {module}.{name.name}")
        elif isinstance(node, ast.Import):
            violations.extend(
                f"{path}:{node.lineno}: {name.name}"
                for name in node.names
                if name.name in DELEGATES
            )
    assert not violations, "\n".join(violations)
