"""The folder a test run saves its screenshots in (D-TEST-1018).

KESTREL_SHOT_DIR when it is set (the gate launcher sets one per run). Otherwise a folder of this
pytest run under the temp folder, named from xdist's run id (shared by the run's workers) or the
process id, so two runs on one machine never overwrite each other's files.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path


def shot_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    named = env.get("KESTREL_SHOT_DIR")
    if named:
        folder = Path(named)
    else:
        key = env.get("PYTEST_XDIST_TESTRUNUID") or str(os.getpid())
        key = re.sub(r"[^A-Za-z0-9_-]", "_", key)[:40]  # a name, never a path
        folder = Path(tempfile.gettempdir()) / f"kestrel-shots-{key}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def save_shot(page, name: str, **options) -> None:
    """Save page.screenshot() as <name>.png in KESTREL_SHOT_DIR, when one is named (D-TEST-31104).

    Not on WebKit: its screenshot always injects an inline style element (Playwright's
    sync-animations step, whatever the caret and animations options), which the app policy
    (style-src 'self') refuses, and the always-on policy watch (D-INST-8) fails the test for it.
    """
    if not os.environ.get("KESTREL_SHOT_DIR") or page.context.browser.browser_type.name == "webkit":
        return
    page.screenshot(path=str(shot_dir() / f"{name}.png"), **options)
