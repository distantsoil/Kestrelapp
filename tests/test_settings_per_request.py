"""The key guard reads the settings once for each request, not twice (D-SEC-39992)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kestrel import config
from kestrel.web import auth

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


@pytest.fixture
def client():
    from kestrel.web.app import build_app

    with TestClient(build_app(worker=False), base_url="http://127.0.0.1:8765",
                    client=("127.0.0.1", 1)) as c:
        yield c


def test_a_static_file_reads_the_settings_once(client, monkeypatch):
    real, calls = config.get_settings, []
    monkeypatch.setattr(config, "get_settings", lambda: calls.append(1) or real())
    assert client.get("/static/js/kestrel-ui.js").status_code == 200
    assert len(calls) == 1


def test_a_request_through_a_proxy_still_needs_the_key(client):
    """What the one reading decides is unchanged: a forwarded request is not this computer."""
    auth.set_cached_key("invented-lan-key")
    try:
        forwarded = {"X-Forwarded-For": "203.0.113.9"}
        assert client.get("/static/js/kestrel-ui.js", headers=forwarded).status_code == 401
        assert client.get("/static/js/kestrel-ui.js").status_code == 200
    finally:
        auth.reset_cache()
