"""Extension port discovery (AFTERACTION 3.9), cloud-safe: real sockets on loopback, no browser.

The browser extension cannot read runtime.json, because an MV3 service worker has no filesystem
access. Its only way to find a running Kestrel is to probe a known ladder of ports and confirm the
thing that answers identifies itself as Kestrel. Both halves of that contract are asserted here:
the app must actually claim a ladder port, and /health must carry the identity marker.
"""

from __future__ import annotations

import errno
import os
import socket
import sys

import pytest
from fastapi.testclient import TestClient

from kestrel.web import serve
from tests import port_block

# _isolate_data_home is autouse in conftest.py, so it is not restated here.


@pytest.fixture(autouse=True)
def _reset_key():
    """The LAN key is process-cached; the extension-origin tests set it and must not leak it."""
    from kestrel.web import auth

    yield
    auth.reset_cache()


def _client() -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False))


def _occupy(port: int) -> socket.socket | None:
    """Hold a port so the ladder must step over it. None if it is already taken."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        s.close()
        return None
    return s


def test_health_carries_the_kestrel_identity_marker():
    # The extension POSTs the operator's page text, so it must positively identify Kestrel before
    # sending anything. Without this marker it cannot tell Kestrel from any other local server.
    with _client() as c:
        body = c.get("/health").json()
    assert body["service"] == "kestrel"
    assert body["status"] == "ok"


def _synthetic_ladder(n: int) -> tuple[list[int], list[socket.socket]]:
    """Reserve n consecutive-ish free ports this test owns, then release them.

    Tests assert against THIS ladder rather than the real 8765 one, so they neither depend on what
    else is listening on the operator's machine nor transiently deny a real rung to a Kestrel that
    happens to be launching. Returns the ports and the still-open holders of the ports it did not
    hand back, so the caller can decide what to occupy. The system may hand out one of its last
    ports, with too few above it, so it is asked again; no ports at all is a failure, not a skip.
    """
    # Under the gate launcher the rungs come from this worker's slice of the run's leased block,
    # which no other process is handed, so a freed rung stays free (D-GATE-982). Without a lease
    # they start at the OS's next ephemeral port, as before, and stay below 65536 (bind() raises
    # OverflowError, NOT an OSError, above it).
    for _ in range(_LADDER_ATTEMPTS):
        holders: list[socket.socket] = []
        ports: list[int] = []
        for candidate in port_block.candidates():
            held = _occupy(candidate)
            if held is not None:
                holders.append(held)
                ports.append(candidate)
            if len(ports) == n:
                return ports, holders
        for h in holders:
            h.close()
    pytest.fail(f"could not reserve {n} free ports in {_LADDER_ATTEMPTS} attempts")


def test_a_ladder_is_reserved_even_when_the_first_ports_are_too_few(monkeypatch):
    """The system may hand out one of its last ports, with none above it. Two tests then skipped,
    which stops the full gate, because the skip is not on tests/allowed_skips.txt (#328)."""
    real, asked = port_block.candidates, []

    def candidates():
        asked.append(1)
        found = list(real())
        return iter(found[:1] if len(asked) == 1 else found)

    monkeypatch.setattr(port_block, "candidates", candidates)
    ports, holders = _synthetic_ladder(2)
    try:
        assert len(ports) == 2 and len(set(ports)) == 2
        assert [h.getsockname()[1] for h in holders] == ports
    finally:
        for h in holders:
            h.close()


# A rung this test frees can be taken by another process before bind_free_port reaches it (seen
# on Windows with three full runs on one PC: the OS hands out ephemeral ports in sequence, right
# next to the synthetic ladder). That is a collision, not a product result, so the arrangement is
# retried a bounded number of times and the test FAILS if every attempt collides. Nothing is
# weakened: the spy below calls the real _try_bind, and a successful attempt asserts the exact
# rungs it asked for.
_LADDER_ATTEMPTS = 5


# "Address in use": the only refusal that means another owner holds the port (D-GATE-992).
IN_USE = {errno.EADDRINUSE, 10048}  # 10048 is WSAEADDRINUSE


def _refusal(port: int, host: str = "127.0.0.1") -> int | None:
    """None when the port binds right now (nobody holds it), else the bind's errno."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError as exc:
            return exc.errno if exc.errno is not None else -1
    return None


def _bind_on_synthetic_ladder(
    monkeypatch, *, keep_held: int, record=None
) -> tuple[list[int], int, list]:
    """Run bind_free_port over a 2-rung synthetic ladder whose first `keep_held` rungs stay held.

    Returns (ladder, port, asked) from the first attempt where no rung this test freed was refused,
    where asked is every (port, bound) pair the binder tried, in order. The number of retried
    collisions is printed and, given `record` (pytest's record_property), written to the junit
    report as ladder_collisions, so a product that intermittently refuses a free rung shows up
    as a rising count instead of being retried away unseen (D-GATE-982).
    """
    collisions: list[list] = []
    for _ in range(_LADDER_ATTEMPTS):
        ladder, holders = _synthetic_ladder(2)
        for h in holders[keep_held:]:
            h.close()  # free these so the binder can take one
        real = serve._try_bind
        asked: list[tuple[int, bool]] = []
        why_refused: dict[int, int | None] = {}

        def _spy(port, host="127.0.0.1", _real=real, _asked=asked, _why=why_refused):
            sock = _real(port, host)
            _asked.append((port, sock is not None))
            if sock is None:
                _why[port] = _refusal(port, host)  # None: free; else the OS's reason
            return sock

        monkeypatch.setattr(serve, "PORT_LADDER", tuple(ladder))
        monkeypatch.setattr(serve, "_try_bind", _spy)
        try:
            sock, port = serve.bind_free_port()
            sock.close()
        finally:
            monkeypatch.setattr(serve, "_try_bind", real)
            for h in holders[:keep_held]:
                h.close()
        freed = set(ladder[keep_held:])
        product = sorted(p for p in freed if p in why_refused and why_refused[p] is None)
        if product:  # D-GATE-991: only another owner's hold is retried
            pytest.fail(f"bind_free_port refused a free rung {product} (a product failure, not "
                        f"a collision: the port bound right after the refusal): {asked}")
        other = {p: why_refused[p] for p in sorted(freed)
                 if why_refused.get(p) is not None and why_refused[p] not in IN_USE}
        if other:  # D-GATE-992: EACCES and the rest are not another owner's hold
            pytest.fail("a freed rung was refused for another reason than address in use, so "
                        "it is not a collision: " + ", ".join(
                            f"port {p} errno {code}" for p, code in other.items()))
        if any(p in freed and not bound for p, bound in asked):
            collisions.append(asked)  # another process took a rung we freed: retry
            continue
        print(f"ladder collisions retried: {len(collisions)}")
        if collisions:  # the state a later reader needs to name the second owner (D-TEST-3335)
            print(f"ladder collision attempts (port, bound): {collisions}")
        if record is not None:
            record("ladder_collisions", len(collisions))
        return ladder, port, asked
    if record is not None:
        record("ladder_collisions", len(collisions))
    pytest.fail(
        f"all {_LADDER_ATTEMPTS} attempts were refused a rung this test had freed (another process "
        f"took it, or _try_bind cannot bind a free port): {collisions}"
    )


def test_app_claims_a_ladder_port_so_the_extension_can_find_it(monkeypatch, record_property):
    # Asserted against a ladder the test owns, so a regression to ephemeral-only FAILS here instead
    # of skipping because the machine happened to be busy.
    ladder, port, asked = _bind_on_synthetic_ladder(
        monkeypatch, keep_held=0, record=record_property
    )
    assert asked == [(ladder[0], True)]
    assert port == ladder[0], "must claim the first free rung, not an ephemeral port"


def test_ladder_steps_over_a_taken_rung(monkeypatch, record_property):
    # Rung 0 stays held by this test, rung 1 is free.
    ladder, port, asked = _bind_on_synthetic_ladder(
        monkeypatch, keep_held=1, record=record_property
    )
    # It tried rung 0, was refused, then took exactly rung 1.
    assert asked == [(ladder[0], False), (ladder[1], True)]
    # Exactly the next rung: proves it stepped over, not fell through to ephemeral.
    assert port == ladder[1]


def _hijack_rungs(monkeypatch, times: int) -> tuple[list[socket.socket], list[int]]:
    """Force the race: the first `times` rungs the binder WOULD have been granted are kept by
    another owner instead, still bound, so the port really is taken and the binder sees a refusal.

    Deterministic even with other processes on the machine: a real grant is turned into a refusal,
    rather than a second bind that could itself lose the port to a third party.
    """
    real = serve._try_bind
    kept: list[socket.socket] = []
    refused: list[int] = []

    def _racing(port, host="127.0.0.1"):
        sock = real(port, host)
        if sock is not None and len(kept) < times:
            kept.append(sock)  # another owner now holds it
            sock = None
        if sock is None:
            refused.append(port)
        return sock

    monkeypatch.setattr(serve, "_try_bind", _racing)
    return kept, refused


def test_a_freed_rung_taken_by_another_process_is_retried_not_misreported(monkeypatch, capsys):
    # Red-first for the Windows flake: under the old test this race failed 'assert 63299 == 63298'
    # (the binder fell through to the next ephemeral port).
    kept, _ = _hijack_rungs(monkeypatch, times=1)
    try:
        recorded: list = []
        ladder, port, asked = _bind_on_synthetic_ladder(
            monkeypatch, keep_held=1, record=lambda *kv: recorded.append(kv)
        )
    finally:
        for s in kept:
            s.close()
    # The forced race is one collision. A second process (INFERRED to be a neighboring xdist
    # worker, never captured) may take a rung on a retry too, and the helper is built to retry
    # that, so the count is 1 plus any real ones, never fewer than the forced one (D-TEST-3335).
    assert len(recorded) == 1 and recorded[0][0] == "ladder_collisions"
    retried = recorded[0][1]
    assert retried >= 1  # the forced collision is visible
    assert f"ladder collisions retried: {retried}" in capsys.readouterr().out
    assert len(kept) == 1, "the forced race must actually have taken a rung"
    assert asked == [(ladder[0], False), (ladder[1], True)]
    assert port == ladder[1]


def test_a_rung_lost_on_every_attempt_fails_instead_of_passing(monkeypatch):
    # The refusal and its reason are both faked: a third program holding a freed rung exclusively
    # answers EACCES, which fails the helper for a different reason (D-TEST-33264).
    refused: list[int] = []
    monkeypatch.setattr(serve, "_try_bind", lambda port, host="127.0.0.1": refused.append(port))
    monkeypatch.setattr(
        sys.modules[__name__], "_refusal", lambda port, host="127.0.0.1": errno.EADDRINUSE
    )
    recorded: list = []
    with pytest.raises(pytest.fail.Exception, match="all 5 attempts were refused a rung"):
        _bind_on_synthetic_ladder(
            monkeypatch, keep_held=1, record=lambda *kv: recorded.append(kv)
        )
    # Two rungs refused per attempt (rung 0 held by the test, rung 1 taken), every attempt.
    assert len(refused) == 2 * _LADDER_ATTEMPTS
    assert recorded == [("ladder_collisions", _LADDER_ATTEMPTS)]


def test_falls_back_to_ephemeral_when_every_rung_is_taken(monkeypatch):
    ladder, holders = _synthetic_ladder(2)
    try:
        # Every rung stays held, so the binder cannot take one.
        monkeypatch.setattr(serve, "PORT_LADDER", tuple(ladder))
        sock, port = serve.bind_free_port()
        try:
            # It must still come up rather than fail to serve, and must not have stolen a rung
            # another socket is holding. No ordering assumption about the ephemeral port itself:
            # the OS may hand back anything, and asserting a range is pure flake.
            assert port not in ladder
            assert sock.getsockname()[1] == port
        finally:
            sock.close()
    finally:
        for h in holders:
            h.close()


def test_shipped_head_revision_is_readable_without_a_database():
    # doctor compares this against the operator's applied revision. If it ever returns None on a
    # healthy tree, doctor silently stops reporting a behind database and the false PASS is back.
    from kestrel.db import migrate

    assert migrate.head_revision() is not None


def test_head_revision_reports_none_instead_of_raising_on_a_broken_tree(monkeypatch, tmp_path):
    # Missing migrations is precisely the frozen-packaging failure doctor exists to diagnose, so
    # doctor must report it rather than traceback. alembic raises CommandError here, which does not
    # derive from OSError/RuntimeError/ValueError and so has to be caught by name.
    import contextlib

    from kestrel.db import migrate

    missing = tmp_path / "no-migrations-here"

    @contextlib.contextmanager
    def _missing(_arg):
        yield str(missing)

    monkeypatch.setattr(migrate.paths, "resource_path", _missing)
    assert migrate.head_revision() is None


class TestCrossOriginGuard:
    """A third-party page must not be able to drive the app now that its port is predictable.

    These assert the MIDDLEWARE decision, so they use raise_server_exceptions=False: what matters
    is whether the request was refused at the door (403) or handed to the route, not whether the
    route then succeeded against a database this test never seeded.
    """

    @staticmethod
    def _c() -> TestClient:
        from kestrel.web.app import build_app

        return TestClient(build_app(worker=False), raise_server_exceptions=False)

    def test_cross_origin_unsafe_request_is_refused(self):
        with self._c() as c:
            r = c.post("/api/scan/now", headers={"Origin": "https://evil.example"})
        # Without this the page could trigger real outbound scrapes from the operator's IP.
        assert r.status_code == 403
        assert "cross-origin" in r.json()["detail"]

    def test_same_origin_ui_still_works(self):
        with self._c() as c:
            r = c.post("/api/scan/now", headers={"Host": "127.0.0.1:8765",
                                                 "Origin": "http://127.0.0.1:8765"})
        assert r.status_code != 403

    def test_any_ladder_rung_counts_as_same_origin(self):
        # The app moves along the ladder, so the UI's own Origin carries whichever rung it took,
        # and so does the request's Host (D-SEC-39631: the two must name the same port).
        with self._c() as c:
            r = c.post("/api/scan/now", headers={"Host": "localhost:8771",
                                                 "Origin": "http://localhost:8771"})
        assert r.status_code != 403

    def test_extension_origin_with_the_shared_key_works(self):
        # The operator installed the extension deliberately and it is the documented capture
        # path, but the SCHEME names every extension with a localhost permission, not that one.
        # The Kestrel extension identifies itself with the shared key.
        from kestrel.web import auth

        auth.set_cached_key("ext-key")
        with self._c() as c:
            r = c.post(
                "/api/scan/now",
                headers={"Origin": "chrome-extension://abcdef", "X-Kestrel-Key": "ext-key"},
            )
        assert r.status_code != 403

    def test_extension_origin_without_the_key_is_refused(self):
        from kestrel.web import auth

        auth.set_cached_key("ext-key")
        with self._c() as c:
            r = c.post("/api/scan/now", headers={"Origin": "chrome-extension://abcdef"})
            wrong = c.post(
                "/api/scan/now",
                headers={"Origin": "chrome-extension://abcdef", "X-Kestrel-Key": "not-it"},
            )
        assert r.status_code == 403 and wrong.status_code == 403
        assert "X-Kestrel-Key" in r.json()["detail"]

    def test_extension_origin_with_no_secret_generated_is_refused_with_instructions(self):
        # Fails closed, and the body tells the operator what to do rather than a bare 403.
        from kestrel.web import auth

        auth.set_cached_key(None)
        with self._c() as c:
            r = c.post("/api/scan/now", headers={"Origin": "moz-extension://abcdef"})
        assert r.status_code == 403
        detail = r.json()["detail"]
        assert "Settings > LAN" in detail and "options" in detail

    def test_extension_key_does_not_ride_on_the_cookie(self):
        # A hostile extension could carry the browser's cookie jar; only the header counts.
        from kestrel.web import auth

        auth.set_cached_key("ext-key")
        with self._c() as c:
            c.cookies.set(auth.COOKIE_NAME, "ext-key")
            r = c.post("/api/scan/now", headers={"Origin": "chrome-extension://abcdef"})
        assert r.status_code == 403

    def test_no_origin_header_still_works(self):
        # curl, the MCP server, and these tests are not browser-driven and carry no ambient cookie.
        with self._c() as c:
            r = c.post("/api/scan/now")
        assert r.status_code != 403

    def test_cross_origin_get_is_untouched(self):
        # Reads are not blocked by ORIGIN; confidentiality of reads is the Host guard's job below.
        with self._c() as c:
            r = c.get("/health", headers={"Origin": "https://evil.example"})
        assert r.status_code == 200

    @pytest.mark.parametrize(
        "origin",
        ["null", "file:///C:/x", "data:text/html,<h1>x", "blob:http://evil.com/x", "about:blank"],
    )
    def test_opaque_and_non_extension_schemes_are_refused(self, origin):
        # An earlier cut trusted ANY non-http(s) scheme, so file:/data:/blob:/about: were all
        # allowed. Browsers serialize those as "null" today, which made it unexploitable by luck
        # rather than by design. These pin the intent: only real extension schemes are trusted.
        with self._c() as c:
            r = c.post("/api/scan/now", headers={"Origin": origin})
        assert r.status_code == 403


class TestHostGuard:
    """DNS rebinding is what makes a guessable port dangerous on the READ side.

    The origin guard stops a hostile page writing, but it cannot stop it reading: rebinding makes
    the attacker's own document same-origin, so responses become readable. /settings renders the
    LAN shared secret in cleartext and the download routes return the operator's resume PDFs.
    Pinning Host is the control that breaks rebinding, because the attacker cannot forge it.
    """

    @staticmethod
    def _c() -> TestClient:
        from kestrel.web.app import build_app

        return TestClient(build_app(worker=False), raise_server_exceptions=False)

    def test_rebound_host_is_refused(self):
        with self._c() as c:
            r = c.get("/health", headers={"Host": "evil.example"})
        assert r.status_code == 400

    @pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8770", "127.0.0.1"])
    def test_loopback_hosts_are_accepted(self, host):
        with self._c() as c:
            r = c.get("/health", headers={"Host": host})
        assert r.status_code == 200


def test_test_helper_never_consumes_a_ladder_rung():
    # running_server() uses ladder=False. If it took a rung it could collide with the operator's
    # actual running Kestrel, or two concurrent tests would fight over the same port.
    sock, port = serve.bind_free_port(ladder=False)
    try:
        assert port not in serve.PORT_LADDER
    finally:
        sock.close()


class TestStateChangingGetIsGuarded:
    """GET /renders/new creates a DocRender row and launches Edge through Playwright to write a
    PDF. Under a method-only guard a hostile page could drive it with a bare <img src=...> loop:
    unbounded headless-browser spawns and disk writes on the operator's machine."""

    @staticmethod
    def _c() -> TestClient:
        from kestrel.web.app import build_app

        return TestClient(build_app(worker=False), raise_server_exceptions=False)

    def test_cross_origin_state_changing_get_is_refused(self):
        with self._c() as c:
            r = c.get("/renders/new?master_id=1", headers={"Origin": "https://evil.example"})
        assert r.status_code == 403

    def test_same_origin_state_changing_get_still_works(self):
        with self._c() as c:
            r = c.get("/renders/new?master_id=1", headers={"Host": "127.0.0.1:8765",
                                                           "Origin": "http://127.0.0.1:8765"})
        assert r.status_code != 403

    def test_ordinary_reads_are_still_exempt(self):
        # The guard must not become "block all cross-origin GETs": reads are not the threat.
        with self._c() as c:
            r = c.get("/health", headers={"Origin": "https://evil.example"})
        assert r.status_code == 200

    @pytest.mark.parametrize("site", ["cross-site", "same-site", "Cross-Site"])
    def test_no_cors_get_without_origin_is_refused_by_sec_fetch_site(self, site):
        # Browsers OMIT Origin on a no-cors GET (<img src>, <link>, a navigation) and send only
        # Sec-Fetch-Site. An Origin-only guard let <img src="http://127.0.0.1:8765/renders/new">
        # straight into the render path from a loopback peer.
        with self._c() as c:
            r = c.get("/renders/new?master_id=1", headers={"Sec-Fetch-Site": site})
        assert r.status_code == 403

    @pytest.mark.parametrize("site", ["same-origin", "none"])
    def test_operator_initiated_get_is_allowed(self, site):
        # Our own links and a typed URL or bookmark are the operator acting deliberately.
        with self._c() as c:
            r = c.get("/renders/new?master_id=1", headers={"Sec-Fetch-Site": site})
        assert r.status_code != 403

    def test_non_browser_get_with_neither_header_is_allowed(self):
        # curl and tests send neither Origin nor Sec-Fetch-Site; they are not a drive-by.
        with self._c() as c:
            r = c.get("/renders/new?master_id=1")
        assert r.status_code != 403

    def test_sec_fetch_site_does_not_block_ordinary_reads(self):
        with self._c() as c:
            r = c.get("/health", headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 200


class TestOutOfRangeIdsAreNotServerErrors:
    """FastAPI parses {id} as an unbounded Python int; SQLite INTEGER is 64-bit. session.get with a
    huge id raised OverflowError deep in the driver and surfaced as a 500 on 37 route/id pairs. The
    per-route "never 500" handlers could not help, because their error path re-renders the page and
    re-runs the same failing lookup outside the guard."""

    _BIG = "99999999999999999999"

    @staticmethod
    def _c() -> TestClient:
        from kestrel.db import migrate
        from kestrel.web.app import build_app

        migrate.run_migrations()
        return TestClient(build_app(worker=False), raise_server_exceptions=False)

    def test_a_huge_id_is_not_found_not_a_server_error(self):
        with self._c() as c:
            for path in (
                f"/opportunities/{self._BIG}/role/archive",
                f"/opportunities/{self._BIG}",
                f"/api/opportunities/{self._BIG}",
            ):
                r = c.post(path) if path.endswith("archive") else c.get(path)
                assert r.status_code != 500, f"{path} -> 500"

    def test_a_huge_page_number_is_not_a_server_error(self):
        # Reachable with no id at all: the paginator's OFFSET overflows the same way.
        with self._c() as c:
            assert c.get(f"/api/opportunities?page={self._BIG}").status_code != 500
            assert c.get(f"/opportunities?page={self._BIG}").status_code != 500


# Review round 1, finding 5 (D-GATE-991): a retry absorbs only a real collision, a freed rung that
# another owner now holds. A product that refuses a rung that is free right then is a product
# failure and fails at once, even if it would work the next time.
def test_a_product_that_refuses_a_free_rung_once_fails_instead_of_being_retried(monkeypatch):
    real = serve._try_bind
    refused_once: list[int] = []

    def flaky(port, host="127.0.0.1"):
        sock = real(port, host)
        if sock is not None and not refused_once:
            sock.close()  # the port stays free: nobody else holds it
            refused_once.append(port)
            return None
        return sock

    monkeypatch.setattr(serve, "_try_bind", flaky)
    with pytest.raises(pytest.fail.Exception, match="refused a free rung"):
        _bind_on_synthetic_ladder(monkeypatch, keep_held=0)
    assert len(refused_once) == 1


# Review round 2, blocker 4 (D-GATE-992): only "address in use" (EADDRINUSE, WSAEADDRINUSE 10048
# on Windows) is a collision. A rung the OS refuses for another reason, such as EACCES (a port in
# an excluded range), is not another owner's hold: the test fails visibly, never retries it.
class _RefusingSocket(socket.socket):
    """A socket whose bind on a chosen port fails with a chosen errno, for every caller (the
    product's _try_bind and the test's own probe), as the OS would."""

    ports: set[int] = set()
    error = errno.EACCES

    def bind(self, address):
        if address[1] in type(self).ports:
            raise OSError(type(self).error, os.strerror(type(self).error))
        return super().bind(address)


@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM, errno.EADDRNOTAVAIL])
def test_a_rung_refused_for_another_reason_than_in_use_fails_the_test(monkeypatch, code):
    real_ladder = _synthetic_ladder

    def ladder_whose_free_rung_refuses(n):
        ports, holders = real_ladder(n)
        if not _RefusingSocket.ports:
            _RefusingSocket.ports = {ports[-1]}  # the rung the test frees
        return ports, holders

    monkeypatch.setattr(_RefusingSocket, "ports", set())
    monkeypatch.setattr(_RefusingSocket, "error", code)
    monkeypatch.setattr(sys.modules[__name__], "_synthetic_ladder", ladder_whose_free_rung_refuses)
    monkeypatch.setattr(socket, "socket", _RefusingSocket)
    with pytest.raises(pytest.fail.Exception, match=f"errno {code}"):
        _bind_on_synthetic_ladder(monkeypatch, keep_held=1)


def test_an_address_in_use_refusal_is_still_retried_as_a_collision(monkeypatch):
    """The control: the forced race (another owner holds the rung) is EADDRINUSE and retried."""
    kept, _ = _hijack_rungs(monkeypatch, times=1)
    try:
        recorded: list = []
        _bind_on_synthetic_ladder(monkeypatch, keep_held=1,
                                  record=lambda *kv: recorded.append(kv))
    finally:
        for s in kept:
            s.close()
    # The forced refusal is one collision; a neighboring worker (INFERRED, never captured) may
    # add a real one, so the count is at least 1, never fewer (D-TEST-3335).
    assert len(recorded) == 1 and recorded[0][0] == "ladder_collisions"
    assert recorded[0][1] >= 1
    assert len(kept) == 1, "the forced refusal must actually have taken a rung"


def test_an_ephemeral_bind_never_returns_a_port_the_browser_refuses(monkeypatch):
    """Chromium and Edge refuse port 10080 (net::ERR_UNSAFE_PORT). A PC whose dynamic range starts
    at 10000 can hand it out for a bind to port 0, which failed a browser test (D-TEST-3331)."""
    real = socket.socket
    made: list[socket.socket] = []

    class Claims10080First(real):
        def getsockname(self):
            host, port = super().getsockname()
            return (host, 10080) if self is made[0] else (host, port)

    def build(*args, **kwargs):
        sock = Claims10080First(*args, **kwargs)
        made.append(sock)
        return sock

    monkeypatch.setattr(serve.socket, "socket", build)
    sock, port = serve.bind_free_port(ladder=False, host="127.0.0.1")
    try:
        assert port != 10080
        assert len(made) == 2 and made[0].fileno() == -1  # the refused port's socket was closed
    finally:
        sock.close()
