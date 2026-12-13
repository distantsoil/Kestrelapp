"""Import every module that binds a settings loader by name, before any test runs (D-TEST-3311).

`build_app()` imports the page modules lazily, and many product modules bind
`load_settings_with_db` (and its siblings) from `kestrel.services.setting_overrides` by name at
import. A test that patches the loader at its source and then builds the app was the first
importer in its worker, so every page module captured the test's stub for the rest of that
worker, and a later test failed with an argument the stub did not take (the int/wave10 stress
run, seed 1503641245). Importing all of them once from `tests/conftest.py`, before any test
module, binds the real functions; a later patch at the source no longer reaches them.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
from pathlib import Path

SOURCE = "kestrel.services.setting_overrides"


def _top_level_imports(tree: ast.Module) -> list[ast.ImportFrom]:
    """`from X import ...` statements that run at import: the module body and any if/try at
    that level, never a function or class body (those look the name up when they run)."""
    found: list[ast.ImportFrom] = []
    stack: list[ast.stmt] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.ImportFrom):
            found.append(node)
        elif isinstance(node, ast.If | ast.Try | ast.With):
            for field in ("body", "orelse", "finalbody", "handlers"):
                for child in getattr(node, field, []):
                    if isinstance(child, ast.ExceptHandler):
                        stack.extend(child.body)
                    else:
                        stack.append(child)
    return found


def binders(source: str = SOURCE) -> dict[str, tuple[str, ...]]:
    """Every kestrel module that binds a name from `source` at import, with the names it binds."""
    spec = importlib.util.find_spec("kestrel")
    assert spec is not None and spec.submodule_search_locations
    root = Path(next(iter(spec.submodule_search_locations)))
    out: dict[str, tuple[str, ...]] = {}
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        names = [
            alias.name
            for node in _top_level_imports(tree)
            if node.level == 0 and node.module == source
            for alias in node.names
        ]
        if names:
            parts = path.relative_to(root.parent).with_suffix("").parts
            module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
            out[module] = tuple(names)
    return out


def page_modules() -> tuple[str, ...]:
    """The page modules `build_app()` imports lazily."""
    from kestrel.web import app

    return tuple(f"kestrel.web.pages.{name}" for name in app._PAGE_MODULES)


def preload() -> tuple[str, ...]:
    """Import the page modules and every loader binder; return the module names imported."""
    names = (*page_modules(), *binders())
    for name in names:
        importlib.import_module(name)
    return names
