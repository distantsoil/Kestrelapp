"""Only an explicit local click may start Claude Code. No real account or client."""

from __future__ import annotations

import re
import subprocess
import threading
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from kestrel import paths
from kestrel.llm import claude_plan
from kestrel.services import claude_login as login
from kestrel.web import auth
from tests.test_hosted_mode import _fresh_app
from tests.test_local_only_routes import KEY, LAN_PEER, _app
from tests.test_models_chatgpt import _rows

PATH = "/models/claude"
POST = "/models/online/claude"


def _action(html, op="start"):
    match = re.search(rf'name="op" value="{op}">\s*'
                      r'<input type="hidden" name="stamp" value="([0-9a-f]{64})"', html)
    assert match
    return {"op": op, "stamp": match[1]}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    launcher = login.Login()
    monkeypatch.setattr(login, "session", launcher)
    monkeypatch.setattr(claude_plan, "current", lambda: None)
    binary = tmp_path / "claude"
    monkeypatch.setattr(login, "_executable", lambda: binary)
    done = threading.Event()
    process = Mock()
    process.wait.side_effect = lambda timeout: 0 if done.wait(timeout=timeout) else 1
    process.kill.side_effect = done.set
    popen = Mock(return_value=process)
    monkeypatch.setattr(login, "_spawn", popen)
    yield popen, process, done
    launcher.reset()


def test_explicit_login_handoff_is_single_use_and_never_changes_approval(fake):
    start, proc, done = fake
    client = _fresh_app()
    baseline = _rows()
    first = client.get(PATH)
    assert "Continue with Claude" in first.text and "Claude Code" in first.text
    assert "signing in selects this plan for all online steps" in first.text
    assert "no-store" in first.headers["Cache-Control"]
    assert not start.called
    action = _action(first.text)
    for extra in ({"op": "save"}, {"api_key": "synthetic"}, {"stamp": "0" * 64}):
        client.post(POST, data=action | extra)
        assert not start.called
    pending = client.post(POST, data=action)
    assert "Cancel sign-in" in pending.text
    client.post(POST, data=action)
    client.get(PATH)
    assert start.call_count == 1
    done.set()
    assert login.session.finished.wait(5)
    result = client.get(PATH)
    assert "Claude Code reported a successful sign-in" in result.text
    assert "signing in selects this plan for all online steps" in result.text
    assert "This Claude setup changed" in client.post(POST, data=action).text
    assert start.call_count == 1 and not proc.kill.called
    assert _rows() == baseline


def test_cancel_and_reset_only_stop_the_current_attempt(fake):
    start, proc, _ = fake
    client = _fresh_app()
    begin = _action(client.get(PATH).text)
    pending = client.post(POST, data=begin)
    cancel = _action(pending.text, "cancel")
    client.post(POST, data=begin | {"op": "cancel"})
    assert not proc.kill.called
    client.post(POST, data=cancel)
    assert login.session.finished.wait(5)
    assert "successful" not in client.get(PATH).text
    proc.kill.assert_called_once()
    stale = _action(client.get(PATH).text)
    login.session.reset()
    client.post(POST, data=stale)
    assert start.call_count == 1


def test_browser_login_requires_the_panel_to_apply_after_completion(fake, monkeypatch):
    _, _, done = fake
    client = _fresh_app()
    pending = client.post(POST, data=_action(client.get(PATH).text))
    finish = _action(pending.text, "finish")
    assert client.post(POST, data=finish).status_code == 204
    done.set()
    assert login.session.finished.wait(5)
    monkeypatch.setattr(claude_plan, "current", lambda: "1" * 24)
    ready = client.post(POST, data=finish)
    assert "data-plan-apply" in ready.text
    assert claude_plan.binding() is None
    assert "data-plan-apply" not in client.get(PATH).text
    connected = client.post(POST, data=_action(ready.text, "apply"))
    assert "Connected to Claude Code." in connected.text
    assert claude_plan.binding() == "1" * 24
    assert connected.headers.get("HX-Trigger-After-Swap") is None


def test_no_client_or_private_error_is_a_safe_retry(fake, monkeypatch):
    start, _, _ = fake
    client = _fresh_app()
    with monkeypatch.context() as patch:
        patch.setattr(login, "_executable", lambda: None)
        response = client.post(POST, data=_action(client.get(PATH).text))
        assert "Install Claude Code" in response.text
        assert not start.called
    start.side_effect = OSError("private-path-synthetic")
    response = client.post(POST, data=_action(response.text))
    assert "private-path-synthetic" not in response.text
    assert "Continue with Claude" in response.text


def test_login_cannot_fall_back_to_a_profile_folder(fake, monkeypatch):
    client = _fresh_app()
    action = _action(client.get(PATH).text)
    monkeypatch.setattr(paths, "own_folder", lambda path: None)
    response = client.post(POST, data=action)
    assert "Continue with Claude" in response.text
    fake[0].assert_not_called()


def test_remote_access_cannot_start_or_inspect_login(fake, monkeypatch):
    action = _action(_fresh_app().get(PATH).text)
    auth.set_cached_key(KEY)
    with TestClient(_app(monkeypatch, tunnel=True), client=(LAN_PEER, 50000)) as client:
        headers = {"X-Kestrel-Key": KEY}
        assert client.get(PATH, headers=headers).status_code == 403
        assert client.post(POST, headers=headers, data=action).status_code == 403
    assert not fake[0].called


def test_fixed_child_has_no_inherited_keys_or_terminal(monkeypatch, tmp_path):
    popen = Mock()
    monkeypatch.setattr(subprocess, "Popen", popen)
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "KESTREL_KEY",
                 "OPENAI_API_KEY", "BROWSER", "NODE_OPTIONS", "ANTHROPIC_BASE_URL"):
        monkeypatch.setenv(name, "synthetic-private")
    binary = tmp_path / "claude"
    login._spawn(binary, tmp_path)
    args, kwargs = popen.call_args
    assert args == ([str(binary), "auth", "login"],)
    assert not kwargs.get("shell") and kwargs["close_fds"]
    assert kwargs["cwd"] == tmp_path and "synthetic-private" not in kwargs["env"].values()
    assert all(kwargs["env"][key] == str(tmp_path) for key in ("TMPDIR", "TEMP", "TMP"))
    assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL


@pytest.mark.parametrize("failure", ["timeout", "denied"])
def test_client_failure_never_reports_success_or_shows_process_output(fake, failure):
    _, proc, _ = fake
    if failure == "timeout":
        proc.wait.side_effect = [subprocess.TimeoutExpired("private-command", 180), -1]
    else:
        proc.wait.side_effect = [1]
    client = _fresh_app()
    original = _rows()
    client.post(POST, data=_action(client.get(PATH).text))
    assert login.session.finished.wait(5)
    result = client.get(PATH).text
    assert "successful" not in result and "private-command" not in result
    assert "Continue with Claude" in result
    assert proc.kill.called == (failure == "timeout")
    assert _rows() == original


def test_native_discovery_does_not_use_working_directory_or_path(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    name = "claude.exe" if os.name == "nt" else "claude"
    impostor = tmp_path / name
    impostor.write_bytes(b"synthetic")
    impostor.chmod(0o700)
    assert login._executable() != impostor
    native = tmp_path / ".local/bin" / name
    native.parent.mkdir(parents=True)
    native.write_bytes(b"\x7fELFsynthetic")
    native.chmod(0o700)
    assert login._executable() == native.resolve()


def test_clear_everything_invalidates_a_finished_but_unapplied_login(fake, monkeypatch):
    """The old browser tab may still hold an Apply form after a reset in another tab."""
    from tests.test_reset_files import RESET

    _, _, done = fake
    identity = Mock(return_value="c" * 24)
    monkeypatch.setattr(claude_plan, "current", identity)
    with _fresh_app() as client:
        pending = client.post(POST, data=_action(client.get(PATH).text))
        done.set()
        assert login.session.finished.wait(5)
        ready = client.post(POST, data=_action(pending.text, "finish"))
        apply = _action(ready.text, "apply")
        assert identity.call_count == 1 and claude_plan.binding() is None
        response = client.post("/onboarding/restart", data=RESET, follow_redirects=False)
        assert response.headers["location"] == "/onboarding"
        assert login.session.snapshot()["state"] == "idle"
        before = _rows()
        result = client.post(POST, data=apply)
        assert claude_plan.binding() is None
        assert identity.call_count == 1 and _rows() == before
        assert "This Claude setup changed" in result.text


def test_visible_cancel_invalidates_completed_login_before_apply(fake, monkeypatch):
    """The browser can still show Cancel while the finish response is in flight."""
    _, _, done = fake
    identity = Mock(return_value="c" * 24)
    monkeypatch.setattr(claude_plan, "current", identity)
    client = _fresh_app()
    pending = client.post(POST, data=_action(client.get(PATH).text))
    cancel = _action(pending.text, "cancel")
    done.set()
    assert login.session.finished.wait(5)
    ready = client.post(POST, data=_action(pending.text, "finish"))
    apply = _action(ready.text, "apply")
    result = client.post(POST, data=cancel)
    late = client.post(POST, data=apply)
    assert claude_plan.binding() is None and identity.call_count == 1
    assert "stopped waiting" in result.text
    assert "This Claude setup changed" in late.text

    # An old Cancel can never withdraw a subsequent login.
    again = client.post(POST, data=_action(result.text))
    assert login.session.finished.wait(5)
    assert "This Claude setup changed" in client.post(POST, data=cancel).text
    completed = client.post(POST, data=_action(again.text, "finish"))
    client.post(POST, data=_action(completed.text, "apply"))
    assert claude_plan.binding() == "c" * 24


@pytest.mark.parametrize(
    ("native", "user", "machine", "expected"),
    [
        (False, False, True, "machine"),
        (False, True, True, "user"),
        (True, True, True, "native"),
        (False, False, False, None),
    ],
    ids=["machine-only", "prefers-user", "prefers-native", "ignores-path"],
)
def test_windows_native_discovery_checks_both_winget_scopes(
    tmp_path, monkeypatch, native, user, machine, expected,
):
    from pathlib import Path
    from types import SimpleNamespace

    from kestrel.llm import claude_cli

    home = tmp_path / "User Profile"
    local = home / "AppData" / "Local"
    program_files = tmp_path / "Program Files"
    working = tmp_path / "working"
    candidates = {
        "native": home / ".local/bin/claude.exe",
        "user": local / "Microsoft/WinGet/Links/claude.exe",
        "machine": program_files / "WinGet/Links/claude.exe",
    }
    fixtures = [working / "claude.exe"]
    fixtures.extend(candidates[name] for name, present in zip(
        ("native", "user", "machine"), (native, user, machine), strict=True,
    ) if present)
    for path in fixtures:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fictional executable")
    monkeypatch.chdir(working)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(claude_cli, "os", SimpleNamespace(
        name="nt", X_OK=1, access=lambda path, mode: path.is_file(),
        environ={"LOCALAPPDATA": str(local), "ProgramFiles": str(program_files),
                 "PATH": str(working)},
    ))
    assert claude_cli._executable() == (candidates[expected].resolve() if expected else None)
