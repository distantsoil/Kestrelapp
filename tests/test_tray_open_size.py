"""Open from the tray brings the window back at the size it had (D-UI-39903). The fakes stand in
for pywebview 6.2.1 on Windows, where restore() sets the normal size whatever the window was."""

from __future__ import annotations

import pytest

from kestrel.desktop import frame, shell


class _Window:
    native = object()

    def __init__(self) -> None:
        self.calls: list[str] = []

    def show(self) -> None:
        self.calls.append("show")

    def restore(self) -> None:
        self.calls.append("restore")


@pytest.fixture
def desk(monkeypatch):
    """A Windows desktop: the window, and the window-menu commands it was sent."""
    win = _Window()
    sent: list[int] = []
    monkeypatch.setattr(shell, "IS_WINDOWS", True)
    monkeypatch.setattr(shell, "IS_MACOS", False)
    monkeypatch.setattr(shell, "window", win)
    monkeypatch.setattr(shell, "_hidden", True)
    monkeypatch.setattr(shell, "_minimized", False)
    monkeypatch.setattr(shell, "_started", False)
    api = frame.WindowApi(lambda: win, close_intent=lambda: "tray", close=lambda: None,
                          platform="win32")
    monkeypatch.setattr(shell, "_frame_api", api)
    monkeypatch.setattr(frame, "_win_is_zoomed", lambda _form: None)
    monkeypatch.setattr(frame, "_win_syscommand", lambda _form, cmd: sent.append(cmd) or True)
    win.sent = sent
    return win


def test_open_leaves_a_maximized_window_maximized(desk):
    shell._on_maximized(True)
    shell.show_window()
    assert desk.calls == ["show"] and desk.sent == []
    assert shell.window_visible()


def test_open_brings_a_minimized_window_back_to_the_size_it_had(desk):
    shell._on_maximized(True)
    shell._on_minimized()
    shell.show_window()
    # Windows' own Restore returns a minimized window to maximized or normal, whichever it was.
    assert desk.calls == ["show"] and desk.sent == [frame.SC_RESTORE]


def test_a_window_back_from_the_taskbar_maximized_is_not_minimized_any_more(desk):
    shell._on_minimized()
    shell._on_maximized(True)  # WinForms reports maximized here, never restored
    shell.show_window()
    assert desk.calls == ["show"] and desk.sent == []


def test_a_minimized_window_still_comes_back_when_windows_cannot_be_asked(desk, monkeypatch):
    monkeypatch.setattr(frame, "_win_syscommand", lambda _form, _cmd: False)
    shell._on_minimized()
    shell.show_window()
    assert desk.calls == ["show", "restore"]


def test_off_windows_open_still_restores(desk, monkeypatch):
    """On macOS and Linux restore() only un-minimizes and raises the window; it is still called."""
    monkeypatch.setattr(shell, "IS_WINDOWS", False)
    monkeypatch.setattr(shell._frame_api, "_os", frame.os_key("linux"))
    shell.show_window()
    assert desk.calls == ["show", "restore"] and desk.sent == []
