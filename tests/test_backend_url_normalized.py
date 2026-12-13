"""One address for the consent decision and the request (D-VRAM-3 round 3).

INVARIANT: the address a backend is classified by (this computer, the local network, the
internet) is the address its request goes to; nothing goes to an unconsented internet host.
A base URL with surrounding whitespace is normalized once, at the settings boundary, and every
request builder reads that one value. An address that still holds whitespace or a control
character (written past the boundary) is the internet, so it is refused without consent.

Invented data only; no network (every request reaching a real transport is recorded and refused).
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from kestrel import netloc
from kestrel.config import BackendConfig, load_settings

ASK = [{"role": "user", "content": "An invented question."}]

CASES = [
    "http://127.0.0.1 ",
    "http://localhost ",
    "http://192.168.1.1 ",
    "http://127.0.0.1:11434/v1 ",
    "  http://127.0.0.1:11434/v1",
    "\thttp://localhost:11434/v1\n",
    "http://192.168.1.1:11434/v1\r\n",
]
EMBEDDED = [
    "http://127.0.0.1 :11434/v1",
    "http://localhost\t:11434/v1",
    "http://127.0.0.1\n.evil.example/v1",
    "http://192.168.1.1\x00/v1",
    "http://localhost /v1",
]


def _wire(monkeypatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    async def ahandle(self, request):
        sent.append(request)
        raise httpx.ConnectError("test: the network is closed")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ahandle)
    return sent


def _send(settings) -> None:
    from kestrel.llm.client import LLMClient

    # Either refused before the wire or not connected on it: neither returns a reply. What
    # reached the wire is what each test then decides on.
    with pytest.raises(Exception):  # noqa: B017, PT011
        asyncio.run(LLMClient(settings).complete(tier="tier1", messages=ASK))


def _with(base_url: str, *, assign: bool) -> object:
    settings = load_settings()
    name = settings.llm.tiers["tier1"].backend
    old = settings.llm.backends[name]
    if assign:  # written past the settings boundary
        old.base_url = base_url
    else:
        data = old.model_dump(by_alias=True)
        data["base_url"] = base_url
        settings.llm.backends[name] = BackendConfig.model_validate(data)
    return settings


@pytest.mark.parametrize("raw", CASES)
def test_surrounding_whitespace_is_dropped_once_at_the_boundary(raw):
    assert BackendConfig(base_url=raw).base_url == raw.strip()


@pytest.mark.parametrize("raw", CASES)
def test_the_request_goes_where_the_backend_is_classified(raw, monkeypatch):
    sent = _wire(monkeypatch)
    settings = _with(raw, assign=False)
    backend = settings.llm.backends[settings.llm.tiers["tier1"].backend]
    _send(settings)
    assert len(sent) == 1
    assert netloc.classify_url(str(sent[0].url)) == backend.location
    assert sent[0].url.host == netloc.host_of(raw.strip())


@pytest.mark.parametrize("raw", CASES + EMBEDDED)
def test_an_address_written_past_the_boundary_is_never_sent_unconsented(raw, monkeypatch):
    """Consent is off (the shipped settings). An address that still carries whitespace or a
    control character is the internet, so the online gate refuses it and nothing is sent."""
    sent = _wire(monkeypatch)
    settings = _with(raw, assign=True)
    backend = settings.llm.backends[settings.llm.tiers["tier1"].backend]
    assert backend.location == netloc.INTERNET
    assert backend.external
    _send(settings)
    assert sent == []


@pytest.mark.parametrize("raw", EMBEDDED)
def test_embedded_whitespace_is_the_internet(raw):
    assert netloc.classify_url(raw) == netloc.INTERNET


@pytest.mark.parametrize("raw", ["http://127.0.0.1:11434 ", " http://localhost:11434"])
def test_the_native_address_is_normalized_at_the_same_boundary(raw):
    settings = load_settings()
    data = settings.llm.model_dump(by_alias=True)
    data["ollama_native_url"] = raw
    assert type(settings.llm).model_validate(data).ollama_native_url == raw.strip()


def test_an_ideographic_full_stop_stays_the_internet():
    """httpx turns 'localhost' + U+3002 into 'localhost.'; the classifier does not follow it
    there and keeps such a name on the internet (conservative: consent is asked)."""
    assert netloc.classify_url("http://localhost。:11434/v1") == netloc.INTERNET


# ------------------------------------------- the restore preview reads the address the same way
def _preview_note(url: str) -> tuple[str, bool]:
    from kestrel.services.backup_preview import build_preview

    tree = {"llm": {"backends": {"invented": {"base_url": url}}}}
    item = next(i for i in build_preview(tree).servers if i.label == "invented")
    return item.value, item.warn


@pytest.mark.parametrize("raw,where", [
    ("http://127.0.0.1:11434 ", "this computer"),
    (" http://192.168.1.1:11434", "your local network"),
])
def test_the_preview_shows_where_the_restored_address_will_run(raw, where):
    """Settings drop the surrounding whitespace when the backup is restored, so the preview says
    where the address will run then, not "the internet"."""
    note, warn = _preview_note(raw)
    assert note.endswith(f"on {where}")
    assert warn is False


@pytest.mark.parametrize("raw", ["http://127.0.0.1.:11434", "http://127.0.0.1%2e.evil.example:1"])
def test_the_preview_calls_a_resolver_bound_host_a_name(raw):
    note, warn = _preview_note(raw)
    assert note.endswith("(a host name counts as the internet)")
    assert warn is True
