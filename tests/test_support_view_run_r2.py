"""Details for support, review round 2 (#214 slice 2, D-PRIV-959).

1. Run ownership fails closed: the window and the rows are read in one snapshot; runs whose
   starts go against their ids (a clock set back) show "hidden" rather than a guess; a start later
   than the read is not a time.
2. A time is a time only when it parses as one (a calendar date and a clock in range), not when
   it merely has the shape.
3. An id from the address that is not a whole number from 1 to 2**63 - 1 gets the plain
   not-found, never a server error, on both Details for support routes.
4. A model name shows only when this computer's settings name it or the app writes it itself
   (its derived tier models and the shipped catalog's tags), in the role view too.

Invented text only. Nothing reaches the network."""

from __future__ import annotations

import asyncio
import re
import sqlite3

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.web import queries, support_view
from tests.test_support_view import _seed as _seed_role
from tests.test_support_view import _switch
from tests.test_support_view_run import _seed as _seed_run
from tests.test_support_view_run_r1 import NOW, _owners, _scratch_async, t

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

DAY_ = "2026-03-04T"


def _client() -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), base_url="http://127.0.0.1",
                      raise_server_exceptions=False, client=("127.0.0.1", 12345))


def _ids_in(text: str, prefix: str) -> set[int]:
    return set(map(int, re.findall(rf"^{prefix} (\d+):", text or "", re.M)))


# ------------------------------------------------------------ 1a: one snapshot per view
def test_a_run_and_row_written_during_the_read_never_show_under_two_runs(monkeypatch):
    """Another writer adds a run and a task at that run's start while the first run's view is
    being built: the first view (read in one snapshot) does not show the new task."""
    from kestrel.config import get_settings

    monkeypatch.setattr(support_view, "_now", lambda: NOW, raising=False)
    run_ids, _tasks, _q = asyncio.run(_scratch_async([(t("09:00"), None, "running")], []))
    # The race point: after the window is read, before the views are made and read.
    real = queries.support_narrow_run
    added: dict[str, int] = {}

    def racing(conn, run_id, window):
        if not added:
            other = sqlite3.connect(str(paths.db_path()))
            try:
                cur = other.execute(
                    "INSERT INTO run (name, status, mode, started_at, counts) "
                    "VALUES ('desktop', 'running', 'local', ?, '{}')", (t("10:00"),))
                added["run"] = cur.lastrowid
                cur = other.execute(
                    "INSERT INTO task (type, status, priority, attempts, max_attempts, payload, "
                    "created_at, updated_at) VALUES ('t2', 'done', 0, 1, 3, '{}', ?, ?)",
                    (t("10:00"), t("10:00")))
                added["task"] = cur.lastrowid
                other.commit()
            finally:
                other.close()
        return real(conn, run_id, window)

    monkeypatch.setattr(queries, "support_narrow_run", racing)
    first = support_view.build_run(run_ids[0], get_settings(), None, False)
    second = support_view.build_run(added["run"], get_settings(), None, False)
    owners = [i for i, text in enumerate((first, second)) if added["task"] in _ids_in(text, "Task")]
    assert owners == [1]


# ------------------------------------------- 1b: starts against ids: hidden, never guessed
def test_runs_whose_starts_go_against_their_ids_show_hidden(monkeypatch):
    """Run 2 started before run 1 (a clock set back): neither can own a row, so both say
    hidden; a run before both, untouched, still owns its own rows."""
    runs = [(t("08:00"), t("08:30"), "done"), (t("10:00"), t("11:00"), "done"),
            (t("09:00"), t("09:30"), "done")]
    assert _owners(monkeypatch, runs, {t("08:15"): 0, t("09:15"): None, t("10:15"): None}) == []
    from kestrel.config import get_settings

    texts = [support_view.build_run(rid, get_settings(), None, False) for rid in (2, 3)]
    for text in texts:
        assert "Tasks: hidden" in text.splitlines() and "Quarantine: hidden" in text.splitlines()


# ---------------------------------------------------- 1c: a start after the read is no time
def test_a_start_later_than_the_read_shows_hidden(monkeypatch):
    runs = [(t("09:00"), t("10:00"), "done"), (t("13:00"), None, "running")]  # NOW is 12:00
    # The run before it is hidden too: its window would end at an instant after the read
    # (the final re-check's rule, D-PRIV-959).
    assert _owners(monkeypatch, runs, {t("09:30"): None, t("13:00"): None, t("13:30"): None}) \
        == []
    from kestrel.config import get_settings

    for rid in (1, 2):
        text = support_view.build_run(rid, get_settings(), None, False)
        assert "Tasks: hidden" in text.splitlines(), rid


# ------------------------------------------------- 2: a time must parse, not only look right
def test_a_finish_shaped_right_but_not_a_time_counts_as_no_finish(monkeypatch):
    runs = [(t("09:00"), f"{DAY_}10:00:99+00:00", "done"), (t("11:00"), t("12:00"), "done")]
    assert _owners(monkeypatch, runs, {t("09:30"): 0, t("10:30"): 0, t("11:00"): 1}) == []



@pytest.mark.parametrize("start", [f"{DAY_}09:00:99+00:00", "2026-02-30T09:00:00+00:00",
                                   f"{DAY_}25:00:00+00:00"], ids=["seconds", "day", "hour"])
def test_a_start_shaped_right_but_not_a_time_shows_hidden(monkeypatch, start):
    runs = [(start, t("10:00"), "done")]
    assert _owners(monkeypatch, runs, {t("09:30"): None}) == []


@pytest.mark.parametrize("value", ["2026-02-30", "2026-01-05T10:61:00", "2026-13-01T00:00:00"])
def test_a_shown_time_that_does_not_parse_is_hidden(value):
    assert support_view._pick("task", {"updated_at": value})["updated_at"] == "hidden"
    assert support_view._pick("run", {"started_at": value}, table="run")["started_at"] == "hidden"


def test_the_times_the_app_writes_still_show():
    for value in ("2026-01-05T10:00:00+00:00", "2026-01-05T10:00:00.123456+00:00",
                  "2026-01-05T10:00:00Z", "2026-01-05 10:00:00", "2026-01-05"):
        assert support_view._pick("task", {"updated_at": value})["updated_at"] == value


# ------------------------------------------- 3: ids from the address, both support routes
MAX = 2**63 - 1
BAD_IDS = [str(MAX + 1), "0", "-1", "9" * 400, "abc", "1.5", "0x10", "+5", " 5"]


@pytest.mark.parametrize("raw", BAD_IDS)
@pytest.mark.parametrize("path", ["/runs/{}/support", "/opportunities/{}/role/support"])
def test_an_id_out_of_range_or_not_a_number_is_the_plain_not_found(path, raw):
    _seed_run()
    _switch(True)
    with _client() as c:
        r = c.get(path.format(raw))
        unknown = c.get("/runs/1/no-such-view")
    assert r.status_code == 404 and r.text == unknown.text, (r.status_code, r.text[:200])


@pytest.mark.parametrize("path", ["/runs/{}/support", "/opportunities/{}/role/support"])
def test_the_largest_id_is_an_ordinary_unknown_id(path):
    _seed_run()
    _switch(True)
    with _client() as c:
        r = c.get(path.format(MAX))
        unknown = c.get("/runs/1/no-such-view")
    assert r.status_code == 404 and r.text == unknown.text


@pytest.mark.parametrize("path", ["/runs/{}/support", "/opportunities/{}/role/support"])
def test_a_real_id_still_shows(path):
    ids = _seed_run()
    _switch(True)
    with _client() as c:
        r = c.get(path.format(ids["run"] if path.startswith("/runs") else ids["role"]))
    assert r.status_code == 200


# --------------------------------------------------- 4: closed model list, both views
ROLE_MODELS = {
    "employer-like token": "Larkspurline",
    "name with a dot": "notes.v2",
    "path": "private/notes",
    "url": "https://example.com/model",
    "email": "someone@example.com",
    "long token": "a" * 60,
}


@pytest.mark.parametrize("case", sorted(ROLE_MODELS))
def test_a_model_neither_configured_nor_the_apps_is_hidden_in_the_role_view(case):
    model = ROLE_MODELS[case]
    ids = asyncio.run(_seed_role(model=model))
    _switch(True)
    with _client() as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    assert r.status_code == 200
    pre = BeautifulSoup(r.text, "html.parser").select_one('[data-testid="support-text"]')
    text = pre.get_text()
    assert model not in text
    assert text.count("model hidden") == 2  # the scoring pass's and the quarantine row's


@pytest.mark.parametrize("model", ["kestrel-tier1", "kestrel-tier2", "kestrel-tier3",
                                   "qwen3:14b", "qwen3:8b", "nomic-embed-text",
                                   "all-MiniLM-L6-v2"])
def test_a_model_the_app_writes_still_shows_in_both_views(model):
    assert support_view._pick("quarantine", {"model": model})["model"] == model
    assert support_view._pick("quarantine", {"model": model}, table="run")["model"] == model


def test_a_model_this_computer_names_shows_in_both_views():
    named = frozenset({"vendor/model-a", "my-own-tag"})
    for model in named:
        assert support_view._pick("quarantine", {"model": model}, named)["model"] == model
        assert support_view._pick("quarantine", {"model": model}, named,
                                  table="run")["model"] == model


# ------------------------------------------- Grok round 1: one ASCII-only rule for a time
UNICODE_STAMPS = {
    "arabic-indic": "\u0662\u0660\u0662\u0666-\u0660\u0663-\u0660\u0664T"
                    "\u0661\u0660:\u0660\u0660:\u0660\u0660+00:00",
    "fullwidth": "\uff12\uff10\uff12\uff16-\uff10\uff13-\uff10\uff14T10:00:00+00:00",
    "mixed": "2026-03-0\u0664T10:00:00+00:00",
}


@pytest.mark.parametrize("case", sorted(UNICODE_STAMPS))
def test_a_start_in_other_digits_shows_hidden_and_so_does_the_run_before(monkeypatch, case):
    from kestrel.config import get_settings

    runs = [(t("09:00"), None, "done"), (UNICODE_STAMPS[case], t("11:00"), "done")]
    assert _owners(monkeypatch, runs, {t("09:30"): None, t("10:30"): None}) == []
    texts = [support_view.build_run(rid, get_settings(), None, False) for rid in (1, 2)]
    for text in texts:
        assert "Tasks: hidden" in text.splitlines()
        assert "Quarantine: hidden" in text.splitlines()


@pytest.mark.parametrize("case", sorted(UNICODE_STAMPS))
def test_a_finish_in_other_digits_counts_as_no_finish(monkeypatch, case):
    runs = [(t("09:00"), UNICODE_STAMPS[case], "done"), (t("11:00"), t("12:00"), "done")]
    assert _owners(monkeypatch, runs, {t("09:30"): 0, t("10:30"): 0, t("11:00"): 1}) == []


@pytest.mark.parametrize("case", sorted(UNICODE_STAMPS))
def test_a_shown_time_in_other_digits_is_hidden(case):
    assert support_view._pick("task", {"updated_at": UNICODE_STAMPS[case]})["updated_at"] \
        == "hidden"


def test_a_bound_the_sql_check_refuses_shows_hidden_never_a_not_found(monkeypatch):
    """Should the two time rules ever disagree, the run says hidden; it is never a 404."""
    ids = _seed_run()
    _switch(True)
    # An id the views refuse (the SQL check and the Python one disagree): never a not-found.
    monkeypatch.setattr(support_view, "window_us", lambda _window: ("1) OR (1", 0, None))
    with _client() as c:
        r = c.get(f"/runs/{ids['run']}/support")
    assert r.status_code == 200
    pre = BeautifulSoup(r.text, "html.parser").select_one('[data-testid="run-support-text"]')
    lines = pre.get_text().splitlines()
    assert "Tasks: hidden" in lines and "Quarantine: hidden" in lines


def test_every_pattern_in_the_view_matches_ascii_only():
    for name in ("VERSION", "STAMP", "CODE", "_ID"):
        assert getattr(support_view, name).flags & re.ASCII, name
