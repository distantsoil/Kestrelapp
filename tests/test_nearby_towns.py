"""The Include nearby towns toggle, its help and the three place messages (issue 287, slice 2a).

Offline. The wording is the owner's, approved word for word (item 99: W1, W1b, W2): a test that
pins a sentence pins it exactly. A bare city shows no message at all."""

from __future__ import annotations

import json
import re

import pytest

from kestrel.ingest import places
from tests.test_sources_overhaul import HX, _add, _client, _fresh, rows  # noqa: F401

W1 = ("Enter a city, a ZIP code or a metro area such as Dallas-Fort Worth. Kestrel also searches "
      "up to four of the biggest towns nearby.")
W1B_HELP = ("Search the largest towns around this place too. Turn it off to search only what "
            "you typed.")
UNKNOWN_ZIP = "Kestrel does not know the ZIP code {t}. It searches {t} as you typed it."
AMBIGUOUS = ("More than one metro area matches {t}. Add the state, such as Portland, OR. It "
             "searches {t} as you typed it.")
NOT_US = ("Kestrel's place list covers the United States only, so it searches {t} as you typed "
          "it.")


# ------------------------------------------------------------------------- the message chooser
@pytest.mark.parametrize("text, want", [
    ("00000", UNKNOWN_ZIP),
    ("Portland metro area", AMBIGUOUS),
    ("Toronto, ON", NOT_US),
    ("M5V 2T6", NOT_US),
    ("SW1A 1AA", NOT_US),
    ("London, United Kingdom", NOT_US),
])
def test_each_message_is_the_approved_sentence_with_the_typed_text(text, want):
    assert places.place_note(text) == want.format(t=text)


@pytest.mark.parametrize("text", [
    "Dallas", "Dallas, TX", "Remote", "", "   ", "Dallas-Fort Worth", "75201",
    "Springfield-Nowhereville, XX", None, 42,
])
def test_a_bare_city_a_known_place_and_other_input_show_no_message(text):
    assert places.place_note(text) is None


def test_the_note_classifies_the_value_that_save_stores():
    cut = "x" * 193 + ", Canada"  # 201 characters: save stores the first 200, ending ", Canad"
    assert len(cut) == places.MAX_NOTE_TEXT + 1
    assert places.place_note(cut) is None
    assert places.place_note(" " * 5 + "x" * 187 + ", Canada") == NOT_US.format(
        t="x" * 187 + ", Canada")


@pytest.mark.parametrize("text", ["Mexico", "mexico", "Mexico, MO", "Mexico, NY", "Georgia"])
def test_a_bare_city_that_is_also_a_country_name_shows_no_message(text):
    assert places.place_note(text) is None


def test_a_bare_country_name_that_no_town_has_is_still_not_us():
    assert places.place_note("Canada") == NOT_US.format(t="Canada")


@pytest.mark.parametrize("text", [
    "M٥V 2T6", "٠٠٠٠٠", "<b>x</b>, ON", "Tor\nonto, ON",
    "Toronto,\n\tON", "To\x00ronto, ON", "Toronto​, ON", "Montréal, QC",
])
def test_malformed_input_gets_no_sentence_and_no_echo(text):
    assert places.place_note(text) is None


def test_the_route_never_reflects_malformed_input():
    with _client() as c:
        for text in ("M٥V 2T6", "<b>x</b>, ON", "Tor\nonto, ON"):
            r = c.get("/sources/place-note", params={"place": text, "expand_places": "1"})
            assert r.status_code == 200 and "Kestrel" not in r.text and "<b>" not in r.text


def test_preview_refusal_and_save_all_use_the_same_capped_value():
    cut = "x" * 193 + ", Canada"
    with _client() as c:
        r = c.get("/sources/place-note", params={"place": cut, "expand_places": "1"})
        refused = c.post("/sources/add/boards", headers=HX, data={
            "title": "Nurse", "place": cut, "expand_places_shown": "1", "expand_places": "1"})
        ok = c.post("/sources/add/boards", headers=HX, data={
            "title": "Nurse", "place": cut, "board_indeed": "1", "expand_places_shown": "1",
            "expand_places": "1"})
    assert "United States only" not in r.text
    assert "Pick at least one" in refused.text and "United States only" not in refused.text
    assert ok.status_code == 200
    saved = [v.config["location"] for v in rows().values()]
    assert saved == [cut[:200]]


def test_a_province_code_is_not_a_state_and_a_state_is_not_a_province():
    assert places.expand_search_places("Dallas, TX").reason != "not_us"
    assert places.expand_search_places("Calgary, AB").reason == "not_us"
    assert places.expand_search_places("Portland, ME").reason != "not_us"


# ----------------------------------------------------------------------------- the Add sheet
def _sheet(c) -> str:
    return c.get("/sources/add/boards").text


def test_the_sheet_has_the_toggle_on_by_default_with_its_help_and_the_place_help():
    with _client() as c:
        html = _sheet(c)
    assert re.search(r'<input[^>]*name="expand_places"[^>]*checked', html)
    assert "Include nearby towns" in html
    assert W1B_HELP in html
    assert W1 in html


def test_leaving_the_toggle_on_saves_no_setting_and_turning_it_off_saves_false():
    with _client() as c:
        form = {"title": "Nurse", "place": "75201", "board_indeed": "1",
                "expand_places_shown": "1", "expand_places": "1"}
        c.post("/sources/add/boards", data=form, headers=HX)
        on = rows()["Nurse in 75201"].config
        assert "expand_places" not in on
        form = {**form, "title": "Cook"}
        form.pop("expand_places")
        c.post("/sources/add/boards", data=form, headers=HX)
    assert rows()["Cook in 75201"].config["expand_places"] is False


def test_a_post_without_the_toggle_field_at_all_keeps_the_default():
    with _client() as c:
        c.post("/sources/add/boards",
               data={"title": "Nurse", "place": "Dallas", "board_indeed": "1"}, headers=HX)
    assert "expand_places" not in rows()["Nurse in Dallas"].config


def test_a_refused_add_keeps_the_toggle_and_the_note_for_what_was_typed():
    with _client() as c:
        on = c.post("/sources/add/boards",
                    data={"title": "Nurse", "place": "00000", "expand_places_shown": "1",
                          "expand_places": "1"}, headers=HX)
        off = c.post("/sources/add/boards",
                     data={"title": "Nurse", "place": "00000", "expand_places_shown": "1"},
                     headers=HX)
    assert "Pick at least one job board." in on.text
    assert UNKNOWN_ZIP.format(t="00000") in on.text
    assert re.search(r'<input[^>]*name="expand_places"[^>]*checked', on.text)
    assert "Pick at least one job board." in off.text
    assert "Kestrel does not know" not in off.text  # the box was left off: no sentence
    assert not re.search(r'<input[^>]*name="expand_places"[^>]*checked', off.text)


def test_the_note_route_shows_a_message_only_with_the_toggle_on():
    with _client() as c:
        on = c.get("/sources/place-note", params={"place": "00000", "expand_places": "1"})
        off = c.get("/sources/place-note", params={"place": "00000"})
        bare = c.get("/sources/place-note", params={"place": "Dallas", "expand_places": "1"})
    assert UNKNOWN_ZIP.format(t="00000") in on.text
    assert off.status_code == 200 and "Kestrel does not know" not in off.text
    assert bare.status_code == 200 and "Kestrel" not in bare.text


def test_the_note_route_escapes_the_text_and_never_logs_it(capsys):
    hostile = "<script>alert(1)</script> 00000"
    with _client() as c:
        r = c.get("/sources/place-note", params={"place": hostile, "expand_places": "1"})
        huge = c.get("/sources/place-note", params={"place": "9" * 5_000, "expand_places": "1"})
    assert "<script>" not in r.text
    assert huge.status_code == 200 and len(huge.text) < 2000
    seen = capsys.readouterr()
    assert "alert(1)" not in seen.out + seen.err


# ------------------------------------------------------------------------------- the drawer
def _search(**cfg) -> int:
    config = {"search_term": "nurse", "site_name": ["indeed", "glassdoor"],
              "location": "Dallas-Fort Worth", **cfg}
    return _add(name="Nurse search", kind="jobspy", config=config)


def _form(**over) -> dict:
    src = rows()["Nurse search"]
    base = {"drawer": "1", "name": "Nurse search", "track": "employment", "kind": "jobspy",
            "cadence_hours": "24", "config": json.dumps(src.config), "enabled": "1",
            "expand_places_shown": "1", "expand_places": "1", "expand_places_was": "1"}
    return {**base, **over}


def test_the_drawer_shows_the_toggle_on_unless_the_search_turned_it_off():
    on, off = _search(), _add(name="Other", kind="jobspy", config={
        "search_term": "cook", "site_name": ["indeed"], "location": "Dallas",
        "expand_places": False})
    with _client() as c:
        html_on = c.get(f"/sources/{on}/drawer").text
        html_off = c.get(f"/sources/{off}/drawer").text
    assert re.search(r'<input[^>]*name="expand_places"[^>]*checked', html_on)
    assert not re.search(r'<input[^>]*name="expand_places"[^>]*checked', html_off)
    assert W1B_HELP in html_on and "Include nearby towns" in html_on
    assert W1 in html_on  # item 117: both help texts on both surfaces


def test_the_drawer_has_no_toggle_for_a_source_that_is_not_a_search():
    sid = _add(name="Acme board", kind="greenhouse", config={"token": "acme"})
    with _client() as c:
        assert 'name="expand_places"' not in c.get(f"/sources/{sid}/drawer").text


def test_the_drawer_toggle_saves_false_and_back_to_the_default():
    sid = _search()
    with _client() as c:
        f = _form()
        f.pop("expand_places")
        assert "Saved." in c.post(f"/sources/{sid}", data=f, headers=HX).text
        assert rows()["Nurse search"].config["expand_places"] is False
        f = _form(config=json.dumps(rows()["Nurse search"].config), expand_places_was="")  # redrawn
        assert "Saved." in c.post(f"/sources/{sid}", data=f, headers=HX).text
    assert "expand_places" not in rows()["Nurse search"].config


def test_replaying_the_identical_save_with_the_toggle_off_leaves_it_off():
    sid = _search()
    payload = _form()
    payload.pop("expand_places")
    with _client() as c:
        for _ in range(3):
            assert "Saved." in c.post(f"/sources/{sid}", data=dict(payload), headers=HX).text
            assert rows()["Nurse search"].config["expand_places"] is False
            assert not re.search(r'<input[^>]*name="expand_places"[^>]*checked',
                                 c.get(f"/sources/{sid}/drawer").text)


def test_replaying_the_identical_save_with_the_toggle_on_leaves_it_on():
    sid = _add(name="Nurse search", kind="jobspy", config={
        "search_term": "nurse", "site_name": ["indeed"], "location": "Dallas",
        "expand_places": False})
    payload = _form(expand_places_was="")
    with _client() as c:
        for _ in range(2):
            c.post(f"/sources/{sid}", data=dict(payload), headers=HX)
            assert "expand_places" not in rows()["Nurse search"].config


def test_a_setting_typed_in_the_settings_text_wins_when_the_toggle_is_untouched():
    sid = _search()
    with _client() as c:
        cfg = {**rows()["Nurse search"].config, "expand_places": False}
        c.post(f"/sources/{sid}", data=_form(config=json.dumps(cfg)), headers=HX)
    # the toggle still says on (what was saved), the text says off: the text stands
    assert rows()["Nurse search"].config["expand_places"] is False


def test_the_drawer_note_is_for_the_saved_place_and_hidden_when_the_toggle_is_off():
    zip_ = _search(location="00000")
    off = _add(name="Off", kind="jobspy", config={
        "search_term": "cook", "site_name": ["indeed"], "location": "00000",
        "expand_places": False})
    bare = _add(name="Bare", kind="jobspy", config={
        "search_term": "cook", "site_name": ["indeed"], "location": "Dallas"})
    with _client() as c:
        assert UNKNOWN_ZIP.format(t="00000") in c.get(f"/sources/{zip_}/drawer").text
        assert "Kestrel does not know" not in c.get(f"/sources/{off}/drawer").text
        assert "searches Dallas as you typed" not in c.get(f"/sources/{bare}/drawer").text


def test_the_toggle_reaches_the_search_it_was_made_for():
    from kestrel.ingest.adapters.jobspy import EXPAND_PLACES_KEY

    assert EXPAND_PLACES_KEY == "expand_places"


def test_the_note_route_hands_the_chooser_the_value_cut_the_way_save_cuts_it(monkeypatch):
    seen: list[int] = []
    real = places.place_note
    monkeypatch.setattr(places, "place_note", lambda text: (seen.append(len(text)), real(text))[1])
    with _client() as c:
        c.get("/sources/place-note", params={"place": "9" * 5_000, "expand_places": "1"})
    assert seen == [places.MAX_NOTE_TEXT]


def test_a_value_longer_than_the_cap_is_classified_as_its_stored_first_200():
    stored = "x" * 192 + ", Canada"
    assert places.place_note(stored + "x") == NOT_US.format(t=stored)


def test_look_alike_digits_are_not_a_zip_or_a_postal_code_even_without_the_message_gate():
    assert places.expand_search_places("\u0660\u0660\u0660\u0660\u0660").reason != "unknown_zip"
    assert places.expand_search_places("M\u0665V 2T6").reason != "not_us"


# ------------------------------- a replayed Save must not clear or flip a saved value (item 117)
def _miles_form(**over) -> dict:
    """The drawer form as the app draws it for a search on boards that use the miles field: the
    settings text is what is saved when the form was drawn, and the hidden marker is what the field
    showed then."""
    src = rows()["Nurse search"]
    base = {"drawer": "1", "name": "Nurse search", "track": "employment", "kind": "jobspy",
            "cadence_hours": "24", "config": json.dumps(src.config), "enabled": "1",
            "distance": "", "distance_was": ""}
    return {**base, **over}


def test_replaying_a_drawer_save_that_sets_within_miles_keeps_the_distance():
    sid = _search()
    payload = {**_miles_form(), "distance": "25"}
    with _client() as c:
        for _ in range(3):
            assert "Saved." in c.post(f"/sources/{sid}", data=dict(payload), headers=HX).text
            assert rows()["Nurse search"].config["distance"] == 25


def test_replaying_a_save_that_sets_within_miles_without_the_marker_keeps_the_distance():
    sid = _search()
    payload = {**_miles_form(), "distance": "25"}
    payload.pop("distance_was")  # a form drawn before the marker existed
    with _client() as c:
        for _ in range(3):
            assert "Saved." in c.post(f"/sources/{sid}", data=dict(payload), headers=HX).text
            assert rows()["Nurse search"].config["distance"] == 25


def test_replaying_a_drawer_save_that_changed_the_field_keeps_the_change():
    sid = _search(distance=10)
    payload = _miles_form(distance="25", distance_was="10")  # the field showed 10, 25 was typed
    with _client() as c:
        for _ in range(2):
            assert "Saved." in c.post(f"/sources/{sid}", data=dict(payload), headers=HX).text
            assert rows()["Nurse search"].config["distance"] == 25


def test_the_settings_text_cannot_clear_a_distance_the_untouched_field_shows():
    sid = _search(distance=30)
    text = json.dumps({k: v for k, v in rows()["Nurse search"].config.items() if k != "distance"})
    form = _miles_form(distance="30", config=text)
    form.pop("distance_was")  # a form drawn before the marker existed
    with _client() as c:
        c.post(f"/sources/{sid}", data=form, headers=HX)
    assert rows()["Nurse search"].config["distance"] == 30


def test_the_settings_text_still_sets_a_distance_when_the_field_is_untouched():
    sid = _search(distance=30)
    text = json.dumps({**rows()["Nurse search"].config, "distance": 40})
    with _client() as c:
        c.post(f"/sources/{sid}",
               data=_miles_form(distance="30", distance_was="30", config=text), headers=HX)
    assert rows()["Nurse search"].config["distance"] == 40


def test_the_drawer_draws_what_the_miles_field_showed():
    saved = _search(distance=30)
    bare = _add(name="Bare search", kind="jobspy",
                config={"search_term": "cook", "site_name": ["indeed"], "location": "Dallas"})
    with _client() as c:
        with_miles = c.get(f"/sources/{saved}/drawer").text
        without = c.get(f"/sources/{bare}/drawer").text
    assert re.search(r'name="distance_was"[^>]*value="30"', with_miles)
    assert re.search(r'name="distance_was"[^>]*value=""', without)


@pytest.mark.parametrize("text", ["as saved", "stale"])
def test_a_save_without_the_marker_leaves_the_switch_off_as_it_was_saved(text):
    sid = _add(name="Nurse search", kind="jobspy", config={
        "search_term": "nurse", "site_name": ["indeed"], "location": "Dallas",
        "expand_places": False})
    saved = rows()["Nurse search"].config
    config = json.dumps(saved if text == "as saved" else
                        {k: v for k, v in saved.items() if k != "expand_places"})
    form = _form(config=config, expand_places="1")  # the box says on
    form.pop("expand_places_was")  # and the save never said what the box showed
    with _client() as c:
        r = c.post(f"/sources/{sid}", data=form, headers=HX)
    assert "Saved." in r.text
    assert rows()["Nurse search"].config["expand_places"] is False


@pytest.mark.parametrize("text", ["as saved", "stale"])
def test_a_save_without_the_marker_leaves_the_switch_on_as_it_was_saved(text):
    sid = _search()
    saved = rows()["Nurse search"].config
    config = json.dumps(saved if text == "as saved" else {**saved, "expand_places": False})
    form = _form(config=config)
    form.pop("expand_places")  # the box is unchecked
    form.pop("expand_places_was")  # and the save never said what the box showed
    with _client() as c:
        r = c.post(f"/sources/{sid}", data=form, headers=HX)
    assert "Saved." in r.text
    assert "expand_places" not in rows()["Nurse search"].config
