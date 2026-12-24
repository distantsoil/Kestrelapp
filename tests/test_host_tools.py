"""A tool a test needs: absent, it skips on a contributor's machine, fails on CI (D-TEST-18902)."""

from __future__ import annotations

import shutil

import pytest


@pytest.mark.parametrize(
    ("on_ci", "outcome"), [("true", pytest.fail.Exception), ("", pytest.skip.Exception)]
)
def test_a_missing_tool_fails_on_ci_and_skips_elsewhere(monkeypatch, on_ci, outcome):
    from tests.host_tools import require

    monkeypatch.setenv("GITHUB_ACTIONS", on_ci)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    # Both are caught: a skip that escaped here would skip this test instead of failing it.
    either = (pytest.fail.Exception, pytest.skip.Exception)
    with pytest.raises(either, match="invented-tool is not installed") as got:
        require("invented-tool")
    assert got.type is outcome


def test_a_tool_that_is_there_is_named_by_its_path(monkeypatch):
    from tests.host_tools import require

    monkeypatch.setattr(shutil, "which", lambda name: f"/invented/{name}")
    assert require("node") == "/invented/node"
