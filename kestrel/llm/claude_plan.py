"""A per-install, noncredential account binding for the user's own Claude Code install.

Never look up the CLI on a page view. Its current subscription identity is verified
on explicit connection and by the native transport before each actual request.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from pathlib import Path

from kestrel import paths
from kestrel.config import BackendConfig
from kestrel.llm import credit

PROVIDER = "claude-code"
BACKEND_PREFIX = "claude-plan-"
MODELS = {"sonnet": "Sonnet", "opus": "Opus", "haiku": "Haiku"}
DEFAULT_MODEL = "sonnet"
SIGN_IN = "Sign in to the selected Claude account in Models."
ROUTE_HELD = "Choose a Claude plan model in Models."
_ACCOUNT = re.compile(r"[a-f0-9]{24}")


def valid_model(model: object) -> bool:
    return isinstance(model, str) and model in MODELS


def backend_name(account_id: str) -> str:
    if not isinstance(account_id, str) or not _ACCOUNT.fullmatch(account_id):
        raise ValueError(SIGN_IN)
    return BACKEND_PREFIX + account_id


def backend(account_id: str) -> BackendConfig:
    backend_name(account_id)
    return BackendConfig(provider="claude-code", engine="claude-code", protocol="messages",
                         external=True, claude_account_id=account_id, thinking_control="none")


def current() -> str | None:
    from kestrel.llm import claude_cli

    return claude_cli.account_id()


def _path() -> Path:
    return paths.secrets_dir() / "claude_plan"


def binding() -> str | None:
    path = _path()
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 24
                or paths.own_folder(path.parent) is None
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return None
        with path.open("rb") as handle:
            if not os.path.samestat(info, os.fstat(handle.fileno())):
                return None
            value = handle.read(25).decode("ascii")
        return value if _ACCOUNT.fullmatch(value) else None
    except (OSError, UnicodeError):
        return None


def connected(account_id: str) -> bool:
    return bool(account_id) and account_id == binding()


def connect(account_id: str) -> None:
    backend_name(account_id)
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if paths.own_folder(path.parent) is None:
        raise OSError(SIGN_IN)
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        tmp = Path(folder) / "binding"
        with tmp.open("xb") as handle:
            if os.name != "nt":
                os.fchmod(handle.fileno(), 0o600)
            handle.write(account_id.encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)


def disconnect() -> None:
    path = _path()
    if os.path.lexists(path.parent):
        if paths.own_folder(path.parent) is None:
            raise OSError(SIGN_IN)
        path.unlink(missing_ok=True)


def plan_hold(account: str, *, read_only: bool = False) -> bool:
    return credit.held_provider(backend_name(account), account, read_only=read_only) == PROVIDER


def mark_limit(account: str) -> None:
    credit.mark_out_of_credit(backend_name(account), PROVIDER, account)
