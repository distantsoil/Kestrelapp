"""#302: the macOS menu bar carries Save diagnostics file, Open Help and Open About page in the
Kestrel menu; Windows and Linux start the window exactly as before. No AppKit and no network:
pywebview's menu classes are plain Python, the window toolkit is a fake, and the save route is
answered by a stub. The wording is a draft the owner signs off (D-UI-988)."""

from __future__ import annotations

import sys
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

# shell is imported before any platform patch (KF-009)
from kestrel.desktop import mac_menu, shell

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

NAME = "kestrel-diagnostics-0.0.0-20261204-1200.zip"
TITLES = [mac_menu.SAVE_DIAGNOSTICS, mac_menu.OPEN_HELP, mac_menu.OPEN_ABOUT]


def _menu(opts):
    from webview.menu import Menu, MenuAction

    (top,) = opts["menu"]
    assert isinstance(top, Menu) and top.title == mac_menu.APP_MENU
    assert all(isinstance(i, MenuAction) for i in top.items)
    return top.items


class _Recorder:
    def __init__(self):
        self.opened: list[str] = []
        self.saves = 0
        self.done = threading.Event()

    def open_page(self, path):
        self.opened.append(path)
        self.done.set()
        return True

    def save(self):
        self.saves += 1
        self.done.set()


# ------------------------------------------------------------------------- menu contents
def test_off_macos_there_is_no_menu_argument():
    rec = _Recorder()
    assert (
        mac_menu.start_options(False, ready=lambda: True, open_page=rec.open_page, save=rec.save)
        == {}
    )


def test_on_macos_the_three_entries_join_the_app_menu_in_order():
    rec = _Recorder()
    items = _menu(
        mac_menu.start_options(True, ready=lambda: True, open_page=rec.open_page, save=rec.save)
    )
    assert [i.title for i in items] == TITLES
    assert TITLES == ["Save diagnostics file...", "Open Help", "Open About page"]


@pytest.mark.parametrize(("index", "expected"), [(1, ["/help"]), (2, ["/about"])])
def test_help_and_about_open_their_pages_in_the_window(index, expected):
    rec = _Recorder()
    items = _menu(
        mac_menu.start_options(True, ready=lambda: True, open_page=rec.open_page, save=rec.save)
    )
    items[index].function()
    assert rec.done.wait(5)
    assert rec.opened == expected and rec.saves == 0


def test_save_entry_runs_the_save_once():
    rec = _Recorder()
    items = _menu(
        mac_menu.start_options(True, ready=lambda: True, open_page=rec.open_page, save=rec.save)
    )
    items[0].function()
    assert rec.done.wait(5)
    assert rec.saves == 1 and rec.opened == []


def test_nothing_happens_before_the_app_has_loaded():
    """While the loading page is up, opening a page would replace it: the click does nothing."""
    rec = _Recorder()
    items = _menu(
        mac_menu.start_options(True, ready=lambda: False, open_page=rec.open_page, save=rec.save)
    )
    for item in items:
        item.function()
    assert not rec.done.wait(0.3)
    assert rec.opened == [] and rec.saves == 0


# ------------------------------------------------------------------- the save and the reveal
class _Response:
    def __init__(self, status=200, name=None):
        from kestrel.web.pages import about

        self.status_code = status
        # Round 1: the route also names its folder; "downloads" here, so a refused case is
        # refused by its name or status, never by a missing folder code.
        found = {about.SAVED_NAME_HEADER: name, "X-Kestrel-Saved-Dir": "downloads"}
        self.headers = {} if name is None else found


@pytest.fixture
def downloads(tmp_path, monkeypatch) -> Path:
    from kestrel import paths

    folder = tmp_path / "Downloads"
    folder.mkdir()
    monkeypatch.setattr(paths, "downloads_dir", lambda: folder)
    return folder


def _write(folder: Path, name: str = NAME) -> Path:
    archive = folder / name
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("README.txt", "stub")
    return archive


def test_save_reveals_the_saved_file_in_finder(downloads):
    archive = _write(downloads)
    revealed: list[Path] = []
    opened: list[str] = []
    outcome = mac_menu.save_diagnostics(
        8765,
        reveal=lambda p: revealed.append(p) or True,
        open_page=opened.append,
        post=lambda port: _Response(name=NAME),
    )
    assert outcome == "revealed"
    assert revealed == [archive] and opened == []


def test_a_reveal_that_fails_opens_the_about_page(downloads):
    _write(downloads)
    opened: list[str] = []
    outcome = mac_menu.save_diagnostics(
        8765,
        reveal=lambda p: False,
        open_page=opened.append,
        post=lambda port: _Response(name=NAME),
    )
    assert outcome == "about" and opened == ["/about"]


@pytest.mark.parametrize(
    "response",
    [
        _Response(name=None),  # no header
        _Response(status=403, name=NAME),  # refused
        _Response(status=500, name=NAME),
        _Response(name="../" + NAME),
        _Response(name="kestrel-diagnostics-a\n.zip"),
        _Response(name="kestrel-diagnostics-é.zip"),
        _Response(name="kestrel-diagnostics-" + "a" * 5000 + ".zip"),
        _Response(name=""),
        _Response(name="kestrel-diagnostics-missing.zip"),  # right shape, no such file
    ],
)
def test_anything_but_a_saved_file_opens_the_about_page_and_reveals_nothing(downloads, response):
    _write(downloads)
    revealed: list[Path] = []
    opened: list[str] = []
    outcome = mac_menu.save_diagnostics(
        8765,
        reveal=lambda p: revealed.append(p) or True,
        open_page=opened.append,
        post=lambda port: response,
    )
    assert outcome == "about"
    assert revealed == [] and opened == ["/about"]


def test_a_server_that_does_not_answer_opens_the_about_page(downloads):
    import httpx

    def refuse(port):
        raise httpx.ConnectError("refused")

    opened: list[str] = []
    assert (
        mac_menu.save_diagnostics(8765, reveal=lambda p: True, open_page=opened.append, post=refuse)
        == "about"
    )
    assert opened == ["/about"]


def test_a_second_click_while_a_save_runs_starts_no_second_save(downloads):
    _write(downloads)
    started = threading.Event()
    release = threading.Event()
    posts: list[int] = []

    def slow_post(port):
        posts.append(port)
        started.set()
        assert release.wait(10)
        return _Response(name=NAME)

    results: list[str] = []
    first = threading.Thread(
        target=lambda: results.append(
            mac_menu.save_diagnostics(
                8765, reveal=lambda p: True, open_page=lambda p: None, post=slow_post
            )
        )
    )
    first.start()
    assert started.wait(10)
    second = mac_menu.save_diagnostics(
        8765, reveal=lambda p: True, open_page=lambda p: None, post=slow_post
    )
    release.set()
    first.join(10)
    assert second == "busy" and results == ["revealed"] and posts == [8765]
    # and the lock is free again afterwards: a later click saves
    assert (
        mac_menu.save_diagnostics(
            8765,
            reveal=lambda p: True,
            open_page=lambda p: None,
            post=lambda port: _Response(name=NAME),
        )
        == "revealed"
    )


def test_the_save_route_names_the_file_it_wrote(downloads, monkeypatch):
    """The header the menu reads is the bare name of the file the About page's own route saved."""
    from fastapi.testclient import TestClient

    from kestrel.services import diagnostics
    from kestrel.web.app import build_app
    from kestrel.web.pages import about

    def _build(settings, *, out_dir, **_):
        return _write(Path(out_dir))

    monkeypatch.setattr(diagnostics, "build_bundle", _build)
    r = TestClient(build_app(worker=False)).post("/about/diagnostics/save")
    assert r.status_code == 200
    assert r.headers[about.SAVED_NAME_HEADER] == NAME
    assert (downloads / NAME).is_file()


def test_a_failed_save_names_no_file(downloads, monkeypatch):
    from fastapi.testclient import TestClient

    from kestrel.services import diagnostics
    from kestrel.web.app import build_app
    from kestrel.web.pages import about

    def _fail(settings, *, out_dir, **_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(diagnostics, "build_bundle", _fail)
    r = TestClient(build_app(worker=False)).post("/about/diagnostics/save")
    assert r.status_code == 200
    assert about.SAVED_NAME_HEADER not in r.headers


# ---------------------------------------------------------------- the shell's webview.start
class _Event:
    def __init__(self):
        self.fns = []

    def __iadd__(self, fn):
        self.fns.append(fn)
        return self


class _FakeWebview:
    def __init__(self):
        self.settings: dict = {}
        self.start_calls: list[tuple[tuple, dict]] = []

    def create_window(self, *args, **kwargs):
        names = ("closing", "maximized", "minimized", "restored", "shown", "moved", "resized")
        return SimpleNamespace(events=SimpleNamespace(**{n: _Event() for n in names}))

    def start(self, *args, **kwargs):
        self.start_calls.append((args, kwargs))


@pytest.fixture
def fake_window_run(monkeypatch):
    """Run shell._run_window against a fake toolkit; every outside effect is stubbed."""
    from kestrel.desktop import splash_server

    class _Splash:
        url = "http://127.0.0.1:1/"
        channel = None

        def __init__(self, *a, **k):
            pass

        def start(self):
            return self

        def stop(self):
            pass

    monkeypatch.setattr(splash_server, "SplashServer", _Splash)
    monkeypatch.setattr(shell, "window", None)
    monkeypatch.setattr(shell, "_started", False)
    monkeypatch.setattr(shell, "_window_state", lambda: {})
    monkeypatch.setattr(shell, "_screen_areas", lambda: [])
    monkeypatch.setattr(shell, "_initial_size", lambda *a, **k: (1200, 800))
    monkeypatch.setattr(shell, "_launch_theme", lambda: ("light", False))
    monkeypatch.setattr(shell, "_install_mac_app_delegate", lambda: None)
    monkeypatch.setattr(shell, "start_tray", lambda **k: True)
    monkeypatch.setattr(shell, "_stop_server", lambda: None)
    monkeypatch.setattr(shell, "release_single_instance", lambda: None)
    monkeypatch.setattr(sys, "argv", ["kestrel"])

    def run(*, macos: bool):
        monkeypatch.setattr(shell, "IS_MACOS", macos)
        monkeypatch.setattr(shell, "IS_WINDOWS", False)
        wv = _FakeWebview()
        shell._run_window(wv, busy=False)
        return wv

    return run


def test_macos_window_starts_with_the_support_menu(fake_window_run):
    wv = fake_window_run(macos=True)
    ((args, kwargs),) = wv.start_calls
    assert args[0] is shell._boot
    assert [i.title for i in _menu(kwargs)] == TITLES


def test_windows_and_linux_start_exactly_as_before(fake_window_run):
    wv = fake_window_run(macos=False)
    ((args, kwargs),) = wv.start_calls
    assert args == (shell._boot, (False,))
    assert kwargs == {}


def test_a_name_that_leaves_the_save_folder_is_never_revealed(downloads):
    """The file the name points at exists, one folder up: the name's shape still refuses it."""
    _write(downloads.parent)
    revealed: list[Path] = []
    opened: list[str] = []
    outcome = mac_menu.save_diagnostics(
        8765,
        reveal=lambda p: revealed.append(p) or True,
        open_page=opened.append,
        post=lambda port: _Response(name="../" + NAME),
    )
    assert outcome == "about"
    assert revealed == [] and opened == ["/about"]


@pytest.mark.parametrize(
    ("started", "quitting", "has_window", "expected"),
    [
        (False, False, True, []),  # the loading page is up
        (True, True, True, []),  # a quit has begun
        (True, False, False, []),  # no window
        (True, False, True, ["/help"]),
    ],
)
def test_the_shell_menu_acts_only_once_the_app_has_loaded(
    monkeypatch, started, quitting, has_window, expected
):
    opened: list[str] = []
    done = threading.Event()

    def record(path):
        opened.append(path)
        done.set()
        return True

    monkeypatch.setattr(shell, "IS_MACOS", True)
    monkeypatch.setattr(shell, "_started", started)
    monkeypatch.setattr(shell, "_quitting", quitting)
    monkeypatch.setattr(shell, "window", object() if has_window else None)
    monkeypatch.setattr(shell, "open_in_window", record)
    items = _menu(shell._menu_options())
    items[1].function()
    done.wait(2 if expected else 0.3)
    assert opened == expected
