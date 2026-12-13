"""expect() waits the suite's browser timeout, not Playwright's 5 s (D-TEST-3322).

A context's set_default_timeout does not reach expect(), which keeps its own 5 s default. On a
loaded gate machine a follow-up POST took 11 s to answer and a bare expect(...).to_be_visible()
failed although the page would have shown the answer. Every context the shared helper prepares
now sets expect()'s default to default_timeout_ms() as well. No browser is launched here.
"""

from __future__ import annotations

from typing import Any

from playwright.async_api import expect as async_expect
from playwright.sync_api import expect as sync_expect

from tests import browser


class _FakeContext:
    def __init__(self) -> None:
        self.timeouts: list[tuple[str, int]] = []

    def set_default_timeout(self, ms: int) -> None:
        self.timeouts.append(("default", ms))

    def set_default_navigation_timeout(self, ms: int) -> None:
        self.timeouts.append(("navigation", ms))

    def expose_binding(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def add_init_script(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def on(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def close(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def test_a_prepared_context_gives_expect_the_suite_timeout(monkeypatch):
    before = (sync_expect._timeout, async_expect._timeout)  # noqa: SLF001 (Playwright keeps it here)
    monkeypatch.setattr(browser, "_TRACKER", None)
    monkeypatch.setenv(browser.TIMEOUT_ENV, "43210")
    sync_expect.set_options(timeout=5_000)
    async_expect.set_options(timeout=5_000)
    try:
        ctx = _FakeContext()
        browser._prepare_context(ctx)  # noqa: SLF001 (the helper every launch_sync context uses)
        assert ctx.timeouts == [("default", 43210), ("navigation", 43210)]
        assert sync_expect._timeout == 43210  # noqa: SLF001
        assert async_expect._timeout == 43210  # noqa: SLF001
    finally:
        sync_expect.set_options(timeout=before[0])
        async_expect.set_options(timeout=before[1])


def test_set_expect_timeout_defaults_to_the_suite_timeout(monkeypatch):
    before = (sync_expect._timeout, async_expect._timeout)  # noqa: SLF001
    monkeypatch.setenv(browser.TIMEOUT_ENV, "41000")
    try:
        browser.set_expect_timeout()
        assert sync_expect._timeout == 41000 == browser.default_timeout_ms()  # noqa: SLF001
        assert async_expect._timeout == 41000  # noqa: SLF001
    finally:
        sync_expect.set_options(timeout=before[0])
        async_expect.set_options(timeout=before[1])


def test_no_browser_test_sets_a_fixed_page_timeout():
    """D-TEST-3323: a page or context default timeout comes from default_timeout_ms(), never a
    bare number. test_import_dead_end_browser.py's fixture set 4 s, and its first page load
    timed out on the MacBook during a four-worker full gate."""
    import re
    from pathlib import Path

    fixed = re.compile(r"set_default_(?:navigation_)?timeout\(\s*[0-9_]+\s*\)")
    tests = Path(browser.__file__).resolve().parent
    found = [f"{p.name}:{n}" for p in sorted(tests.glob("*.py"))
             for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
             if fixed.search(line)]
    assert found == []
