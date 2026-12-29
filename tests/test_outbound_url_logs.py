"""Outbound URLs never reach a log line (D-DIAG-710, issue #341).

Invariant: no outbound URL path, query string, token or user-supplied feed URL, and no exception
text that embeds one, reaches a log line from the liveness, research excerpt, RSS and SEC signal
sites; a line may keep the host name only (or a fixed label) and the exception's type name.
Offline: fake clients, invented URLs, structlog.testing.capture_logs."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from structlog.testing import capture_logs

from kestrel.db.models import Opportunity, Org, Pursuit, Source
from kestrel.ingest.signal_base import AdapterError
from kestrel.ingest.signal_sources.rss import RssSignalSource
from kestrel.ingest.signal_sources.sec_edgar import SecEdgarSignalSource
from kestrel.intelligence.liveness import check_liveness, run_liveness_cycle
from kestrel.llm.client import ProviderError
from kestrel.research import excerpts

SECRET = "tok-zq81-invented"
URL = f"https://feeds.example.invalid/private/{SECRET}/jobs.xml?key={SECRET}"


def _assert_clean(events: list[dict]) -> None:
    assert events, "the site should still log something"
    for ev in events:
        text = repr(ev)
        assert SECRET not in text, text
        assert "/private/" not in text, text
        assert "jobs.xml" not in text, text


class _Raises:
    """A client whose every call raises an error that embeds the full URL, as httpx does."""

    user_agent = "Kestrel test (contact: nobody@example.invalid)"

    def __init__(self, exc_for) -> None:
        self._exc_for = exc_for

    async def get_text(self, url, **kw):
        raise self._exc_for(url)

    async def get_json(self, url, **kw):
        raise self._exc_for(url)


def _embeds(url: str) -> Exception:
    return RuntimeError(f"connection failed for {url}")


async def _opp(sm, url: str) -> int:
    async with sm() as s:
        org = Org(name="Acme", normalized_name="acme")
        src = Source(track="employment", kind="greenhouse", name="board", enabled=True)
        s.add_all([org, src])
        await s.flush()
        opp = Opportunity(
            track="employment", opp_type="job_posting", org_id=org.id, source_id=src.id,
            title="VP IT", org_name="Acme", url=url, liveness="live",
        )
        s.add(opp)
        await s.flush()
        s.add(Pursuit(opportunity_id=opp.id, track="employment", status="shortlisted"))
        await s.commit()
        return opp.id


async def test_liveness_fetch_failure_logs_no_url(sm):
    opp_id = await _opp(sm, URL)
    with capture_logs() as events:
        async with sm() as s:
            opp = await s.get(Opportunity, opp_id)
            await check_liveness(s, _Raises(lambda u: httpx.ConnectError(f"no route to {u}")), opp)
    _assert_clean([e for e in events if e["event"] == "liveness_fetch_failed"])


async def test_liveness_transient_status_logs_no_url(sm):
    opp_id = await _opp(sm, URL)

    def _status(u):
        req = httpx.Request("GET", u)
        return httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))

    with capture_logs() as events:
        async with sm() as s:
            opp = await s.get(Opportunity, opp_id)
            await check_liveness(s, _Raises(_status), opp)
    _assert_clean([e for e in events if e["event"] == "liveness_transient"])


async def test_liveness_cycle_item_error_logs_no_url(sm, monkeypatch):
    await _opp(sm, URL)

    async def boom(session, http, opp):
        raise RuntimeError(f"unexpected failure on {URL}")

    monkeypatch.setattr("kestrel.intelligence.liveness.check_liveness", boom)
    settings = SimpleNamespace(liveness=SimpleNamespace(cadence_days=0, recheck_hours=0))
    with capture_logs() as events:
        await run_liveness_cycle(sm, settings, _Raises(_embeds))
    _assert_clean([e for e in events if e["event"] == "liveness_item_error"])


async def test_research_company_page_skip_logs_no_url():
    org = Org(name="Acme", normalized_name="acme", domain=f"example.invalid/{SECRET}")
    with capture_logs() as events:
        await excerpts._company_pages(excerpts._Builder(), _Raises(_embeds), org)
    _assert_clean([e for e in events if e["event"] == "research_page_skip"])


async def test_research_edgar_skip_logs_no_url():
    org = Org(name="Acme", normalized_name="acme")
    with capture_logs() as events:
        await excerpts._edgar(excerpts._Builder(), _Raises(_embeds), org)
    lines = [e for e in events if e["event"] == "research_edgar_skip"]
    _assert_clean(lines)
    assert all("efts.sec.gov" not in repr(e) and "forms=" not in repr(e) for e in lines)


async def test_research_edgar_doc_skip_logs_no_url():
    class _Doc:
        user_agent = "Kestrel test (contact: nobody@example.invalid)"

        async def get_json(self, url, **kw):
            hit = {"_id": f"0000-00-000001:{SECRET}.htm", "_source": {"ciks": ["123"]}}
            return {"hits": {"hits": [hit]}}

        async def get_text(self, url, **kw):
            raise _embeds(url)

    with capture_logs() as events:
        await excerpts._edgar(excerpts._Builder(), _Doc(), Org(name="Acme", normalized_name="acme"))
    _assert_clean([e for e in events if e["event"] == "research_edgar_doc_skip"])


async def test_research_searx_skip_logs_no_url():
    settings = SimpleNamespace(research=SimpleNamespace(searx_url=URL))
    with capture_logs() as events:
        await excerpts._searx(
            excerpts._Builder(), _Raises(_embeds), Org(name="Acme", normalized_name="acme"),
            settings,
        )
    _assert_clean([e for e in events if e["event"] == "research_searx_skip"])


async def test_rss_feed_error_logs_no_url():
    with capture_logs() as events, pytest.raises(AdapterError) as failed:
        await RssSignalSource().fetch({"feeds": [URL]}, _Raises(_embeds))
    # the only address failed, so the check fails; its words name the host alone (D-SRC-39723)
    assert "feeds.example.invalid" in str(failed.value) and SECRET not in str(failed.value)
    _assert_clean([e for e in events if e["event"] == "rss_feed_error"])


async def test_sec_edgar_query_error_logs_no_url():
    with capture_logs() as events, pytest.raises(AdapterError):
        await SecEdgarSignalSource().fetch(
            {"queries": ["acme"], "fetch_documents": False}, _Raises(_embeds)
        )
    lines = [e for e in events if e["event"] == "sec_edgar_query_error"]
    assert lines
    for ev in lines:
        assert "efts.sec.gov" not in repr(ev), ev
        assert "forms=" not in repr(ev), ev
        assert "RuntimeError" in repr(ev), ev


def test_provider_error_text_keeps_the_host_only():
    """ProviderError text reaches quarantine records and log lines that print the exception."""
    err = ProviderError(401, "bad key", f"https://llm.example.invalid/v1/{SECRET}/chat?api_key={SECRET}")
    text = str(err)
    assert "llm.example.invalid" in text and "HTTP 401" in text
    assert SECRET not in text and "/chat" not in text and "api_key" not in text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (URL, "feeds.example.invalid"),
        (f"https://user:{SECRET}@Host.Example.invalid:8443/p?q={SECRET}#f", "host.example.invalid"),
        (f"example.invalid/{SECRET}", "example.invalid"),
        ("", "unknown"),
        (None, "unknown"),
        ("http://[::1", "unknown"),
    ],
)
def test_log_host_keeps_only_the_host(value, expected):
    from kestrel.netloc import log_host

    out = log_host(value)
    assert out == expected
    assert SECRET not in out


async def test_rss_feed_error_schemeless_many_colons_logs_no_url():
    """Review r1 blocker: a schemeless feed whose query holds colons was logged whole."""
    feed = f"feeds.example.invalid/private/rss?token={SECRET}&since=10:00:00"
    with capture_logs() as events, pytest.raises(AdapterError) as failed:
        await RssSignalSource().fetch({"feeds": [feed]}, _Raises(_embeds))
    # the only address failed, so the check fails; its words name the host alone (D-SRC-39723)
    assert "feeds.example.invalid" in str(failed.value) and SECRET not in str(failed.value)
    lines = [e for e in events if e["event"] == "rss_feed_error"]
    _assert_clean(lines)
    assert all(e.get("host") == "feeds.example.invalid" for e in lines), lines


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (f"feeds.example.invalid/private/rss?token={SECRET}&since=10:00:00",
         "feeds.example.invalid"),
        (f"user:pa:{SECRET}@host.example/path?t=1", "host.example"),
        (f"host.example:8080:{SECRET}/p", "unknown"),
        (f"https://host.example\\private\\{SECRET}", "host.example"),
        (f"https://host.example;tok={SECRET}/p", "unknown"),
        (f"https://host.example%2F{SECRET}/p", "unknown"),
        (f"https://h.example\t{SECRET}/p", "unknown"),
        (f"https://[fe80::1%25{SECRET}]/p", "fe80::1"),
        (f"host.example/p?next=https://evil.example/{SECRET}", "host.example"),
        pytest.param("https://" + "a" * 5000 + f".example/{SECRET}", "unknown", id="long-host"),
        (12345, "unknown"),
        (b"https://host.example/p", "unknown"),
    ],
)
def test_log_host_review_r1_shapes(value, expected):
    from kestrel.netloc import log_host

    assert log_host(value) == expected


_HOSTS = [
    "host.example.invalid", "HOST.Example.invalid.", "127.0.0.1", "[::1]", "[fe80::1%25eth0]",
    "fe80::1", "bücher.example", "xn--bcher-kva.example", "例え.テスト", "a" * 300 + ".example",
]
_PREFIXES = ["https://", "http://", "HTTPS://", "feed://", "//", ""]
_USERINFO = ["", f"user:{SECRET}@", f"{SECRET}@", f"u:{SECRET}:x:y@", f"u%40x:{SECRET}@"]
_PORTS = ["", ":8443", ":"]
_TAILS = [
    "", f"/{SECRET}", f"/p?t={SECRET}", f"?t={SECRET}&since=10:00:00", f"#{SECRET}",
    f"/a:b:c/{SECRET}", f"\\{SECRET}", f";{SECRET}", f"%2F{SECRET}", f"\t{SECRET}",
    f" {SECRET}", f"/@{SECRET}:1:2", f"?u=a@{SECRET}#x:y", f"/秘密/{SECRET}",
]


def test_log_host_never_returns_path_query_fragment_or_userinfo():
    """Invariant (D-DIAG-712): for every hostile shape the result is a host built from allowed host
    characters or the fixed label, never any part of the path, query, fragment or user info."""
    from kestrel.netloc import log_host

    checked = 0
    for host in _HOSTS:
        for prefix in _PREFIXES:
            for userinfo in _USERINFO:
                for port in _PORTS:
                    for tail in _TAILS:
                        value = f"{prefix}{userinfo}{host}{port}{tail}"
                        out = log_host(value)
                        checked += 1
                        assert isinstance(out, str) and out, value
                        assert SECRET not in out, (value, out)
                        for bad in ("/", "?", "#", "@", "\\", "%", ";", " ", "\t", "秘密"):
                            assert bad not in out, (value, out)
                        assert len(out) <= 253, (value, out)
                        assert out == "unknown" or all(
                            ch in ".-_:" or ch.isalnum() for ch in out
                        ), (value, out)
    assert checked == (
        len(_HOSTS) * len(_PREFIXES) * len(_USERINFO) * len(_PORTS) * len(_TAILS)
    )


# ----------------------------------------------------- the rest of the url= log keys (D-DIAG-990)
# Invariant: no log line carries an outbound URL's path or query; the pe_portfolio firm address,
# the Remotive address and the update feed address are logged as a host only.
async def test_pe_portfolio_fetch_failure_logs_no_url():
    from kestrel.ingest.signal_sources.pe_portfolio import PePortfolioSignalSource

    firm = {"name": "Firm", "url": URL}
    with capture_logs() as events, pytest.raises(AdapterError) as failed:
        await PePortfolioSignalSource().fetch({"firms": [firm]}, _Raises(_embeds))
    # the only address failed, so the check fails; its words name the host alone (D-SRC-39723)
    assert "feeds.example.invalid" in str(failed.value) and SECRET not in str(failed.value)
    lines = [e for e in events if e["event"] == "pe_portfolio.fetch_failed"]
    _assert_clean(lines)
    assert all(e.get("host") == "feeds.example.invalid" for e in lines), lines


async def test_remotive_fetch_logs_the_host_only():
    from kestrel.ingest.adapters.remotive import RemotiveAdapter

    class _Client:
        async def request(self, method, url, **kw):
            raise httpx.ConnectError(f"no route to {url}")

    with capture_logs() as events, pytest.raises(AdapterError):
        await RemotiveAdapter().fetch({"limit": 5}, _Client())
    lines = [e for e in events if e["event"] == "remotive_fetch"]
    assert lines
    for ev in lines:
        assert "/api/" not in repr(ev) and "limit=" not in repr(ev), ev
        assert ev.get("host") == "remotive.com", ev


async def test_update_feed_failure_logs_the_host_only():
    from kestrel.services.updater import fetch_feed

    def refuse(request):
        raise httpx.ConnectError("refused")

    feed_url = f"https://updates.example.invalid/private/{SECRET}/latest.json?key={SECRET}"
    with capture_logs() as events:
        await fetch_feed(feed_url, None, transport=httpx.MockTransport(refuse))
    lines = [e for e in events if e["event"] == "update_feed_failed"]
    _assert_clean_text(lines)
    assert all(e.get("host") == "updates.example.invalid" for e in lines), lines


def _assert_clean_text(events: list[dict]) -> None:
    assert events, "the site should still log something"
    for ev in events:
        text = repr(ev)
        assert SECRET not in text, text
        assert "/private/" not in text, text


def test_no_log_call_in_the_product_names_a_url_keyword():
    """Any `log.<level>(..., url=...)` is a path or query in a log line waiting to happen: log
    `host=log_host(url)` instead. Found from the code, not from a list of files."""
    import ast
    from pathlib import Path

    levels = {"debug", "info", "warning", "warn", "error", "exception", "critical"}
    found: list[str] = []
    root = Path(__file__).resolve().parents[1] / "kestrel"
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in levels
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in {"log", "logger", "_log"}):
                continue
            for kw in node.keywords:
                if kw.arg and kw.arg.lower() in {"url", "feed_url", "base_url", "link", "href"}:
                    found.append(f"{path.relative_to(root.parent)}:{node.lineno} {kw.arg}")
    assert found == []
