"""Use the installed native Claude Code client on this desktop."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import platform
import re
import subprocess
import sys
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

from kestrel import paths
from kestrel.llm.profiles import no_console_window

# Keep the desktop session needed to open the default browser and OS credential
# store. Never inherit model keys, browser commands, loader flags or Kestrel settings.
_DESKTOP_ENV = {
    "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "DISPLAY", "WAYLAND_DISPLAY",
    "XAUTHORITY", "XDG_RUNTIME_DIR", "XDG_CURRENT_DESKTOP", "DBUS_SESSION_BUS_ADDRESS",
    "SystemRoot", "WINDIR", "COMSPEC", "APPDATA", "LOCALAPPDATA",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "ProgramFiles", "ProgramFiles(x86)", "USERNAME",
}


def _executable() -> Path | None:
    """Resolve a native install without searching the working directory or an inherited PATH."""
    home = Path.home()
    if os.name == "nt":
        candidates = [home / ".local/bin/claude.exe"]
        if root := os.environ.get("LOCALAPPDATA"):
            candidates.append(Path(root) / "Microsoft/WinGet/Links/claude.exe")
        if root := os.environ.get("ProgramFiles"):
            candidates.append(Path(root) / "WinGet/Links/claude.exe")
    else:
        candidates = [home / ".local/bin/claude", Path("/opt/homebrew/bin/claude"),
                      Path("/usr/local/bin/claude"), Path("/usr/bin/claude")]
    for launcher in candidates:
        try:
            if not launcher.is_absolute() or not launcher.is_file():
                continue
            target = launcher.resolve(strict=True)
            if not os.access(target, os.X_OK):
                continue
            if os.name == "nt":
                if target.suffix.lower() == ".exe":
                    return target
                continue
            info = target.stat()
            if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o002:
                continue
            with target.open("rb") as stream:
                if stream.read(4) in (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
                    return target
        except (OSError, RuntimeError):
            continue
    return None


def _environment(cwd: str) -> dict[str, str]:
    env = {key: os.environ[key] for key in _DESKTOP_ENV if key in os.environ}
    env.update(TMPDIR=cwd, TMP=cwd, TEMP=cwd)
    env["PATH"] = os.defpath
    if os.name == "nt":
        system = Path(os.environ["SystemRoot"])
        env["PATH"] = os.pathsep.join((str(system / "System32"), str(system)))
    return env


def _run_environment(cwd: str) -> dict[str, str]:
    # The Claude Code sign-in stays in its normal store. A separate empty directory prevents
    # implicit fallback to a saved Anthropic CLI or federation profile.
    return {**_environment(cwd), **_SAFE_ENV, "ANTHROPIC_CONFIG_DIR": cwd}


# The native CLI documents safe mode as keeping first-party authentication, while bare mode
# disables subscription login. Restricted mode excludes user, project and local settings.
# Managed policy can still run hooks in safe mode and is refused separately.
_AUTH_ARGS = ("auth", "status")  # JSON is the documented default.
_INSTRUCTION = "Follow these messages in order as their roles specify."
_PRINT_ARGS = (
    "--print", "--safe-mode", "--restricted", "--disable-slash-commands",
    "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config",
    "--mcp-config", '{"mcpServers":{}}', "--no-chrome", "--no-session-persistence",
    "--input-format", "text", "--output-format", "json", "--max-turns", "1",
    "--system-prompt", _INSTRUCTION,  # replace the default coding context, never append to it
)
_SAFE_ENV = {
    "CLAUDE_CODE_SAFE_MODE": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1",
    "CLAUDE_CODE_DISABLE_SHELL_HEAD_START": "1",
    "CLAUDE_CODE_DISABLE_ARTIFACT": "1",
    "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",
    "CLAUDE_CODE_MAX_RETRIES": "0",
    "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
}
_MODELS = frozenset({"sonnet", "opus", "haiku"})
# Only Team and Enterprise subscriptions support server-managed settings.
_ACCOUNT = re.compile(r"[0-9a-f]{24}")
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9.-]{1,189}")
_ORG = re.compile(r"[A-Za-z0-9_-]{1,128}")
_AUTH_SECONDS = 6
_MAX_STATUS = 32_768
_MAX_PROMPT = 4_194_304
_MAX_OUTPUT = 4_194_304
_READ_CHUNK = 65_536
_MAX_TOKENS = 2**31


class ClaudeUnavailable(RuntimeError):
    """The prompt never reached Claude Code."""

    def __init__(self, message: str = "Claude Code subscription access is unavailable."):
        super().__init__(message)


class ClaudeFailed(RuntimeError):
    """Claude Code could not provide a complete answer after the prompt was handed over."""

    def __init__(self, message: str = "Claude Code did not return a complete response."):
        super().__init__(message)


class ClaudeLimit(ClaudeFailed):
    """Claude Code reported a subscription usage limit."""

    def __init__(self, message: str = "Claude Code reported a usage limit."):
        super().__init__(message)


class ClaudeTemporaryError(ClaudeFailed):
    """Claude Code returned a complete provider rejection before model output."""

    def __init__(self, status: int):
        super().__init__()
        self.status = status


def _file_present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _windows_policy() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Policies\ClaudeCode", 0,
                                    winreg.KEY_READ | view):
                    return True
            except FileNotFoundError:
                continue
    return False


def _has_managed_policy() -> bool:
    """Refuse managed settings because the native client retains some hooks in safe mode."""
    if sys.platform == "win32":
        if _windows_policy():
            return True
        folder = Path(os.environ["ProgramFiles"]) / "ClaudeCode"
    elif sys.platform == "darwin":
        managed = Path("/Library/Managed Preferences")
        name = "com.anthropic.claudecode.plist"
        if any(_file_present(directory / name) for directory in
               (managed, managed / Path.home().name, Path("/Library/Preferences"))):
            return True
        folder = Path("/Library/Application Support/ClaudeCode")
    elif sys.platform.startswith("linux"):
        if "microsoft" in platform.release().lower():
            return True  # WSL can inherit Windows registry and file policy.
        folder = Path("/etc/claude-code")
    else:
        return True
    names = ("managed-settings.json", "managed-settings.d", "managed-mcp.json")
    return any(_file_present(folder / name) for name in names)


def _account_from_status(raw: bytes) -> str | None:
    if len(raw) > _MAX_STATUS:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(data, dict) or data.get("loggedIn") is not True
            or data.get("authMethod") != "claude.ai" or data.get("apiProvider") != "firstParty"
            or data.get("subscriptionType") not in ("pro", "max", "ultra")):
        return None
    email, org = data.get("email"), data.get("orgId")
    if (not isinstance(email, str) or not _EMAIL.fullmatch(email)
            or not isinstance(org, str) or not _ORG.fullmatch(org)):
        return None
    return hashlib.sha256(f"{email.lower()}\0{org}".encode("ascii")).hexdigest()[:24]


def _status(binary: Path, cwd: str, env: dict[str, str]) -> str | None:
    try:
        if _has_managed_policy():
            return None
        result = subprocess.run(  # noqa: S603 - fixed arguments and trusted native executable
            [str(binary), *_AUTH_ARGS], env=env, cwd=cwd, timeout=_AUTH_SECONDS,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            close_fds=True, check=False, **no_console_window(),
        )
        if result.returncode == 0:
            return _account_from_status(result.stdout)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return None


def account_id() -> str | None:
    """Read an opaque identifier from a bounded native status command."""
    try:
        binary = _executable()
        if binary is not None:
            with paths.claude_scratch() as cwd:
                return _status(binary, cwd, _run_environment(cwd))
    except (OSError, RuntimeError, ValueError, KeyError):
        pass
    return None


def _prompt(messages: list[dict], schema: dict | None) -> bytes:
    # The fixed heading keeps local commands out of the first position. Serialize the original
    # message order and optional schema into stdin, whose contents are absent from the process list.
    if not messages or any(
        not isinstance(message, dict) or message.get("role") not in ("system", "user", "assistant")
        or not isinstance(message.get("content"), str)
        for message in messages
    ) or (schema is not None and not isinstance(schema, dict)):
        raise ClaudeUnavailable()
    envelope = {
        "messages": [{"role": message["role"], "content": message["content"]}
                     for message in messages],
        "output_schema": schema,
    }
    instructions = (
        f"{_INSTRUCTION} When an output_schema "
        "is supplied, return only JSON matching it.\n"
    )
    try:
        prompt = (instructions + json.dumps(envelope, ensure_ascii=False,
                                           allow_nan=False)).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise ClaudeUnavailable() from None
    if len(prompt) > _MAX_PROMPT:
        raise ClaudeUnavailable()
    return prompt


def _tokens(value: object) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_TOKENS:
        raise ClaudeFailed()
    return value


def _usage(usage: object) -> tuple[int, int]:
    if not isinstance(usage, dict):
        raise ClaudeFailed()
    # The result's top-level usage is authoritative for this one turn. The nested cache
    # breakdown and modelUsage repeat these counts and must not be summed again.
    inputs = (
        _tokens(usage.get("input_tokens"))
        + _tokens(usage.get("cache_creation_input_tokens", 0))
        + _tokens(usage.get("cache_read_input_tokens", 0))
    )
    return _tokens(inputs), _tokens(usage.get("output_tokens"))


def _temporary_status(data: dict, exit_status: int) -> int | None:
    api_status = data.get("api_error_status")
    turns = data.get("num_turns")
    if (type(api_status) is not int or api_status not in (503, 529)
            or exit_status not in (0, 1) or data.get("subtype") != "success"
            or data.get("is_error") is not True or data.get("stop_reason", "") is not None
            or data.get("terminal_reason") not in ("api_error", None)
            or type(turns) is not int or turns not in (0, 1)
            or not isinstance(data.get("result"), str)):
        return None
    # An is_error result may contain diagnostic text. Decide from typed status and usage,
    # never from that display text. Reject evidence of output, tools, or an earlier turn.
    if (any(data.get(field) is not None for field in (
            "first_content_frame_ms", "ttft_stream_ms", "ttft_ms", "structured_output",
            "deferred_tool_use",
        )) or data.get("earlier_results", []) != [] or data.get("permission_denials") != []):
        return None
    model_usage = data.get("modelUsage")
    if not isinstance(model_usage, dict) or any(
        not isinstance(usage, dict) or _tokens(usage.get("outputTokens")) != 0
        for usage in model_usage.values()
    ):
        return None
    return api_status if _usage(data.get("usage"))[1] == 0 else None


def _result(raw: bytes, status: int) -> tuple[str, int, int]:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ClaudeFailed() from None
    if not isinstance(data, dict) or data.get("type") != "result":
        raise ClaudeFailed()
    if data.get("is_error") is True and data.get("api_error_status") == 429:
        raise ClaudeLimit()
    if (temporary := _temporary_status(data, status)) is not None:
        raise ClaudeTemporaryError(temporary)
    if (status != 0 or data.get("is_error") is not False or data.get("subtype") != "success"
            or data.get("stop_reason") != "end_turn"):
        raise ClaudeFailed()
    text = data.get("result")
    if not isinstance(text, str) or not text.strip():
        raise ClaudeFailed()
    inputs, outputs = _usage(data.get("usage"))
    return text, inputs, outputs


async def _output(stream: asyncio.StreamReader) -> bytes:
    output = bytearray()
    while chunk := await stream.read(_READ_CHUNK):
        output.extend(chunk)
        if len(output) > _MAX_OUTPUT:
            raise ClaudeFailed()
    return bytes(output)


async def _stop(proc: asyncio.subprocess.Process) -> None:
    if proc.stdin is not None:
        with suppress(OSError):
            proc.stdin.close()
    if proc.returncode is not None:
        return
    with suppress(OSError):
        proc.kill()
    with suppress(OSError, TimeoutError):
        # Drain the bounded asyncio transport buffer so a killed noisy child can be reaped.
        async with asyncio.timeout(2):
            await proc.communicate()


async def complete(
    account: str,
    model: str,
    messages: list[dict],
    schema: dict | None,
    timeout_s: float,
    before_send: Callable[[], Awaitable[None]],
) -> tuple[str, int, int]:
    """Use the native client once, for the exact accepted account and only after the live gate."""
    if (not isinstance(account, str) or not _ACCOUNT.fullmatch(account)
            or not isinstance(model, str) or model not in _MODELS
            or type(timeout_s) not in (int, float)
            or not math.isfinite(timeout_s) or timeout_s <= 0):
        raise ClaudeUnavailable()
    prompt = _prompt(messages, schema)
    sent = False
    gate_failed = False
    try:
        async with asyncio.timeout(timeout_s):
            with paths.claude_scratch() as cwd:
                binary = _executable()
                if binary is None:
                    raise ClaudeUnavailable()
                env = _run_environment(cwd)
                actual = await asyncio.to_thread(_status, binary, cwd, env)
                if actual is None or not hmac.compare_digest(actual, account):
                    raise ClaudeUnavailable()
                proc = await asyncio.create_subprocess_exec(
                    str(binary), *_PRINT_ARGS, "--model", model, cwd=cwd, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    close_fds=True, **no_console_window(),
                )
                try:
                    if proc.stdin is None or proc.stdout is None:
                        raise ClaudeUnavailable()
                    try:
                        await before_send()
                    except Exception:
                        gate_failed = True
                        raise
                    sent = True
                    proc.stdin.write(prompt)
                    proc.stdin.close()
                    raw = await _output(proc.stdout)
                    return _result(raw, await proc.wait())
                finally:
                    await _stop(proc)
    except (OSError, TimeoutError, KeyError, subprocess.SubprocessError):
        if gate_failed:
            raise
        failure = ClaudeFailed if sent else ClaudeUnavailable
        raise failure() from None
