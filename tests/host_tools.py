"""Tools a test runs that are not part of the project's own environment (D-TEST-18902).

Every CI runner has node, bash and uv, so on CI a missing one fails the test: a skip there would
read as a pass. A contributor's machine without the tool still skips."""

from __future__ import annotations

import os
import shutil

import pytest


def on_ci() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def require(tool: str) -> str:
    """The path of `tool`; without it the test fails on CI and skips elsewhere."""
    found = shutil.which(tool)
    if found is None:
        if on_ci():
            pytest.fail(f"{tool} is not installed, and every CI runner should have it")
        pytest.skip(f"{tool} is not installed")
    return found
