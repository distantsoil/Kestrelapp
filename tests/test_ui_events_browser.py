"""D-DIAG-702: the real diag-events.js in a real page leaks nothing into kestrel.log.

A thrown error whose message holds invented text, a failed request to an address that holds it and
a dialog named with it are produced in the page; none of the text may reach the log or the bundle,
while the events themselves (an error code, a route, a dialog) must. Invented text only.
Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import logging
import os
import time

import pytest

from tests.browser import launch_sync, wait_for_app_ready
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
    pytest.mark.usefixtures("_isolate_data_home"),
]

NAME = "SyntheticName"
KEY = "sk-or-v1-" + "0123456789abcdef" * 4
POSTING = "Senior Quillwright at Zorblax Industries pays 187000"
LEAKS = (NAME, KEY, "Zorblax", "Quillwright", "0123456789abcdef", "synthetic-key")


@pytest.fixture
def live_log():
    from playwright.sync_api import sync_playwright

    from kestrel import logging_setup, paths
    from kestrel.db import migrate
    from kestrel.web.serve import running_server

    logging_setup._configured = False
    before = list(logging.getLogger().handlers)
    logging_setup.configure_logging()
    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, paths.logs_dir() / "kestrel.log"
        browser.close()
    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler not in before:
            handler.close()
            root.removeHandler(handler)
    logging_setup._configured = False


def _wait_for(log_path, needle, seconds=8.0) -> str:
    end = time.monotonic() + seconds
    text = ""
    while time.monotonic() < end:
        text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        if needle in text:
            return text
        time.sleep(0.2)
    return text


def test_page_errors_requests_and_dialogs_keep_their_text_out_of_the_log(live_log) -> None:
    base, browser, log_path = live_log
    page = browser.new_context(viewport={"width": 1100, "height": 800}).new_page()
    page.goto(f"{base}/help")
    wait_for_app_ready(page)
    page.evaluate(
        """([name, key, posting]) => {
          setTimeout(() => { throw new TypeError(name + ' ' + key + ' ' + posting); }, 0);
          setTimeout(() => { throw new ReferenceError(posting); }, 0);
          const d = document.createElement('dialog');
          d.setAttribute('data-testid', name + key);
          d.id = name; document.body.appendChild(d); d.showModal(); d.close(key);
          window.htmx.ajax('GET', '/' + name + '/synthetic-key?k=' + key, {target: 'body'});
          return null;
        }""",
        [NAME, KEY, POSTING],
    )
    text = _wait_for(log_path, "diag_htmx_error")
    text = _wait_for(log_path, "diag_dialog_closed")
    assert "diag_js_error" in text and '"error": "TypeError"' in text
    assert '"error": "ReferenceError"' in text
    assert "diag_dialog_opened" in text and '"dialog": "other"' in text
    assert "diag_htmx_error" in text and '"path": "other"' in text
    assert "diag_viewport" in text
    for leak in LEAKS:
        assert leak not in text, leak
