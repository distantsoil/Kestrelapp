"""The Resume page limit row in Settings > Preferences (D-DOC-972): a whole number from 1 to 5,
blank means 2, saved as the `docs.max_pages` setting row, read by the page guard on the next
render. Cloud-safe: TestClient on the real app, a throwaway data directory, invented data, no
model, no network."""

from __future__ import annotations

import asyncio
import json
import re

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, make_async_engine
from kestrel.db.models import Setting
from kestrel.services.setting_overrides import load_settings_with_db
from tests import tailor_seed

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

URL = "/settings/prefs/page-limit"
REFUSAL = "Resume page limit must be a whole number from 1 to 5."
LABEL = "Resume page limit"
HELP = ("How many pages a resume or capability statement can run before Kestrel lists lines you "
        "could leave out. Kestrel never cuts text for you. Leave it blank for 2.")


def _client() -> TestClient:
    from kestrel.web.app import build_app

    migrate.run_migrations()
    forget_engine()
    return TestClient(build_app(worker=False))


def _db(fn):
    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                return await fn(s)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _row():
    async def f(s):
        row = await s.get(Setting, "docs.max_pages")
        return None if row is None else row.value

    return _db(f)


def _limit() -> int:
    async def f(s):
        return (await load_settings_with_db(s)).docs.max_pages

    return _db(f)


def _toast(resp) -> dict:
    return json.loads(resp.headers["HX-Trigger"])["k-toast"]


def _post(c: TestClient, value):
    return c.post(URL, data={"value": value}, headers={"HX-Request": "true"})


# ------------------------------------------------------------------------------ the row
def test_the_row_is_in_preferences_with_the_agreed_words():
    with _client() as c:
        page = c.get("/settings").text
    assert LABEL in page and HELP in page.replace("&#39;", "'")
    assert 'data-testid="st-page-limit"' in page
    assert re.search(r'<input[^>]*name="value"[^>]*data-testid="st-page-limit-input"', page)


def test_the_box_shows_the_current_limit_and_a_hand_edited_value_as_typed(monkeypatch):
    with _client() as c:
        assert 'value="2"' in re.search(r'<input[^>]*st-page-limit-input[^>]*>',
                                        c.get("/settings").text).group(0)

        async def seed(s):
            s.add(Setting(key="docs.max_pages", value=9))
            await s.commit()

        _db(seed)
        shown = re.search(r'<input[^>]*st-page-limit-input[^>]*>', c.get("/settings").text)
        assert 'value="9"' in shown.group(0)
        assert _limit() == 9  # the guard keeps working; nothing rewrote it
        assert _row() == 9


@pytest.mark.parametrize("n", [1, 3, 5])
def test_saving_a_number_changes_the_setting(n):
    with _client() as c:
        r = _post(c, str(n))
        assert r.status_code == 200
        assert _row() == n and _limit() == n
        assert f"Resume page limit set to {n}" in _toast(r)["message"]


def test_the_guard_reads_the_new_limit_on_the_next_render():
    from bs4 import BeautifulSoup

    async def go():
        return (await tailor_seed.seed_async(pdf_pages=4))["render"]

    def guard(c, render):
        node = BeautifulSoup(c.get(f"/renders/{render}").text, "html.parser").select_one(
            "#tl-guard")
        return node, " ".join(node.get_text().split())

    with _client() as c:
        render = asyncio.run(go())
        node, text = guard(c, render)
        assert "is-over" in node["class"] and "4 pages, your limit is 2." in text
        _post(c, "3")
        node, text = guard(c, render)
        assert "is-over" in node["class"] and "4 pages, your limit is 3." in text
        _post(c, "5")
        node, text = guard(c, render)
        assert "is-ok" in node["class"] and "Fits on 4 pages." in text
        _post(c, "1")
        node, text = guard(c, render)
        assert "is-over" in node["class"] and "4 pages, your limit is 1." in text


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_resets_to_two_even_over_a_hand_edited_value(blank):
    with _client() as c:
        _post(c, "5")
        r = _post(c, blank)
        assert r.status_code == 200 and _limit() == 2
        assert "2" in _toast(r)["message"]


@pytest.mark.parametrize("bad", ["0", "6", "-1", "2.5", "abc", "05x", "²", "１", "1 2",
                                 "['1']",
                                 pytest.param("9" * 5000, id="long-nines"),
                                 pytest.param("1" * 400, id="long-ones")])
def test_a_value_that_is_not_one_to_five_is_refused_and_changes_nothing(bad):
    with _client() as c:
        _post(c, "4")
        r = _post(c, bad)
        assert REFUSAL in r.text
        assert _row() == 4 and _limit() == 4
        assert "HX-Trigger" not in r.headers  # no "saved" toast for a refusal


@pytest.mark.parametrize("body", [{"value": [1, 2]}, {"value": 2.5}, {"value": True},
                                  {"value": {"a": 1}}])
def test_a_json_list_or_number_body_is_refused_too(body):
    with _client() as c:
        _post(c, "4")
        r = c.post(URL, json=body, headers={"HX-Request": "true"})
        assert REFUSAL in r.text and _row() == 4


def test_a_json_whole_number_is_accepted():
    with _client() as c:
        c.post(URL, json={"value": 3}, headers={"HX-Request": "true"})
        assert _row() == 3


def test_saving_the_same_value_again_says_nothing_and_writes_nothing():
    with _client() as c:
        _post(c, "3")
        r = _post(c, "3")
        assert r.status_code == 200 and "HX-Trigger" not in r.headers and _row() == 3


# ----------------------------------------------------------------- backup, restore, egress
def test_a_backup_with_the_row_restores_it_and_the_guard_follows(tmp_path):
    from kestrel.services import backup

    with _client() as c:
        _post(c, "4")
        zip_path = backup.create_backup(tmp_path)
        _post(c, "1")
        assert _limit() == 1
        backup.restore_backup(zip_path)
        forget_engine()
        assert _row() == 4 and _limit() == 4


def test_the_diagnostics_file_holds_the_limit_only_where_it_already_did():
    """`settings.redacted.yml` already dumps every setting; the limit is a plain integer there
    and appears nowhere else in the bundle's summary or doctor members."""
    from kestrel.config import load_settings
    from kestrel.services.diagnostics import redacted_settings_yaml

    current = load_settings()
    s = current.model_copy(update={"docs": current.docs.model_copy(update={"max_pages": 4})})
    dumped = yaml.safe_load(redacted_settings_yaml(s))
    assert dumped["settings"]["docs"] == {"max_pages": 4}
    assert isinstance(dumped["settings"]["docs"]["max_pages"], int)


def test_no_outbound_path_names_the_limit():
    """It is a plain integer used by the page guard and the CLI line; nothing in the online
    send, notify, update or extension code reads it."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "kestrel"
    users = sorted(
        p.relative_to(root).as_posix() for p in root.rglob("*.py")
        if re.search(r"docs\.max_pages|\"docs\.max_pages\"", p.read_text(encoding="utf-8"))
    )
    assert users == ["cli.py", "docs/service.py", "web/pages/renders.py",
                     "web/pages/settings.py", "web/pages/settings_prefs.py"], users


# ----------------------------------------------------------- a row that is not a limit at all
def _store(value):
    async def f(s):
        row = await s.get(Setting, "docs.max_pages")
        if row is None:
            s.add(Setting(key="docs.max_pages", value=value))
        else:
            row.value = value
        await s.commit()

    _db(f)


@pytest.mark.parametrize("hostile", ["abc", [1], 0, -3, 2.5, True, None, {"a": 1}])
def test_a_stored_row_that_is_not_a_limit_reads_as_two_and_nothing_breaks(hostile):
    with _client() as c:
        _store(hostile)
        assert _limit() == 2
        assert c.get("/settings").status_code == 200


def test_a_larger_hand_edited_number_keeps_working_and_a_digit_string_counts():
    with _client():
        _store(9)
        assert _limit() == 9
        _store("4")
        assert _limit() == 4


def test_a_backup_that_carries_a_bad_row_restores_without_breaking_the_app(tmp_path):
    from kestrel.services import backup

    with _client() as c:
        _store("abc")
        zip_path = backup.create_backup(tmp_path)
        _store(3)
        backup.restore_backup(zip_path)
        forget_engine()
        assert _limit() == 2
        assert c.get("/settings").status_code == 200
        assert REFUSAL in _post(c, "abc").text  # and the row still validates a new value
        _post(c, "5")
        assert _limit() == 5


# ------------------------------------------------- round 1: only an explicit empty field resets
def _raw(c: TestClient, body: bytes | str, ctype: str):
    return c.post(URL, content=body, headers={"content-type": ctype, "HX-Request": "true"})


FORM = "application/x-www-form-urlencoded"


@pytest.mark.parametrize("padded", [" 3 ", "3\n", "\t3", "3\r\n"])
def test_padded_digits_are_trimmed_like_within_miles_and_save_the_number(padded):
    """The sibling Within (miles) route trims (`str(raw).strip()`) then takes ASCII digits only."""
    with _client() as c:
        r = _post(c, padded)
        assert _row() == 3 and _limit() == 3 and "set to 3" in _toast(r)["message"]


def test_a_whitespace_only_short_field_is_an_explicit_empty_and_resets():
    with _client() as c:
        _post(c, "4")
        _raw(c, "value=%20%20%0A", FORM)
        assert _row() == 2 and _limit() == 2


REFUSED_BODIES = [
    pytest.param("", FORM, id="empty-body-no-field"),
    pytest.param("other=3", FORM, id="other-field-only"),
    pytest.param("value=0&value=3", FORM, id="duplicate-zero-three"),
    pytest.param("value=3&value=3", FORM, id="duplicate-same"),
    pytest.param("value=&value=3", FORM, id="duplicate-blank-three"),
    pytest.param("value=3", "text/plain", id="text-plain"),
    pytest.param("3", "application/octet-stream", id="octet-stream"),
    pytest.param("[1]", "application/json", id="json-array"),
    pytest.param("{bad", "application/json", id="json-malformed"),
    pytest.param("", "application/json", id="json-empty-body"),
    pytest.param('{"other": 3}', "application/json", id="json-missing-value"),
    pytest.param('{"value": null}', "application/json", id="json-null"),
    pytest.param('{"value": [3]}', "application/json", id="json-list"),
    pytest.param('{"value": {"a": 3}}', "application/json", id="json-dict"),
    pytest.param('{"value": 3.0}', "application/json", id="json-float"),
    pytest.param('{"value": true}', "application/json", id="json-bool"),
    pytest.param("value=" + "%20" * 10000, FORM, id="oversize-spaces-form"),
    pytest.param(" " * 10000, "application/json", id="oversize-spaces-json"),
    pytest.param("value=3&pad=" + "x" * 10000, FORM, id="oversize-padding-field"),
    pytest.param('{"value": 3, "pad": "' + "x" * 10000 + '"}', "application/json",
                 id="oversize-json"),
    pytest.param("value=" + "%20" * 40 + "3", FORM, id="long-padded-field"),
]


@pytest.mark.parametrize("stored", [4, None])
@pytest.mark.parametrize("body,ctype", REFUSED_BODIES)
def test_every_other_shape_is_refused_with_the_sentence_and_changes_nothing(body, ctype, stored):
    with _client() as c:
        if stored is not None:
            _post(c, str(stored))
        r = _raw(c, body, ctype)
        assert r.status_code == 200 and REFUSAL in r.text
        assert "HX-Trigger" not in r.headers
        assert _row() == stored  # read back: untouched, and no row made when there was none
        assert _limit() == (stored or 2)


def test_a_multipart_form_is_refused_too():
    with _client() as c:
        _post(c, "4")
        r = c.post(URL, files={"value": (None, "3")}, headers={"HX-Request": "true"})
        assert REFUSAL in r.text and _row() == 4


# ------------------------------------------- round 1: a value that loaded before loads the same
BASE_TABLE = [  # (stored value, what the base loaded it as; None = the base raised)
    (1, 1), (2, 2), (3, 3), ("3", 3), (3.0, 3), ("3.0", 3), (10, 10), (0, 0), (-1, -1),
    (2.5, None), ("abc", None), (None, None), ([], None), ({}, None), (True, 1), ("", None),
]
# What this head loads, in the same order. Every base value that was a whole number of at least 1
# is the same number; the rest read 2. True is the one departure from "what the base loaded": a
# JSON true loaded as 1 on the base and now reads 2 (a bool is not a page count).
HEAD_COLUMN = [1, 2, 3, 3, 3, 3, 10, 2, 2, 2, 2, 2, 2, 2, 2, 2]


def _head(value):
    from kestrel.config import Docs

    return Docs(max_pages=value).max_pages


@pytest.mark.parametrize("row,head", list(zip(BASE_TABLE, HEAD_COLUMN, strict=True)),
                         ids=[repr(v) for v, _ in BASE_TABLE])
def test_effective_limit_head_vs_base(row, head):
    assert _head(row[0]) == head


LOADED_BEFORE = [(v, b) for v, b in BASE_TABLE
                 if b is not None and b >= 1 and not isinstance(v, bool)]


@pytest.mark.parametrize("value,base", LOADED_BEFORE, ids=[repr(v) for v, _ in LOADED_BEFORE])
def test_a_value_that_loaded_as_a_positive_whole_number_loads_as_the_same_number(value, base):
    assert _head(value) == base


@pytest.mark.parametrize("value", [3.0, "3.0", "3", 3, 10, 7.0, "07"])
def test_a_whole_number_stays_as_typed_in_settings_and_in_diagnostics(value):
    from kestrel.config import load_settings
    from kestrel.services.diagnostics import redacted_settings_yaml

    expect = int(float(value))
    s = load_settings().model_copy(update={"docs": _docs_from(value)})
    assert s.docs.max_pages == expect
    assert yaml.safe_load(redacted_settings_yaml(s))["settings"]["docs"] == {"max_pages": expect}


def _docs_from(value):
    from kestrel.config import Docs

    return Docs(max_pages=value)


@pytest.mark.parametrize("junk", [float("nan"), float("inf"), float("-inf"), [], {}, [3], 2.5,
                                  "abc", "nan", "inf", None, True, False, 0, -4, "", "0"])
def test_what_never_loaded_or_is_below_one_reads_as_two(junk):
    assert _head(junk) == 2


@pytest.mark.parametrize("stored", [3.0, "3.0", "3"])
def test_a_stored_row_of_a_whole_number_keeps_its_value_through_the_settings_load(stored):
    with _client():
        _store(stored)
        assert _limit() == 3
