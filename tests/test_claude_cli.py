"""Prove the native client's local boundary with synthetic status and child processes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from kestrel import paths
from kestrel.llm import claude_cli as cli

_ACCOUNT = {
    "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
    "email": "Example@example.test", "orgId": "org-fixture", "subscriptionType": "max",
}
_FINGERPRINT = hashlib.sha256(b"example@example.test\0org-fixture").hexdigest()[:24]
_REPLY = {
    "type": "result", "is_error": False, "subtype": "success", "stop_reason": "end_turn",
    "result": '{"score":10}', "usage": {"input_tokens": 12, "output_tokens": 4},
}
_MESSAGES = [
    {"role": "system", "content": "Fictional instruction."},
    {"role": "user", "content": "/synthetic @private-example record"},
]
_SCHEMA = {"type": "object", "title": "Synthetic schema title"}


@pytest.fixture
def native(monkeypatch, tmp_path):
    observed = []
    binary = tmp_path / "claude"
    monkeypatch.setattr(cli, "_executable", lambda: binary)
    monkeypatch.setattr(cli, "_has_managed_policy", lambda: False)

    def status(args, **kwargs):
        observed.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, json.dumps(_ACCOUNT).encode("utf-8"))

    monkeypatch.setattr(cli.subprocess, "run", status)
    return binary, observed


@pytest.mark.parametrize(("field", "value"), [
    ("loggedIn", False), ("authMethod", "api_key"), ("authMethod", "oauth_token"),
    ("authMethod", "third_party"), ("apiProvider", "bedrock"),
    ("subscriptionType", "free"), ("subscriptionType", "team"),
    ("subscriptionType", "enterprise"), ("subscriptionType", ["max"]),
    ("orgId", ""), ("email", "synthetic\n@example.test"), ("email", "é@example.test"),
])
def test_account_requires_personal_first_party_subscription(field, value):
    status = json.dumps(dict(_ACCOUNT, **{field: value})).encode("utf-8")
    assert cli._account_from_status(status) is None


def test_account_fingerprint_binds_address_and_organization():
    original = cli._account_from_status(json.dumps(_ACCOUNT).encode("utf-8"))
    new_org = dict(_ACCOUNT, orgId="org-other")
    new_user = dict(_ACCOUNT, email="other@example.test")
    assert original == _FINGERPRINT
    assert cli._account_from_status(json.dumps(new_org).encode("utf-8")) != original
    assert cli._account_from_status(json.dumps(new_user).encode("utf-8")) != original


def test_status_runs_only_fixed_args_under_sanitized_environment(native, monkeypatch):
    binary, observed = native
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
                 "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CONFIG_DIR", "OTEL_LOG_USER_PROMPTS"):
        monkeypatch.setenv(name, "synthetic-fixture")
    assert cli.account_id() == _FINGERPRINT
    [(args, kwargs)] = observed
    assert args == [str(binary), "auth", "status"]
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["timeout"] == cli._AUTH_SECONDS
    assert kwargs["env"]["ANTHROPIC_CONFIG_DIR"] == kwargs["cwd"]
    assert not Path(kwargs["cwd"]).exists()
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
                "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CONFIG_DIR", "OTEL_LOG_USER_PROMPTS"
                }.intersection(kwargs["env"])


def test_managed_policy_stops_before_status(native, monkeypatch):
    _, observed = native
    monkeypatch.setattr(cli, "_has_managed_policy", lambda: True)
    assert cli.account_id() is None
    assert observed == []


@pytest.mark.asyncio
async def test_account_mismatch_stops_before_spawning_print(native, monkeypatch):
    _, observed = native
    spawn = AsyncMock(return_value=_Process([]))
    allowed = AsyncMock()
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(cli.ClaudeUnavailable):
        await cli.complete("a" * 24, "sonnet", _MESSAGES, None, 2, allowed)
    assert len(observed) == 1
    assert spawn.await_count == 0
    assert allowed.await_count == 0


class _Stream:
    def __init__(self, timeline):
        self.timeline = timeline
        self.closed = False

    def write(self, data):
        self.timeline.append(("stdin", data))

    def close(self):
        self.closed = True


class _Process:
    def __init__(self, timeline):
        self.stdin = _Stream(timeline)
        self.stdout = AsyncMock()
        self.stdout.read.side_effect = [json.dumps(_REPLY).encode(), b""]
        self.returncode = None
        self.killed = False

    async def wait(self):
        self.returncode = 0
        return 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def communicate(self):
        return b"", b""


@pytest.mark.parametrize("root", [
    "", "Windows", r"X:Windows", r"\\server\Windows", r"C:\Users\Example\Windows",
    r"C:\Windows\..\Example", r"C:\Windows\Temp",
])
def test_windows_scratch_rejects_profile_relative_and_network_paths(root):
    with pytest.raises(OSError):
        paths._windows_scratch(root)


def test_windows_scratch_is_a_system_location():
    assert str(paths._windows_scratch(r"D:\Windows")) == r"D:\Windows\Temp"


@pytest.mark.asyncio
async def test_unknown_scratch_location_blocks_before_status_or_send(native, monkeypatch):
    _, observed = native
    monkeypatch.setattr(paths, "own_folder", lambda path: None)
    spawn = AsyncMock(return_value=_Process([]))
    allowed = AsyncMock()
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", spawn)
    assert cli.account_id() is None
    with pytest.raises(cli.ClaudeUnavailable):
        await cli.complete(_FINGERPRINT, "sonnet", _MESSAGES, None, 2, allowed)
    assert not observed
    spawn.assert_not_awaited()
    allowed.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_temp_path_is_never_the_client_cwd(native, monkeypatch, tmp_path):
    _, observed = native
    profile = tmp_path / "ExamplePrivateName"
    profile.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(profile))
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(profile))
    assert cli.account_id() == _FINGERPRINT
    spawn = AsyncMock(return_value=_Process([]))
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", spawn)
    await cli.complete(_FINGERPRINT, "sonnet", _MESSAGES, None, 2, AsyncMock())
    assert observed[0][1]["cwd"] != observed[1][1]["cwd"]
    for launch in (observed[0][1], observed[1][1], spawn.await_args.kwargs):
        folder = Path(launch["cwd"])
        assert not folder.is_relative_to(profile)
        assert not await asyncio.to_thread(folder.exists)
        for name in ("TMPDIR", "TEMP", "TMP"):
            assert launch["env"][name] == str(folder)


@pytest.mark.asyncio
async def test_print_uses_fresh_status_and_gate_before_prompt(native, monkeypatch):
    binary, observed = native
    timeline = []
    proc = _Process(timeline)
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", spawn)

    async def allowed():
        timeline.append(("approved", len(observed)))

    answer = await cli.complete(_FINGERPRINT, "sonnet", _MESSAGES, _SCHEMA, 2, allowed)
    assert answer == ('{"score":10}', 12, 4)
    assert [event[0] for event in timeline] == ["approved", "stdin"]
    assert timeline[0][1] == 1
    payload = json.loads(timeline[1][1].decode("utf-8").partition("\n")[2])
    assert payload == {"messages": _MESSAGES, "output_schema": _SCHEMA}
    args = spawn.await_args.args
    kwargs = spawn.await_args.kwargs
    assert args == (
        str(binary), "--print", "--safe-mode", "--restricted", "--disable-slash-commands",
        "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config",
        "--mcp-config", '{"mcpServers":{}}', "--no-chrome", "--no-session-persistence",
        "--input-format", "text", "--output-format", "json", "--max-turns", "1",
        "--system-prompt", "Follow these messages in order as their roles specify.",
        "--model", "sonnet",
    )
    assert kwargs["env"] == observed[0][1]["env"]
    assert kwargs["env"]["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] == "1"
    assert kwargs["env"]["CLAUDE_CODE_MAX_RETRIES"] == "0"
    assert kwargs["cwd"] == observed[0][1]["cwd"]
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert proc.stdin.closed
    assert not proc.killed


@pytest.mark.parametrize("missing", ["stdin", "stdout"])
@pytest.mark.asyncio
async def test_missing_pipe_stops_before_prompt_and_gate(native, monkeypatch, missing):
    timeline = []
    proc = _Process(timeline)
    setattr(proc, missing, None)
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    allowed = AsyncMock()
    with pytest.raises(cli.ClaudeUnavailable):
        await cli.complete(_FINGERPRINT, "opus", _MESSAGES, None, 2, allowed)
    allowed.assert_not_awaited()
    assert proc.killed and not timeline


@pytest.mark.asyncio
async def test_consent_hold_is_unchanged_and_never_writes_prompt(native, monkeypatch):
    timeline = []
    proc = _Process(timeline)
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    refused = TimeoutError("synthetic live consent hold")
    allowed = AsyncMock(side_effect=refused)
    with pytest.raises(TimeoutError) as raised:
        await cli.complete(_FINGERPRINT, "opus", _MESSAGES, None, 2, allowed)
    assert raised.value is refused
    assert allowed.await_count == 1
    assert timeline == []
    assert proc.killed


@pytest.mark.asyncio
async def test_canceled_print_kills_the_child_without_a_retry(native, monkeypatch):
    timeline = []
    proc = _Process(timeline)
    reads_started = asyncio.Event()

    async def incomplete_output(_size):
        reads_started.set()
        await asyncio.Event().wait()

    proc.stdout.read.side_effect = incomplete_output
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(cli.complete(
        _FINGERPRINT, "haiku", _MESSAGES, None, 5, AsyncMock(),
    ))
    await reads_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [event[0] for event in timeline] == ["stdin"]
    assert proc.killed
    assert spawn.await_count == 1


@pytest.mark.asyncio
async def test_oversize_output_is_a_generic_post_send_failure(native, monkeypatch):
    proc = _Process([])
    monkeypatch.setattr(cli, "_MAX_OUTPUT", 8)
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    with pytest.raises(cli.ClaudeFailed, match="did not return a complete response"):
        await cli.complete(_FINGERPRINT, "haiku", _MESSAGES, None, 2, AsyncMock())
    assert proc.killed


@pytest.mark.asyncio
async def test_completed_real_child_uses_only_the_stdin_pipe(native, monkeypatch):
    launch = asyncio.create_subprocess_exec
    cwd_used = []
    # Replace only the executable command. Use the actual pipe and process lifetime code.
    script = (
        "import json,sys; raw=sys.stdin.read(); text=json.loads(raw.split('\\n',1)[1]); "
        "result=" + repr(_REPLY) + "; result['result']=json.dumps(text['messages']); "
        "print(json.dumps(result))"
    )

    async def fake_native(*args, **kwargs):
        cwd_used.append(kwargs["cwd"])
        return await launch(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", fake_native)
    answer, input_tokens, output_tokens = await cli.complete(
        _FINGERPRINT, "haiku", _MESSAGES, None, 3, AsyncMock(),
    )
    assert json.loads(answer) == _MESSAGES
    assert (input_tokens, output_tokens) == (12, 4)
    assert len(cwd_used) == 1
    assert not await asyncio.to_thread(Path(cwd_used[0]).exists)


@pytest.mark.parametrize(("change", "error"), [
    ({"is_error": True, "api_error_status": 429}, cli.ClaudeLimit),
    ({"is_error": True, "api_error_status": 503}, cli.ClaudeFailed),
    ({"stop_reason": "max_tokens"}, cli.ClaudeFailed),
    ({"subtype": "error_max_turns"}, cli.ClaudeFailed),
    ({"usage": {"input_tokens": -1, "output_tokens": 3}}, cli.ClaudeFailed),
    ({"result": ""}, cli.ClaudeFailed),
    ({"type": "assistant"}, cli.ClaudeFailed),
])
def test_cli_results_require_a_complete_success_or_explicit_limit(change, error):
    with pytest.raises(error) as raised:
        cli._result(json.dumps(dict(_REPLY, **change)).encode("utf-8"), 0)
    assert type(raised.value) is error


def test_cli_usage_counts_each_top_level_cache_field_once():
    reply = dict(_REPLY, usage={
        "input_tokens": 4, "output_tokens": 23,
        "cache_creation_input_tokens": 5000, "cache_read_input_tokens": 10000,
        "cache_creation": {"ephemeral_5m_input_tokens": 5000},
    }, modelUsage={"sonnet": {"inputTokens": 4, "cacheReadInputTokens": 10000}})
    assert cli._result(json.dumps(reply).encode(), 0) == (_REPLY["result"], 15004, 23)


@pytest.mark.parametrize("counts", [
    {"cache_creation_input_tokens": -1},
    {"cache_read_input_tokens": True},
    {"cache_creation_input_tokens": 3.5},
    {"cache_read_input_tokens": "10000"},
    {"cache_creation_input_tokens": None},
    {"cache_read_input_tokens": {"value": 10000}},
    {"cache_creation_input_tokens": 2**31 + 1},
    {"input_tokens": 2**31, "cache_read_input_tokens": 1},
])
def test_cli_usage_rejects_invalid_or_overflowing_cache_counts(counts):
    reply = dict(_REPLY, usage=_REPLY["usage"] | counts)
    with pytest.raises(cli.ClaudeFailed):
        cli._result(json.dumps(reply).encode(), 0)


def _api_rejection(api_status=503):
    # The native CLI reports a terminated API request as result/success with is_error true.
    return {
        "type": "result", "subtype": "success", "is_error": True,
        "api_error_status": api_status, "num_turns": 1,
        "stop_reason": None, "terminal_reason": "api_error",
        "result": "Invented CLI diagnostic, not model output.",
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "modelUsage": {}, "permission_denials": [],
    }


@pytest.mark.parametrize("api_status,exit_status", [(503, 0), (529, 1)])
def test_cli_recognizes_explicit_admission_or_overload_before_output(api_status, exit_status):
    with pytest.raises(cli.ClaudeFailed) as caught:
        cli._result(json.dumps(_api_rejection(api_status)).encode(), exit_status)
    assert type(caught.value).__name__ == "ClaudeTemporaryError"
    assert caught.value.status == api_status


@pytest.mark.parametrize("change,exit_status", [
    ({"usage": {"input_tokens": 0, "output_tokens": 1}}, 1),
    ({"usage": {"input_tokens": 0, "output_tokens": False}}, 1),
    ({"usage": {}}, 1),
    ({"modelUsage": {"sonnet": {"outputTokens": 2}}}, 1),
    ({"modelUsage": {"sonnet": {"outputTokens": False}}}, 1),
    ({"first_content_frame_ms": 0}, 1),
    ({"ttft_stream_ms": 1}, 1),
    ({"ttft_ms": 25}, 1),
    ({"structured_output": {}}, 1),
    ({"earlier_results": [{"result": "Invented earlier result."}]}, 1),
    ({"deferred_tool_use": {"name": "example"}}, 1),
    ({"permission_denials": [{"tool_name": "example"}]}, 1),
    ({"stop_reason": "tool_use"}, 1),
    ({"terminal_reason": "aborted_streaming"}, 1),
    ({"num_turns": 2}, 1),
    ({"api_error_status": 503.0}, 1),
    ({"api_error_status": 504}, 1),
    ({"api_error_status": None, "error": "overloaded"}, 1),
    ({"subtype": "error_during_execution"}, 1),
    ({"result": None}, 1),
    ({}, -15),
])
def test_cli_does_not_retry_ambiguous_temporary_or_late_failures(change, exit_status):
    with pytest.raises(cli.ClaudeFailed) as caught:
        cli._result(json.dumps(_api_rejection() | change).encode(), exit_status)
    assert type(caught.value) is cli.ClaudeFailed
