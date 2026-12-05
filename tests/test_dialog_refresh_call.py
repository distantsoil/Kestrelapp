"""The browser tests in tests/test_dialog_fallback_browser.py make the scan-button refresh with
the same call toast.js makes; this keeps the two the same (the call names #scan-btn as its source,
so the button's data-k-when guard applies to it)."""

from __future__ import annotations

from importlib.resources import files

from tests.test_dialog_fallback_browser import REFRESH_CALL


def _squash(text: str) -> str:
    return " ".join(text.split())


def test_toast_makes_the_refresh_the_tests_make():
    js = (files("kestrel.web") / "static" / "js" / "partials" / "toast.js").read_text(
        encoding="utf-8")
    assert _squash(REFRESH_CALL) in _squash(js)
