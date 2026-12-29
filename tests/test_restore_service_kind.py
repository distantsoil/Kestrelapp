"""A restore and the privacy options of an online service (D-PRIV-39101, D-PRIV-39102).

Invariant: a restore never loosens the privacy options an online service is sent. Which service a
model server is, is decided once (`kestrel.llm.client.is_openrouter`), from its address as well as
its `provider` name, so a name that was damaged, or that a backup changed, cannot drop OpenRouter's
`data_collection` and `zdr` from a request. A service whose kind could not be read on this
computer is not used online until the person turns online models on again.

The requests are the real `LLMClient.complete` over a transport that keeps them: nothing reaches
the network. All names, addresses and keys are invented."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from kestrel.config import HostedMode, HostedOptions
from kestrel.llm.client import ExternalBackendError, LLMClient
from tests import test_notice_owed_368 as n
from tests import test_restore_damaged_settings as d
from tests.test_hosted_mode import _db_settings
from tests.test_request_bytes import KEY, MESSAGES, MODEL, REPLY, SCHEMA
from tests.test_restore_damaged_settings import _no_settings_file_left  # noqa: F401 (a fixture)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

OPENROUTER = "https://openrouter.ai/api/v1"
UNKNOWN = "https://models.example.test/v1"
PRIVATE = {"data_collection": "deny", "zdr": True}


def _sent(settings, changes: dict) -> list[dict]:
    """The body of every request one Fit rating call makes with SETTINGS, the OpenRouter server
    changed by CHANGES, online models on and a key saved."""
    b = settings.llm.backends["frontier"]
    hosted = b.hosted.model_copy(update={"zdr": True})
    settings.llm.backends["frontier"] = b.model_copy(
        update={"api_key": KEY, "hosted": hosted, **changes})
    settings.llm.tiers["tier2"] = settings.llm.tiers["tier2"].model_copy(
        update={"backend": "frontier", "model": MODEL})
    settings.llm.hosted_mode = HostedMode(
        enabled=True, acknowledged_at="2026-10-01T00:00:00+00:00",
        acknowledged_terms=HostedMode().disclosure_terms())
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=REPLY)

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            await LLMClient(settings, http=http).complete(
                tier="tier2", messages=MESSAGES, schema=SCHEMA, temperature=0.0,
                max_tokens=300, schema_name="kind_v1")

    asyncio.run(go())
    return seen


def _privacy(body: dict) -> dict:
    return {k: v for k, v in body.get("provider", {}).items() if k in PRIVATE}


# ------------------------------------------------------------------------------ the request
@pytest.mark.parametrize("address", [
    OPENROUTER, "https://OpenRouter.ai/api/v1", "https://openrouter.ai./api/v1",
    "https://openrouter.ai:443/api/v1", "https://eu.openrouter.ai/api/v1"])
@pytest.mark.parametrize("provider", ["generic", "openai", "openrouter"])
def test_a_request_to_openrouters_address_carries_the_privacy_options(provider, address):
    """Whatever the server's `provider` says: the address is OpenRouter's."""
    from kestrel.config import load_settings

    sent = _sent(load_settings(), {"provider": provider, "base_url": address})
    assert [_privacy(body) for body in sent] == [PRIVATE]


def _sent_to(settings, changes: dict) -> list[tuple[str, dict]]:
    """`_sent`, with the host each request went to as the sender read it. An address the sender
    refuses raises from the client and nothing is sent."""
    hosts: list[str] = []
    real = httpx.MockTransport.handle_async_request

    async def seen(self, request):
        hosts.append(request.url.raw_host.decode("ascii").lower().rstrip("."))
        return await real(self, request)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(httpx.MockTransport, "handle_async_request", seen)
        try:
            sent = _sent(settings, changes)
        except (httpx.InvalidURL, ValueError):
            # Refused, or an address with no host, which only this transport would take.
            assert not any(host.endswith("openrouter.ai") for host in hosts)
            return []
    return list(zip(hosts, sent, strict=True))


@pytest.mark.parametrize("address", [
    "https://openrouter\u3002ai/api/v1", "https://openrouter\uff0eai/api/v1",
    "https://openrouter\uff61ai/api/v1", "https://OPENROUTER\u3002AI./api/v1",
    "https://someone@openrouter.ai/api/v1", "https://eu\uff0eopenrouter.ai/api/v1"],
    ids=["ideographic", "fullwidth", "halfwidth", "upper-and-trailing", "user", "subdomain"])
def test_an_address_the_sender_reads_as_openrouters_carries_the_privacy_options(address):
    """The sender (httpx) reads three more characters as a full stop. The decision goes by the
    host the request is sent to, never by another reading of the address (review round 1, B1)."""
    from kestrel.config import load_settings

    sent = _sent_to(load_settings(), {"provider": "generic", "base_url": address})
    assert [host.removeprefix("eu.") for host, _body in sent] == ["openrouter.ai"]
    assert [_privacy(body) for _host, body in sent] == [PRIVATE]


@pytest.mark.parametrize("address", [
    "https://openrouter.ai:99999999/api/v1", "https://[openrouter.ai/api/v1",
    "https://openrouter.ai\x00/api/v1", "https://openrouter.ai\\@example.test/v1", "",
    "not an address"], ids=["port", "bracket", "nul", "backslash", "empty", "words"])
def test_an_odd_address_is_decided_without_an_error_and_never_reaches_openrouter_bare(address):
    """Whatever the sender makes of it: refused (nothing sent), or sent, and then with the
    privacy options whenever the host it went to is OpenRouter's."""
    from kestrel.config import load_settings
    from kestrel.llm.client import is_openrouter

    settings = load_settings()
    backend = settings.llm.backends["frontier"].model_copy(
        update={"provider": "generic", "base_url": address})
    assert is_openrouter(backend) in (True, False)  # an answer, never an error
    sent = _sent_to(settings, {"provider": "generic", "base_url": address})
    bare = [host for host, body in sent
            if (host == "openrouter.ai" or host.endswith(".openrouter.ai"))
            and _privacy(body) != PRIVATE]
    assert bare == []


@pytest.mark.parametrize("address", [
    UNKNOWN, "https://openrouter.ai.example.test/v1", "https://notopenrouter.ai/v1",
    "https://example.test/openrouter.ai/v1"])
def test_another_address_is_not_sent_openrouters_options(address):
    """A name inside another address is not the address: a service of the person's own gets
    nothing provider-specific, as before."""
    from kestrel.config import load_settings

    sent = _sent(load_settings(), {"provider": "generic", "base_url": address,
                                   "api_key_env": None})
    assert len(sent) == 1 and "provider" not in sent[0]


@pytest.mark.parametrize("protocol", ["responses", "messages"])
@pytest.mark.parametrize("provider", ["generic", "openrouter"])
def test_openrouter_is_spoken_to_only_in_the_form_that_carries_the_options(provider, protocol):
    """The other two request forms have no place for them, so nothing is sent at all."""
    from kestrel.config import load_settings

    sent: list[dict] = []
    with pytest.raises(ExternalBackendError):
        sent = _sent(load_settings(), {"provider": provider, "protocol": protocol})
    assert sent == []


def test_the_privacy_options_follow_the_servers_own_settings():
    """`deny` and `zdr` are this computer's choices, not constants of the request."""
    from kestrel.config import load_settings

    settings = load_settings()
    b = settings.llm.backends["frontier"]
    settings.llm.backends["frontier"] = b.model_copy(update={"provider": "generic"})
    sent = _sent(settings, {"hosted": HostedOptions(data_collection="allow", zdr=False)})
    assert [_privacy(body) for body in sent] == [{"data_collection": "allow"}]


# ------------------------------------------------------------------------------ the restore
def _own_with(address: str, provider) -> dict:
    tree = d._shipped()
    tree["llm"]["backends"]["frontier"].update(base_url=address, provider=provider)
    return tree


@d.TICKED
@pytest.mark.parametrize("via", ["file", "row"])
@pytest.mark.parametrize("provider", [7, "openroutr", None, ["openrouter"]], ids=str)
@pytest.mark.parametrize("address", [OPENROUTER, UNKNOWN], ids=["openrouter", "unknown"])
def test_a_service_whose_kind_cannot_be_read_here_is_held(tmp_path, address, provider, via, ticked):
    """This computer's own server lost its `provider`: what it limited is unknown, so online models
    go off and the person is told."""
    archive = d._crafted(tmp_path, {"max_posting_age_days": 31}, d._shipped())
    if via == "file":
        d._own_file(_own_with(address, provider))
    else:
        d._own_file(_own_with(address, "openrouter"))
        n._put("llm.backends.frontier.provider", provider)
    n._accepted()
    result = d._restore(archive, ticked)
    settings = _db_settings()
    assert settings.max_posting_age_days == 31
    assert not settings.llm.hosted_mode.enabled and not settings.llm.hosted_mode.active
    assert "Online models are off. To turn them on," in " ".join(result.notes())


def test_turned_on_again_the_restored_server_still_sends_the_privacy_options(tmp_path):
    """The whole path: the damaged name is gone after the restore, the address is still
    OpenRouter's, and the next request says so."""
    archive = d._crafted(tmp_path, {"max_posting_age_days": 31}, d._shipped())
    d._own_file(_own_with(OPENROUTER, 7))
    n._accepted()
    d._restore(archive)
    settings = _db_settings()
    assert settings.llm.backends["frontier"].provider == "generic"  # the name was left out
    assert [_privacy(body) for body in _sent(settings, {})] == [PRIVATE]


@pytest.mark.parametrize("changed", [{"provider": "generic"}, {"provider": "openai"}])
def test_a_backup_that_renames_this_computers_server_does_not_drop_the_options(tmp_path, changed):
    """The box ticked: the backup's `provider` is a value the schema accepts and is restored, the
    address stays this computer's (a key is saved for it), and the request is still private."""
    tree = d._shipped()
    tree["llm"]["backends"]["frontier"].update(changed)
    archive = d._crafted(tmp_path, None, tree)
    d._own_file()
    n._accepted()
    d._restore(archive, ticked=True)
    settings = _db_settings()
    assert settings.llm.backends["frontier"].base_url.startswith("https://openrouter.ai/")
    assert [_privacy(body) for body in _sent(settings, {})] == [PRIVATE]
