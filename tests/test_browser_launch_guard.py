"""D-TEST-3338: a test that is not a browser test fails by name when it starts a real browser,
and a browser test keeps the real launch (tests/browser_launch_guard.py).

The cases run in a pytest of their own, with only the guard loaded, so each one's own result is
what is asserted. No case starts anything: the programs named do not exist."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

from tests import browser_launch_guard as guard

ROOT = Path(__file__).resolve().parent.parent

COMMON = '''
import asyncio
import subprocess
import sys

import pytest
from playwright._impl._browser_type import BrowserType

REAL_LAUNCH = BrowserType.launch
REAL_POPEN = subprocess.Popen.__init__


class Stub:
    name = "chromium"


def real_launch_kept():
    return BrowserType.launch is REAL_LAUNCH and subprocess.Popen.__init__ is REAL_POPEN
'''

PLAIN = COMMON + '''

def test_playwright():
    asyncio.run(BrowserType.launch(Stub()))


def test_edge_program():
    subprocess.Popen(["/nowhere/msedge", "--headless"])


def test_caught():
    try:
        subprocess.run(["/nowhere/Google Chrome"], check=False)
    except Exception:
        pass


def test_other_program():
    done = subprocess.run([sys.executable, "-c", "print(7)"], capture_output=True, text=True,
                          encoding="utf-8", check=True)
    assert done.stdout.strip() == "7"


@pytest.mark.real_browser
def test_marked():
    assert real_launch_kept()


@pytest.fixture
def browser_fallback():
    return None


def test_fallback(browser_fallback):
    assert real_launch_kept()
'''

KEPT = COMMON + '''

def test_kept():
    assert real_launch_kept()
'''

pytestmark = pytest.mark.timeout(180)  # one more pytest start, on a loaded machine


@pytest.fixture(scope="module")
def problems(tmp_path_factory) -> dict[str, str]:
    """What the inner run reported against each case, keyed by "file::test": the text of its
    failure and of its teardown error, empty for a case that passed."""
    folder = tmp_path_factory.mktemp("guard_cases")
    (folder / "test_plain.py").write_text(PLAIN, encoding="utf-8")
    (folder / "test_page_browser.py").write_text(KEPT, encoding="utf-8")
    (folder / "test_names_launcher.py").write_text(
        KEPT + "\n\ndef helper(playwright):\n    return launch_sync(playwright)\n",
        encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.browser_launch_guard",
         "-p", "no:cacheprovider", "-q", "--junitxml=report.xml",
         "--basetemp", str(folder / "tmp")],
        cwd=folder, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True,
        encoding="utf-8", check=False)
    report = folder / "report.xml"
    assert report.is_file(), done.stdout + done.stderr
    found: dict[str, str] = {}
    for case in ElementTree.parse(report).iter("testcase"):
        key = f"{case.get('classname')}.py::{case.get('name')}"
        said = "".join(f"{kind.tag}: {kind.get('message')}\n{kind.text}\n" for kind in case)
        found[key] = found.get(key, "") + said
    return found


@pytest.mark.parametrize(("case", "what"), [
    ("test_plain.py::test_playwright", "Playwright chromium launch"),
    ("test_plain.py::test_edge_program", "subprocess msedge"),
    ("test_plain.py::test_caught", "subprocess google chrome"),
])
def test_a_launch_outside_a_browser_test_fails_and_names_the_test(problems, case, what):
    assert f"{case} tried to start a real browser ({what}" in problems[case]
    assert "is not a browser test" in problems[case]


def test_a_launch_the_code_caught_still_fails_the_test(problems):
    # The case itself passed (it caught the refusal), so the only report is the teardown's.
    assert problems["test_plain.py::test_caught"].startswith("error: ")


@pytest.mark.parametrize("case", [
    "test_plain.py::test_marked",
    "test_plain.py::test_fallback",
    "test_page_browser.py::test_kept",
    "test_names_launcher.py::test_kept",
])
def test_a_browser_test_keeps_the_real_launch(problems, case):
    assert problems[case] == ""


def test_another_program_still_starts(problems):
    assert problems["test_plain.py::test_other_program"] == ""


@pytest.mark.parametrize(("args", "kwargs", "name"), [
    (["msedge.exe"], {}, "msedge.exe"),
    ([r"C:\Program Files\Google\Chrome\Application\chrome.exe", "--headless"], {}, "chrome.exe"),
    ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", {}, "microsoft edge"),
    (Path("/usr/bin/chromium-browser"), {}, "chromium-browser"),
    ("google-chrome-stable --version", {"shell": True}, "google-chrome-stable"),
    (["wrapper"], {"executable": "/opt/chrome-headless-shell"}, "chrome-headless-shell"),
    ([sys.executable, "chrome_notes.py"], {}, None),
    ("git log --grep chrome", {"shell": True}, None),
    (["node", "cli.js", "run-driver"], {}, None),
])
def test_which_programs_count_as_a_browser(args, kwargs, name):
    assert guard.browser_program(args, **kwargs) == name


def test_this_file_is_guarded_itself(_no_real_browser_outside_browser_tests):
    assert _no_real_browser_outside_browser_tests == []


# --- a browser that does not finish starting (D-TEST-40277) -----------------------------------
def _launch(monkeypatch, *answers, **asked):
    """What the wrapped launch returns, and the timeout each real launch was given."""
    from playwright._impl._browser_type import BrowserType

    given = []

    async def real(self, **kwargs):
        given.append(kwargs.get("timeout"))
        answer = answers[len(given) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(BrowserType, "launch", real)
    guard.retry_a_stuck_launch()
    stub = type("Stub", (), {"name": "chromium"})()
    try:
        return asyncio.run(BrowserType.launch(stub, **asked)), given
    except BaseException as exc:  # noqa: BLE001 (pytest.fail is not an Exception)
        return exc, given


def _stuck():
    from playwright._impl._errors import TimeoutError as StuckLaunch
    return StuckLaunch("Timeout exceeded")


def test_a_stuck_browser_start_is_tried_once_more(monkeypatch):
    got, given = _launch(monkeypatch, _stuck(), "browser")
    assert got == "browser"
    assert given == [guard.STUCK_LAUNCH_MS] * 2


def test_a_browser_that_sticks_twice_fails_the_test_and_never_skips_it(monkeypatch):
    got, given = _launch(monkeypatch, _stuck(), _stuck(), "never reached")
    assert isinstance(got, pytest.fail.Exception)
    assert not isinstance(got, Exception)  # launch_sync turns an Exception into a skip
    assert len(given) == 2


def test_another_launch_error_and_a_launch_with_its_own_limit_are_left_alone(monkeypatch):
    missing = RuntimeError("no such executable")
    assert _launch(monkeypatch, missing, "browser") == (missing, [guard.STUCK_LAUNCH_MS])
    own = _stuck()
    assert _launch(monkeypatch, own, "browser", timeout=500) == (own, [500])


def test_two_stuck_starts_end_before_the_browser_tests_own_limit():
    from tests.conftest import BROWSER_TEST_TIMEOUT_SECONDS

    assert 2 * guard.STUCK_LAUNCH_MS < BROWSER_TEST_TIMEOUT_SECONDS * 1000
