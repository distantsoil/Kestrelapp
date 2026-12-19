"""D-IMPORT-7: a document import always shows it is working and always ends with a message.

Both ways of sending the proposal (the processing form that starts on load, and the online
consent dialog's "Send and import") show one progress panel at once, and every failure of the
request (an error answer, an empty one, no answer, a hang) ends the spinner and writes a plain
message with Try again. The proposal request is intercepted in the browser, or held by a real
local server that never answers; nothing leaves the machine. Gated like the other live-browser
tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
import re
import socket
import sys
import threading
from urllib.parse import urlsplit

import pytest

from tests import profile_seed
from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_PROPOSE = "**/api/documents/import"
_READ = "**/api/documents/import/read"
_TEXT = "Pat Example\n## Experience\nAcme | Town, ST  Jan 2020 - Dec 2022\n- Ran the desk.\n"


@pytest.fixture(params=["chromium", "webkit"])
def live(request):
    """The app in each engine; WebKit is what the macOS app renders in (#315, D-TEST-31501)."""
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    master_id = profile_seed.seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        if request.param == "webkit":
            if sys.platform == "win32":
                pytest.skip("WebKit is not run on Windows in this file (D-TEST-3327, #355)")
            browser = _wrap_browser(p.webkit.launch())
        else:
            browser = launch_sync(p)
        yield base, browser, master_id
        browser.close()


def _online_read_page() -> str:
    """The read step's answer on an online model: the real consent partial, as the server renders
    it when the route is online."""
    from kestrel.web.deps import templates

    html = templates().get_template("partials/doc_online_consent.html").render(
        dialog_id="doc-import-online", post_url="/api/documents/import", target="#import-proposal",
        action="Send and import",
        route={"provider": "Example", "model": "m", "dest": "d", "sends": "Your resume",
               "this_send": "every bullet", "employer": "hidden"},
        extra={"text": _TEXT, "track": "employment", "doc_kind": "resume",
               "extracted_shown": "1"},
    )
    return '<div class="import-result">' + html + "</div>"


def _page(live, path: str, *, timeout_ms: int | None = None, clock: bool = False):
    base, browser, master_id = live
    # WebKit's service worker (k-chrome.js -> /sw.js) intercepts the import POSTs, so page.route
    # never sees them and the route-stubbed proposals above leak to the real server (distantsoil/
    # kestrel#315). These tests intercept the import requests, so block the SW in this context only;
    # the SW-exercising tests live in other files with their own contexts.
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, color_scheme="light",
                              service_workers="block")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if timeout_ms:
        page.add_init_script(f"window.__kImportTimeoutMs = {timeout_ms};")
    if clock:
        page.clock.install()
    page.goto(f"{base}/documents?master_id={master_id}")
    page.wait_for_selector("#import-form")
    wait_for_layout(page)
    return ctx, page, errors


def _start(page, path: str) -> None:
    """Press Propose import; on the online path the read step answers with the consent dialog,
    which is then confirmed."""
    if path == "online":
        page.route(_READ, lambda r: r.fulfill(status=200, content_type="text/html",
                                              body=_online_read_page()))
    page.fill("#import-form textarea[name=text]", _TEXT)
    page.click("#import-form button[type=submit]")
    if path == "online":
        page.wait_for_selector('[data-testid="doc-online-send"]', state="visible")
        page.click('[data-testid="doc-online-send"]')


def _answer(kind: str):
    def handler(route):
        if kind == "500":
            route.fulfill(status=500, body="boom")
        elif kind == "403":
            route.fulfill(status=403, content_type="application/json",
                          body='{"detail": "cross-origin request refused"}')
        elif kind == "400":
            route.fulfill(status=400, body="Field exceeded maximum size")
        elif kind == "204":
            route.fulfill(status=204, body="")
        elif kind == "abort":
            route.abort("connectionreset")
    return handler


def _silent_import_base(app_base: str) -> tuple[str, object]:
    """A real HTTP server in front of the app: it forwards every request the browser sends,
    except POST /api/documents/import, which it accepts and never answers. The hang is then a
    real connection the server does not respond to, so the browser's own XHR timeout
    (window.__kImportTimeoutMs) ends it the same way in WebKit and Chromium. A held Playwright
    route never reaches the network and does not time out in WebKit (distantsoil/kestrel#315).
    Returns (proxy base URL, stop); stop closes the listener and every held connection."""
    app = urlsplit(app_base)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    proxy_base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    release = threading.Event()
    held: list[socket.socket] = []

    def read_request(conn: socket.socket):
        """Read one HTTP request (head + body). Returns (head, body) or None on EOF."""
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = conn.recv(4096)
            if not chunk:
                return None
            head += chunk
        idx = head.index(b"\r\n\r\n")
        head_part, body = head[: idx + 4], head[idx + 4:]
        cl = 0
        for line in head_part.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                cl = int(line.split(b":", 1)[1].strip())
        while len(body) < cl:
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk
        return head_part, body[:cl]

    def serve(conn: socket.socket) -> None:
        try:
            while not release.is_set():
                pr = read_request(conn)
                if pr is None:
                    return
                head_part, body = pr
                first = head_part.split(b"\r\n", 1)[0]
                parts = first.split()
                if (len(parts) >= 2 and parts[0].lower() == b"post"
                        and (parts[1] == b"/api/documents/import"
                             or parts[1].startswith(b"/api/documents/import?"))):
                    held.append(conn)
                    return  # the one request the server never answers; the XHR timeout ends it
                # Force Connection: close, replacing the browser's keep-alive: each request is then
                # checked for the hold, upstream closes as soon as it has answered (not after its
                # 5 s idle timeout), and the browser never reuses a socket this server is closing.
                head_part = re.sub(rb"(?im)^connection:[^\r\n]*\r\n", b"", head_part)
                head_part = head_part[:-2] + b"Connection: close\r\n\r\n"
                upstream = socket.create_connection((app.hostname, app.port), timeout=10)
                upstream.sendall(head_part + body)
                resp = b""
                while True:
                    c = upstream.recv(65536)
                    if not c:
                        break
                    resp += c
                upstream.close()
                conn.sendall(resp)
                return  # Connection: close => fresh connection per request
        except OSError:
            try:
                conn.close()
            except OSError:
                pass

    def serve_loop() -> None:
        # The listener stays blocking: on Windows a socket accepted from a
        # non-blocking listening socket is itself non-blocking, so the request read
        # below would raise BlockingIOError instead of waiting (WinError 10035).
        while not release.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                break
            threading.Thread(target=serve, args=(conn,), daemon=True).start()
        try:
            listener.close()
        except OSError:
            pass

    threading.Thread(target=serve_loop, daemon=True).start()

    def stop() -> None:
        release.set()
        for conn in held:
            try:
                conn.close()
            except OSError:
                pass
        try:
            listener.close()
        except OSError:
            pass

    return proxy_base, stop


@pytest.mark.parametrize("path", ["local", "online"])
@pytest.mark.parametrize("kind", ["500", "403", "400", "204", "abort"])
def test_a_failed_proposal_ends_the_spinner_and_says_so_with_try_again(live, path, kind):
    ctx, page, errors = _page(live, path)
    try:
        page.route(_PROPOSE, _answer(kind))
        _start(page, path)
        page.wait_for_selector('[data-testid="import-error"]', timeout=5000)
        assert page.is_visible('[data-testid="import-error"]')
        assert "Nothing was saved" in page.inner_text('[data-testid="import-error"]')
        assert page.is_visible('[data-testid="import-retry"]')
        assert page.query_selector('[data-testid="import-working"]') is None  # the spinner ended
        # The generic toast does not say it a second time.
        assert page.query_selector(".k-toast") is None
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("path", ["local", "online"])
def test_try_again_sends_the_same_import_once_more(live, path):
    ctx, page, errors = _page(live, path)
    try:
        calls: list[int] = []

        def handler(route):
            calls.append(1)
            if len(calls) == 1:
                route.fulfill(status=500, body="boom")
            else:
                route.fulfill(status=200, content_type="text/html",
                              body='<div data-testid="import-second">second answer</div>')

        page.route(_PROPOSE, handler)
        _start(page, path)
        page.wait_for_selector('[data-testid="import-retry"]', timeout=5000)
        page.click('[data-testid="import-retry"]')
        if path == "online":  # D-SEC-7: starting over shows the consent dialog; Send confirms
            page.wait_for_selector("#doc-import-online.is-open", state="visible", timeout=5000)
            assert len(calls) == 1
            page.click('[data-testid="doc-online-send"]')
        page.wait_for_selector('[data-testid="import-second"]', timeout=5000)
        assert len(calls) == 2 and page.query_selector('[data-testid="import-error"]') is None
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("path", ["local", "online"])
def test_a_hang_shows_the_long_wait_line_then_ends_with_a_message(live, path):
    base, browser, master_id = live
    proxy_base, stop_proxy = _silent_import_base(base)
    ctx = None
    try:
        ctx, page, errors = _page((proxy_base, browser, master_id), path,
                                  timeout_ms=20000, clock=True)
        # D-TEST-834: freeze the page clock before the import starts, so only run_for moves it.
        page.clock.pause_at("2030-01-01T00:00:00Z")
        # The import POST reaches the real server in front of the app, which never answers it;
        # the browser's own XHR timeout (window.__kImportTimeoutMs) is what ends it, the same in
        # WebKit and Chromium (a held Playwright route does not, distantsoil/kestrel#315).
        _start(page, path)
        # htmx 2 processes swapped-in content in a settle pass that runs on a 20 ms timer, and
        # a frozen page clock never fires it. On the local path the read answer's processing
        # form (it sends on load) is therefore inserted but never sends. The form itself is
        # inserted at swap time, so it can be waited for without the clock; one small run_for
        # then runs the settle pass and the send starts. The online path needs no help: the
        # consent dialog is processed by its own mount (the modal layer), so the Send click
        # starts the import at once.
        if path == "local":
            page.wait_for_selector('[data-testid="import-processing"]', state="attached")
            page.clock.run_for(50)  # the 20 ms settle pass; the counter starts inside this window
        page.wait_for_selector('[data-testid="import-working"]', timeout=5000)
        assert not page.is_visible('[data-testid="import-long"]')
        page.clock.run_for(61_000)  # a minute of the page's own time
        assert page.is_visible('[data-testid="import-long"]')
        assert "taking longer" in page.inner_text('[data-testid="import-long"]')
        # D-TEST-834: the clock was frozen with pause_at before the import started, so only
        # run_for moves it: 61 s of run_for fires the 1 s interval 61 times and the line is exact.
        shown = page.inner_text('[data-testid="import-elapsed"]').strip()
        assert shown == "61 s", shown
        page.wait_for_selector('[data-testid="import-error"]', timeout=40000)  # the client gave up
        assert "too long" in page.inner_text('[data-testid="import-error"]')
        assert page.query_selector('[data-testid="import-working"]') is None
        assert not errors, errors
    finally:
        if ctx is not None:
            ctx.close()
        stop_proxy()


@pytest.mark.parametrize("path", ["local", "online"])
def test_a_second_send_while_one_runs_is_ignored(live, path):
    ctx, page, errors = _page(live, path)
    try:
        held: list = []
        page.route(_PROPOSE, lambda route: held.append(route))
        _start(page, path)
        page.wait_for_selector('[data-testid="import-working"]', timeout=5000)
        # A second send, however it is made, never reaches the server.
        if path == "online":
            page.evaluate("document.querySelector('[data-testid=\"doc-online-send\"]').click()")
        else:
            page.evaluate("""() => { const f = document.querySelector('form.import-processing');
              htmx.ajax('POST', '/api/documents/import',
                        {source: f, target: '.import-result'}); }""")
        page.wait_for_timeout(600)
        assert len(held) == 1
        assert len(page.query_selector_all('[data-testid="import-working"]')) == 1
        held[0].fulfill(status=500, body="boom")
        page.wait_for_selector('[data-testid="import-error"]', timeout=5000)
        assert not errors, errors
    finally:
        ctx.close()


def test_the_online_path_shows_the_processing_panel_in_the_click(live):
    ctx, page, errors = _page(live, "online")
    try:
        page.route(_PROPOSE, lambda route: None)
        _start_online_without_click(page)
        # D-IMPORT-7: htmx:beforeRequest inserts the panel during the click, and this
        # bubble listener (registered after htmx) reads visibility in that same click.
        # Presence is not enough: a hidden node would pass querySelector and a timer
        # could reveal it later. The entrance animation starts at opacity 0
        # (kestrel.css .import-wait) and still has layout boxes, so opacity is not the check.
        page.evaluate("""() => {
          window.__kt = {pressed: false, sync: false};
          function visibleInThisClick(el) {
            if (!el || el.hidden) return false;
            var style = getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden') return false;
            return el.getClientRects().length > 0;
          }
          document.addEventListener('click', (e) => {
            var closest = e.target && e.target.closest;
            var node = closest && closest.call(e.target, '[data-testid="doc-online-send"]');
            if (node) window.__kt.pressed = true;
          }, true);
          document.addEventListener('click', () => {
            if (!window.__kt.pressed) return;
            window.__kt.sync = visibleInThisClick(
              document.querySelector('[data-testid="import-working"]'));
          });
        }""")
        page.click('[data-testid="doc-online-send"]')
        page.wait_for_selector('[data-testid="import-working"]', state="visible", timeout=5000)
        shown_in_click = page.evaluate("() => window.__kt.sync")
        assert shown_in_click is True
        assert not errors, errors
    finally:
        ctx.close()


def test_try_again_on_the_online_path_asks_for_consent_again_and_never_posts_alone(live):
    """D-SEC-7: a fast failure closes the dialog (its own request ended), and Try again starts
    over from Propose import, so the consent dialog shows again. Nothing posts a confirmed send
    until the person presses Send, and a dialog opened after the failure is not closed by anything.
    """
    ctx, page, errors = _page(live, "online")
    try:
        posts: list[str] = []

        def handler(route):
            posts.append(route.request.post_data or "")
            route.fulfill(status=403, content_type="application/json",
                          body='{"detail": "cross-origin request refused"}')

        page.route(_PROPOSE, handler)
        _start(page, "online")
        page.wait_for_selector('[data-testid="import-error"]', timeout=5000)
        page.wait_for_selector("#doc-import-online.is-open", state="detached", timeout=3000)
        assert len(posts) == 1 and "confirmed=1" in posts[0]
        page.click('[data-testid="import-retry"]')
        page.wait_for_selector("#doc-import-online.is-open", state="visible", timeout=5000)
        page.wait_for_timeout(1000)  # no timer, request or script may close the second dialog
        assert page.is_visible("#doc-import-online.is-open")
        assert len(posts) == 1, "Try again posted without the consent dialog being confirmed"
        page.click('[data-testid="doc-online-send"]')
        page.wait_for_selector('[data-testid="import-error"]', timeout=5000)
        assert len(posts) == 2
        assert not errors, errors
    finally:
        ctx.close()


def _start_online_without_click(page) -> None:
    page.route(_READ, lambda r: r.fulfill(status=200, content_type="text/html",
                                          body=_online_read_page()))
    page.fill("#import-form textarea[name=text]", _TEXT)
    page.click("#import-form button[type=submit]")
    page.wait_for_selector('[data-testid="doc-online-send"]', state="visible")


def test_a_chosen_resume_name_is_bold_and_larger_on_profile_documents(live, tmp_path):
    """Owner, 2026-11-17: the chosen file's name on Profile > Documents shows bold and two
    points larger (13 px to 15 px); the Choose file button keeps its size and weight."""
    ctx, page, errors = _page(live, "/documents")
    try:
        picker = page.locator("#import-file")
        style = "e => [getComputedStyle(e).fontWeight, getComputedStyle(e).fontSize]"
        button = ("e => [getComputedStyle(e, '::file-selector-button').fontWeight,"
                  " getComputedStyle(e, '::file-selector-button').fontSize]")
        assert picker.evaluate(style) == ["400", "13px"]
        before = picker.evaluate(button)
        resume = tmp_path / "invented-resume.md"
        resume.write_text("# Pat Example\n\n- Ran an invented depot.\n", encoding="utf-8")
        picker.set_input_files(str(resume))
        page.wait_for_function(
            "() => document.getElementById('import-file').classList.contains('is-chosen')")
        wait_for_layout(page)
        weight, size = picker.evaluate(style)
        assert int(weight) >= 600 and size == "15px"
        assert picker.evaluate(button) == before
        shots = os.environ.get("KESTREL_SHOT_DIR")
        # Chromium only: a WebKit screenshot adds a <style> the policy refuses (D-TEST-31501).
        if shots and live[1].browser_type.name == "chromium":
            page.screenshot(path=os.path.join(shots, "documents-resume-chosen-light-1280.png"))
        picker.set_input_files([])
        page.wait_for_function(
            "() => !document.getElementById('import-file').classList.contains('is-chosen')")
        assert not errors, errors
    finally:
        ctx.close()


# ---- #174 batch D: a refused upload shows its code under the sentence (IMP-001)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 1280])
def test_a_refused_upload_shows_its_code_under_the_sentence(live, theme, width, tmp_path):
    from playwright.sync_api import expect

    from tests.error_code_layout import assert_code_under, shot

    base, browser, master_id = live
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/documents?master_id={master_id}")
        page.wait_for_selector("#import-form")
        wait_for_layout(page)
        odd = tmp_path / "notes.xyz"
        odd.write_text("hello", encoding="utf-8")
        page.set_input_files('#import-form input[type=file]', str(odd))
        page.locator("#import-form").evaluate("f => f.requestSubmit()")
        problem = page.locator('[data-testid="import-error"]')
        expect(problem.locator('[data-testid="error-code"]')).to_have_text("Code IMP-001")
        problem.scroll_into_view_if_needed()
        wait_for_layout(page)
        assert_code_under(page, '[data-testid="import-error"]', "IMP-001")
        shot(page, f"documents-import-imp001-{theme}-{width}")
        assert not errors, errors
    finally:
        ctx.close()
