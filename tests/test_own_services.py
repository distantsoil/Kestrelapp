"""Several online services of your own (issue 321): each key goes only to the address it was
entered for, nothing goes to a service that was not accepted for that exact address, and
removing a service removes its key and its acceptance. Invented names, addresses and keys."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import zipfile
from html import unescape

import httpx
import pytest
import respx
from bs4 import BeautifulSoup

from kestrel import config, paths
from kestrel.llm import consent
from kestrel.llm import providers as prov
from kestrel.services import other_service as svc
from tests.test_hosted_mode import _db_settings
from tests.test_other_service import _rows
from tests.test_settings_page import _client

A_URL, A_KEY = "https://alpha-models.example/v1", "alpha-test-key-1234567890"
B_URL, B_KEY = "https://beta-models.example/v1", "beta-test-key-0987654321"
OLD_URL, OLD_KEY = "https://private-service.example/v1", "private-test-key-123456789"
MODELS = {"data": [{"id": "custom-chat", "context_length": 128000}]}
MESSAGES = [{"role": "user", "content": "test"}]
SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}


@pytest.fixture(autouse=True)
def _no_ollama(monkeypatch):
    from kestrel.services import setup_state

    monkeypatch.setattr(setup_state, "probe_ollama", lambda settings: (None, []))


def _post(c, op="save", **values):
    data = {"provider": "other", "service": "new", "name": "Alpha", "base_url": A_URL,
            "api_key": A_KEY, "op": op, **values}
    return c.post("/settings/computer/key", data=data)


def _id(name: str) -> str:
    return next(s.id for s in svc.services() if s.name == name)


def _connect(c, name: str, address: str, **more):
    return c.post("/models/online/connect",
                  data={"service": _id(name), "address": address, "ack": "on", **more})


def _two(c) -> tuple[str, str]:
    assert "saved" in _post(c).text
    assert "saved" in _post(c, name="Beta", base_url=B_URL, api_key=B_KEY).text
    return _id("Alpha"), _id("Beta")


def _env() -> str:
    path = paths.dotenv_path()
    return path.read_text(encoding="utf-8") if path.exists() else ""


async def _complete(settings, tier="tier1"):
    from kestrel.llm.client import LLMClient

    async with httpx.AsyncClient() as http:
        return await LLMClient(settings, http=http).complete(
            tier=tier, messages=MESSAGES, schema=SCHEMA)


def _ticked(settings, backend: str):
    """Online models on with the tick current, and the first scoring step on `backend`."""
    hm = settings.llm.hosted_mode
    hm.enabled, hm.acknowledged_at = True, "2026-12-01T00:00:00+00:00"
    hm.acknowledged_terms = hm.disclosure_terms()
    settings.llm.tiers["tier1"].backend = backend
    settings.llm.tiers["tier1"].model = "custom-chat"
    return settings


# ------------------------------------------------------------------ two services, two keys
def test_two_services_keep_their_own_address_and_key():
    with _client() as c:
        a, b = _two(c)
        assert a != b and a.startswith("other_") and b.startswith("other_")
        st = config.load_settings()
        assert st.llm.backends[a].base_url == A_URL and st.llm.backends[b].base_url == B_URL
        assert prov.secret_value(st.llm.backends[a].api_key_env) == A_KEY
        assert prov.secret_value(st.llm.backends[b].api_key_env) == B_KEY
        assert st.llm.backends[a].external and st.llm.backends[b].external
        with respx.mock(assert_all_called=False) as router:
            alpha = router.get(A_URL + "/models").respond(200, json=MODELS)
            beta = router.get(B_URL + "/models").respond(200, json=MODELS)
            r = _post(c, "test", service=b, name="Beta", base_url=B_URL, api_key="")
            assert "connection works" in r.text
            assert beta.call_count == 1 and not alpha.called
            assert beta.calls.last.request.headers["authorization"] == f"Bearer {B_KEY}"
        page = c.get("/settings/computer/mode").text
        for shown in ("Alpha", "Beta", A_URL, B_URL):
            assert shown in page
        assert page.count('data-testid="st-own-remove"') == 2
        assert A_KEY not in page and B_KEY not in page
    assert _rows() == {} or all(A_URL not in json.dumps(v) for v in _rows().values())


def test_saving_adds_nothing_to_the_setting_table_and_sends_nothing():
    with _client() as c, respx.mock(assert_all_called=False) as router:
        before = _rows()
        _two(c)
        assert not router.calls and _rows() == before


# ------------------------------------------------------- the same address or name twice
def test_the_same_address_twice_is_refused():
    with _client() as c:
        _post(c)
        before = _env()
        r = _post(c, name="Second", api_key=B_KEY)
        assert "already have a service at this address" in r.text
        assert _env() == before and [s.name for s in svc.services()] == ["Alpha"]


@pytest.mark.parametrize("name", ["Alpha", " alpha ", "OpenRouter", "openai"])
def test_a_name_in_use_or_a_shipped_providers_name_is_refused(name):
    with _client() as c:
        _post(c)
        before = _env()
        r = _post(c, name=name, base_url=B_URL, api_key=B_KEY)
        assert "already" in r.text and "name" in r.text
        assert _env() == before


def test_a_name_holding_markup_is_stored_encoded_and_shown_escaped():
    name = '<b onclick="x()">Mine</b> & "co"'
    with _client() as c:
        r = _post(c, name=name)
        assert "saved" in r.text
        assert "<b onclick" not in _env() and "onclick" not in _env()
        assert svc.services()[0].name == name
        for page in (c.get("/settings/computer/mode").text, c.get("/models/online").text,
                     r.text):
            assert "<b onclick" not in page
            assert name in unescape(page)


@pytest.mark.parametrize("name", ["x" * 41, "two\nlines", "tab\there", "nul\x00"])
def test_a_name_too_long_or_with_control_characters_is_refused(name):
    with _client() as c:
        response = _post(c, name=name)
        result = BeautifulSoup(response.text, "html.parser").select_one(
            '[data-testid="st-key-result"]',
        )
        assert "st-res__t--bad" in result["class"] and "saved" not in result.get_text()
    assert not svc.services()


# ---------------------------------------------- an address edited after a key was saved
def test_a_saved_key_is_never_sent_to_or_kept_for_another_address():
    with _client() as c:
        _post(c)
        a = _id("Alpha")
        with respx.mock(assert_all_called=False) as router:
            router.get(B_URL + "/models").respond(200, json=MODELS)
            r = _post(c, "test", service=a, base_url=B_URL, api_key="")
            assert "key again" in r.text and not router.calls
        before = _env()
        r = _post(c, service=a, base_url=B_URL, api_key="")
        assert "key again" in r.text and _env() == before
        assert "saved" in _post(c, service=a, base_url=B_URL, api_key=B_KEY).text
        st = config.load_settings()
        assert st.llm.backends[a].base_url == B_URL
        assert prov.secret_value(st.llm.backends[a].api_key_env) == B_KEY
        assert A_KEY not in _env() and A_URL not in _env()


@pytest.mark.parametrize("fail", ["URL_SECRET", "API_KEY"])
def test_a_failed_address_change_never_leaves_a_key_beside_another_address(monkeypatch, fail):
    with _client() as c:
        _post(c)
        a = _id("Alpha")
        original = prov.write_secret

        def failing(name, value):
            if name.endswith(fail) and value:
                raise OSError("disk")
            original(name, value)

        monkeypatch.setattr(prov, "write_secret", failing)
        r = _post(c, service=a, base_url=B_URL, api_key=B_KEY)
        assert "not saved" in r.text
        monkeypatch.setattr(prov, "write_secret", original)
        env = _env()
        assert not (A_KEY in env and B_URL in env) and not (B_KEY in env and A_URL in env)
        assert [s.id for s in svc.services()] == [a]  # still listed, so it can be removed


# ------------------------------------------------- acceptance for the exact address
def test_connect_names_the_service_and_its_address_and_records_the_acceptance():
    with _client() as c:
        a, b = _two(c)
        body = c.get("/models/online").text
        assert "Use Alpha" in body and "Use Beta" in body
        assert A_URL in body and B_URL in body
        assert consent.service_held(config.load_settings().llm.backends[a]) is not None
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            beta = router.get(B_URL + "/models").respond(200, json=MODELS)
            stale = _connect(c, "Alpha", B_URL)  # the page showed another address
            assert "Nothing was saved" in stale.text and not router.calls
            unticked = c.post("/models/online/connect", data={"service": a, "address": A_URL})
            assert "nothing was saved" in unticked.text and not router.calls
            assert consent.service_held(config.load_settings().llm.backends[a]) is not None
            assert "Connected to Alpha" in _connect(c, "Alpha", A_URL, switch="on").text
            assert not beta.called
        st = _db_settings()
        assert st.llm.tiers["tier1"].backend == a
        assert consent.service_held(st.llm.backends[a]) is None
        assert consent.service_held(st.llm.backends[b]) is not None  # Beta was never accepted
        assert A_URL not in json.dumps(_rows()) and "Alpha" not in json.dumps(_rows())


def test_a_step_on_a_service_that_was_never_accepted_sends_nothing():
    """The tick is current (any provider's Connect gives it) and a step names a saved service
    the person never connected: nothing goes."""
    from kestrel.llm.client import ExternalBackendError

    with _client() as c:
        a, _b = _two(c)
        st = _ticked(_db_settings(), a)
        assert consent.online_send_held(st) is None
        with respx.mock(assert_all_called=False) as router:
            router.post(A_URL + "/chat/completions").respond(200, json={})
            with pytest.raises(ExternalBackendError, match="nothing was sent"):
                asyncio.run(_complete(st))
            assert not router.calls


def test_an_address_edited_after_consent_needs_a_new_acceptance():
    from kestrel.llm.client import ExternalBackendError

    with _client() as c:
        _post(c)
        a = _id("Alpha")
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            assert "Connected to Alpha" in _connect(c, "Alpha", A_URL, switch="on").text
        assert _db_settings().llm.hosted_mode.acknowledgement_current
        _post(c, service=a)  # the same address again keeps the acceptance
        assert consent.service_held(_db_settings().llm.backends[a]) is None
        _post(c, service=a, base_url=B_URL, api_key=B_KEY)
        st = _db_settings()
        assert not st.llm.hosted_mode.acknowledgement_current
        assert st.llm.backends[a].base_url == B_URL
        assert consent.service_held(st.llm.backends[a]) is not None
        with respx.mock(assert_all_called=False) as router:
            router.post(B_URL + "/chat/completions").respond(200, json={})
            with pytest.raises(ExternalBackendError):
                asyncio.run(_complete(_ticked(st, a)))
            assert not router.calls
            # Going back to the first address does not bring the old acceptance back.
            _post(c, service=a, base_url=A_URL, api_key=A_KEY)
            assert consent.service_held(_db_settings().llm.backends[a]) is not None


def test_the_action_dialog_names_the_service_and_its_address():
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import online_consent as oc

    with _client() as c:
        _post(c)
    st = _ticked(_db_settings(), _id("Alpha"))
    st.confidential_mode = False

    async def route():
        async with get_sessionmaker()() as s:
            return await oc.online_route(s, st, "tier1")

    assert asyncio.run(route())["provider"] == f"Alpha ({A_URL})"


# ------------------------------------------------------------------------------ remove
def test_remove_takes_the_key_and_the_acceptance_and_moves_no_step_elsewhere():
    from kestrel.llm.client import ExternalBackendError

    with _client() as c:
        a, b = _two(c)
        with respx.mock(assert_all_called=False) as router:
            router.get(B_URL + "/models").respond(200, json=MODELS)
            router.get(A_URL + "/models").respond(200, json=MODELS)
            _connect(c, "Beta", B_URL)
            _connect(c, "Alpha", A_URL, switch="on")
        tiers_before = {k: v for k, v in _rows().items() if "tiers" in k}
        assert any(v == a for v in tiers_before.values())
        with respx.mock(assert_all_called=False) as router:
            r = _post(c, "remove", service=a, base_url="", api_key="")
            assert not router.calls
        assert "Removed Alpha" in r.text
        env = _env()
        assert A_KEY not in env and A_URL not in env and a.removeprefix("other_").upper() not in env
        assert B_KEY in env and B_URL in env
        assert [s.id for s in svc.services()] == [b]
        assert {k: v for k, v in _rows().items() if "tiers" in k} == tiers_before
        st = _db_settings()
        assert st.llm.tiers["tier1"].backend == a and st.llm.backends[a].base_url == ""
        with respx.mock(assert_all_called=False) as router:
            router.route().respond(200, json={})
            with pytest.raises(ExternalBackendError, match="nothing was sent"):
                asyncio.run(_complete(st))
            assert not router.calls
        # Adding a service again at the old address starts with no acceptance.
        _post(c)
        assert consent.service_held(config.load_settings().llm.backends[_id("Alpha")])


def test_a_request_after_a_remove_or_an_edit_is_refused_at_the_door():
    """A task that was running holds the settings it started with: its next request is held."""
    from kestrel.llm import egress
    from kestrel.llm.client import OnlineSendHeld

    async def send(settings, url, **kw):
        async with httpx.AsyncClient() as http:
            return await egress.send(http, url + "/chat/completions", purpose="inference",
                                     json={}, headers={}, settings=settings, **kw)

    with _client() as c:
        a, _b = _two(c)
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            _connect(c, "Alpha", A_URL, switch="on")
        running = _db_settings()
        alpha = running.llm.backends[a]  # the door is asked about the backend itself
        with respx.mock(assert_all_called=False) as router:
            sent = router.post(A_URL + "/chat/completions").respond(200, json={})
            asyncio.run(send(running, A_URL, online=True, what="x", backend=alpha))
            assert sent.call_count == 1  # accepted: it goes
            _post(c, service=a, base_url="https://moved.example/v1", api_key=A_KEY)
            # The edit cleared the tick; connecting the other service ticks it again, so
            # only the question about this service stands between the task and a send.
            router.get(B_URL + "/models").respond(200, json=MODELS)
            assert "Connected to Beta" in _connect(c, "Beta", B_URL, switch="on").text
            assert asyncio.run(consent.inference_now(running)).allowed
            with pytest.raises(OnlineSendHeld, match="nothing was sent"):
                asyncio.run(send(running, A_URL, online=True, what="x", backend=alpha))
            _post(c, "remove", service=a)
            assert asyncio.run(consent.inference_now(running)).allowed
            with pytest.raises(OnlineSendHeld, match="nothing was sent"):
                asyncio.run(send(running, A_URL, online=True, what="x", backend=alpha))
            assert sent.call_count == 1


@pytest.mark.parametrize("left", ["API_KEY", "URL_SECRET", "NAME_SECRET", "ACCEPTED_SECRET"])
def test_a_half_written_or_half_removed_service_is_listed_unsendable_and_removable(left):
    """A restart in the middle of a save or a remove leaves any one entry behind."""
    sid = "AB12CD"
    value = {"URL_SECRET": A_URL, "ACCEPTED_SECRET": A_URL, "NAME_SECRET": "QWxwaGE"}.get(
        left, A_KEY)
    prov.write_secret(f"OTHER_SERVICE_{sid}_{left}", value)
    with _client() as c:
        assert [s.id for s in svc.services()] == ["other_ab12cd"]
        backend = config.load_settings().llm.backends.get("other_ab12cd")
        assert backend is None or consent.service_held(backend) is not None
        assert 'data-testid="st-own-remove"' in c.get("/settings/computer/mode").text
        _post(c, "remove", service="other_ab12cd")
    assert not svc.services() and sid not in _env()


def test_a_remove_stopped_part_way_can_be_pressed_again(monkeypatch):
    with _client() as c:
        _post(c)
        a = _id("Alpha")
        original = prov.write_secret

        def failing(name, value):
            if name.endswith("URL_SECRET"):
                raise OSError("disk")
            original(name, value)

        monkeypatch.setattr(prov, "write_secret", failing)
        r = _post(c, "remove", service=a)
        assert "Removed" not in r.text and "not removed" in r.text
        monkeypatch.setattr(prov, "write_secret", original)
        assert A_KEY not in _env()  # the key and the acceptance go first
        assert consent.service_held(config.load_settings().llm.backends[a]) is not None
        assert "Removed Alpha" in _post(c, "remove", service=a).text
    assert not svc.services()


# ------------------------------------------------------------------------------ backup
def test_a_backup_carries_no_service_and_a_restored_step_reaches_none(tmp_path):
    from kestrel.llm.client import ExternalBackendError
    from kestrel.services.backup import create_backup

    with _client() as c:
        a, _b = _two(c)
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            _connect(c, "Alpha", A_URL, switch="on")
        with zipfile.ZipFile(create_backup(tmp_path / "backups")) as z:
            assert not any(n.endswith(".env") for n in z.namelist())
            for n in z.namelist():
                data = z.read(n)
                for private in (A_URL, B_URL, A_KEY, B_KEY, "alpha-models.example"):
                    assert private.encode() not in data, n
        # The other install: the rows travelled, the private store did not. It has a service
        # of its own, which the restored step must not reach.
        paths.dotenv_path().unlink()
        config._dotenv_state["mtime"] = None
        _post(c, name="Theirs", base_url=B_URL, api_key=B_KEY)
        st = _ticked(_db_settings(), a)
        assert st.llm.backends[a].base_url == ""
        with respx.mock(assert_all_called=False) as router:
            router.route().respond(200, json={})
            with pytest.raises(ExternalBackendError, match="nothing was sent"):
                asyncio.run(_complete(st))
            assert not router.calls


# ------------------------------------------------------------------- address shapes
@pytest.mark.parametrize("url", [
    "http://alpha-models.example/v1", "http://10.0.0.5/v1",
    "https://someone@alpha-models.example/v1", "https://someone:word@alpha-models.example/v1",
])
def test_http_and_an_address_with_a_login_are_refused(url):
    with _client() as c, respx.mock(assert_all_called=False) as router:
        for op in ("test", "save"):
            response = _post(c, op, base_url=url)
            result = BeautifulSoup(response.text, "html.parser").select_one(
                '[data-testid="st-key-result"]',
            )
            assert "st-res__t--bad" in result["class"] and "saved" not in result.get_text()
        assert not router.calls
    assert not svc.services() and not _env()


def test_a_redirect_is_not_followed_and_the_key_goes_nowhere_else():
    with _client() as c, respx.mock(assert_all_called=False) as router:
        first = router.get(A_URL + "/models").respond(
            302, headers={"location": "https://elsewhere.example/v1/models"})
        second = router.get("https://elsewhere.example/v1/models").respond(200, json=MODELS)
        r = _post(c, "test")
        assert "connection failed" in r.text
        assert first.call_count == 1 and not second.called


def test_a_private_network_address_is_an_online_service_like_a_public_one():
    from kestrel.config import BackendConfig
    from kestrel.llm.client import ExternalBackendError

    private = "https://10.0.0.5/v1"
    with _client() as c:
        _post(c, base_url=private)
        a = _id("Alpha")
        st = _ticked(_db_settings(), a)
        assert st.llm.backends[a].external and consent.tier_goes_online(st, "tier1")
        with respx.mock(assert_all_called=False) as router:
            router.route().respond(200, json={})
            with pytest.raises(ExternalBackendError, match="nothing was sent"):
                asyncio.run(_complete(st))  # saved, never accepted
            assert not router.calls
        # A server on the network (no consent there) cannot be given this service's key.
        env = st.llm.backends[a].api_key_env
        assert env in prov.online_key_env_names()
        assert BackendConfig(base_url="http://192.168.1.20:8000/v1", api_key_env=env
                             ).api_key_env is None


# ------------------------------------------------------------------------ old installs
def _as_the_old_connect_left_it():
    """The setting rows the Connect form of the version before this one wrote for Other service:
    the tick, the steps on `other`, and the picks recorded as defaults. None of them holds the
    address, and the hosted steps form and the Models page write the same rows."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Setting
    from kestrel.services import hosted_models as hm

    terms = _db_settings().llm.hosted_mode.disclosure_terms()

    async def go():
        async with get_sessionmaker()() as s:
            rows = {**consent.turn_on_rows("2026-12-01T00:00:00+00:00", terms),
                    **consent.assign_step_rows("tier1", "other", "custom-chat", online=True),
                    hm.DEFAULTS_KEY: {"tier1": {"backend": "other", "model": "custom-chat"}}}
            for key, value in rows.items():
                await s.merge(Setting(key=key, value=value))
            await s.commit()

    asyncio.run(go())


@pytest.mark.parametrize("connected_before", [False, True])
def test_an_old_install_keeps_its_service_and_key_and_is_asked_once(connected_before):
    """Missing evidence holds (round 1, blocker 1): nothing the version before this one stored
    says that the person accepted Other service at this address, so the first service of an old
    install keeps its address and key with no action and sends nothing until it is connected
    once on Models, where its address is shown."""
    from kestrel.llm.client import ExternalBackendError

    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    before = _env()
    with _client() as c:
        if connected_before:
            _as_the_old_connect_left_it()
        st = _ticked(_db_settings(), "other")
        assert st.llm.backends["other"].base_url == OLD_URL
        assert st.llm.backends["other"].api_key_env == svc.KEY_ENV
        assert consent.online_send_held(st) is None  # the tick alone would let it go
        assert consent.service_held(st.llm.backends["other"]) == consent.SERVICE_NOT_ACCEPTED
        with respx.mock(assert_all_called=False) as router:
            router.post(OLD_URL + "/chat/completions").respond(500)
            with pytest.raises(ExternalBackendError, match="nothing was sent"):
                asyncio.run(_complete(st))
            assert not router.calls
        page = c.get("/settings/computer/mode").text
        assert "Other service" in page and OLD_URL in page
        assert [(s.id, s.name, s.has_key, s.accepted) for s in svc.services()] == [
            ("other", "Other service", True, False)]
        assert _env() == before  # reading it wrote nothing, and nothing has to be typed again
        # Asked once: Connect on Models shows the address, and the old key is the one used.
        with respx.mock(assert_all_called=False) as router:
            router.get(OLD_URL + "/models").respond(200, json=MODELS)
            assert "Connected to Other service" in _connect(
                c, "Other service", OLD_URL, switch="on").text
        st = _ticked(_db_settings(), "other")
        assert consent.service_held(st.llm.backends["other"]) is None
        with respx.mock(assert_all_called=False) as router:
            sent = router.post(OLD_URL + "/chat/completions").respond(500)
            with pytest.raises(Exception) as caught:  # noqa: PT011 - any failure of the 500
                asyncio.run(_complete(st))
            assert "nothing was sent" not in str(caught.value) and sent.called
            assert sent.calls.last.request.headers["authorization"] == f"Bearer {OLD_KEY}"
        # A second service beside it; the old one is untouched.
        _post(c)
        assert consent.service_held(_db_settings().llm.backends["other"]) is None
        assert OLD_KEY in _env() and OLD_URL in _env()


def test_a_first_save_without_a_service_field_is_not_accepted_either():
    """A request that names no service saves the first one (the form of the version before
    this one): its address and key are kept, and it is no more accepted than any other."""
    with _client() as c:
        r = c.post("/settings/computer/key", data={
            "provider": "other", "op": "save", "base_url": A_URL, "api_key": A_KEY})
        assert "saved" in r.text
        assert [(s.id, s.accepted) for s in svc.services()] == [("other", False)]
        st = _ticked(_db_settings(), "other")
        assert consent.service_held(st.llm.backends["other"]) == consent.SERVICE_NOT_ACCEPTED
        with respx.mock(assert_all_called=False) as router:
            router.post(A_URL + "/chat/completions").respond(200, json={})
            with pytest.raises(Exception, match="nothing was sent"):
                asyncio.run(_complete(st))
            assert not router.calls


def test_the_old_service_once_edited_needs_its_own_acceptance():
    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    with _client() as c:
        _post(c, service="other", name="", base_url=B_URL, api_key=B_KEY)
        assert consent.service_held(_db_settings().llm.backends["other"]) is not None
        _post(c, "remove", service="other")
        assert not svc.services()
        _post(c, service="other", name="", base_url=OLD_URL, api_key=OLD_KEY)
        assert consent.service_held(_db_settings().llm.backends["other"]) is not None


# ---------------------------------------------------------------- no key anywhere
def test_no_key_or_address_in_a_log_a_page_or_the_diagnostics(caplog):
    from kestrel.services.diagnostics import (
        make_scrubber,
        redacted_settings_yaml,
        saved_secret_values,
    )

    caplog.set_level(logging.DEBUG)
    with _client() as c:
        pages = []
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            router.get(B_URL + "/models").respond(401)
            pages.append(_post(c, "test").text)
            a, b = _two(c)
            pages.append(_post(c, "test", service=b, name="Beta", base_url=B_URL,
                               api_key="").text)
            pages.append(_connect(c, "Alpha", A_URL).text)
        logging.getLogger("own-services-test").info("to %s with %s and %s", B_URL, A_KEY, B_KEY)
        pages += [c.get(p).text for p in ("/settings/computer/mode", "/models/online",
                                          "/settings/hosted/review")]
        exported = make_scrubber({}, saved_secret_values())(
            redacted_settings_yaml(_db_settings()))
        pages.append(_post(c, "remove", service=a).text)
    for key in (A_KEY, B_KEY):
        assert key not in caplog.text and key not in exported
        assert all(key not in page for page in pages)
    for private in (A_URL, B_URL, "alpha-models.example", "beta-models.example"):
        assert private not in caplog.text and private not in exported
    assert f"{a}:" in exported and f"{b}:" in exported


def test_a_form_that_does_not_show_the_address_connects_no_own_service():
    """Settings > Online models has a Connect form with no address on it: the tick there is
    not for an address, so it accepts no service of the person's own."""
    with _client() as c, respx.mock(assert_all_called=False) as router:
        _post(c)
        a = _id("Alpha")
        r = c.post("/settings/hosted/connect", data={"provider": a, "ack": "on", "switch": "on"})
        assert "on Models, where its address is shown" in unescape(r.text)
        assert not router.calls
        assert consent.service_held(config.load_settings().llm.backends[a]) is not None
        assert not _db_settings().llm.hosted_mode.acknowledged_at


def test_a_send_confirmed_item_by_item_still_needs_the_saved_address():
    """A confirmed deeper read needs no standing acceptance, but a client that still holds the
    old address after an edit or a remove must not send: the key in the store is no longer the
    one entered for that address."""
    with _client() as c:
        _post(c)
        a = _id("Alpha")
        held = config.load_settings().llm.backends[a]
        assert consent.service_held(held) == consent.SERVICE_NOT_ACCEPTED
        assert consent.service_held(held, confirmed=True) is None
        _post(c, service=a, base_url=B_URL, api_key=B_KEY)
        assert consent.service_held(held, confirmed=True) == consent.SERVICE_GONE
        _post(c, "remove", service=a)
        assert consent.service_held(held, confirmed=True) == consent.SERVICE_GONE


# --------------------------------- a key is handed only to its own address (round 1, blocker 5)
def _a_hand_written_backend_naming_the_first_services_key():
    import yaml

    target = paths.config_dir() / "settings.yml"
    target.parent.mkdir(parents=True, exist_ok=True)
    tree = yaml.safe_load(
        (paths.packaged_config() / "settings.yml").read_text(encoding="utf-8"))
    tree["llm"]["backends"]["elsewhere"] = {
        "base_url": B_URL, "external": True, "api_key_env": svc.KEY_ENV}
    tree["llm"]["tiers"]["tier1"]["backend"] = "elsewhere"
    target.write_text(yaml.safe_dump(tree), encoding="utf-8")


def test_a_hand_written_backend_never_gets_a_services_key_on_any_path():
    """settings.yml names the first service's key for a backend at another address. The key
    was entered for the service's address, so no path hands it to that backend: not the
    command line's key check, not the pages' key check, not a scoring request."""
    from typer.testing import CliRunner

    from kestrel.cli import app

    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    _a_hand_written_backend_naming_the_first_services_key()
    with _client() as c, respx.mock(assert_all_called=False) as router:
        router.get(B_URL + "/models").respond(200, json=MODELS)
        router.post(B_URL + "/chat/completions").respond(200, json={})
        st = _db_settings()
        assert st.llm.backends["elsewhere"].base_url == B_URL
        assert st.llm.backends["elsewhere"].api_key_env is None
        assert st.llm.backends["other"].api_key_env == svc.KEY_ENV  # its own address keeps it
        out = CliRunner().invoke(app, ["provider", "test", "--backend", "elsewhere"])
        assert out.exit_code != 0
        c.post("/settings/hosted/test", data={"backend": "elsewhere"})
        with contextlib.suppress(Exception):  # whether it goes is the tick's question
            asyncio.run(_complete(_ticked(st, "elsewhere")))
        assert not [call for call in router.calls if OLD_KEY in str(call.request.headers)]


def test_saving_a_key_for_that_backend_does_not_replace_the_services_key():
    from typer.testing import CliRunner

    from kestrel.cli import app

    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    _a_hand_written_backend_naming_the_first_services_key()
    with _client() as c:
        c.post("/settings/hosted/key", data={"backend": "elsewhere", "api_key": B_KEY})
        assert prov.secret_value(svc.KEY_ENV) == OLD_KEY
        out = CliRunner().invoke(app, ["provider", "set-key", "elsewhere", "--key", B_KEY])
        assert out.exit_code != 0
        assert prov.secret_value(svc.KEY_ENV) == OLD_KEY and B_KEY not in _env()


# ------------------------- decided by the service and its exact address (round 1, 2 to 4)
OAI = "https://api.openai.com/v1"


def _visible(html: str) -> str:
    """The words a person reads on a page: no tag, attribute, script or style."""
    import re

    bare = re.sub(r"<(script|style).*?</\1>", " ", html, flags=re.S)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", bare)))


def _connect_alpha(c):
    with respx.mock(assert_all_called=False) as router:
        router.get(A_URL + "/models").respond(200, json=MODELS)
        assert "Connected to Alpha" in _connect(c, "Alpha", A_URL, switch="on").text


def _sent(settings, url) -> bool:
    with respx.mock(assert_all_called=False) as router:
        there = router.post(url + "/chat/completions").respond(500)
        with contextlib.suppress(Exception):
            asyncio.run(_complete(settings))
        return there.called


def test_the_models_key_form_posts_the_address_and_a_key_typed_for_it_goes_nowhere_else():
    """The page showed A; another window moved the service to B. A key typed for A is neither
    tested against B nor saved beside it, and a typed key with no address is refused."""
    with _client() as c:
        _post(c)
        a = _id("Alpha")
        page = c.get("/models/online").text
        assert f'name="address.{a}" value="{A_URL}"' in page
        assert "saved" in _post(c, service=a, base_url=B_URL, api_key=B_KEY).text
        before = _env()
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            router.get(B_URL + "/models").respond(200, json=MODELS)
            for op in ("test", "save"):
                stale = c.post("/models/online/key", data={
                    "provider": a, "op": op, "api_key": A_KEY, f"address.{a}": A_URL})
                assert "address changed" in unescape(stale.text)
                bare = c.post("/models/online/key",
                              data={"provider": a, "op": op, "api_key": A_KEY})
                assert "address changed" in unescape(bare.text)
            assert not router.calls and _env() == before
            # The address the service has now, and its own key: that is the pair.
            ok = c.post("/models/online/key", data={
                "provider": a, "op": "test", "api_key": B_KEY, f"address.{a}": B_URL})
            assert "connection works" in ok.text
            assert [str(call.request.url) for call in router.calls] == [B_URL + "/models"]
            assert router.calls.last.request.headers["authorization"] == f"Bearer {B_KEY}"


def test_connect_without_the_address_field_accepts_nothing():
    with _client() as c, respx.mock(assert_all_called=False) as router:
        _post(c)
        a = _id("Alpha")
        r = c.post("/models/online/connect", data={"service": a, "ack": "on", "switch": "on"})
        assert "Connected" not in r.text and "Nothing was saved" in unescape(r.text)
        assert not router.calls
        assert consent.service_held(_db_settings().llm.backends[a]) is not None


def test_an_acceptance_refused_for_a_changed_address_is_not_a_key_that_was_not_saved():
    """ONL-009 tells the person to paste the key again. An acceptance refused because the
    address is no longer the saved one is not that: its caller says the service changed
    (hosted_connect.CHANGED_MEANWHILE), so the refusal carries no code of its own
    (D-ERR-39204)."""
    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    with pytest.raises(ValueError, match="saved address") as caught:
        consent.accept_service(svc.KEY_ENV, "https://moved.example/v1")
    assert not isinstance(caught.value, prov.SecretWriteError)
    assert getattr(caught.value, "code", None) is None
    assert not svc.services()[0].accepted


def test_the_door_refuses_a_read_with_the_saved_key_from_a_service_never_accepted():
    """The model list is a read with the saved key (provider_read). Its callers ask first; the
    door asks too, so a caller that forgets sends nothing (D-PRIV-39205)."""
    from kestrel.llm.client import ExternalBackendError

    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    with _client():
        backend = _db_settings().llm.backends["other"]
        assert consent.service_held(backend) == consent.SERVICE_NOT_ACCEPTED
        with respx.mock(assert_all_called=False) as router:
            router.get(OLD_URL + "/models").respond(200, json=MODELS)
            with pytest.raises(ExternalBackendError, match="nothing was sent"):
                asyncio.run(prov.list_models(backend, purpose="provider_read"))
            assert not router.calls


def test_the_door_refuses_a_key_check_at_an_address_the_service_has_left():
    """The settings were read, then the service's address was changed: a key check built from
    the old settings (the command line's, setup's) does not carry the saved key to the old
    address. A check at the saved address still goes, accepted or not (D-PRIV-39205)."""
    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    with _client():
        backend = _db_settings().llm.backends["other"]
        with respx.mock(assert_all_called=False) as router:
            there = router.get(OLD_URL + "/models").respond(200, json=MODELS)
            assert asyncio.run(prov.verify_key(backend, purpose="key_check")).ok
            assert there.call_count == 1  # never accepted, and a Test is still allowed
            prov.write_secret(svc.URL_ENV, "https://moved.example/v1")
            status = asyncio.run(prov.verify_key(backend, purpose="key_check"))
            assert not status.ok
            assert there.call_count == 1
            assert status.detail == consent.SERVICE_GONE  # the real reason, in words


def test_a_key_check_of_a_removed_service_says_so_in_words():
    """The settings were read, then the service was removed: the check sends nothing and says
    the service is gone, not the name of an internal entry (D-ERR-39209)."""
    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    with _client():
        backend = _db_settings().llm.backends["other"]
        assert svc.remove("other", _db_settings())["ok"]
        with respx.mock(assert_all_called=False) as router:
            router.get(OLD_URL + "/models").respond(200, json=MODELS)
            status = asyncio.run(prov.verify_key(backend, purpose="key_check"))
            assert not router.calls
    assert not status.ok and status.detail == consent.SERVICE_GONE


def test_the_balance_read_does_not_carry_a_saved_key_to_a_service_never_accepted():
    """A hand-written backend of the OpenRouter kind that names a service's saved key: the
    balance read is a read with the saved key, and the door is told whose it is (D-PRIV-39205)."""
    from kestrel.config import BackendConfig
    from kestrel.services import hosted_balance

    prov.write_secret(svc.URL_ENV, OLD_URL)
    prov.write_secret(svc.KEY_ENV, OLD_KEY)
    with _client():
        backend = BackendConfig(base_url=OLD_URL, external=True, provider="openrouter",
                                api_key_env=svc.KEY_ENV)
        assert consent.service_held(backend) == consent.SERVICE_NOT_ACCEPTED
        with respx.mock(assert_all_called=False) as router:
            router.get(OLD_URL + "/key").respond(200, json={"data": {}})
            reading = asyncio.run(hosted_balance._fetch(backend))
            assert not router.calls
    assert not reading.ok


@pytest.mark.parametrize("act", ["edit", "remove"])
def test_a_change_made_while_connect_runs_is_not_reported_as_connected(monkeypatch, act):
    with _client() as c:
        _post(c)
        a = _id("Alpha")

        async def list_models(backend, *, purpose):
            if act == "edit":
                prov.write_secret(svc._stem(a) + "URL_SECRET", B_URL)
            else:
                svc.remove(a, config.load_settings())
            return [prov.ModelInfo(id="custom-chat")]

        async def verify_key(backend, *, purpose):
            return prov.KeyStatus(True, "generic", "ok")

        monkeypatch.setattr(prov, "list_models", list_models)
        monkeypatch.setattr(prov, "verify_key", verify_key)
        r = _connect(c, "Alpha", A_URL, switch="on")
        assert "Connected" not in r.text and "Nothing" in unescape(r.text)
        assert not any(s.accepted for s in svc.services())
        assert _db_settings().llm.tiers["tier1"].backend != a


def test_a_neighbour_at_a_shorter_address_does_not_hold_an_accepted_service():
    with _client() as c:
        assert "saved" in _post(c, name="Short", base_url="https://alpha-models.example").text
        assert "saved" in _post(c, name="Long", base_url=A_URL, api_key=B_KEY).text
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            assert "Connected to Long" in _connect(c, "Long", A_URL, switch="on").text
        st = _db_settings()
        assert st.llm.tiers["tier1"].backend == _id("Long")
        assert _sent(st, A_URL)
        assert not _sent(_ticked(_db_settings(), _id("Short")), "https://alpha-models.example")


def test_a_service_at_a_shipped_providers_host_does_not_stop_that_provider():
    with _client() as c:
        with respx.mock(assert_all_called=False) as router:
            router.get(url__startswith=OAI + "/models").respond(
                200, json={"data": [{"id": "gpt-5"}, {"id": "gpt-5-mini"}]})
            r = c.post("/settings/hosted/connect", data={
                "provider": "openai", "api_key": "sk-test-openai-123456", "ack": "on",
                "switch": "on"})
            assert "Connected to OpenAI" in r.text
        assert _sent(_db_settings(), OAI)
        assert "saved" in _post(c, name="Mine", base_url="https://api.openai.com").text
        assert _sent(_db_settings(), OAI)


@pytest.mark.parametrize("typed", [
    "HTTPS://ALPHA-Models.example:443/v1/", "https://alpha-models.example:443/v1"])
def test_one_form_of_an_address_is_stored_compared_accepted_and_sent_to(typed):
    with _client() as c:
        assert "saved" in _post(c, base_url=typed).text
        a = _id("Alpha")
        assert svc.services()[0].address == A_URL
        assert _db_settings().llm.backends[a].base_url == A_URL
        twin = _post(c, name="Second", base_url=A_URL, api_key=B_KEY)
        assert "already have a service at this address" in twin.text
        assert f'name="address" value="{A_URL}"' in c.get("/models/online").text
        _connect_alpha(c)
        st = _db_settings()
        assert consent.service_held(st.llm.backends[a]) is None
        assert _sent(st, A_URL)


def test_an_address_stored_in_another_form_by_an_earlier_build_still_matches():
    prov.write_secret("OTHER_SERVICE_AB12CD_URL_SECRET", "https://alpha-models.example:443/v1")
    prov.write_secret("OTHER_SERVICE_AB12CD_API_KEY", A_KEY)
    with _client() as c:
        assert svc.services()[0].address == A_URL
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            assert "Connected" in _connect(c, "Other service", A_URL, switch="on").text
        assert _sent(_db_settings(), A_URL)


CONSENT_PAGES = ["/scan/choose"]
PAGES = [*CONSENT_PAGES, "/rescore/choose", "/rescore/choose?ids=1", "/", "/models",
         "/models/online", "/bench", "/bench/panel", "/runs",
         "/settings", "/settings/computer/mode", "/settings/hosted/review"]


def test_the_run_dialogs_ask_by_the_services_name_and_address():
    with _client() as c:
        _post(c)
        _connect_alpha(c)
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            for path in CONSENT_PAGES:
                words = _visible(c.get(path).text)
                assert f"Send this to Alpha ({A_URL})?" in words, path


def test_no_page_shows_the_id_of_a_service_of_your_own():
    import re

    with _client() as c:
        a, b = _two(c)
        _connect_alpha(c)
        with respx.mock(assert_all_called=False) as router:
            router.get(A_URL + "/models").respond(200, json=MODELS)
            for path in PAGES:
                r = c.get(path)
                assert r.status_code == 200, path
                assert not re.findall(r"(?i)other[_ ][0-9a-f]{6}", _visible(r.text)), path
            assert "Alpha" in _visible(c.get("/models").text)
            # The readout beside the menu is drawn by script from this answer.
            from kestrel.web.routes_control import _provider_name

            assert (_provider_name(a), _provider_name(b)) == ("Alpha", "Beta")
            assert _provider_name("openrouter") == "OpenRouter"


def test_the_action_dialog_survives_a_hand_written_backend():
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import online_consent as oc

    _a_hand_written_backend_naming_the_first_services_key()
    with _client():
        st = _ticked(_db_settings(), "elsewhere")

    async def route():
        async with get_sessionmaker()() as s:
            return await oc.online_route(s, st, "tier1")

    assert asyncio.run(route())["provider"] == "elsewhere"


def test_the_keys_row_of_a_service_points_to_where_its_key_lives():
    with _client() as c, respx.mock(assert_all_called=False) as router:
        _post(c)
        before = _env()
        r = c.post("/settings/hosted/keybox",
                   data={"provider": _id("Alpha"), "op": "save", "api_key": B_KEY})
        assert "beside its address" in unescape(r.text) and "Choose a provider" not in r.text
        assert _env() == before and not router.calls


def test_a_private_store_that_cannot_be_read_sends_nothing_and_says_so_plainly():
    from kestrel.llm.client import ExternalBackendError

    with _client() as c:
        _post(c)
        _connect_alpha(c)
        st = _db_settings()
        assert consent.service_held(st.llm.backends[_id("Alpha")]) is None
        paths.dotenv_path().write_bytes(b"\xff\xfe\x00\x81" * 30)
        config._dotenv_state["mtime"] = None
        with respx.mock(assert_all_called=False) as router:
            router.post(A_URL + "/chat/completions").respond(200, json={})
            with pytest.raises(ExternalBackendError, match="nothing was sent"):
                asyncio.run(_complete(st))
            assert not router.calls
