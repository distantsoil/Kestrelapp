"""A test that patches a settings loader at its source never leaks it into a page module
(D-TEST-3311).

The int/wave10 stress run failed because a test patched
`setting_overrides.load_settings_with_db` with a one-argument stub and then built the app; the
page modules, imported for the first time inside `build_app()`, bound the stub, and a later test
on the same worker called it with `mode="local"`. The check runs in a fresh interpreter so the
result does not depend on which tests ran earlier in this one.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests.binding_preload import binders, page_modules

ROOT = Path(__file__).resolve().parent.parent

# A fresh interpreter loads the real conftest (its preload is what is under test), then does
# what tests/test_follow_up.py's `loader` did: patch every loader function at its source with a
# stub, and build the app for the first time in the process. Every module that binds a loader
# by name must still hold the real function.
_SCRIPT = """
import importlib, inspect, json
import tests.conftest  # noqa: F401  (the preload under test)
from kestrel.services import setting_overrides as so
from tests.binding_preload import binders

async def stub(_session):
    raise AssertionError("a test stub reached product code")

bound = binders()
patched = sorted({
    name for names in bound.values() for name in names
    if inspect.isfunction(getattr(so, name))
})
for name in patched:
    setattr(so, name, stub)
from kestrel.web.app import build_app
build_app(worker=False)
leaked = []
for module, names in sorted(bound.items()):
    mod = importlib.import_module(module)
    leaked += [f"{module}.{name}" for name in names if getattr(mod, name) is stub]
print(json.dumps({"patched": patched, "checked": sorted(bound), "leaked": leaked}))
"""


def test_the_scan_finds_the_modules_that_bind_the_loader():
    """The guard below is only as wide as this scan: it must see the settings page's binding
    (the one that failed) and the pages build_app imports lazily."""
    bound = binders()
    assert "load_settings_with_db" in bound["kestrel.web.pages.settings"]
    assert "load_settings_with_db" in bound["kestrel.services.follow_up"]
    assert "kestrel.web.pages.settings" in page_modules()
    # A function body's import looks the name up when it runs, so it is not a binder.
    assert "kestrel.cli" not in bound


def test_a_loader_patched_before_the_app_is_built_never_reaches_a_page_module():
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert "load_settings_with_db" in result["patched"]
    assert "kestrel.web.pages.settings" in result["checked"]
    assert result["leaked"] == []
