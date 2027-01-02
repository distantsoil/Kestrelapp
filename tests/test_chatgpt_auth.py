"""Synthetic SIWC protocol and local state tests. No browser or remote requests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import stat
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from kestrel.llm import chatgpt_auth as auth
from kestrel.llm import egress

_CLIENT = "oaiapp_fixture"
_SUBJECT = "user-fixture"
_LABEL = "example@example.test"
_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
_TERMINAL_REFRESH_CODES = (
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
)
_CODE = "synthetic-test-code"
_ISSUER = "https://auth.openai.com"
_TOKEN_ENDPOINT = f"{_ISSUER}/api/accounts/oauth/token"
_REVOKE_ENDPOINT = f"{_ISSUER}/api/accounts/oauth/revoke"
_JWKS_ENDPOINT = f"{_ISSUER}/.well-known/jwks.json"


@pytest.fixture(scope="module")
def signing_keys():
    return tuple(rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))


@dataclass
class _Provider:
    keys: tuple
    authorization: list[dict[str, list[str]]] = field(default_factory=list)
    requests: list[tuple[str, str, dict]] = field(default_factory=list)
    claim_patch: dict = field(default_factory=dict)
    response_patch: dict = field(default_factory=dict)
    second_key: bool = False
    form_status: int = 200
    form_error: str | dict | None = "invalid_grant"
    revoke_status: int = 200
    renew_calls: int = 0
    renew_token_type: str = "Bearer"
    sign_in_started: asyncio.Event = field(default_factory=asyncio.Event)
    sign_in_release: asyncio.Event | None = None
    issued_client: str = _CLIENT
    renew_started: asyncio.Event = field(default_factory=asyncio.Event)
    renew_release: asyncio.Event | None = None

    def browser(self, url):
        self.authorization.append(parse_qs(urlsplit(url).query))
        return True

    async def serve(self, request):
        url = str(request.url)
        form = parse_qs(request.content.decode("ascii"))
        self.requests.append((request.method, url, form))
        if url == _JWKS_ENDPOINT:
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.keys[0].public_key()))
            return httpx.Response(200, json={"keys": [dict(jwk, kid="fixture", alg="RS256")]})
        if url == _REVOKE_ENDPOINT:
            return httpx.Response(self.revoke_status)
        if url != _TOKEN_ENDPOINT:
            pytest.fail("Unexpected outbound destination")
        if self.form_status != 200:
            if self.form_error is None:
                return httpx.Response(self.form_status, content=b"synthetic gateway failure")
            return httpx.Response(self.form_status, json={"error": self.form_error})
        if form["grant_type"] == ["refresh_token"]:
            self.renew_calls += 1
            self.renew_started.set()
            if self.renew_release is not None:
                await self.renew_release.wait()
            return httpx.Response(200, json={
                "access_token": f"access-{self.renew_calls}",
                "refresh_token": f"refresh-{self.renew_calls}",
                "token_type": self.renew_token_type,
                "expires_in": 3600,
            })
        claims = {
            "iss": _ISSUER,
            "aud": self.issued_client,
            "sub": _SUBJECT,
            "nonce": self.authorization[-1]["nonce"][0],
            "email": _LABEL,
            "exp": 4_102_444_800,  # 2100-01-01 UTC, outside the test chronology.
        }
        claims.update(self.claim_patch)
        self.sign_in_started.set()
        if self.sign_in_release is not None:
            await self.sign_in_release.wait()
        id_token = jwt.encode(claims, self.keys[int(self.second_key)], algorithm="RS256",
                              headers={"kid": "fixture"})
        body = {
            "access_token": "access-original",
            "refresh_token": "refresh-original",
            "id_token": id_token,
            "token_type": "Bearer",
            "scope": _SCOPE,
            "expires_in": 3600,
        }
        body.update(self.response_patch)
        return httpx.Response(200, json=body)


@pytest.fixture
def provider(monkeypatch, tmp_path, signing_keys):
    monkeypatch.setenv("KESTREL_DATA_HOME", str(tmp_path / "isolated"))
    monkeypatch.setattr(auth, "_rejected", None)
    fake = _Provider(signing_keys)
    monkeypatch.setattr(auth.webbrowser, "open", fake.browser)
    real_client = httpx.AsyncClient

    def make_client(*, trust_env, follow_redirects):
        return real_client(trust_env=trust_env, follow_redirects=follow_redirects,
                           transport=httpx.MockTransport(fake.serve))

    monkeypatch.setattr(auth.httpx, "AsyncClient", make_client)
    return fake


def _callback(authorization, **changes):
    params = {"code": _CODE, "state": authorization["state"][0], "client_id": _CLIENT}
    params.update(changes)
    return urlencode(params)


async def _request_callback(authorization, query, *, route="/auth/callback", host=None):
    uri = urlsplit(authorization["redirect_uri"][0])
    reader, writer = await asyncio.open_connection(uri.hostname, uri.port)
    try:
        destination = host if host is not None else uri.netloc
        writer.write(f"GET {route}?{query} HTTP/1.1\r\nHost: {destination}\r\n\r\n"
                     .encode("ascii"))
        await writer.drain()
        return await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()


async def _sign_in(provider, *, new_account=False):
    await auth.start(new_account=new_account)
    authorization = provider.authorization[-1]
    return await _request_callback(authorization, _callback(authorization,
                                                           client_id=provider.issued_client))


@pytest.mark.asyncio
@pytest.mark.parametrize("issuer_field", [{}, {"iss": _ISSUER}], ids=["omitted", "present"])
async def test_signed_identity_and_pkce_are_bound_to_the_request(
    provider, tmp_path, monkeypatch, issuer_field,
):
    completed_revision = await auth.start()
    generation_before = auth.generation()
    await auth.start()
    assert len(provider.authorization) == 1
    authorization = provider.authorization[0]
    assert authorization["client_id"] == ["dynamic_agent_client"]
    assert authorization["scope"] == [_SCOPE]
    assert authorization["agent_name_hint"] == ["Kestrel"]
    assert auth.current() is None

    result = await _request_callback(authorization, _callback(authorization, **issuer_field))
    assert result.startswith(b"HTTP/1.1 200 OK")
    assert _CODE.encode() not in result
    assert b"Referrer-Policy: no-referrer" in result
    assert auth.pending() is False
    assert generation_before != auth.generation()
    assert completed_revision == auth.generation()
    assert [item[:2] for item in provider.requests] == [
        ("POST", _TOKEN_ENDPOINT), ("GET", _JWKS_ENDPOINT),
    ]
    form = provider.requests[0][2]
    challenge = hashlib.sha256(form["code_verifier"][0].encode("ascii")).digest()
    assert form == {
        "grant_type": ["authorization_code"], "code": [_CODE], "client_id": [_CLIENT],
        "code_verifier": form["code_verifier"],
        "redirect_uri": authorization["redirect_uri"], "resource": ["https://api.openai.com/v1"],
    }
    assert authorization["code_challenge_method"] == ["S256"]
    assert authorization["code_challenge"] == [base64.urlsafe_b64encode(challenge)
                                                .rstrip(b"=").decode("ascii")]
    account_id = hashlib.sha256(f"{_CLIENT}\0{_SUBJECT}".encode()).hexdigest()[:24]
    assert auth.current() == auth.Account(account_id, _LABEL)
    assert await auth.access_token(account_id) == "access-original"
    assert auth.connected(account_id)
    assert auth.connected("0" * 24) is False
    with pytest.raises(auth.PlanError, match="Sign in to ChatGPT"):
        await auth.access_token("0" * 24)
    posix_mode = stat.S_IMODE(auth._record_path().stat().st_mode) if os.name != "nt" else None
    assert posix_mode == (None if os.name == "nt" else stat.S_IRUSR | stat.S_IWUSR)
    with monkeypatch.context() as other:
        empty = tmp_path / "different"
        other.setenv("KESTREL_DATA_HOME", str(empty))
        assert (auth.current(), auth.pending(), auth.generation(), auth.last_error()) == (
            None, False, "", None,
        )
        assert not empty.exists()
    assert auth.connected(account_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["state", "missing_state", "path", "host", "duplicate", "unicode",
                                  "empty_code", "newline", "encoding", "oversize"])
async def test_bad_loopback_requests_do_not_use_the_code(provider, case):
    await auth.start()
    original = provider.authorization[0]
    query = _callback(original)
    route, host = "/auth/callback", None
    if case == "state":
        query = _callback(original, state="A" * 43)
    elif case == "missing_state":
        query = urlencode({"code": _CODE, "client_id": _CLIENT})
    elif case == "path":
        route = "/callback"
    elif case == "host":
        host = "example.test"
    elif case == "duplicate":
        query += f"&state={original['state'][0]}"
    elif case == "unicode":
        query = _callback(original, code="☃")
    elif case == "empty_code":
        query = _callback(original, code="")
    elif case == "newline":
        query = _callback(original, code="synthetic\ntest")
    elif case == "encoding":
        query = query.replace(_CODE, "%XX")
    else:
        query = _callback(original, code="a" * auth._MAX_HEADER)
    try:
        result = await _request_callback(original, query, route=route, host=host)
        assert result.startswith(b"HTTP/1.1 400 Bad Request")
        assert _CODE.encode() not in result
        assert provider.requests == []
        assert auth.pending() is True
    finally:
        await auth.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("issuers", [
    ["https://issuer.example"], [f"{_ISSUER}/"], [_ISSUER, _ISSUER], [""],
], ids=["different", "trailing-slash", "duplicate", "empty"])
async def test_invalid_callback_issuer_leaves_the_attempt_unused(provider, issuers):
    await auth.start()
    authorization = provider.authorization[-1]
    revision = auth.generation()
    query = _callback(authorization) + "&" + urlencode({"iss": issuers}, doseq=True)
    try:
        result = await _request_callback(authorization, query)
        assert result.startswith(b"HTTP/1.1 400 Bad Request") and b"(CG-01)" in result
        assert provider.requests == []
        assert auth.pending() and auth.generation() == revision
        assert auth.current() is None and not auth.has_registration()
    finally:
        await auth.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["access_denied", "missing_client", "dynamic_client"])
async def test_rejected_callback_consumes_the_attempt_without_exchanging(provider, problem):
    await auth.start()
    original = provider.authorization[0]
    fields = {"state": original["state"][0]}
    if problem == "access_denied":
        fields.update(error="access_denied", code=_CODE, client_id=_CLIENT)
    else:
        fields["code"] = _CODE
        if problem == "dynamic_client":
            fields["client_id"] = "dynamic_agent_client"
    result = await _request_callback(original, urlencode(fields))
    assert result.startswith(b"HTTP/1.1 400 Bad Request")
    assert provider.requests == []
    assert auth.pending() is False
    assert auth.last_error() == "ChatGPT sign-in could not be completed. Try again."


@pytest.mark.asyncio
async def test_invalid_code_retries_with_issued_registration_and_fresh_state(provider):
    provider.form_status = 400
    result = await _sign_in(provider)
    assert result.startswith(b"HTTP/1.1 400 Bad Request")
    assert auth.current() is None
    assert auth.has_registration() is False
    assert auth.pending() is False
    provider.form_status = 200
    await auth.start()
    first, retry = provider.authorization
    assert retry["client_id"] == [_CLIENT]
    assert retry["state"] != first["state"]
    query = urlencode({"code": "synthetic-replacement-code", "state": retry["state"][0]})
    result = await _request_callback(retry, query)
    assert result.startswith(b"HTTP/1.1 200 OK")
    assert auth.has_registration()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error"), [
    (400, "invalid_refresh_token"),
    (400, "token_expired"),
    (400, "refresh_token_expired"),
    (400, "refresh_token_invalidated"),
    (400, "refresh_token_reused"),
    (400, {"code": "invalid_grant"}),
    (401, "invalid_grant"),
])
async def test_code_exchange_does_not_use_refresh_recovery(provider, status, error):
    provider.form_status = status
    provider.form_error = error
    result = await _sign_in(provider)
    assert result.startswith(b"HTTP/1.1 400 Bad Request")
    assert auth.current() is None
    assert auth.has_registration() is False
    assert auth.pending() is False
    assert len(provider.authorization) == 1
    await auth.start()
    try:
        assert provider.authorization[-1]["client_id"] == ["dynamic_agent_client"]
    finally:
        await auth.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["nonce", "issuer", "audience", "authorized_party", "expiry",
                                    "subject", "signature", "scope", "redirect"])
async def test_only_signed_current_identity_with_granted_plan_scope_connects(provider, problem):
    if problem == "signature":
        provider.second_key = True
    elif problem == "scope":
        provider.response_patch["scope"] = _SCOPE.removesuffix(" chatgpt.tokens.use.direct")
    elif problem == "redirect":
        provider.form_status = 302
    else:
        name, value = {
            "nonce": ("nonce", "A" * 43), "issuer": ("iss", "https://example.test"),
            "audience": ("aud", "oaiapp_other"), "expiry": ("exp", 1), "subject": ("sub", ""),
            "authorized_party": ("azp", "oaiapp_other"),
        }[problem]
        provider.claim_patch[name] = value
    result = await _sign_in(provider)
    assert result.startswith(b"HTTP/1.1 400 Bad Request")
    assert auth.current() is None
    assert auth.pending() is False


@pytest.mark.asyncio
async def test_cancelled_attempt_cannot_complete_against_the_new_listener(provider):
    await auth.start()
    first = provider.authorization[0]
    await auth.cancel()
    assert auth.pending() is False
    await auth.start()
    second = provider.authorization[1]
    try:
        result = await _request_callback(second, _callback(first))
        assert result.startswith(b"HTTP/1.1 400 Bad Request")
        assert provider.requests == []
        assert first["ext_agent_host_id"] == second["ext_agent_host_id"]
        assert first["state"] != second["state"]
    finally:
        await auth.cancel()


@pytest.mark.asyncio
async def test_cancelled_exchange_cannot_activate_using_late_signed_tokens(provider):
    provider.sign_in_release = asyncio.Event()
    await auth.start()
    first = provider.authorization[0]
    callback = asyncio.create_task(_request_callback(first, _callback(first)))
    await provider.sign_in_started.wait()
    try:
        await auth.cancel()
        await auth.start()
        provider.sign_in_release.set()
        result = await callback
        assert result.startswith(b"HTTP/1.1 400 Bad Request")
        assert auth.current() is None
        assert auth.pending() is True
    finally:
        await auth.cancel()
        if not callback.done():
            callback.cancel()
            with pytest.raises(asyncio.CancelledError):
                await callback


@pytest.mark.asyncio
async def test_expiry_closes_the_listener_and_keeps_read_paths_local(provider, monkeypatch):
    monkeypatch.setattr(auth, "_WAIT", 0)
    await auth.start()
    await asyncio.sleep(0)
    assert auth.pending() is False
    assert auth.last_error() == "ChatGPT sign-in expired. Start again."
    assert provider.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("sign_in_type", "refresh_type"), [
    ("Bearer", "Bearer"),
    ("bearer", "Bearer"),
    ("Bearer", "bEaReR"),
])
async def test_refresh_uses_rotated_token_and_signout_reuses_registration(
    provider, monkeypatch, sign_in_type, refresh_type,
):
    provider.response_patch["token_type"] = sign_in_type
    provider.renew_token_type = refresh_type
    assert b"200 OK" in await _sign_in(provider)
    account = auth.current()
    original_time = auth._clock()
    monkeypatch.setattr(auth, "_clock", lambda: original_time + 3500)
    tokens = await asyncio.gather(auth.access_token(account.id), auth.access_token(account.id))
    assert tokens == ["access-1", "access-1"]
    assert provider.renew_calls == 1
    assert provider.requests[-1] == ("POST", _TOKEN_ENDPOINT, {
        "grant_type": ["refresh_token"], "client_id": [_CLIENT],
        "refresh_token": ["refresh-original"], "resource": ["https://api.openai.com/v1"],
    })
    await auth.sign_out()
    await auth.sign_out()
    assert [row for row in provider.requests if row[1] == _REVOKE_ENDPOINT] == [
        ("POST", _REVOKE_ENDPOINT, {
            "token": ["refresh-1"], "token_type_hint": ["refresh_token"], "client_id": [_CLIENT],
        }),
    ]
    assert auth.current() is None
    assert b"refresh-1" not in auth._record_path().read_bytes()
    with pytest.raises(auth.PlanError, match="Sign in to ChatGPT"):
        await auth.access_token(account.id)
    await auth.start()
    reauth = provider.authorization[-1]
    query = urlencode({"code": _CODE, "state": reauth["state"][0]})
    result = await _request_callback(reauth, query)
    assert result.startswith(b"HTTP/1.1 200 OK")
    assert reauth["client_id"] == [_CLIENT]
    assert "agent_name_hint" not in reauth
    assert auth.current() == account
    assert auth.has_registration()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401])
@pytest.mark.parametrize("shape", ["string", "nested"])
@pytest.mark.parametrize("code", _TERMINAL_REFRESH_CODES)
async def test_documented_refresh_rejection_clears_session_and_reuses_registration(
    provider, monkeypatch, status, shape, code,
):
    await _sign_in(provider)
    account = auth.current()
    original = auth._clock()
    monkeypatch.setattr(auth, "_clock", lambda: original + 3601)
    provider.form_status = status
    provider.form_error = code if shape == "string" else {"code": code}
    active_generation = auth.generation()
    with pytest.raises(auth.PlanError, match="Sign in to ChatGPT"):
        await auth.access_token(account.id)
    assert auth.current() is None
    assert auth.has_registration()
    assert auth.generation() != active_generation
    assert len(provider.authorization) == 1
    await auth.start()
    try:
        assert provider.authorization[-1]["client_id"] == [_CLIENT]
    finally:
        await auth.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error"), [
    (400, "invalid_client"),
    (401, "invalid_client"),
    (401, None),
    (429, "invalid_grant"),
    (503, "invalid_grant"),
    (401, "Expired refresh token"),
    (400, {"code": "invalid_client"}),
    (401, {"code": ["token_expired"]}),
    (401, {"code": "refresh_token_invalidated\n"}),
    (401, {"message": "refresh_token_reused"}),
    (403, {"code": "refresh_token_expired"}),
    (500, {"code": "refresh_token_reused"}),
])
async def test_ambiguous_or_transient_refresh_denial_preserves_session(
    provider, monkeypatch, status, error,
):
    await _sign_in(provider)
    account = auth.current()
    original = auth._clock()
    monkeypatch.setattr(auth, "_clock", lambda: original + 3601)
    provider.form_status = status
    provider.form_error = error
    with pytest.raises(auth.PlanError, match="could not refresh the ChatGPT session"):
        await auth.access_token(account.id)
    assert auth.current() == account
    assert auth.has_registration()


@pytest.mark.asyncio
async def test_stale_access_rejection_cannot_clear_a_session_restored_after_refresh(
    provider, monkeypatch,
):
    await _sign_in(provider)
    account = auth.current()
    old_authorization = f"Bearer {await auth.access_token(account.id)}"
    original = auth._clock()
    monkeypatch.setattr(auth, "_clock", lambda: original + 3601)
    provider.form_status = 401
    provider.form_error = {"code": "refresh_token_reused"}
    with pytest.raises(auth.PlanError, match="Sign in to ChatGPT"):
        await auth.access_token(account.id)

    provider.form_status = 200
    provider.response_patch["access_token"] = "access-replacement"
    restored = await _sign_in(provider)
    assert restored.startswith(b"HTTP/1.1 200 OK")
    new_generation = auth.generation()
    await auth.invalidate_access(account.id, old_authorization)
    assert auth.current() == account
    assert auth.generation() == new_generation
    assert await auth.access_token(account.id) == "access-replacement"


@pytest.mark.asyncio
async def test_rejected_current_access_clears_only_its_session(provider):
    await _sign_in(provider)
    account = auth.current()
    authorization = f"Bearer {await auth.access_token(account.id)}"
    original_revision = auth.generation()
    requests = list(provider.requests)

    await auth.invalidate_access(account.id, authorization)
    assert auth.current() is None
    assert auth.has_registration()
    assert auth.generation() != original_revision
    with pytest.raises(auth.PlanError, match="Sign in to ChatGPT"):
        await auth.access_token(account.id)
    cleared_revision = auth.generation()
    await auth.invalidate_access(account.id, authorization)
    assert auth.generation() == cleared_revision
    assert provider.requests == requests
    await auth.start()
    try:
        assert provider.authorization[-1]["client_id"] == [_CLIENT]
    finally:
        await auth.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", ["", "bearer access-original", "Bearer x\ny",
                                          "Bearer synthetic-other-token"])
async def test_unmatched_authorization_cannot_disconnect(provider, authorization):
    await _sign_in(provider)
    account = auth.current()
    revision = auth.generation()
    await auth.invalidate_access(account.id, authorization)
    assert auth.current() == account
    assert auth.generation() == revision


@pytest.mark.asyncio
async def test_late_rejected_access_waits_for_refresh_and_preserves_the_replacement(
    provider, monkeypatch,
):
    await _sign_in(provider)
    account = auth.current()
    old_authorization = f"Bearer {await auth.access_token(account.id)}"
    original = auth._clock()
    monkeypatch.setattr(auth, "_clock", lambda: original + 3601)
    provider.renew_release = asyncio.Event()
    refresh = asyncio.create_task(auth.access_token(account.id))
    await provider.renew_started.wait()
    rejected = asyncio.create_task(auth.invalidate_access(account.id, old_authorization))
    try:
        await asyncio.sleep(0)
        assert not rejected.done()
    finally:
        provider.renew_release.set()
        await asyncio.gather(refresh, rejected)
    assert await auth.access_token(account.id) == "access-1"
    assert auth.current() == account
    assert provider.renew_calls == 1


@pytest.mark.asyncio
async def test_late_rejected_access_cannot_disconnect_a_different_account(provider):
    await _sign_in(provider)
    previous = auth.current()
    authorization = f"Bearer {await auth.access_token(previous.id)}"
    await auth.sign_out()
    provider.issued_client = "oaiapp_replacement"
    await _sign_in(provider, new_account=True)
    current = auth.current()
    assert current != previous
    # Reuse the same synthetic token so only the account comparison can protect the new session.
    assert authorization == f"Bearer {await auth.access_token(current.id)}"
    await auth.invalidate_access(previous.id, authorization)
    assert auth.current() == current


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["access", "refresh", "lock"])
async def test_storage_error_holds_only_the_rejected_session_until_reauthorization(
    provider, monkeypatch, tmp_path, source,
):
    key = b"\x01" * 32
    monkeypatch.setattr(auth, "_REJECTION_KEY", key, raising=False)
    await _sign_in(provider)
    account = auth.current()
    authorization = f"Bearer {await auth.access_token(account.id)}"
    original_revision = auth.generation()

    def unavailable(*_args):
        raise auth.PlanError("ChatGPT sign-in could not access its local account record.")

    def lock_timeout(*_args, **_kwargs):
        raise auth.LockTimeout("synthetic")

    with monkeypatch.context() as fault:
        if source == "lock":
            fault.setattr(auth, "AsyncFileLock", lock_timeout)
        else:
            fault.setattr(auth, "_write", unavailable)
        if source == "refresh":
            original = auth._clock()
            fault.setattr(auth, "_clock", lambda: original + 3601)
            provider.form_status = 401
            with pytest.raises(auth.PlanError, match="could not access its local account record"):
                await auth.access_token(account.id)
        else:
            with pytest.raises(auth.PlanError, match="could not access its local account record"):
                await auth.invalidate_access(account.id, authorization)

    assert auth._rejected is not None
    access = authorization.removeprefix("Bearer ").encode("ascii")
    assert auth._rejected.access_digest == hmac.digest(key, access, "sha256")
    assert auth.current() is None
    assert not auth.connected(account.id)
    assert auth.has_registration()
    assert auth.generation() != original_revision
    with pytest.raises(auth.PlanError, match="Sign in to ChatGPT"):
        await auth.access_token(account.id)
    provider.form_status = 200
    with monkeypatch.context() as other:
        other.setenv("KESTREL_DATA_HOME", str(tmp_path / "other"))
        await _sign_in(provider)
        assert auth.current() == account
        assert f"Bearer {await auth.access_token(account.id)}" == authorization
    assert auth.current() is None
    provider.response_patch["access_token"] = "access-replacement"
    result = await _sign_in(provider)
    assert result.startswith(b"HTTP/1.1 200 OK")
    assert auth.current() == account
    assert await auth.access_token(account.id) == "access-replacement"
    await auth.invalidate_access(account.id, authorization)
    assert auth.current() == account


@pytest.mark.asyncio
async def test_switching_accounts_requires_signout_and_does_not_inherit_identity(provider):
    await _sign_in(provider)
    first = auth.current()
    with pytest.raises(auth.PlanError, match="Sign out of the current"):
        await auth.start(new_account=True)
    await auth.sign_out()
    provider.issued_client = "oaiapp_replacement"
    result = await _sign_in(provider, new_account=True)
    assert result.startswith(b"HTTP/1.1 200 OK")
    assert provider.authorization[-1]["client_id"] == ["dynamic_agent_client"]
    assert auth.current().id != first.id
    assert auth.connected(first.id) is False
    with pytest.raises(auth.PlanError, match="Sign in to ChatGPT"):
        await auth.access_token(first.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["client_id", "subject"])
async def test_reauthorization_cannot_replace_the_saved_identity(provider, change):
    await _sign_in(provider)
    await auth.sign_out()
    await auth.start()
    reauth = provider.authorization[-1]
    fields = {"code": _CODE, "state": reauth["state"][0]}
    if change == "client_id":
        provider.issued_client = "oaiapp_replacement"
        fields["client_id"] = provider.issued_client
    else:
        provider.claim_patch["sub"] = "user-other-fixture"
    result = await _request_callback(reauth, urlencode(fields))
    assert result.startswith(b"HTTP/1.1 400 Bad Request")
    assert auth.current() is None


@pytest.mark.asyncio
async def test_cancelled_refresh_saves_its_replacement_before_releasing_the_lock(
    provider, monkeypatch,
):
    await _sign_in(provider)
    account_id = auth.current().id
    original = auth._clock()
    monkeypatch.setattr(auth, "_clock", lambda: original + 3601)
    provider.renew_release = asyncio.Event()
    first = asyncio.create_task(auth.access_token(account_id))
    await provider.renew_started.wait()
    first.cancel()
    provider.renew_release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await auth.access_token(account_id) == "access-1"
    assert provider.renew_calls == 1


@pytest.mark.asyncio
async def test_signout_with_failed_remote_revocation_keeps_the_session_inactive(provider):
    await _sign_in(provider)
    provider.revoke_status = 503
    with pytest.raises(auth.PlanError, match="Remote sign-out could not be confirmed"):
        await auth.sign_out()
    assert auth.current() is None
    assert len([row for row in provider.requests if row[1] == _REVOKE_ENDPOINT]) == 2
    assert b"refresh-original" not in auth._record_path().read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_form", ["purpose", "method", "json", "destination", "proxy"])
async def test_auth_forms_cannot_reach_unapproved_request_paths(bad_form):
    requests = []

    async def record(request):
        requests.append(str(request.url))
        return httpx.Response(200)

    form = {"token": "synthetic-fixture"}
    url = _REVOKE_ENDPOINT
    args = {"purpose": "key_check", "form": form}
    if bad_form == "purpose":
        args["purpose"] = "inference"
    elif bad_form == "method":
        args["method"] = "GET"
    elif bad_form == "json":
        args["json"] = {}
    elif bad_form == "destination":
        url = "https://example.test"
    async with httpx.AsyncClient(transport=httpx.MockTransport(record),
                                 follow_redirects=bad_form == "proxy", trust_env=False) as client:
        with pytest.raises((egress.NoPurpose, egress.NotLocal)):
            await egress.send(client, url, **args)
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "reference"), [
    ("query", "CG-01"), ("state", "CG-02"), ("denied", "CG-03"),
    ("client", "CG-04"), ("exchange", "CG-05"), ("expired", "CG-06"),
    ("scope", "CG-07"), ("tokens", "CG-08"), ("identity", "CG-09"),
    ("storage", "CG-11"),
])
async def test_callback_failure_has_only_a_fixed_stage_reference(
    provider, monkeypatch, failure, reference,
):
    await auth.start()
    login = provider.authorization[-1]
    params = {}
    if failure == "query":
        params["extra"] = "private"
    elif failure == "state":
        params["state"] = "a" * 43
    elif failure == "denied":
        params.update(error="access_denied", error_description="private")
    elif failure == "client":
        params["client_id"] = "dynamic_agent_client"
    elif failure in ("exchange", "expired"):
        provider.form_status = 503 if failure == "exchange" else 400
    elif failure == "scope":
        provider.response_patch["scope"] = "openid"
    elif failure == "tokens":
        provider.response_patch["token_type"] = "private"
    elif failure == "identity":
        provider.claim_patch["nonce"] = "private"
    elif failure == "storage":
        def unavailable(*args):
            raise auth.PlanError("private")
        monkeypatch.setattr(auth, "_write", unavailable)
    try:
        response = await _request_callback(login, _callback(login, **params))
        assert response.startswith(b"HTTP/1.1 400 Bad Request")
        assert response.split(b"\r\n\r\n")[1] == (
            f"ChatGPT sign-in was not completed. Return to Kestrel. ({reference})".encode()
        )
        assert auth.current() is None
        assert auth.pending() == (failure in ("query", "state"))
    finally:
        await auth.cancel()


@pytest.mark.asyncio
async def test_verified_identity_without_plan_retains_only_registration_for_next_click(provider):
    provider.response_patch["scope"] = _SCOPE.removesuffix(" chatgpt.tokens.use.direct")
    result = await _sign_in(provider)
    assert b"CG-07" in result
    assert auth.current() is None and auth.has_registration()
    record = auth._read(auth._record_path())
    assert record and record.profile and record.session is None
    assert record.profile.label != _LABEL
    assert not auth.connected(record.profile.account().id)
    with pytest.raises(auth.PlanError):
        await auth.access_token(record.profile.account().id)
    assert len(provider.authorization) == 1 and provider.renew_calls == 0
    provider.response_patch.clear()
    assert b"200 OK" in await _sign_in(provider)
    assert provider.authorization[-1]["client_id"] == [_CLIENT]
    assert provider.authorization[-1]["scope"] == [_SCOPE]
    assert provider.authorization[-1]["prompt"] == ["consent"]
    assert auth.current().id == record.profile.account().id
    await auth.sign_out()
    assert b"200 OK" in await _sign_in(provider)
    assert "prompt" not in provider.authorization[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,nonce", [
    ("openid", "wrong"), ("openid unknown", None), ("openid openid", None),
    ("email", None), ("openid chatgpt.tokens.use.direct", None),
])
async def test_partial_or_unverified_grant_cannot_create_a_registration(provider, scope, nonce):
    provider.response_patch["scope"] = scope
    if nonce:
        provider.claim_patch["nonce"] = nonce
    result = await _sign_in(provider)
    assert b"400 Bad Request" in result
    assert auth.current() is None and not auth.has_registration()


@pytest.mark.asyncio
async def test_arrival_deadline_does_not_interrupt_claimed_exchange(provider):
    provider.sign_in_release = asyncio.Event()
    await auth.start()
    first = provider.authorization[0]
    path = auth._record_path()
    attempt = auth._attempts[path]
    callback = asyncio.create_task(_request_callback(first, _callback(first)))
    try:
        await provider.sign_in_started.wait()
        # Advance the browser deadline while the bounded token exchange is in flight.
        assert attempt.timer is not None
        if not attempt.timer.cancelled():
            auth._retire(path, attempt, auth._TIMED_OUT)
    finally:
        provider.sign_in_release.set()
        result = await callback
    assert result.startswith(b"HTTP/1.1 200 OK")
    assert auth.current() and not auth.pending() and not auth.last_error()


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_local_launch_failure_preserves_only_unexpired_retry(provider, monkeypatch, expired):
    provider.form_status = 400
    assert b"CG-06" in await _sign_in(provider)
    retry = auth._retry
    assert retry is not None
    with monkeypatch.context() as patch:
        patch.setattr(auth.webbrowser, "open", lambda url: False)
        with pytest.raises(auth.PlanError):
            await auth.start()
    assert not auth.pending() and auth._retry is retry
    if expired:
        monkeypatch.setattr(auth, "monotonic", lambda: retry.deadline)
    provider.form_status = 200
    assert b"200 OK" in await _sign_in(provider)
    expected = "dynamic_agent_client" if expired else _CLIENT
    assert provider.authorization[-1]["client_id"] == [expected]
    assert auth._retry is None
