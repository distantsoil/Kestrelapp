"""Within N miles on a job search (issue 286): the settings field is shown only for searches whose
boards use it, is validated and saved as a whole number, and reaches JobSpy's scrape_jobs."""

from __future__ import annotations

import re
import sys
import types

import pandas as pd
import pytest

from kestrel.ingest.adapters.jobspy import JobSpyAdapter
from kestrel.ingest.base import SourceConfigError
from tests.test_sources_overhaul import HX, _add, _client, _fresh, rows  # noqa: F401

_A = JobSpyAdapter()
_FIELD = 'name="distance"'


def _search(**cfg) -> int:
    config = {"search_term": "nurse", "site_name": ["indeed", "glassdoor"], **cfg}
    return _add(name="Nurse search", kind="jobspy", config=config)


def _form(sid: int, **over) -> dict:
    src = rows()["Nurse search"]
    import json

    base = {"drawer": "1", "name": "Nurse search", "track": "employment", "kind": "jobspy",
            "cadence_hours": "24", "config": json.dumps(src.config), "enabled": "1"}
    return {**base, **over}


def _drawer(c, sid: int) -> str:
    return c.get(f"/sources/{sid}/drawer").text


# ------------------------------------------------------------------------ reaches the search
@pytest.mark.asyncio
async def test_distance_reaches_scrape_jobs(monkeypatch):
    seen: list[dict] = []
    fake = types.ModuleType("jobspy")
    fake.scrape_jobs = lambda **kw: (seen.append(kw), pd.DataFrame())[1]
    monkeypatch.setitem(sys.modules, "jobspy", fake)
    await _A.fetch({"site_name": ["indeed"], "search_term": "nurse", "location": "Exampleville, ZZ",
                    "distance": 25})
    assert seen and all(call["distance"] == 25 for call in seen)


def test_distance_does_not_touch_the_indeed_one_filter_rule():
    base = {"site_name": ["indeed"], "search_term": "nurse", "distance": 25}
    _A.validate_config({**base, "hours_old": 72})  # distance is not one of the filters
    with pytest.raises(SourceConfigError):
        _A.validate_config({**base, "hours_old": 72, "easy_apply": True})


# ------------------------------------------------------------------------------ the field
def test_the_field_shows_for_a_search_on_a_board_that_uses_it_with_its_value():
    sid = _search(distance=30)
    with _client() as c:
        html = _drawer(c, sid)
    assert _FIELD in html
    assert re.search(r'name="distance"[^>]*value="30"', html)
    assert "Within (miles)" in html


def test_the_field_shows_the_default_when_none_is_saved():
    sid = _search()
    with _client() as c:
        html = _drawer(c, sid)
    assert re.search(r'name="distance"[^>]*placeholder="50"', html)


def test_the_field_is_hidden_for_sources_that_ignore_it():
    google = _add(name="Google only", kind="jobspy",
                  config={"search_term": "nurse", "google_search_term": "nurse jobs",
                          "site_name": ["google"]})
    board = _add(name="Acme board", kind="greenhouse", config={"token": "acme"})
    with _client() as c:
        assert _FIELD not in _drawer(c, google)
        assert _FIELD not in _drawer(c, board)


# ------------------------------------------------------------------------- saved, reloaded
def test_saving_a_distance_stores_a_whole_number_and_reloads_it():
    sid = _search()
    with _client() as c:
        r = c.post(f"/sources/{sid}", data=_form(sid, distance="25"), headers=HX)
        assert "Saved." in r.text
        assert rows()["Nurse search"].config["distance"] == 25
        assert isinstance(rows()["Nurse search"].config["distance"], int)
        assert re.search(r'name="distance"[^>]*value="25"', _drawer(c, sid))


def test_clearing_the_field_goes_back_to_the_default():
    sid = _search(distance=25)
    with _client() as c:
        c.post(f"/sources/{sid}", data=_form(sid, distance=""), headers=HX)
    assert "distance" not in rows()["Nurse search"].config


@pytest.mark.parametrize("bad", ["abc", "0", "-5", "101", "2.5", "1e1", "10 miles"])
def test_a_bad_distance_is_refused_and_nothing_is_written(bad):
    sid = _search(distance=30)
    with _client() as c:
        r = c.post(f"/sources/{sid}", data=_form(sid, distance=bad), headers=HX)
    assert 'data-testid="edit-error"' in r.text
    assert "whole number of miles from 1 to 100" in r.text
    assert rows()["Nurse search"].config["distance"] == 30


def test_the_edge_values_are_accepted():
    sid = _search()
    with _client() as c:
        for ok in ("1", "100"):
            r = c.post(f"/sources/{sid}", data=_form(sid, distance=ok), headers=HX)
            assert "Saved." in r.text and rows()["Nurse search"].config["distance"] == int(ok)


def test_a_distance_sent_for_a_source_that_ignores_it_is_not_saved():
    sid = _add(name="Nurse search", kind="jobspy",
               config={"search_term": "nurse", "google_search_term": "nurse jobs",
                       "site_name": ["google"]})
    with _client() as c:
        r = c.post(f"/sources/{sid}", data=_form(sid, distance="25"), headers=HX)
    assert "Saved." in r.text and "distance" not in rows()["Nurse search"].config


def test_a_distance_edited_in_the_settings_text_still_wins_when_the_field_is_untouched():
    sid = _search(distance=30)
    with _client() as c:
        form = _form(sid, distance="30",
                     config='{"search_term": "nurse", "site_name": ["indeed"], "distance": 40}')
        c.post(f"/sources/{sid}", data=form, headers=HX)
    assert rows()["Nurse search"].config["distance"] == 40


def test_the_indeed_rule_is_still_enforced_when_a_distance_is_saved():
    sid = _search()
    with _client() as c:
        cfg = ('{"search_term": "nurse", "site_name": ["indeed"], "hours_old": 72, '
               '"easy_apply": true}')
        r = c.post(f"/sources/{sid}", data=_form(sid, distance="25", config=cfg), headers=HX)
    assert 'data-testid="edit-error"' in r.text and "ONE of" in r.text
    assert "distance" not in rows()["Nurse search"].config
