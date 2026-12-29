"""Graphics memory safeguards (the safe set of the video memory audit, D-VRAM-1 to D-VRAM-4).

INVARIANTS:
- A local tier the person has not given a parallel count runs at most its hardware profile's
  count (models.yml), so the Ollama parallel setting Kestrel offers follows the profile, not a
  fixed 4. A count the person chose, an online tier and an install with no profile are unchanged.
- The doctor's model fit check counts the KV cache Ollama allocates for the context baked into a
  derived model times the parallel setting Ollama reads, and warns (CHK-026) when that exceeds
  the memory budget.
- After a run, and on quit, Kestrel unloads only its own configured local models that Ollama
  reports loaded, with every request bounded in time; another program's model is never touched.
- Test browsers on Windows launch with --disable-gpu (tests only).

Invented data only; no network (Ollama is an httpx MockTransport)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

from kestrel import doctor
from kestrel.config import load_settings
from kestrel.llm import profiles
from kestrel.llm.profiles import Hardware
from kestrel.services import ollama_env as oe

GIB = 1024**3


# ------------------------------------------------------------------------------------ helpers
def _use_profile(name: str) -> None:
    profiles.save_active_profile(name, "test")


class _Env(oe.Backend):
    """An Ollama environment that holds one OLLAMA_NUM_PARALLEL value, or fails to read."""

    def __init__(self, value: str | None, error: Exception | None = None) -> None:
        self.value = value
        self.error = error
        self.extra = {}

    def read(self, name: str) -> str | None:
        if self.error is not None:
            raise self.error
        return self.value if name == oe.PARALLEL else None


@pytest.fixture
def env():
    """Push a fake Ollama environment; popped after the test."""
    pushed: list[oe.Backend] = []

    def _push(value: str | None, error: Exception | None = None) -> None:
        be = _Env(value, error)
        oe._override.append(be)
        pushed.append(be)

    yield _push
    for be in pushed:
        oe._override.remove(be)


class _Rep:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str, tuple, dict]] = []

    def add(self, name: str, status: str, detail: str = "", *rest: Any, **kw: Any) -> None:
        self.rows.append((name, status, detail, rest, kw))

    def fit(self) -> tuple[str, str, dict]:
        rows = [r for r in self.rows if r[0] == "Model fit"]
        assert len(rows) == 1, rows
        return rows[0][1], rows[0][2], rows[0][4]


class _NoShow:
    """Ollama is not answering /api/show, so sizes come from models.yml."""

    def show(self, model: str) -> dict:
        raise httpx.ConnectError("not running")


def _gpu(monkeypatch, vram_gb: float) -> None:
    monkeypatch.setattr(
        profiles,
        "detect_hardware",
        lambda: Hardware(os="windows", gpu_vendor="nvidia", vram_gb=vram_gb, ram_gb=64.0),
    )


# ======================================================== S1: profile concurrency (D-VRAM-1)
def test_an_install_with_no_profile_keeps_the_shipped_counts():
    s = load_settings()
    assert (s.concurrency.tier1, s.concurrency.tier2, s.concurrency.embed) == (4, 2, 4)
    assert oe.need_for(s) == 4


@pytest.mark.parametrize(
    "profile,expected",
    [
        ("gpu_12gb", (2, 1, 2)),
        ("cpu_8gb", (1, 1, 1)),
        ("mac_16gb", (2, 1, 2)),
        ("mac_32gb", (3, 2, 3)),
        # At most the limit each profile declares (D-LLM-38201).
        ("gpu_16gb", (1, 1, 1)),
        ("gpu_24gb", (2, 2, 2)),
        ("mac_64gb", (4, 2, 4)),
    ],
)
def test_a_local_profile_sets_the_counts_nobody_chose(profile, expected):
    _use_profile(profile)
    s = load_settings()
    assert (s.concurrency.tier1, s.concurrency.tier2, s.concurrency.embed) == expected
    # The Ollama parallel count Kestrel offers to set follows the same profile.
    assert oe.need_for(s) == max(expected)


def test_a_count_the_person_chose_is_kept():
    _use_profile("gpu_12gb")
    s = load_settings(db_overrides={"concurrency": {"tier1": 4, "tier2": 2}})
    assert (s.concurrency.tier1, s.concurrency.tier2) == (4, 2)
    assert s.concurrency.embed == 2  # not chosen, so it follows the profile


def test_an_environment_count_is_a_choice(monkeypatch):
    _use_profile("cpu_8gb")
    monkeypatch.setenv("KESTREL_CONCURRENCY__TIER1", "4")
    s = load_settings()
    assert (s.concurrency.tier1, s.concurrency.tier2) == (4, 1)


def test_a_profile_never_raises_a_count():
    _use_profile("gpu_24gb")
    s = load_settings(db_overrides={"concurrency": {"tier1": 1}})
    assert (s.concurrency.tier1, s.concurrency.tier2) == (1, 2)


def test_the_hosted_profile_changes_nothing():
    _use_profile(profiles.HOSTED_PROFILE)
    s = load_settings()
    assert (s.concurrency.tier1, s.concurrency.tier2, s.concurrency.embed) == (4, 2, 4)


def test_an_unknown_profile_name_changes_nothing():
    _use_profile("no_such_profile")
    s = load_settings()
    assert (s.concurrency.tier1, s.concurrency.tier2, s.concurrency.embed) == (4, 2, 4)


def test_an_online_tier_is_not_capped_by_the_profile():
    _use_profile("cpu_8gb")
    s = load_settings(
        db_overrides={
            "llm": {"tiers": {"tier1": {"backend": "frontier", "model": "vendor/invented"}}}
        }
    )
    assert s.concurrency.tier1 == 4  # online: this computer's memory is not used
    assert s.concurrency.tier2 == 1


def test_the_profile_change_is_seen_on_the_next_load():
    _use_profile("mac_64gb")
    assert load_settings().concurrency.tier1 == 4
    _use_profile("cpu_8gb")
    assert load_settings().concurrency.tier1 == 1


def test_saving_the_speed_form_unchanged_keeps_the_profile_count_automatic():
    """The Speed card shows the profile's counts until the person sets them. Saving it unchanged
    must not store them as a choice, so a later profile change still applies."""
    from fastapi.testclient import TestClient

    from kestrel.db.engine import get_sessionmaker
    from kestrel.services.setting_overrides import load_settings_with_db
    from kestrel.web.app import build_app
    from tests import role_seed

    async def seeded():
        await role_seed.seed_async()

    async def effective():
        async with get_sessionmaker()() as s:
            return await load_settings_with_db(s)

    asyncio.run(seeded())
    _use_profile("cpu_8gb")
    with TestClient(build_app(worker=False)) as c:
        assert c.post("/models/speed", data={"tier1": "1", "tier2": "1"}).status_code == 200
    _use_profile("mac_64gb")
    after = asyncio.run(effective())
    assert (after.concurrency.tier1, after.concurrency.tier2) == (4, 2)
    # A count the person does type stays theirs.
    with TestClient(build_app(worker=False)) as c:
        c.post("/models/speed", data={"tier1": "3", "tier2": "2"})
    _use_profile("cpu_8gb")
    chosen = asyncio.run(effective())
    assert (chosen.concurrency.tier1, chosen.concurrency.tier2) == (3, 1)


# ============================================================ S3: fit check counts KV (D-VRAM-2)
def test_the_kv_table_covers_every_local_base_tag():
    cat = profiles.load_catalog()
    tiers = {
        t
        for p in cat.profiles.values()
        if not p.hosted
        for t in (p.models.for_tier(x) for x in profiles.DERIVED_TIERS)
        if t
    }
    assert tiers and tiers <= set(cat.kv_bytes_per_token)


def test_the_settings_layer_reads_the_same_counts_as_the_catalog():
    """config.profile_counts_for parses models.yml on its own (the settings layer imports nothing
    above it); it must give the catalog's answer for every profile."""
    from kestrel import config

    cat = profiles.load_catalog()
    for name, prof in cat.profiles.items():
        c = prof.concurrency
        expected = None if prof.hosted else (min(c.tier1, c.parallel), min(c.tier2, c.parallel))
        assert config.profile_counts_for(name) == expected, name
    assert config.profile_counts_for("no_such_profile") is None


@pytest.mark.parametrize(
    "profile",
    [
        "kind: hosted\n    models: {tier1: a, tier2: b}",  # hosted by its kind alone
        "kind: gpu\n    models: {tier1: null, tier2: null}",  # no local model at all
        "kind: gpu\n    models: {tier1: a, tier2: b}\n    concurrency: {tier1: 0, tier2: 1}",
        "kind: gpu\n    models: {tier1: a, tier2: b}\n    concurrency: {tier1: true, tier2: 1}",
    ],
)
def test_the_settings_layer_reads_no_counts_from_a_profile_that_runs_nothing_here(
    monkeypatch, tmp_path, profile
):
    from kestrel import config

    base = "    concurrency: {tier1: 2, tier2: 1}\n" if "concurrency" not in profile else ""
    (tmp_path / "models.yml").write_text(
        f"profiles:\n  invented:\n    {profile}\n{base}", encoding="utf-8"
    )
    monkeypatch.setattr(config.paths, "packaged_config", lambda: tmp_path)
    assert config.profile_counts_for("invented") is None


def test_the_settings_layer_reads_the_counts_of_a_local_profile(monkeypatch, tmp_path):
    from kestrel import config

    (tmp_path / "models.yml").write_text(
        "profiles:\n  invented:\n    kind: gpu\n    models: {tier1: a, tier2: b}\n"
        "    concurrency: {tier1: 3, tier2: 1}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config.paths, "packaged_config", lambda: tmp_path)
    assert config.profile_counts_for("invented") == (3, 1)


def test_kv_cache_grows_with_context_and_parallel():
    cat = profiles.load_catalog()
    per = cat.kv_bytes_per_token["qwen3:14b"]
    assert profiles.kv_cache_gb(cat, "qwen3:14b", 20480, 1) == round(per * 20480 / GIB, 2)
    assert profiles.kv_cache_gb(cat, "qwen3:14b", 20480, 4) == round(per * 20480 * 4 / GIB, 2)
    assert profiles.kv_cache_gb(cat, "unknown:tag", 20480, 4) is None


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, 1),  # not set: Ollama's own default, 1 (FAQ, read 2026-12-04)
        ("0", 1),  # 0 also means Ollama's default
        ("3", 3),
        (" 2 ", 2),
    ],
)
def test_the_parallel_count_is_what_ollama_reads(env, value, expected):
    env(value)
    assert oe.fit_parallel(load_settings()) == expected


@pytest.mark.parametrize(
    "value",
    ["four", "-1", "2.5", "٣", "²", "1\n2", "", "99999", pytest.param("x" * 5000, id="huge")],
)
def test_an_unreadable_parallel_value_counts_as_the_count_kestrel_offers(env, value):
    env(value)
    s = load_settings()
    assert oe.fit_parallel(s) == oe.need_for(s)


def test_a_failed_read_counts_as_the_count_kestrel_offers(env):
    env(None, OSError("registry unavailable"))
    s = load_settings()
    assert oe.fit_parallel(s) == oe.need_for(s) == 4


def test_the_16gb_profile_at_four_parallel_does_not_fit_a_16gb_card(env, monkeypatch):
    _use_profile("gpu_16gb")
    _gpu(monkeypatch, 16.0)
    env("4")
    rep = _Rep()
    doctor._model_fit(rep, load_settings(), _NoShow())
    status, detail, kw = rep.fit()
    cat = profiles.load_catalog()
    kv = profiles.kv_cache_gb(cat, "qwen3:14b", 20480, 4)
    need = round(9.3 + kv + profiles.FIT_HEADROOM_GB, 1)
    assert (status, kw.get("code")) == ("WARN", "CHK-026")
    assert f"kestrel-tier3 ~9.3 GB weights, needs ~{need:g} GB; 16 GB VRAM" in detail


def test_the_16gb_profile_at_one_parallel_fits(env, monkeypatch):
    _use_profile("gpu_16gb")
    _gpu(monkeypatch, 16.0)
    env("1")
    rep = _Rep()
    doctor._model_fit(rep, load_settings(), _NoShow())
    status, detail, _kw = rep.fit()
    cat = profiles.load_catalog()
    need = round(
        9.3 + profiles.kv_cache_gb(cat, "qwen3:14b", 20480, 1) + profiles.FIT_HEADROOM_GB, 1
    )
    assert status == "PASS"
    assert f"kestrel-tier3 ~9.3 GB weights, needs ~{need:g} GB; 16 GB VRAM" in detail


def test_ollama_unset_counts_one_parallel(env, monkeypatch):
    _use_profile("gpu_16gb")
    _gpu(monkeypatch, 16.0)
    env(None)
    rep = _Rep()
    doctor._model_fit(rep, load_settings(), _NoShow())
    assert rep.fit()[0] == "PASS"


def test_a_model_with_no_kv_figure_keeps_the_old_estimate(env, monkeypatch):
    """A tier pointed at a tag that is not a Kestrel derived model has no known context or KV
    size: the earlier estimate (weights plus 20 percent plus 1 GB) still applies."""
    _gpu(monkeypatch, 16.0)
    env("4")
    tiers = {t: {"backend": "local", "model": "qwen3:14b"} for t in profiles.TIERS}
    rep = _Rep()
    doctor._model_fit(rep, load_settings(db_overrides={"llm": {"tiers": tiers}}), _NoShow())
    status, detail, _kw = rep.fit()
    # Ollama does not answer, so the size is the tag's own entry in the models.yml size table.
    assert status == "PASS"
    assert f"qwen3:14b ~9.3 GB weights, needs ~{round(9.3 * 1.2 + 1.0, 1):g} GB" in detail


# =============================================== S5: unload after a run and on quit (D-VRAM-3)
class _Ollama:
    """A fake Ollama behind httpx's one-shot functions (the doorway's send_sync looks them up at
    call time): /api/ps lists `loaded`; every /api/generate body is recorded. A hanging one waits
    out each request's own timeout, as httpx would, then times out."""

    def __init__(self, loaded: list[str], hang: bool | str = False) -> None:
        self.loaded = loaded
        self.hang = hang  # True: every request; "/api/generate": only the unloads
        self.unloaded: list[str] = []
        self.paths: list[str] = []
        # What /api/generate answers (an unload Ollama took, by default).
        self.reply: tuple[int, Any] = (200, {"model": "", "done": True, "done_reason": "unload"})
        # context_length per loaded model, for /api/ps (left out when not given).
        self.ctx: dict[str, Any] = {}
        # A blocking request that ignores its own timeout (a stuck socket), seconds.
        self.block_s = 0.0

    def _answer(self, url: str, timeout: Any, body: dict | None = None) -> httpx.Response:
        path = httpx.URL(url).path
        self.paths.append(path)
        request = httpx.Request("POST" if body is not None else "GET", url)
        if self.block_s:
            time.sleep(self.block_s)
        if self.hang is True or self.hang == path:
            time.sleep(min(float(timeout), 60.0))
            raise httpx.ReadTimeout("no answer", request=request)
        if path == "/api/ps":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": n,
                            "model": n,
                            **({"context_length": self.ctx[n]} if n in self.ctx else {}),
                        }
                        for n in self.loaded
                    ]
                },
                request=request,
            )
        if path == "/api/generate" and body is not None:
            assert body["keep_alive"] == 0
            self.unloaded.append(body["model"])
            status, reply = self.reply
            if 200 <= status < 300 and not (isinstance(reply, dict) and "error" in reply):
                self.loaded = [n for n in self.loaded if n != body["model"]]
            if isinstance(reply, str):
                return httpx.Response(status, text=reply, request=request)
            return httpx.Response(status, json=reply, request=request)
        return httpx.Response(404, request=request)

    def get(self, url: str, **kw: Any) -> httpx.Response:
        return self._answer(url, kw.get("timeout", 5.0))

    def post(self, url: str, **kw: Any) -> httpx.Response:
        return self._answer(url, kw.get("timeout", 5.0), kw.get("json"))


@pytest.fixture(autouse=True)
def _fresh_process_use(monkeypatch):
    """Each test starts as a fresh process that has sent no model a request (the record of use
    is process-global; this sets the precondition instead of relying on test order)."""
    from kestrel.llm import client as client_mod

    monkeypatch.setattr(client_mod, "_USED", {}, raising=False)


NATIVE = "http://127.0.0.1:11434"  # the shipped ollama_native_url the release asks


@pytest.fixture
def ollama(monkeypatch):
    """A fake Ollama with `loaded` resident. By default this process has used every loaded model
    (as after a run); `used=[]` is a fresh process that has sent nothing."""
    from kestrel.llm import client as client_mod

    def _make(
        loaded: list[str], hang: bool | str = False, used: list[str] | None = None
    ) -> _Ollama:
        fake = _Ollama(loaded, hang)
        monkeypatch.setattr(httpx, "get", fake.get)
        monkeypatch.setattr(httpx, "post", fake.post)
        for name in loaded if used is None else used:
            client_mod.note_used(name, NATIVE)
        return fake

    return _make


def test_a_fresh_process_leaves_a_resident_kestrel_model_alone(ollama):
    """Review r2 (last round): a fresh process found another Kestrel window's kestrel-tier1:latest
    in /api/ps and unloaded it. The name proves only that it is Kestrel's model, not that THIS
    process loaded it: nothing it never sent a request to is unloaded, and nothing is asked."""
    fake = ollama(["kestrel-tier1:latest", "kestrel-tier2"], used=[])
    assert asyncio.run(profiles.release_local_models(load_settings())) == 0
    assert fake.unloaded == []
    assert fake.paths == []


def test_only_the_models_this_process_used_are_unloaded(ollama):
    fake = ollama(["kestrel-tier1:latest", "kestrel-tier2"], used=["kestrel-tier1"])
    assert asyncio.run(profiles.release_local_models(load_settings())) == 1
    assert fake.unloaded == ["kestrel-tier1:latest"]
    assert "kestrel-tier2" in fake.loaded


def test_a_used_model_that_is_no_longer_resident_is_not_asked_for(ollama):
    fake = ollama(["kestrel-tier2"], used=["kestrel-tier1", "kestrel-tier2"])
    assert asyncio.run(profiles.release_local_models(load_settings())) == 1
    assert fake.unloaded == ["kestrel-tier2"]


def _wire(monkeypatch) -> list[httpx.Request]:
    """Every request that reaches a real async transport is recorded, then refused."""
    sent: list[httpx.Request] = []

    async def ahandle(self, request):
        sent.append(request)
        raise httpx.ConnectError("test: the network is closed")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ahandle)
    return sent


def _online_send(monkeypatch, model: str = "kestrel-tier1") -> list[httpx.Request]:
    """Review r3, the reviewer's mock: one ONLINE request (Online in use, tier2 on the online
    provider) for a model that happens to be named kestrel-tier1."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.llm.client import LLMClient
    from tests.test_online_send_gate import ASK, IN_USE, _load, _put
    from tests.test_settings_routes import _client

    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    sent = _wire(monkeypatch)

    async def go():
        sm = get_sessionmaker()
        async with sm() as s:
            await _put(s, **IN_USE)
        settings = await _load(sm)
        t = settings.llm.tiers["tier2"]
        assert settings.llm.backends[t.backend].external
        settings.llm.tiers["tier2"] = t.model_copy(update={"model": model})
        with pytest.raises(httpx.ConnectError):
            await LLMClient(settings).complete(tier="tier2", messages=ASK)

    with _client():
        asyncio.run(go())
    return sent


def _local_send(monkeypatch) -> list[httpx.Request]:
    """One request to the local Ollama backend (tier1, kestrel-tier1), refused on the wire."""
    from kestrel.llm.client import LLMClient
    from tests.test_online_send_gate import ASK

    sent = _wire(monkeypatch)
    settings = load_settings()
    assert not settings.llm.backends[settings.llm.tiers["tier1"].backend].external
    with pytest.raises(httpx.ConnectError):
        asyncio.run(LLMClient(settings).complete(tier="tier1", messages=ASK))
    return sent


def _snapshot(sent: list[httpx.Request]) -> list[tuple]:
    return [(r.method, str(r.url), sorted(r.headers.items()), r.content) for r in sent]


def test_an_online_request_for_a_kestrel_named_model_frees_nothing(ollama, monkeypatch):
    """Review r3: an online-only request for a model named kestrel-tier1 made the release unload
    ANOTHER process's resident kestrel-tier1:latest. Only a local dispatch records a model."""
    sent = _online_send(monkeypatch)
    assert [r.url.host for r in sent] == ["openrouter.ai"]
    fake = ollama(["kestrel-tier1:latest"], used=[])
    assert asyncio.run(profiles.release_local_models(load_settings())) == 0
    assert fake.unloaded == []
    assert fake.paths == []


def test_the_recording_never_runs_for_an_external_backend(monkeypatch):
    from kestrel.llm import client as client_mod

    calls: list[tuple] = []
    monkeypatch.setattr(client_mod, "note_used", lambda *a, **k: calls.append(a))
    _online_send(monkeypatch)
    assert calls == []


def test_a_local_pipeline_request_records_its_model_for_its_ollama(ollama, monkeypatch):
    """The local branch of LLMClient.complete records the model under the backend's native
    address, so the release after a run frees what the run loaded."""
    from kestrel.llm import client as client_mod

    calls: list[tuple] = []
    real = client_mod.note_used
    monkeypatch.setattr(client_mod, "note_used", lambda *a: (calls.append(a), real(*a)))
    _local_send(monkeypatch)
    assert calls == [("kestrel-tier1", "http://127.0.0.1:11434/v1")]
    fake = ollama(["kestrel-tier1:latest"], used=[])
    assert asyncio.run(profiles.release_local_models(load_settings())) == 1
    assert fake.unloaded == ["kestrel-tier1:latest"]


@pytest.mark.parametrize("send", ["local", "online"])
def test_the_recording_changes_no_request(monkeypatch, send):
    """The request a server sees (method, address, headers, bytes) is the same with the
    recording and with it switched off."""
    from kestrel.llm import client as client_mod

    go = _local_send if send == "local" else _online_send
    with_line = _snapshot(go(monkeypatch))
    monkeypatch.setattr(client_mod, "note_used", lambda *a, **k: None)
    without_line = _snapshot(go(monkeypatch))
    assert with_line == without_line
    assert len(with_line) == 1


def test_a_model_used_on_another_ollama_is_not_freed_here(ollama):
    """Ownership is per Ollama instance: a model this process sent to another address is never
    unloaded from the one the release asks."""
    from kestrel.llm import client as client_mod

    fake = ollama(["kestrel-tier1:latest"], used=[])
    client_mod.note_used("kestrel-tier1", "http://192.0.2.7:11434/v1")
    assert asyncio.run(profiles.release_local_models(load_settings())) == 0
    assert fake.paths == []


@pytest.mark.parametrize(
    "a,b",
    [
        ("http://127.0.0.1:11434/v1", "http://127.0.0.1:11434"),
        ("http://127.0.0.1:11434/v1/", "http://127.0.0.1:11434/"),
        ("HTTP://127.0.0.1:11434/V1", "http://127.0.0.1:11434"),
    ],
)
def test_the_v1_and_native_addresses_of_one_ollama_are_one_key(a, b):
    from kestrel.llm import client as client_mod

    assert client_mod.ollama_key(a) == client_mod.ollama_key(b)


@pytest.mark.parametrize("method", ["chat", "chat_with_usage"])
def test_a_lan_chat_records_the_lan_address_not_the_loopback_release_url(
    ollama, monkeypatch, method
):
    """Item 136, final send-path check: the synchronous chat paths record the address they
    actually POST to (the client's base_url), not the native URL the release asks. A model sent
    to a LAN Ollama is never freed from the loopback one."""
    from kestrel.services.setup_state import ollama_client

    settings = load_settings()
    settings.llm.backends["local"].base_url = "http://192.168.20.7:11434/v1"
    fake = ollama(["kestrel-tier1:latest"], used=[])
    urls: list[str] = []
    real_post = fake.post

    def post(url, **kw):
        urls.append(url)
        if url.endswith("/chat/completions"):
            reply = {"choices": [{"message": {"content": "mock"}}], "usage": {}}
            return httpx.Response(200, json=reply, request=httpx.Request("POST", url))
        return real_post(url, **kw)

    monkeypatch.setattr(httpx, "post", post)
    getattr(ollama_client(settings), method)("kestrel-tier1", [{"role": "user", "content": "ok"}])
    assert urls == ["http://192.168.20.7:11434/v1/chat/completions"]
    assert asyncio.run(profiles.release_local_models(settings)) == 0
    assert fake.unloaded == []
    assert fake.paths == []


@pytest.mark.parametrize(
    "a,b",
    [
        ("http://localhost:11434/v1", "http://127.0.0.1:11434"),
        ("http://LOCALHOST:11434", "http://127.0.0.1:11434/v1/"),
        ("http://[::1]:11434/v1", "http://127.0.0.1:11434"),
    ],
)
def test_every_loopback_spelling_of_one_ollama_is_one_key(a, b):
    from kestrel.llm import client as client_mod

    assert client_mod.ollama_key(a) == client_mod.ollama_key(b)


@pytest.mark.parametrize("name", ["loopback", "LOOPBACK"])
def test_a_lan_host_named_loopback_is_not_the_loopback_group(name):
    """The loopback group's key is one no hostname can produce: a real LAN DNS name 'loopback'
    on the same port is a different Ollama from 127.0.0.1."""
    from kestrel.llm import client as client_mod

    lan = client_mod.ollama_key(f"http://{name}:11434/v1")
    group = {
        client_mod.ollama_key(u)
        for u in (
            "http://localhost:11434/v1",
            "http://127.0.0.1:11434",
            "http://[::1]:11434/v1",
        )
    }
    assert len(group) == 1
    assert lan not in group


def test_a_model_sent_to_a_host_named_loopback_is_not_freed_from_127(ollama):
    from kestrel.llm import client as client_mod

    fake = ollama(["kestrel-tier1:latest"], used=[])
    client_mod.note_used("kestrel-tier1", "http://loopback:11434/v1")
    assert asyncio.run(profiles.release_local_models(load_settings())) == 0
    assert fake.unloaded == []


@pytest.mark.parametrize(
    "a,b",
    [
        ("http://localhost:11434/v1", "http://127.0.0.1:11435"),
        ("http://192.0.2.7:11434/v1", "http://127.0.0.1:11434"),
        ("http://192.0.2.7:11434", "http://192.0.2.8:11434"),
    ],
)
def test_a_different_port_or_host_is_a_different_key(a, b):
    from kestrel.llm import client as client_mod

    assert client_mod.ollama_key(a) != client_mod.ollama_key(b)


def test_a_localhost_dispatch_is_released_at_the_loopback_native_url(ollama, monkeypatch):
    """The alias match: a model dispatched to http://localhost:11434/v1 is this process's to
    free from the shipped http://127.0.0.1:11434."""
    from kestrel.llm import client as client_mod

    fake = ollama(["kestrel-tier1:latest"], used=[])
    client_mod.note_used("kestrel-tier1", "http://localhost:11434/v1")
    assert asyncio.run(profiles.release_local_models(load_settings())) == 1
    assert fake.unloaded == ["kestrel-tier1:latest"]


@pytest.mark.parametrize("model,url", [(None, NATIVE), ("kestrel-tier1", None), (3, NATIVE)])
def test_recording_never_raises(model, url):
    from kestrel.llm import client as client_mod

    client_mod.note_used(model, url)  # a bad value is ignored, never an error in a send path
    assert client_mod._USED == {}


@pytest.mark.parametrize("method", ["chat", "chat_with_usage"])
def test_a_doctor_probe_records_its_model_as_used(ollama, monkeypatch, method):
    from kestrel.llm import client as client_mod

    fake = ollama(["kestrel-tier3"], used=[])
    real_post = fake.post

    def post(url, **kw):
        if url.endswith("/chat/completions"):
            req = httpx.Request("POST", url)
            reply = {"choices": [{"message": {"content": "OK"}}], "usage": {}}
            return httpx.Response(200, json=reply, request=req)
        return real_post(url, **kw)

    monkeypatch.setattr(httpx, "post", post)
    oc = client_mod.OllamaClient("http://127.0.0.1:11434/v1", "http://127.0.0.1:11434", "x")
    getattr(oc, method)("kestrel-tier3", [{"role": "user", "content": "Say OK."}])
    assert asyncio.run(profiles.release_local_models(load_settings())) == 1
    assert fake.unloaded == ["kestrel-tier3"]


# ------------------------------------------- an unload only ever goes to THIS computer (D-VRAM-3)
# INVARIANT: the release sends /api/ps and keep_alive 0 only to an Ollama on this computer
# (kestrel.netloc.THIS_COMPUTER). A model sent to a LAN Ollama or to one online is never
# recorded, and a release whose address is not this computer asks nothing at all.
LAN = "http://192.168.1.50:11434"  # a literal private address (netloc: local network)
ONLINE = "https://ollama.example.com"  # a host name (netloc: internet)
ELSEWHERE = [LAN, ONLINE, "http://[fd00::5]:11434", "http://10.1.2.3:11434",
             "http://loopback:11434", "http://localhost.example.com:11434",
             # Names a resolver looks up, though they start like a loopback literal (round 2).
             "http://127.0.0.1%2e.evil.example:11434", "http://127.0.0.1.:11434",
             "http://localhost..:11434"]


class _AnyHost(_Ollama):
    """A fake Ollama that answers at EVERY address and records the full URL of each request, so
    a request to a LAN or online host is seen, not lost to a 404."""

    def __init__(self, loaded: list[str]) -> None:
        super().__init__(loaded, False)
        self.urls: list[str] = []

    def _answer(self, url: str, timeout: Any, body: dict | None = None) -> httpx.Response:
        self.urls.append(url)
        if url.endswith("/chat/completions"):
            reply = {"choices": [{"message": {"content": "OK"}}], "usage": {}}
            return httpx.Response(200, json=reply, request=httpx.Request("POST", url))
        return super()._answer(url, timeout, body)


@pytest.fixture
def anyhost(monkeypatch):
    fake = _AnyHost(["kestrel-tier1:latest", "kestrel-tier3"])
    monkeypatch.setattr(httpx, "get", fake.get)
    monkeypatch.setattr(httpx, "post", fake.post)
    return fake


def _release_at(native: str) -> int:
    settings = load_settings()
    settings.llm.ollama_native_url = native
    return asyncio.run(profiles.release_local_models(settings))


@pytest.mark.parametrize("where", [LAN, ONLINE])
@pytest.mark.parametrize("method", ["chat", "chat_with_usage"])
def test_a_chat_to_an_ollama_not_on_this_computer_is_never_unloaded(anyhost, method, where):
    """Second-family repro 2: OllamaClient.chat recorded a model sent to https://ollama.example.com
    and the release then sent it GET /api/ps and POST /api/generate keep_alive 0."""
    from kestrel.llm import client as client_mod

    oc = client_mod.OllamaClient(f"{where}/v1", where, "x")
    ask = [{"role": "user", "content": "Say OK."}]
    if where == ONLINE:
        # Round 5: the local engine's chat is a local request, so the door refuses it to an
        # internet address before the wire; nothing at all is sent there.
        with pytest.raises(httpx.ConnectError):
            getattr(oc, method)("kestrel-tier1", ask)
        expected: list[str] = []
    else:
        getattr(oc, method)("kestrel-tier1", ask)
        expected = [f"{where}/v1/chat/completions"]
    assert _release_at(where) == 0
    assert anyhost.urls == expected
    assert anyhost.unloaded == []


def test_a_pipeline_request_to_a_lan_ollama_is_never_unloaded(anyhost, monkeypatch):
    """Second-family repro 1: a literal LAN address is not external, so LLMClient.complete
    recorded kestrel-tier1 and the release sent GET /api/ps and POST /api/generate
    {model: kestrel-tier1:latest, keep_alive: 0} to the LAN host."""
    from kestrel.llm.client import LLMClient
    from tests.test_online_send_gate import ASK

    sent = _wire(monkeypatch)
    settings = load_settings()
    backend = settings.llm.backends[settings.llm.tiers["tier1"].backend]
    backend.base_url = f"{LAN}/v1"
    settings.llm.ollama_native_url = LAN
    assert not backend.external
    with pytest.raises(httpx.ConnectError):
        asyncio.run(LLMClient(settings).complete(tier="tier1", messages=ASK))
    assert [r.url.host for r in sent] == ["192.168.1.50"]
    assert asyncio.run(profiles.release_local_models(settings)) == 0
    assert anyhost.urls == []


@pytest.mark.parametrize("where", ELSEWHERE)
def test_a_dispatch_elsewhere_records_nothing(where):
    from kestrel.llm import client as client_mod

    client_mod.note_used("kestrel-tier1", f"{where}/v1")
    client_mod.note_used("kestrel-tier1", where)
    assert client_mod._USED == {}


@pytest.mark.parametrize("where", ELSEWHERE)
def test_the_release_asks_nothing_of_an_address_not_on_this_computer(anyhost, where):
    """Defense in depth: even with a record for that address (written past note_used), the
    release sends no request to an Ollama that is not on this computer."""
    from kestrel.llm import client as client_mod

    client_mod._USED[client_mod.ollama_key(where)] = {"kestrel-tier1", "kestrel-tier3"}
    assert _release_at(where) == 0
    assert anyhost.urls == []


@pytest.mark.parametrize("used", ["http://localhost:11434/v1", "http://127.0.0.1:11434/v1",
                                  "http://[::1]:11434/v1"])
@pytest.mark.parametrize("native", ["http://localhost:11434", "http://127.0.0.1:11434",
                                    "http://[::1]:11434"])
def test_every_loopback_spelling_still_frees_this_computers_ollama(anyhost, used, native):
    from kestrel.llm import client as client_mod

    client_mod.note_used("kestrel-tier1", used)
    assert _release_at(native) == 1
    assert anyhost.unloaded == ["kestrel-tier1:latest"]
    assert {httpx.URL(u).host for u in anyhost.urls} == {httpx.URL(native).host}


@pytest.mark.parametrize(
    "a,b",
    [
        ("http://localhost.:11434/v1", "http://127.0.0.1:11434"),
        ("http://[::ffff:127.0.0.1]:11434/v1", "http://127.0.0.1:11434"),
        ("http://[0000::1]:11434/v1", "http://[::1]:11434"),
        ("http://localhost/v1", "http://127.0.0.1:80"),
        ("https://localhost/v1", "https://[::1]:443"),
    ],
)
def test_the_loopback_group_follows_the_one_classifier(a, b):
    """The alias group comes from kestrel.netloc, not a second list: a trailing dot, an
    IPv4-mapped or zero-padded loopback, and an explicit default port are the same server."""
    from kestrel.llm import client as client_mod

    assert client_mod.ollama_key(a) == client_mod.ollama_key(b)


@pytest.mark.parametrize(
    "a,b",
    [
        ("http://127.0.0.2:11434/v1", "http://127.0.0.1:11434"),
        ("http://localhost:80/v1", "https://localhost:443"),
        ("http://loopback:11434/v1", "http://127.0.0.1:11434"),
        ("http://127.0.0.1%2e.evil.example:11434/v1", "http://127.0.0.1:11434"),
        ("http://127.0.0.1.:11434/v1", "http://127.0.0.1:11434"),
        ("http://localhost..:11434/v1", "http://localhost:11434"),
    ],
)
def test_the_loopback_group_merges_only_one_server(a, b):
    """127.0.0.2 is another address an Ollama may not listen on, and http and https are two
    servers: kept apart, so a missed unload is the worst case, never another server's model."""
    from kestrel.llm import client as client_mod

    assert client_mod.ollama_key(a) != client_mod.ollama_key(b)


def test_only_kestrels_own_loaded_models_are_unloaded(ollama):
    fake = ollama(
        [
            "kestrel-tier2:latest",
            "someone-else:7b",
            "kestrel-tier1:latest",
            "nomic-embed-text:latest",
        ]
    )
    sent = asyncio.run(profiles.release_local_models(load_settings()))
    # The embed model is a public tag another program may share: never Kestrel's to unload
    # (review r1, finding 1). Only Kestrel's own derived models are.
    assert fake.unloaded == ["kestrel-tier2:latest", "kestrel-tier1:latest"]
    assert sent == 2
    assert "someone-else:7b" in fake.loaded
    assert "nomic-embed-text:latest" in fake.loaded


def test_a_shared_model_another_app_loaded_is_never_unloaded(ollama):
    """Review r1 finding 1, the reviewer's mock: only another app's nomic-embed-text:latest is
    resident. Kestrel's settings name that tag for embed, but a public tag is not Kestrel's."""
    fake = ollama(["nomic-embed-text:latest"])
    assert asyncio.run(profiles.release_local_models(load_settings())) == 0
    assert fake.unloaded == []
    assert fake.paths == []  # no Kestrel model of this process's to free: nothing is asked


def test_a_base_tag_a_tier_is_pointed_at_is_never_unloaded(ollama):
    """A tier pointed at a public base tag (not a Kestrel derived model) may be shared with
    another program, so it stays loaded too."""
    fake = ollama(["qwen3:14b", "kestrel-tier1"])
    s = load_settings(
        db_overrides={"llm": {"tiers": {"tier2": {"backend": "local", "model": "qwen3:14b"}}}}
    )
    asyncio.run(profiles.release_local_models(s))
    assert fake.unloaded == ["kestrel-tier1"]
    assert "qwen3:14b" in fake.loaded


@pytest.mark.parametrize(
    "reply",
    [
        (500, {"error": "invented failure"}),
        (404, {"error": "model not found"}),
        (200, {"error": "invented failure in a 200"}),
        (200, "not json"),
        (503, "busy"),
        (500, {"done": True}),  # a clean body does not make a 500 a success
        (200, ["not", "an", "object"]),
    ],
)
def test_only_an_unload_ollama_took_counts(ollama, reply):
    """Review r1 finding 2: an HTTP 500 (any non-2xx, or an error body) is a failure, not a
    success. It is recorded, never raised, and the next model is still tried."""
    fake = ollama(["kestrel-tier2", "kestrel-tier1"])
    fake.reply = reply
    assert asyncio.run(profiles.release_local_models(load_settings())) == 0
    assert fake.unloaded == ["kestrel-tier2", "kestrel-tier1"]


def test_a_stuck_ollama_does_not_hold_the_caller_past_the_bound(ollama):
    """Review r1 finding 3, the reviewer's mock: blocking I/O that ignores its timeout made
    asyncio.run wait for the executor long after the bound. The caller, the event loop and its
    shutdown all end within the bound; the stuck request is left to finish on its own."""
    fake = ollama(["kestrel-tier1"])
    fake.block_s = 3.0
    limit = 0.05
    started = time.monotonic()
    assert asyncio.run(profiles.release_local_models(load_settings(), limit_s=limit)) == 0
    assert time.monotonic() - started < fake.block_s / 2


def test_quit_with_a_stuck_ollama_ends_within_its_bound(ollama, monkeypatch):
    from kestrel.web import app as app_mod

    fake = ollama(["kestrel-tier1"])
    fake.block_s = 3.0
    monkeypatch.setattr(app_mod, "UNLOAD_WAIT_S", 0.05)
    started = time.monotonic()
    asyncio.run(app_mod._release_models_on_quit())
    assert time.monotonic() - started < fake.block_s / 2


def test_releasing_twice_sends_nothing_the_second_time(ollama):
    fake = ollama(["kestrel-tier2:latest"])
    first = asyncio.run(profiles.release_local_models(load_settings()))
    second = asyncio.run(profiles.release_local_models(load_settings()))
    assert (first, second) == (1, 0)
    assert fake.unloaded == ["kestrel-tier2:latest"]


def test_an_online_tier_model_is_never_unloaded(ollama):
    fake = ollama(["vendor/invented", "kestrel-tier1"])
    s = load_settings(
        db_overrides={
            "llm": {"tiers": {"tier2": {"backend": "frontier", "model": "vendor/invented"}}}
        }
    )
    asyncio.run(profiles.release_local_models(s))
    assert fake.unloaded == ["kestrel-tier1"]


def _all_online():
    tiers = {
        t: {"backend": "frontier", "model": "vendor/invented"} for t in (*profiles.TIERS, "trigger")
    }
    tiers["embed"] = {"backend": "inprocess", "model": "invented-embed"}
    return load_settings(db_overrides={"llm": {"tiers": tiers}})


def test_nothing_is_asked_when_every_step_is_online_and_nothing_was_used(ollama):
    fake = ollama(["kestrel-tier1"], used=[])
    assert asyncio.run(profiles.release_local_models(_all_online())) == 0
    assert fake.paths == []


def test_a_model_this_process_loaded_before_moving_online_is_still_freed(ollama):
    """Ownership is what this process sent requests to (review r2), not today's settings: a
    kestrel-tier1 it loaded before the person moved every step online would otherwise be held
    for OLLAMA_KEEP_ALIVE."""
    fake = ollama(["kestrel-tier1"], used=["kestrel-tier1"])
    assert asyncio.run(profiles.release_local_models(_all_online())) == 1
    assert fake.unloaded == ["kestrel-tier1"]


def test_a_hanging_ollama_is_given_up_on_within_the_bound(ollama):
    ollama(["kestrel-tier1"], hang=True)
    bound = 0.3
    started = time.monotonic()
    assert asyncio.run(profiles.release_local_models(load_settings(), limit_s=bound)) == 0
    assert time.monotonic() - started < bound + 5.0


def test_an_unload_that_hangs_is_given_up_on_within_the_bound(ollama):
    """The list answers; the unload requests do not. Each unload waits only for what is left of
    the bound, so the whole release still ends within it."""
    fake = ollama(["kestrel-tier1", "kestrel-tier2"], hang="/api/generate")
    bound = 0.3
    started = time.monotonic()
    assert asyncio.run(profiles.release_local_models(load_settings(), limit_s=bound)) == 0
    assert time.monotonic() - started < bound + 5.0
    assert fake.paths[0] == "/api/ps"


def test_a_stopped_ollama_is_not_an_error(monkeypatch):
    def refuse(url, **kw):
        raise httpx.ConnectError("refused")

    from kestrel.llm import client as client_mod

    client_mod.note_used("kestrel-tier1", NATIVE)
    monkeypatch.setattr(httpx, "get", refuse)
    monkeypatch.setattr(httpx, "post", refuse)
    assert asyncio.run(profiles.release_local_models(load_settings())) == 0


def test_a_finished_run_releases_the_models_once_and_an_idle_cycle_does_not(monkeypatch):
    from kestrel.db.models import Task
    from kestrel.web import app as app_mod
    from tests.test_scan_activity import _patch_loop, _seed, _src

    calls: list[float] = []

    async def _release(settings, limit_s=profiles.RELEASE_TIMEOUT_S):
        calls.append(limit_s)
        return 0

    monkeypatch.setattr(profiles, "release_local_models", _release)
    asyncio.run(_seed([_src(), Task(type="scrape", status="pending", payload={"source_id": 1})]))
    stop = asyncio.Event()
    _patch_loop(monkeypatch, stop, scrape_work=True)
    asyncio.run(asyncio.wait_for(app_mod._worker_loop(stop), timeout=20.0))
    assert calls == [profiles.RELEASE_TIMEOUT_S]


def test_an_idle_loop_releases_nothing(monkeypatch):
    from kestrel.web import app as app_mod
    from tests.test_scan_activity import _patch_loop, _seed

    calls: list[float] = []

    async def _release(settings, limit_s=profiles.RELEASE_TIMEOUT_S):
        calls.append(limit_s)
        return 0

    monkeypatch.setattr(profiles, "release_local_models", _release)
    asyncio.run(_seed([]))
    stop = asyncio.Event()
    _patch_loop(monkeypatch, stop, scrape_work=False)
    asyncio.run(asyncio.wait_for(app_mod._worker_loop(stop), timeout=20.0))
    assert calls == []


def test_quit_releases_the_models_inside_its_own_bound(monkeypatch):
    from kestrel.web import app as app_mod

    calls: list[float] = []

    async def _release(settings, limit_s=profiles.RELEASE_TIMEOUT_S):
        calls.append(limit_s)
        await asyncio.sleep(60)  # an Ollama that never answers
        return 0

    monkeypatch.setattr(profiles, "release_local_models", _release)
    monkeypatch.setattr(app_mod, "UNLOAD_WAIT_S", 0.2)
    started = time.monotonic()
    asyncio.run(app_mod._release_models_on_quit())
    assert calls == [0.2]
    assert time.monotonic() - started < app_mod.UNLOAD_WAIT_S + 5.0


def test_the_quit_ceiling_still_fits_with_the_unload():
    from kestrel.config import Server
    from kestrel.desktop import shell
    from kestrel.web import app as app_mod
    from kestrel.web import serve

    largest = Server(quit_grace_s=10_000).quit_grace_s
    needed = (
        serve.GRACEFUL_REQUEST_S
        + largest
        + app_mod.CANCEL_WAIT_S
        + app_mod.RELEASE_WAIT_S
        + app_mod.UNLOAD_WAIT_S
    )
    assert shell.QUIT_JOIN_S >= needed + 5


# ========================================================== S11: test browsers (D-VRAM-4)
def test_windows_test_browsers_launch_without_the_gpu():
    from tests import browser

    assert browser.launch_args("win32") == ["--disable-gpu"]


async def test_a_finished_command_line_run_releases_the_models_once(sm, monkeypatch):
    from kestrel.config import get_settings
    from kestrel.pipeline.worker import Worker
    from tests.pipeline_fakes import FakeLLM

    calls: list[float] = []

    async def _release(settings, limit_s=profiles.RELEASE_TIMEOUT_S):
        calls.append(limit_s)
        return 0

    monkeypatch.setattr(profiles, "release_local_models", _release)
    settings = get_settings()
    await Worker(sm, FakeLLM(settings), settings).run()
    assert calls == [profiles.RELEASE_TIMEOUT_S]


async def test_a_stopped_command_line_run_releases_nothing(sm, monkeypatch):
    from kestrel.config import get_settings
    from kestrel.pipeline.worker import Worker
    from tests.pipeline_fakes import FakeLLM

    calls: list[float] = []

    async def _release(settings, limit_s=profiles.RELEASE_TIMEOUT_S):
        calls.append(limit_s)
        return 0

    monkeypatch.setattr(profiles, "release_local_models", _release)
    settings = get_settings()
    stop = asyncio.Event()
    stop.set()
    await Worker(sm, FakeLLM(settings), settings, stop=stop).run()
    assert calls == []


@pytest.mark.parametrize("worker", [True, False])
def test_the_app_quit_releases_the_models_once_when_its_worker_ran(monkeypatch, worker):
    """The lifespan's own shutdown calls the release after the worker stop, once; an app started
    without the worker (a UI-only start) has nothing to free and asks nothing."""
    from fastapi.testclient import TestClient

    from kestrel.db import migrate
    from kestrel.web import app as app_mod
    from tests.test_startup_retry import _recorders

    migrate.run_migrations()
    _recorders(monkeypatch)
    monkeypatch.setattr(app_mod, "WORKER_DELAY_S", 0.0)
    calls: list[str] = []

    async def _on_quit():
        calls.append("quit")

    monkeypatch.setattr(app_mod, "_release_models_on_quit", _on_quit)
    with TestClient(app_mod.build_app(worker=worker)) as c:
        assert c.get("/health").status_code == 200
        deadline = time.monotonic() + 5
        while worker and app_mod._work_loops["worker"] is None and time.monotonic() < deadline:
            time.sleep(0.01)
    assert calls == (["quit"] if worker else [])


# ================================ review r1 finding 4: the parallel count Ollama runs now
def _fit_with_running(env, ollama, monkeypatch, set_value, loaded_ctx):
    _use_profile("gpu_16gb")
    _gpu(monkeypatch, 16.0)
    env(set_value)
    fake = ollama(list(loaded_ctx))
    fake.ctx = dict(loaded_ctx)
    rep = _Rep()
    doctor._model_fit(rep, load_settings(), _NoShow(), ask_ollama=True)
    return rep.fit()


def _need(parallel: int) -> float:
    cat = profiles.load_catalog()
    kv = profiles.kv_cache_gb(cat, "qwen3:14b", 20480, parallel)
    return round(9.3 + kv + profiles.FIT_HEADROOM_GB, 1)


def test_a_lowered_value_not_yet_applied_does_not_pass_while_ollama_runs_wider(
    env, ollama, monkeypatch
):
    """The reviewer's case: 4 changed to 1 in the environment, Ollama not restarted. The running
    kestrel-tier3 still holds 4 slots (context_length 20480 x 4), so the check must not pass."""
    status, detail, kw = _fit_with_running(
        env, ollama, monkeypatch, "1", {"kestrel-tier3:latest": 20480 * 4}
    )
    assert (status, kw.get("code")) == ("WARN", "CHK-026")
    assert f"needs ~{_need(4):g} GB" in detail


def test_a_raised_value_not_yet_applied_still_counts(env, ollama, monkeypatch):
    status, detail, _kw = _fit_with_running(
        env, ollama, monkeypatch, "4", {"kestrel-tier3:latest": 20480}
    )
    assert status == "WARN"
    assert f"needs ~{_need(4):g} GB" in detail


def test_running_and_set_agree_at_one(env, ollama, monkeypatch):
    status, detail, _kw = _fit_with_running(
        env, ollama, monkeypatch, "1", {"kestrel-tier3:latest": 20480, "kestrel-tier2": 16384}
    )
    assert status == "PASS"
    assert f"needs ~{_need(1):g} GB" in detail


@pytest.mark.parametrize("ctx", ["81920", True, 0, -20480, 20480 * 4 + 1, 10**12, None, 2.5e4])
def test_an_unusable_running_context_is_ignored(env, ollama, monkeypatch, ctx):
    status, _detail, _kw = _fit_with_running(
        env, ollama, monkeypatch, "1", {"kestrel-tier3:latest": ctx}
    )
    assert status == "PASS"


def test_another_programs_model_says_nothing_about_kestrels_parallel(env, ollama, monkeypatch):
    status, _detail, _kw = _fit_with_running(
        env, ollama, monkeypatch, "1", {"someone-else:7b": 20480 * 8}
    )
    assert status == "PASS"


def test_the_running_value_alone_is_read_from_ollama(ollama):
    fake = ollama(["kestrel-tier3", "kestrel-tier1"])
    fake.ctx = {"kestrel-tier3": 20480 * 2, "kestrel-tier1": 4096 * 2}
    _use_profile("gpu_16gb")
    assert profiles.running_parallel(load_settings()) == 2
    fake.ctx = {}
    assert profiles.running_parallel(load_settings()) is None


def test_the_doctor_asks_ollama_only_when_it_answered(env, ollama, monkeypatch):
    """Without ask_ollama (Ollama down, or no step on it) nothing is requested."""
    _use_profile("gpu_16gb")
    _gpu(monkeypatch, 16.0)
    env("1")
    fake = ollama(["kestrel-tier3"])
    fake.ctx = {"kestrel-tier3": 20480 * 4}
    rep = _Rep()
    doctor._model_fit(rep, load_settings(), _NoShow())
    assert fake.paths == []
    assert rep.fit()[0] == "PASS"


@pytest.mark.parametrize("up", [True, False])
def test_the_doctor_reads_the_running_count_only_when_ollama_answered(monkeypatch, up):
    """run_doctor's model fit asks the running Ollama only in the branch where Ollama answered."""
    from kestrel.db import migrate
    from tests.test_setup_page import _mock_doctor_probes

    _mock_doctor_probes(monkeypatch)
    if not up:
        monkeypatch.setattr(doctor, "_check_ollama", lambda rep, client: False)
    seen: list[bool] = []
    monkeypatch.setattr(
        doctor, "_model_fit", lambda rep, s, c, ask_ollama=False: seen.append(ask_ollama)
    )
    migrate.run_migrations()
    doctor.run_doctor(quick=True)
    assert seen == ([True] if up else [])
