"""The start-with-my-computer entry (`--tray`) shows no window on Windows (D-UI-39905). The fake
stands in for pywebview 6.2.1 there: `shown` also fires for a window created hidden, and resize()
(SWP_SHOWWINDOW) and a maximize show a hidden window."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from kestrel import paths
from kestrel.desktop import frame, shell

PLACE = {"x": 40, "y": 30, "width": 1300, "height": 800}


class _Handler(list):
    def __iadd__(self, fn):
        self.append(fn)
        return self


class _Events:
    def __init__(self) -> None:
        for name in ("closing", "maximized", "minimized", "restored", "shown", "moved", "resized"):
            setattr(self, name, _Handler())


class _Window:
    native = None
    x, y, width, height = 40, 30, 1284, 761  # what WinForms leaves until it is sized again

    def __init__(self, hidden: bool) -> None:
        self.events = _Events()
        self.visible = not hidden
        self.calls: list[tuple] = []

    def show(self) -> None:
        self.visible = True
        self.calls.append(("show",))

    def resize(self, width: int, height: int) -> None:
        self.visible = True
        self.calls.append(("resize", width, height))

    def maximize(self) -> None:
        self.visible = True
        self.calls.append(("maximize",))

    def restore(self) -> None:
        self.calls.append(("restore",))


@pytest.fixture
def launch(monkeypatch):
    """Run the window up to the point where pywebview has created it, then `then(window)`."""
    monkeypatch.setattr(shell, "IS_WINDOWS", True)
    monkeypatch.setattr(shell, "IS_MACOS", False)
    for name, value in (("window", None), ("icon", None), ("server", None),
                        ("server_thread", None), ("_hidden", False), ("_minimized", False),
                        ("_started", False), ("_quitting", False), ("_quiet", False),
                        ("_boot_failed", False), ("_frame_api", None),
                        ("_splash_server", None), ("_app_channel", None)):
        monkeypatch.setattr(shell, name, value)
    monkeypatch.setattr(shell, "_place_on_show", None, raising=False)  # absent before the fix
    monkeypatch.setattr(shell, "_screen_areas", lambda: [(0, 0, 1920, 1080)])
    monkeypatch.setattr(shell, "_os_dark", lambda: False)  # reads the registry on Windows
    monkeypatch.setattr(shell, "release_single_instance", lambda: None)
    monkeypatch.setattr(frame, "install_resizable_frame", lambda *_a: None)

    def run(then, *, quiet: bool, maximized: bool = False) -> None:
        paths.ensure_dirs()
        paths.window_state_json().write_text(
            json.dumps({"geometry": {**PLACE, "maximized": maximized}}), encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["kestrel", *(["--tray"] if quiet else [])])

        class _Webview:
            settings: dict = {}
            made: _Window

            @classmethod
            def create_window(cls, *_a, hidden=False, **_k):
                cls.made = _Window(hidden)
                return cls.made

            @classmethod
            def start(cls, *_a, **_k):
                for fn in cls.made.events.shown:
                    fn()
                then(cls.made)

        shell._run_window(_Webview, busy=False)

    return run


@pytest.mark.parametrize("maximized", [False, True])
def test_a_quiet_start_shows_nothing_until_it_is_opened(launch, maximized):
    def then(win):
        assert win.calls == [] and not win.visible
        shell.show_window()
        placed = [("show",), ("resize", 1300, 800)] + ([("maximize",)] if maximized else [])
        assert win.calls == placed  # as a normal start leaves it
        shell.show_window()
        assert win.calls == [*placed, ("show",)]  # placed once, never again

    launch(then, quiet=True, maximized=maximized)


def test_a_quiet_start_never_opened_keeps_the_saved_place(launch, monkeypatch):
    def then(_win):
        monkeypatch.setattr(shell, "_started", True)
        shell._save_geometry()  # a Quit from the tray, or Windows shutting down
        monkeypatch.setattr(shell, "_started", False)
        saved = json.loads(paths.window_state_json().read_text(encoding="utf-8"))
        assert saved["geometry"] == {**PLACE, "maximized": True}

    launch(then, quiet=True, maximized=True)


def test_a_quiet_start_that_fails_still_shows_its_window(launch):
    def then(win):
        splash = SimpleNamespace(fail=lambda *_a: None)
        shell._show_problem(splash, "Invented reason.", "Invented details.", "health_never_up")
        assert win.visible and ("resize", 1300, 800) in win.calls

    launch(then, quiet=True)


@pytest.mark.parametrize("maximized", [False, True])
def test_a_normal_start_is_sized_as_soon_as_it_is_shown(launch, maximized):
    def then(win):
        placed = [("resize", 1300, 800)] + ([("maximize",)] if maximized else [])
        assert win.visible and win.calls == placed
        shell.show_window()
        assert win.calls == [*placed, ("show",)]

    launch(then, quiet=False, maximized=maximized)
