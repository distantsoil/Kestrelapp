"""A shown error code links to its entry in Help (#174 task G acceptance, public #149).

"Code STA-006" under an error's sentence is a link to `/help#sta-006`, in the page's own link
style, same tab. The text and the test id stay what each surface already uses. A code with no Help
entry (retired or unknown) stays plain text, and so does a code inside another button or link.
Offline: no network, no browser."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from kestrel import error_codes
from kestrel.error_codes import CODES, RETIRED, RetiredCode
from kestrel.web.errors import code_href, code_html, code_tag


@pytest.fixture
def keep_codes_order(monkeypatch):
    """Put CODES back in its own order after a test deletes an entry. monkeypatch restores a
    deleted key at the end of the dict, and tests/test_check_runner.py compares the registry's
    order, so a random order failed (#322, D-TEST-3310). Depends on monkeypatch so this runs
    first at teardown, and monkeypatch's re-insert then keeps the restored position."""
    order = dict(CODES)
    yield
    CODES.clear()
    CODES.update(order)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "kestrel/web/templates"


def test_a_live_code_is_a_link_to_its_own_anchor_for_every_registered_code():
    assert CODES
    for code in CODES:
        out = str(code_tag(code, "k-err-code", "error-code"))
        assert out.startswith("<a "), code
        assert f'href="/help#{error_codes.anchor(code)}"' in out, code
        assert out.endswith(f">Code {code}</a>"), code
        assert 'data-testid="error-code"' in out and 'class="k-err-code k-code-link"' in out
        assert "target=" not in out  # the same tab


def test_the_text_and_test_id_are_the_ones_the_surface_passes():
    out = str(code_tag("MDL-001", "mo-code", "mo-hc-code-engine", "div"))
    assert 'class="mo-code k-code-link k-code-link--block"' in out
    assert 'data-testid="mo-hc-code-engine"' in out
    assert ">Code MDL-001</a>" in out


def test_a_block_tag_keeps_the_link_on_its_own_line_and_an_inline_tag_stays_inline():
    code = next(iter(CODES))
    for tag in ("div", "p", "li", "dd"):
        assert "k-code-link--block" in str(code_tag(code, "x", "y", tag)), tag
    assert "k-code-link--block" not in str(code_tag(code, "x", "y", "span"))
    assert "k-code-link--block" not in str(code_tag(code, "x", "y"))


def test_a_retired_code_stays_a_plain_span(monkeypatch, keep_codes_order):
    live = next(iter(CODES.values()))
    monkeypatch.delitem(CODES, live.code)
    monkeypatch.setitem(RETIRED, live.code, RetiredCode(entry=live, retired="2026-12-01"))
    assert code_href(live.code) is None
    assert str(code_tag(live.code, "k-err-code", "error-code")) == (
        f'<span class="k-err-code" data-testid="error-code">Code {live.code}</span>'
    )


def test_an_unknown_code_stays_a_plain_span_and_nothing_is_a_link():
    assert code_href("ZZZ-999") is None
    assert code_html("ZZZ-999").startswith("<span ")
    assert code_html(None) == "" and str(code_tag("", "x", "y")) == ""


def test_a_code_inside_another_control_can_ask_for_plain_text():
    code = next(iter(CODES))
    assert code_html(code, link=False).startswith("<span ")
    assert code_html(code).startswith("<a ")


def test_the_access_refusal_page_does_not_link_to_a_page_it_may_not_open():
    src = (ROOT / "kestrel/web/auth.py").read_text(encoding="utf-8")
    assert "code_html(code, link=False)" in src


# Where a template may still print "Code {{ ... }}" itself: a plain-text details block, or a code
# inside a button (a link in a button is invalid and the click would open the drawer instead).
_PLAIN_TEXT_SITES = {
    "partials/runs_history.html",  # inside the run's button; the drawer shows the linked code
    "partials/runs_drawer.html",  # the <pre> details block
    "partials/models_health.html",  # the mono "Show details" lines
}


def test_no_template_prints_a_code_line_by_hand_outside_the_plain_text_sites():
    """Every code line goes through `code_tag`, so every one is a link when it can be."""
    offenders = []
    for path in TEMPLATES.rglob("*.html"):
        rel = path.relative_to(TEMPLATES).as_posix()
        if rel in _PLAIN_TEXT_SITES:
            continue
        if re.search(r"Code \{\{", path.read_text(encoding="utf-8")):
            offenders.append(rel)
    assert offenders == []


def test_the_script_sites_link_to_the_help_entry():
    profile = (ROOT / "kestrel/web/static/js/profile.js").read_text(encoding="utf-8")
    toast = (ROOT / "kestrel/web/static/js/kestrel-ui.js").read_text(encoding="utf-8")
    assert "'/help#' + String(e.detail.code).toLowerCase()" in profile
    assert "'/help#' + String(opts.code).toLowerCase()" in toast
    assert "opts.href ? 'span' : 'a'" in toast  # never a link inside a link


JS_CODE = re.compile(r"""['"]([A-Z]{3}-\d{3})['"]""")


def test_every_code_a_script_names_is_a_registered_live_code():
    """A code written into a script (the generic failure toast's fallback, D-ERR-17402) is one the
    registry defines, so its Help link resolves; the registry stays the only place codes live."""
    named = {}
    for path in (ROOT / "kestrel/web/static/js").rglob("*.js"):
        for code in JS_CODE.findall(path.read_text(encoding="utf-8")):
            named.setdefault(code, path.name)
    assert named, "no script names a code: the generic failure toast lost its fallback"
    assert {c: f for c, f in named.items() if c not in CODES} == {}


def test_the_generic_failure_toast_falls_back_to_its_own_code():
    """D-ERR-17402: an error answer with no code of its own shows APP-002 under the generic
    sentence, and a code the answer names wins. The browser proof is
    tests/test_toast_undo_browser.py; this is the offline pin."""
    toast = (ROOT / "kestrel/web/static/js/kestrel-ui.js").read_text(encoding="utf-8")
    assert "var FAILED_CODE = 'APP-002';" in toast
    assert "answerCode(d.xhr) || FAILED_CODE" in toast
    assert CODES["APP-002"].title == "An action did not go through"


def test_markup_escapes_what_it_is_given():
    out = str(code_tag("A<b>", 'c"x', "t<i>"))
    assert "<b>" not in out and "<i>" not in out and 'c"x' not in out


@pytest.mark.usefixtures("_isolate_data_home")
def test_a_flash_failure_on_a_real_page_shows_its_code_as_a_link():
    from fastapi.testclient import TestClient

    from kestrel.db import migrate
    from kestrel.web.app import build_app
    from kestrel.web.flash import FLASH, Notice

    key, notice = next((k, v) for k, v in FLASH.items()
                       if isinstance(v, Notice) and v.code in CODES)
    migrate.run_migrations()
    with TestClient(build_app(worker=False)) as c:
        body = c.get("/settings", params={"msg": key}).text
    link = f'data-testid="error-code" href="/help#{error_codes.anchor(notice.code)}">'
    assert link + f"Code {notice.code}</a>" in body
