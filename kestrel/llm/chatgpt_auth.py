"""Sign in with ChatGPT for a local, public OAuth client.

The provider's sign-in and session notes define the fixed redirect path, required scopes,
dynamic registration and rotating refresh tokens. This module owns the credential record.
Model access and work consent belong to the separate inference path.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import webbrowser
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from time import monotonic, sleep
from time import time as _clock
from typing import TypeGuard
from urllib.parse import parse_qs, urlencode
from uuid import uuid4

import httpx
import jwt
from filelock import AsyncFileLock, FileLock
from filelock import Timeout as LockTimeout

from kestrel import paths
from kestrel.llm import egress

_ISSUER = "https://auth.openai.com"
_AUTHORIZE = f"{_ISSUER}/api/accounts/authorize"
_RESOURCE = "https://api.openai.com/v1"
_DYNAMIC_CLIENT = "dynamic_agent_client"
_HOST = "127.0.0.1"
_CALLBACK = "/auth/callback"
_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
_REQUIRED_SCOPES = frozenset({"openid", "offline_access", "resource.invoke",
                              "chatgpt.tokens.use.direct"})
_KNOWN_SCOPES = frozenset(_SCOPE.split())
_WAIT = 180
_IO_TIMEOUT = 8
_LOCK_TIMEOUT = 30
_READ_TIMEOUT = 4
_MAX_HEADER = 8_192
_MAX_CONNECTIONS = 8
_MAX_RECORD = 65_536
_MAX_EXPIRY = 86_400
_REFRESH_MARGIN = 120
# OpenAI SIWC Errors and recovery identifies these codes as unusable refresh tokens.
_UNUSABLE_REFRESH = frozenset({
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
})

_OPAQUE = re.compile(r"[!-~]{1,255}")
_CLIENT = re.compile(r"[A-Za-z0-9_.-]{1,255}")
_RANDOM_ID = re.compile(r"[A-Za-z0-9_-]{43}")
_HOST_ID = re.compile(r"urn:uuid:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_ACCOUNT_ID = re.compile(r"[0-9a-f]{24}")
_CODE = re.compile(r"[!-~]{1,4096}")
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{1,16384}")
_JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9.-]{1,189}")
_FALLBACK_LABEL = "ChatGPT account"
_CALLBACK_FIELDS = frozenset({"state", "code", "client_id", "scope", "error",
                              "error_description", "error_uri", "iss"})

_UNAVAILABLE = "ChatGPT sign-in could not access its local account record."
_RECONNECT = "Sign in to ChatGPT to continue."
_UNCONFIRMED = (
    "Signed out in Kestrel. Remote sign-out could not be confirmed. "
    "You can disconnect Kestrel in ChatGPT Settings."
)
_RENEW_FAILED = "Kestrel could not refresh the ChatGPT session. Try again."
_SIGNIN_FAILED = "ChatGPT sign-in could not be completed. Try again."
_TIMED_OUT = "ChatGPT sign-in expired. Start again."
_BROWSER_FAILED = "Kestrel could not open the browser for ChatGPT sign-in."
_INACTIVE_ACCOUNT = "Sign out of the current ChatGPT account before connecting a different one."


class PlanError(RuntimeError):
    """A fixed explanation safe to display in Kestrel."""


class CatalogUnavailable(PlanError):
    """A transient discovery failure with no new information about permission."""


class _GrantExpired(PlanError):
    """The provider explicitly rejected a renewable grant."""


@dataclass(frozen=True)
class Account:
    id: str
    label: str


@dataclass(frozen=True, repr=False)
class _Profile:
    client_id: str
    subject: str
    label: str
    needs_consent: bool = False

    def account(self) -> Account:
        digest = hashlib.sha256(f"{self.client_id}\0{self.subject}".encode("ascii"))
        return Account(digest.hexdigest()[:24], self.label)


@dataclass(frozen=True, repr=False)
class _Session:
    access: str
    refresh: str
    id_token: str
    expires: int
    scopes: str


@dataclass(frozen=True, repr=False)
class _Record:
    host: str
    revision: str
    profile: _Profile | None = None
    session: _Session | None = None


class _Failure(Enum):
    """Fixed browser references. Never interpolate provider or exception text."""

    REQUEST = b"CG-01"
    STATE = b"CG-02"
    DECLINED = b"CG-03"
    REGISTRATION = b"CG-04"
    EXCHANGE = b"CG-05"
    GRANT = b"CG-06"
    PERMISSIONS = b"CG-07"
    SESSION = b"CG-08"
    IDENTITY = b"CG-09"
    ACCOUNT = b"CG-10"
    STORAGE = b"CG-11"
    SUPERSEDED = b"CG-12"


@dataclass(repr=False)
class _Attempt:
    record: _Record
    profile: _Profile | None
    client_id: str
    new_account: bool
    state: str
    nonce: str
    verifier: str
    success_revision: str
    redirect: str = ""
    server: asyncio.Server | None = None
    timer: asyncio.TimerHandle | None = None
    claimed: bool = False
    clients: int = 0
    failure: _Failure = _Failure.REGISTRATION


@dataclass(frozen=True)
class _Retry:
    path: Path
    revision: str
    client_id: str
    new_account: bool
    deadline: float


@dataclass(frozen=True, repr=False)
class _Rejected:
    path: Path
    account_id: str
    access_digest: bytes
    revision: str | None
    stamp: str


_attempts: dict[Path, _Attempt] = {}
_signing_out: set[Path] = set()
_last_failure: tuple[Path, str] | None = None
_retry: _Retry | None = None
_rejected: _Rejected | None = None
# Both the rejection marker and its key live only in this process.
_REJECTION_KEY = secrets.token_bytes(32)


def _random_id() -> str:
    return secrets.token_urlsafe(32)


def _string(value: object, pattern: re.Pattern[str]) -> TypeGuard[str]:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _issued_client(value: object) -> TypeGuard[str]:
    return _string(value, _CLIENT) and value != _DYNAMIC_CLIENT


def _id_token(value: object) -> TypeGuard[str]:
    return _string(value, _TOKEN) and _string(value, _JWT)


def _grants(value: object) -> frozenset[str]:
    if not isinstance(value, str) or len(value) > len(_SCOPE):
        return frozenset()
    parts = value.split(" ")
    grants = frozenset(parts)
    return grants if len(parts) == len(grants) and grants <= _KNOWN_SCOPES else frozenset()


def _scopes(value: object) -> TypeGuard[str]:
    return _REQUIRED_SCOPES <= _grants(value)


def _record_path() -> Path:
    return paths.secrets_dir().absolute() / "chatgpt_plan.json"


def _check_folder(path: Path) -> None:
    if paths.own_folder(path.parent) is None:
        raise PlanError(_UNAVAILABLE)


def _windows_protect(data: bytes, *, encrypt: bool) -> bytes:
    """DPAPI binds the record to the Windows user even with an overridden data home."""
    if sys.platform != "win32":
        raise PlanError(_UNAVAILABLE)
    import ctypes as ct
    from ctypes import wintypes as wt

    class Blob(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("data", ct.POINTER(ct.c_char))]

    buffer = ct.create_string_buffer(data)
    source = Blob(len(data), ct.cast(buffer, ct.POINTER(ct.c_char)))
    target = Blob()
    provider = ct.windll.crypt32
    protect = provider.CryptProtectData if encrypt else provider.CryptUnprotectData
    no_prompt = 1  # CRYPTPROTECT_UI_FORBIDDEN, user scope (no CRYPTPROTECT_LOCAL_MACHINE).
    if not protect(ct.byref(source), None, None, None, None, no_prompt, ct.byref(target)):
        raise PlanError(_UNAVAILABLE)
    try:
        return ct.string_at(target.data, target.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.cast(target.data, ct.c_void_p))


def _read(path: Path) -> _Record | None:
    try:
        if not os.path.lexists(path):
            return None
        _check_folder(path)
        info = path.lstat()
        if os.name != "nt" and info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PlanError(_UNAVAILABLE)
        raw = paths.read_regular_file(path, _MAX_RECORD)
        if raw is None:
            raise PlanError(_UNAVAILABLE)
        if os.name == "nt":
            raw = _windows_protect(raw, encrypt=False)
        return _parse_record(json.loads(raw))
    except (OSError, ValueError, TypeError, RecursionError):
        raise PlanError(_UNAVAILABLE) from None


def _parse_record(data: object) -> _Record:
    if not isinstance(data, dict) or data.keys() != {"host", "revision", "profile", "session"}:
        raise PlanError(_UNAVAILABLE)
    host, revision = data["host"], data["revision"]
    if not _string(host, _HOST_ID) or not _string(revision, _RANDOM_ID):
        raise PlanError(_UNAVAILABLE)
    profile = data["profile"]
    if profile is not None:
        profile = _Profile(**profile)
        if type(profile.needs_consent) is not bool or (
            profile.needs_consent
            and (data["session"] is not None or profile.label != _FALLBACK_LABEL)
        ):
            raise PlanError(_UNAVAILABLE)
        if not (_issued_client(profile.client_id) and _string(profile.subject, _OPAQUE)
                and (profile.label == _FALLBACK_LABEL or _string(profile.label, _EMAIL))):
            raise PlanError(_UNAVAILABLE)
    session = data["session"]
    if session is not None:
        session = _Session(**session)
        if not (profile and _string(session.access, _TOKEN) and _string(session.refresh, _TOKEN)
                and _id_token(session.id_token) and _scopes(session.scopes)
                and type(session.expires) is int and 0 < session.expires < 2**53):
            raise PlanError(_UNAVAILABLE)
    return _Record(host, revision, profile, session)


def _write(path: Path, record: _Record) -> None:
    """One owner-only file, replaced whole. A failed replace preserves the previous record."""
    temporary = None
    try:
        data = asdict(record)
        if record.profile and not record.profile.needs_consent:
            data["profile"].pop("needs_consent")
        raw = json.dumps(data, separators=(",", ":")).encode("ascii")
        if os.name == "nt":
            raw = _windows_protect(raw, encrypt=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.stem}-", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(6):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                # A concurrent Windows reader can briefly prevent replacement.
                if os.name != "nt" or attempt == 5:
                    raise
                sleep(0.02)
    except OSError:
        raise PlanError(_UNAVAILABLE) from None
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


@asynccontextmanager
async def _locked(path: Path) -> AsyncIterator[None]:
    """Use a bounded OS lock across desktop processes. Reads of current state need no lock."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_folder(path)
        lock = AsyncFileLock(path.with_suffix(".lock"), mode=0o600, timeout=_LOCK_TIMEOUT,
                             run_in_executor=False, fallback_to_soft=False)
        async with lock:
            for temporary in path.parent.glob(f".{path.stem}-*"):
                with suppress(OSError):
                    temporary.unlink()
            yield
    except (OSError, LockTimeout):
        raise PlanError(_UNAVAILABLE) from None


def forget_for_reset() -> bool:
    """Remove local plan data under the refresh lock, including after interrupted reset.

    The reset worker runs off the event loop. It must also handle broken records without
    decoding them or making any network request. A lock file carries no identity.
    """
    path = _record_path()
    if not os.path.lexists(path.parent):
        return False
    if paths.own_folder(path.parent) is None:
        raise OSError("Cannot clear the ChatGPT account folder")
    if not (os.path.lexists(path) or any(path.parent.glob(f".{path.stem}-*"))):
        return False
    with FileLock(path.with_suffix(".lock"), mode=0o600, timeout=_LOCK_TIMEOUT,
                  fallback_to_soft=False):
        path.unlink(missing_ok=True)
        for temporary in path.parent.glob(f".{path.stem}-*"):
            temporary.unlink(missing_ok=True)
    return True


def _snapshot(path: Path) -> _Record | None:
    try:
        return _read(path)
    except PlanError:
        return None


def _access_digest(access: str) -> bytes:
    return hmac.digest(_REJECTION_KEY, access.encode("ascii"), "sha256")


def _remember_rejected(path: Path, account_id: str, access: str, revision: str | None) -> None:
    """Hold the one rejected credential if its durable record could not be cleared."""
    global _rejected
    digest = _access_digest(access)
    previous = _rejected
    if (previous is not None and previous.path == path and previous.account_id == account_id
            and previous.revision == revision and previous.access_digest == digest):
        return
    _rejected = _Rejected(path, account_id, digest, revision, _random_id())


def _rejection(path: Path, record: _Record) -> _Rejected | None:
    rejection = _rejected
    if (rejection is None or rejection.path != path or record.profile is None
            or record.session is None or rejection.account_id != record.profile.account().id
            or rejection.revision not in (None, record.revision)):
        return None
    digest = _access_digest(record.session.access)
    return rejection if hmac.compare_digest(rejection.access_digest, digest) else None


def current() -> Account | None:
    path = _record_path()
    if path in _signing_out:
        return None
    record = _snapshot(path)
    if record and record.profile and record.session and _rejection(path, record) is None:
        return record.profile.account()
    return None


def connected(account_id: str) -> bool:
    account = current()
    return bool(account and _string(account_id, _ACCOUNT_ID) and account.id == account_id)


def has_registration() -> bool:
    record = _snapshot(_record_path())
    return record is not None and record.profile is not None


def pending() -> bool:
    return _record_path() in _attempts


def generation() -> str:
    """Local comparison value for a UI action rendered against a particular account state."""
    path = _record_path()
    attempt = _attempts.get(path)
    if attempt is not None:
        # The comparison value must not reveal the OAuth state or any credential.
        return hashlib.sha256(attempt.state.encode("ascii")).hexdigest()
    record = _snapshot(path)
    if record is None:
        return ""
    rejection = _rejection(path, record)
    return rejection.stamp if rejection is not None else record.revision


def last_error() -> str | None:
    outcome = _last_failure
    return outcome[1] if outcome and outcome[0] == _record_path() else None


def _set_error(path: Path, error: str | None) -> None:
    global _last_failure
    if error is not None:
        _last_failure = (path, error)
    elif _last_failure is not None and _last_failure[0] == path:
        _last_failure = None


def _retire(path: Path, attempt: _Attempt, error: str | None = None) -> None:
    if _attempts.get(path) is attempt:
        del _attempts[path]
        _set_error(path, error)
    if attempt.timer is not None:
        attempt.timer.cancel()
    if attempt.server is not None:
        attempt.server.close()


def _pending_retry(path: Path, record: _Record, new_account: bool) -> _Retry | None:
    global _retry
    saved = _retry
    if saved is None or saved.path != path:
        return None
    if (saved.revision == record.revision and saved.deadline > monotonic()
            and saved.new_account == new_account):
        return saved
    _retry = None
    return None


async def start(*, new_account: bool = False) -> str | None:
    """Start one bounded sign-in. Only this attempt can install the returned revision."""
    global _retry
    path = _record_path()
    if path in _attempts or path in _signing_out:
        return
    attempt = None
    try:
        async with _locked(path):
            if path in _attempts or path in _signing_out:
                return
            record = _read(path)
            if record and record.session and _rejection(path, record) is None:
                if new_account:
                    raise PlanError(_INACTIVE_ACCOUNT)
                return
            if record is None:
                record = _Record(f"urn:uuid:{uuid4()}", _random_id())
                _write(path, record)
            profile = None if new_account else record.profile
            retry = _pending_retry(path, record, new_account)
            client_id = profile.client_id if profile else _DYNAMIC_CLIENT
            if retry and not profile:
                client_id = retry.client_id
            attempt = _Attempt(record, profile, client_id, new_account,
                               _random_id(), _random_id(), _random_id(), _random_id())
            _set_error(path, None)
            _attempts[path] = attempt

        async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await _receive(path, attempt, reader, writer)

        async with asyncio.timeout(_IO_TIMEOUT):
            attempt.server = await asyncio.start_server(
                receive, _HOST, 0, limit=_MAX_HEADER, backlog=_MAX_CONNECTIONS,
            )
            if _attempts.get(path) is not attempt:
                attempt.server.close()
                return
            port = attempt.server.sockets[0].getsockname()[1]
            attempt.redirect = f"http://{_HOST}:{port}{_CALLBACK}"
            attempt.timer = asyncio.get_running_loop().call_later(
                _WAIT, _retire, path, attempt, _TIMED_OUT,
            )
            if not await asyncio.to_thread(webbrowser.open, _authorize_url(attempt)):
                raise PlanError(_BROWSER_FAILED)
            # A failed launch has used no registration. A fast callback may
            # already have replaced it with a new retry for the next attempt.
            if _retry is retry:
                _retry = None
            return attempt.success_revision
    except (OSError, TimeoutError, webbrowser.Error):
        if attempt is not None:
            _retire(path, attempt, _BROWSER_FAILED)
        raise PlanError(_BROWSER_FAILED) from None
    except PlanError as error:
        if attempt is not None:
            _retire(path, attempt, str(error))
        raise
    except asyncio.CancelledError:
        if attempt is not None:
            _retire(path, attempt)
        raise


def _authorize_url(attempt: _Attempt) -> str:
    challenge = hashlib.sha256(attempt.verifier.encode("ascii")).digest()
    query = {
        "client_id": attempt.client_id,
        "ext_agent_host_id": attempt.record.host,
        "response_type": "code",
        "redirect_uri": attempt.redirect,
        "scope": _SCOPE,
        "resource": _RESOURCE,
        "state": attempt.state,
        "nonce": attempt.nonce,
        "code_challenge_method": "S256",
        "code_challenge": base64.urlsafe_b64encode(challenge).rstrip(b"=").decode("ascii"),
    }
    if attempt.client_id == _DYNAMIC_CLIENT:
        query["agent_name_hint"] = "Kestrel"
    elif attempt.profile and attempt.profile.needs_consent:
        # Only a deliberate retry of a verified identity-only grant. Ordinary
        # returning logins, sign-out and a new account use the provider default.
        query["prompt"] = "consent"
    return f"{_AUTHORIZE}?{urlencode(query)}"


async def cancel() -> None:
    global _retry
    path = _record_path()
    attempt = _attempts.get(path)
    if attempt is not None:
        _retire(path, attempt)
    if _retry is not None and _retry.path == path:
        _retry = None


def _callback_query(raw: bytes, redirect: str) -> dict[str, str]:
    if len(raw) > _MAX_HEADER:
        return {}
    request, *headers = raw.decode("ascii").split("\r\n")
    method, target, version = request.split(" ")
    host = redirect.removeprefix("http://").removesuffix(_CALLBACK)
    if method != "GET" or version not in ("HTTP/1.0", "HTTP/1.1"):
        return {}
    seen_hosts = [line.split(":", 1)[1].strip() for line in headers
                  if line.lower().startswith("host:")]
    route, separator, query = target.partition("?")
    if seen_hosts != [host] or route != _CALLBACK or not separator:
        return {}
    if "#" in query or re.search(r"%(?![0-9A-Fa-f]{2})", query):
        return {}
    fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=8,
                      errors="strict")
    if fields.keys() - _CALLBACK_FIELDS:
        return {}
    if any(len(values) != 1 or not _string(values[0].replace(" ", "+"), _CODE)
           for values in fields.values()):
        return {}
    parameters = {key: values[0] for key, values in fields.items()}
    # The documented callback can omit iss. When sent, RFC 9207 requires an exact match.
    if parameters.get("iss", _ISSUER) != _ISSUER:
        return {}
    return parameters


async def _receive(path: Path, attempt: _Attempt, reader: asyncio.StreamReader,
                   writer: asyncio.StreamWriter) -> None:
    if attempt.clients >= _MAX_CONNECTIONS:
        writer.close()
        return
    attempt.clients += 1
    try:
        try:
            async with asyncio.timeout(_READ_TIMEOUT):
                body = await reader.readuntil(b"\r\n\r\n")
                query = _callback_query(body, attempt.redirect)
        except (TimeoutError, UnicodeError, ValueError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            query = {}
        state = query.get("state")
        valid = (_attempts.get(path) is attempt and not attempt.claimed
                 and _string(state, _RANDOM_ID) and hmac.compare_digest(state, attempt.state))
        success = False
        failure = _Failure.STATE if query else _Failure.REQUEST
        if valid:
            attempt.claimed = True
            # Only arrival is subject to the browser deadline. Token and
            # identity requests and the record lock have their own bounds.
            if attempt.timer is not None:
                attempt.timer.cancel()
            if attempt.server is not None:
                attempt.server.close()
            try:
                success = await _finish(path, attempt, query)
            except PlanError:
                success = False
            finally:
                from kestrel.llm import chatgpt_plan

                reason = (chatgpt_plan.PERMISSION if attempt.failure is _Failure.PERMISSIONS
                          else _SIGNIN_FAILED)
                _retire(path, attempt, None if success else reason)
            failure = attempt.failure
        status = b"200 OK" if success else b"400 Bad Request"
        text = b"ChatGPT sign-in finished. Return to Kestrel." if success else (
            b"ChatGPT sign-in was not completed. Return to Kestrel. (" + failure.value + b")"
        )
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: text/plain; charset=utf-8\r\n"
                     b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
                     b"Connection: close\r\n\r\n" + text)
        async with asyncio.timeout(_READ_TIMEOUT):
            await writer.drain()
    except (OSError, TimeoutError):
        return
    finally:
        attempt.clients -= 1
        writer.close()


async def _finish(path: Path, attempt: _Attempt, query: dict[str, str]) -> bool:
    global _rejected, _retry
    client_id = query.get("client_id", attempt.client_id)
    code = query.get("code")
    if "error" in query:
        attempt.failure = _Failure.DECLINED
        return False
    if not _issued_client(client_id) or not _string(code, _CODE):
        return False
    if attempt.client_id != _DYNAMIC_CLIENT and client_id != attempt.client_id:
        return False
    attempt.failure = _Failure.EXCHANGE
    try:
        data = await _request(egress.CHATGPT_TOKEN_URL, {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "code_verifier": attempt.verifier,
            "redirect_uri": attempt.redirect,
            "resource": _RESOURCE,
        })
    except _GrantExpired:
        attempt.failure = _Failure.GRANT
        # Keep only the issued client ID, briefly, for a new user-initiated browser attempt.
        if attempt.profile is None and _attempts.get(path) is attempt:
            _retry = _Retry(path, attempt.record.revision, client_id,
                            attempt.new_account, monotonic() + _WAIT)
        return False
    grants = _grants(data.get("scope"))
    attempt.failure = _Failure.PERMISSIONS
    session = None
    if _REQUIRED_SCOPES <= grants:
        attempt.failure = _Failure.SESSION
        session = _session(data)
        id_token = session.id_token
    elif "openid" in grants and "chatgpt.tokens.use.direct" not in grants:
        # A verified registration can be reused on the next explicit login.
        # No credential or email is saved for an identity-only grant.
        id_token = data.get("id_token")
        if not _id_token(id_token):
            return False
    else:
        return False
    attempt.failure = _Failure.IDENTITY
    profile = await _identity(id_token, client_id, nonce=attempt.nonce)
    if session is None:
        profile = replace(profile, label=_FALLBACK_LABEL, needs_consent=True)
    if attempt.profile and profile.subject != attempt.profile.subject:
        attempt.failure = _Failure.ACCOUNT
        return False
    attempt.failure = _Failure.STORAGE
    async with _locked(path):
        stored = _read(path)
        if (_attempts.get(path) is not attempt or path in _signing_out or stored is None
                or stored.revision != attempt.record.revision):
            attempt.failure = _Failure.SUPERSEDED
            return False
        _write(path, replace(stored, revision=attempt.success_revision,
                             profile=profile, session=session))
        if _rejected is not None and _rejected.path == path:
            _rejected = None
    if session is None:
        attempt.failure = _Failure.PERMISSIONS
        return False
    return True


async def _http(url: str, form: dict[str, str] | None = None) -> httpx.Response:
    async with asyncio.timeout(_IO_TIMEOUT):
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            if form is None:
                response = await egress.send(client, url, purpose="key_check", method="GET")
            else:
                response = await egress.send(client, url, purpose="key_check", form=form)
    # OAuth error replies reach _request's explicit grant-error switch. Only _revoke
    # retries server errors. Neither caller treats these statuses as successful.
    if response.status_code in (400, 401) or 500 <= response.status_code < 600:
        return response
    return response.raise_for_status()


async def _request(url: str, form: dict[str, str] | None = None) -> dict:
    try:
        response = await _http(url, form)
        status = response.status_code
        refresh = form is not None and form.get("grant_type") == "refresh_token"
        grant_error = status == 400 or (refresh and status == 401)
        if (status != 200 and not grant_error) or len(response.content) > _MAX_RECORD:
            raise PlanError(_SIGNIN_FAILED)
        data = response.json()
        if not isinstance(data, dict):
            raise PlanError(_SIGNIN_FAILED)
        if grant_error:
            error = data.get("error")
            code = error.get("code") if refresh and isinstance(error, dict) else error
            if (refresh and isinstance(code, str) and code in _UNUSABLE_REFRESH
                    or not refresh and code == "invalid_grant"):
                raise _GrantExpired(_RECONNECT)
            raise PlanError(_SIGNIN_FAILED)
        return data
    except (httpx.HTTPError, TimeoutError, ValueError, RecursionError, egress.NoPurpose):
        raise PlanError(_SIGNIN_FAILED) from None


def _session(data: dict, old: _Session | None = None) -> _Session:
    access, refresh = data.get("access_token"), data.get("refresh_token")
    id_token = data.get("id_token", old.id_token if old else None)
    lifetime = data.get("expires_in")
    scopes = data.get("scope", old.scopes if old else None)
    token_type = data.get("token_type")
    # OAuth 2.0 treats the token type as case-insensitive (RFC 6749 §5.1).
    if not (_string(access, _TOKEN) and _string(refresh, _TOKEN) and _id_token(id_token)
            and _scopes(scopes) and type(lifetime) is int and 0 < lifetime <= _MAX_EXPIRY
            and isinstance(token_type, str) and token_type.lower() == "bearer"):
        raise PlanError(_SIGNIN_FAILED)
    return _Session(access, refresh, id_token, int(_clock()) + lifetime, scopes)


async def _identity(id_token: str, client_id: str, *, nonce: str | None = None) -> _Profile:
    try:
        header = jwt.get_unverified_header(id_token)
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not _string(kid, _OPAQUE):
            raise PlanError(_SIGNIN_FAILED)
        keys = (await _request(egress.CHATGPT_JWKS_URL)).get("keys")
        if not isinstance(keys, list):
            raise PlanError(_SIGNIN_FAILED)
        matches = [key for key in keys if isinstance(key, dict) and key.get("kid") == kid
                   and key.get("kty") == "RSA" and key.get("alg", "RS256") == "RS256"
                   and key.get("use", "sig") == "sig"]
        if len(matches) != 1:
            raise PlanError(_SIGNIN_FAILED)
        key = jwt.PyJWK.from_dict(matches[0], algorithm="RS256").key
        required = ["iss", "aud", "exp", "sub"]
        if nonce is not None:
            required.append("nonce")
        claims = jwt.decode(id_token, key, algorithms=["RS256"], issuer=_ISSUER,
                            audience=client_id, options={"require": required})
        subject, claim_nonce = claims["sub"], claims.get("nonce")
        audiences, authorized_party = claims["aud"], claims.get("azp")
        if authorized_party is not None and authorized_party != client_id:
            raise PlanError(_SIGNIN_FAILED)
        if isinstance(audiences, list) and len(audiences) > 1 and authorized_party != client_id:
            raise PlanError(_SIGNIN_FAILED)
        if not _string(subject, _OPAQUE):
            raise PlanError(_SIGNIN_FAILED)
        if nonce is not None and (not _string(claim_nonce, _RANDOM_ID)
                                  or not hmac.compare_digest(nonce, claim_nonce)):
            raise PlanError(_SIGNIN_FAILED)
        email = claims.get("email")
        label = email if _string(email, _EMAIL) else _FALLBACK_LABEL
        return _Profile(client_id, subject, label)
    except (jwt.PyJWTError, TypeError, ValueError, OverflowError, RecursionError):
        raise PlanError(_SIGNIN_FAILED) from None


def _check_account(
    path: Path, record: _Record | None, account_id: str,
) -> tuple[_Record, _Profile, _Session]:
    if (path in _signing_out or record is None or record.profile is None or record.session is None
            or not _string(account_id, _ACCOUNT_ID) or record.profile.account().id != account_id
            or _rejection(path, record) is not None):
        raise PlanError(_RECONNECT)
    return record, record.profile, record.session


async def invalidate_access(account_id: str, authorization: str) -> None:
    """Clear the rejected session only if it still owns this exact Authorization header."""
    prefix = "Bearer "
    if (not _string(account_id, _ACCOUNT_ID) or not isinstance(authorization, str)
            or not authorization.startswith(prefix)
            or not _TOKEN.fullmatch(authorization, len(prefix))):
        return
    path = _record_path()
    if path in _signing_out or not await asyncio.to_thread(os.path.lexists, path):
        return
    access = authorization[len(prefix):]
    try:
        async with _locked(path):
            stored = _read(path)
            if path not in _signing_out and _matches_access(stored, account_id, access):
                _write(path, replace(stored, revision=_random_id(), session=None))
    except PlanError:
        stored = _snapshot(path)
        if _matches_access(stored, account_id, access):
            _remember_rejected(path, account_id, access, stored.revision)
        elif stored is None and _rejected is None:
            # When storage is unreadable, the exact token can still be refused if it reappears.
            _remember_rejected(path, account_id, access, None)
        raise


def _matches_access(record: _Record | None, account_id: str, access: str) -> TypeGuard[_Record]:
    return bool(record and record.profile and record.session
                and record.profile.account().id == account_id
                and hmac.compare_digest(record.session.access, access))


async def access_token(account_id: str) -> str:
    """Read the current account only. Refresh serializes across processes and rotates together."""
    path = _record_path()
    _, _, session = _check_account(path, _read(path), account_id)
    if session.expires > _clock() + _REFRESH_MARGIN:
        return session.access
    async with _locked(path):
        record, profile, old = _check_account(path, _read(path), account_id)
        if old.expires > _clock() + _REFRESH_MARGIN:
            return old.access
        # A caller can stop waiting while OpenAI rotates the refresh token. Keep the lock until
        # the bounded exchange has saved the replacement or reported a failure.
        renewal = asyncio.create_task(_refresh(path, record, profile, old))
        try:
            session = await asyncio.shield(renewal)
        except asyncio.CancelledError:
            with suppress(PlanError):
                await renewal
            raise
        # A local sign-out may have begun while refresh was on the wire. Give sign-out the
        # rotated token to revoke, but do not return credentials to its competing caller.
        _check_account(path, replace(record, session=session), account_id)
        return session.access


async def _refresh(path: Path, record: _Record, profile: _Profile, old: _Session) -> _Session:
    try:
        data = await _request(egress.CHATGPT_TOKEN_URL, {
            "grant_type": "refresh_token",
            "client_id": profile.client_id,
            "refresh_token": old.refresh,
            "resource": _RESOURCE,
        })
        session = _session(data, old)
        if session.id_token != old.id_token:
            identity = await _identity(session.id_token, profile.client_id)
            if identity.subject != profile.subject:
                raise PlanError(_RENEW_FAILED)
    except _GrantExpired:
        try:
            _write(path, replace(record, revision=_random_id(), session=None))
        except PlanError:
            _remember_rejected(path, profile.account().id, old.access, record.revision)
            raise
        raise PlanError(_RECONNECT) from None
    except PlanError:
        raise PlanError(_RENEW_FAILED) from None
    _write(path, replace(record, session=session))
    return session


async def _revoke(profile: _Profile, session: _Session) -> None:
    form = {"token": session.refresh, "token_type_hint": "refresh_token",
            "client_id": profile.client_id}
    for attempt in range(2):
        try:
            response = await _http(egress.CHATGPT_REVOKE_URL, form)
        except (httpx.TransportError, TimeoutError):
            pass
        except (httpx.HTTPError, egress.NoPurpose):
            break
        else:
            if response.status_code == 200:
                return
            if not 500 <= response.status_code < 600:
                break
        if attempt == 0:
            await asyncio.sleep(0.25)
    raise PlanError(_UNCONFIRMED)


async def sign_out() -> None:
    """Make local credentials unusable immediately, then attempt bounded remote revocation."""
    path = _record_path()
    if path in _signing_out:
        return
    _signing_out.add(path)
    try:
        await cancel()
        _set_error(path, None)
        if not await asyncio.to_thread(os.path.lexists, path):
            return
        async with _locked(path):
            record = _read(path)
            if record is None:
                return
            _write(path, replace(record, revision=_random_id(), session=None))
            if record.profile and record.session:
                await _revoke(record.profile, record.session)
    finally:
        _signing_out.discard(path)
