"""A test that is not a browser test cannot start a real browser (D-TEST-3338).

Full gates timed out when a test started Edge by accident: it faked `render_pdf` on
kestrel.docs.render while kestrel.docs.service had bound the name at import, so the real render
ran and waited on a browser. Such a test now fails at once, by name.

A browser test, which keeps the real launch, is any of:
  - a test in a `*_browser.py` file;
  - a test in a file that names a browser launcher as code (D-TEST-1006, `launches_browser`);
  - a test that takes the `browser_fallback` fixture (it renders through the app's own ladder);
  - a test marked `@pytest.mark.real_browser`.

tests/conftest.py imports the fixture, so it applies to every test.

A browser that does not start within STUCK_LAUNCH_MS is started once more, and the test fails by
name when the second one sticks too (D-TEST-40277, `retry_a_stuck_launch`).
"""

from __future__ import annotations

import ast
import functools
import os
import re
import subprocess

import pytest

BROWSER_LAUNCH_NAMES = {"launch_sync", "launch_async", "sync_playwright", "async_playwright"}

# A program whose file name holds one of these is a browser (msedge.exe, "Microsoft Edge",
# google-chrome-stable, chrome-headless-shell, chromium-browser).
# shortcut: only Popen is watched (subprocess.run and asyncio's subprocesses go through it);
# webbrowser.open, os.startfile and `open -a` are not. Add them when one of those hangs a gate.
BROWSER_PROGRAM_WORDS = ("msedge", "microsoft edge", "microsoft-edge", "chrome", "chromium",
                         "headless_shell")


# Two of these fit inside the browser tests' own limit (BROWSER_TEST_TIMEOUT_SECONDS in conftest).
STUCK_LAUNCH_MS = 75_000


class RealBrowserInTest(RuntimeError):
    """A test that is not a browser test tried to start a real browser."""


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_browser: the test starts a real browser on purpose, outside a *_browser.py file; "
        "the launch guard lets it through (D-TEST-3338)",
    )


def launches_browser(path) -> bool:
    """D-TEST-1006: the file names a browser launcher as code (an import, a call or an attribute).
    A name only inside a string, such as a monkeypatch target, is not a launch."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in BROWSER_LAUNCH_NAMES:
            return True
        if isinstance(node, ast.Attribute) and node.attr in BROWSER_LAUNCH_NAMES:
            return True
        if isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                a.name.split(".")[-1] in BROWSER_LAUNCH_NAMES for a in node.names):
            return True
    return False


_file_launches_browser = functools.cache(launches_browser)  # one parse per test file


def is_browser_test(item) -> bool:
    return (item.path.name.endswith("_browser.py")
            or item.get_closest_marker("real_browser") is not None
            or "browser_fallback" in getattr(item, "fixturenames", ())
            or _file_launches_browser(item.path))


def browser_program(args, executable=None, shell=False) -> str | None:
    """The file name of the program a Popen call starts when it is a browser, else None."""
    program = executable or args
    if not isinstance(program, (str, bytes, os.PathLike)):
        program = program[0] if program else ""
    program = os.fsdecode(program)
    if shell and program.split():
        program = program.split()[0]
    name = re.split(r"[\\/]", program)[-1].lower()
    return name if any(word in name for word in BROWSER_PROGRAM_WORDS) else None


def retry_a_stuck_launch() -> None:
    """A browser that never finishes starting is the machine, not the page under test. Playwright
    waits 180 s for it, which is the whole test's limit. A launch that names its own
    timeout is left alone, and any other launch error passes through as it is."""
    from playwright._impl._browser_type import BrowserType
    from playwright._impl._errors import TimeoutError as StuckLaunch

    real = BrowserType.launch

    async def launch(self, *args, **kwargs):
        if kwargs.get("timeout") is not None:
            return await real(self, *args, **kwargs)
        kwargs["timeout"] = STUCK_LAUNCH_MS
        try:
            return await real(self, *args, **kwargs)
        except StuckLaunch:
            print(f"{self.name} did not start in {STUCK_LAUNCH_MS} ms; starting it once more")
        try:
            return await real(self, *args, **kwargs)
        except StuckLaunch as exc:
            # pytest.fail, not an Error: launch_sync reads an Error as "no browser here" and skips.
            pytest.fail(f"{self.name} did not start, twice in a row (D-TEST-40277): {exc}")

    BrowserType.launch = launch


@pytest.fixture
def no_pdf_browser(monkeypatch):
    """Every PDF render fails as it does on a computer with no browser, and nothing starts. The
    fake goes on both places the app finds render_pdf: kestrel.docs.render, which the pages look
    up when they run, and kestrel.docs.service, which bound the name when it was imported."""
    from kestrel.docs import render, service

    async def no_browser(*args, **kwargs):
        raise render.BrowserUnavailable("test: no browser on this computer")

    monkeypatch.setattr(render, "render_pdf", no_browser)
    monkeypatch.setattr(service, "render_pdf", no_browser)


@pytest.fixture(autouse=True)
def _no_real_browser_outside_browser_tests(request, monkeypatch):
    """Yields the list of refused launches (None in a browser test). The test fails at teardown
    when the list is not empty, so a launch the app caught and carried on from still fails."""
    if is_browser_test(request.node):
        yield None
        return
    from playwright._impl._browser_type import BrowserType

    test = request.node.nodeid
    tried: list[str] = []

    def refuse(what: str):
        tried.append(what)
        raise RealBrowserInTest(
            f"{test} tried to start a real browser ({what}) and is not a browser test. Fake the "
            "launch on the module that calls it (kestrel.docs.service binds render_pdf by name, "
            "so a fake on kestrel.docs.render is not used), or mark a deliberate launch "
            "@pytest.mark.real_browser (D-TEST-3338)."
        )

    # The sync and the async Playwright API, and the app's own ladder, all end in these two.
    async def no_launch(self, *args, **kwargs):
        refuse(f"Playwright {getattr(self, 'name', 'browser')} launch")

    monkeypatch.setattr(BrowserType, "launch", no_launch)
    monkeypatch.setattr(BrowserType, "launch_persistent_context", no_launch)

    real_init = subprocess.Popen.__init__

    def guarded_init(self, *args, **kwargs):
        name = browser_program(args[0] if args else kwargs.get("args", ""),
                               kwargs.get("executable"), kwargs.get("shell", False))
        if name:
            refuse(f"subprocess {name}")
        return real_init(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_init)
    yield tried
    if tried:
        pytest.fail(f"{test} tried to start a real browser ({'; '.join(tried)}) and is not a "
                    "browser test (D-TEST-3338).", pytrace=False)
