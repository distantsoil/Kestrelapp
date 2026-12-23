"""Saving Location never drops or rewrites a metro the person did not edit. A hand-written
profile can hold metros the textarea does not show (no name, a number, a `{name: [aliases]}`
mapping) or shows differently from how they are stored (a `state`, aliases as one string);
a save keeps every one of them exactly as stored and changes only the lines that changed."""
from __future__ import annotations

import itertools

import pytest
import yaml

from kestrel.services import profile_edit as pe

QUARRY = {"name": "Quarrytown", "aliases": ["Quarrytown", "Mossgate"], "state": "ZZ"}
MAPPING = {"Fernhollow": ["Fernhollow", "Ashby Cross"]}
NAMELESS = {"aliases": ["Nameless Vale"]}
NUMBER = 40517
STRING_ALIASES = {"name": "Wrenbury", "aliases": "Wrenbury Heath"}
NUMBER_ALIAS = {"name": "Tollerby", "aliases": ["Tollerby", 7]}
STORED = [QUARRY, MAPPING, NAMELESS, NUMBER, STRING_ALIASES, NUMBER_ALIAS]


def _write(metros: list) -> None:
    pe.profile_path().parent.mkdir(parents=True, exist_ok=True)
    block = {
        "first_name": "Avery", "headline": "Invented headline",
        "geo_rules": {"remote_ok": False, "onsite_states": ["YY"], "onsite_metros": metros},
    }
    pe.profile_path().write_text(yaml.safe_dump({"employment": block}), encoding="utf-8")


@pytest.fixture(autouse=True)
def _profile():
    pe.profile_path().unlink(missing_ok=True)
    _write(STORED)
    yield
    pe.profile_path().unlink(missing_ok=True)
    pe.profile_path().with_name(pe.PROFILE_BAK).unlink(missing_ok=True)


def _stored_block() -> dict:
    return yaml.safe_load(pe.profile_path().read_text(encoding="utf-8"))["employment"]


def _save(metros_text: str) -> list:
    form = {"onsite_states": "YY", "onsite_metros": metros_text}
    pe.save_section("employment", "location", pe.section_from_form("location", form))
    return _stored_block()["geo_rules"]["onsite_metros"]


def test_string_aliases_show_as_one_alias_not_as_letters():
    text = pe.metros_text(_stored_block())
    assert "Wrenbury: Wrenbury Heath" in text.splitlines()
    assert "Tollerby: 7" in text.splitlines()


def test_saving_location_unchanged_keeps_every_metro_as_stored():
    assert _save(pe.metros_text(_stored_block())) == STORED


def test_editing_one_metro_changes_only_that_one():
    lines = pe.metros_text(_stored_block()).splitlines()
    lines[lines.index("Quarrytown: Mossgate")] = "Quarrytown: Mossgate, Pellridge"
    saved = _save("\n".join([*lines, "Hollins Bay"]))
    assert saved[0] == {"name": "Quarrytown", "aliases": ["Quarrytown", "Mossgate", "Pellridge"]}
    assert saved[1:] == [*STORED[1:], {"name": "Hollins Bay", "aliases": ["Hollins Bay"]}]


def test_deleting_one_metro_removes_only_that_one():
    lines = [ln for ln in pe.metros_text(_stored_block()).splitlines()
             if not ln.startswith("Quarrytown")]
    saved = _save("\n".join(lines))
    assert QUARRY not in saved
    assert len(saved) == len(STORED) - 1 and all(m in saved for m in STORED[1:])


def test_editing_one_of_two_same_looking_metros_keeps_the_other_as_stored():
    first = {"name": "Alder", "aliases": ["Alder"], "state": "XX"}
    second = {"name": "Alder", "aliases": ["Alder"], "state": "YY"}
    _write([first, second])
    assert pe.metros_text(_stored_block()).splitlines() == ["Alder", "Alder"]
    saved = _save("Alder: Birch\nAlder")
    assert saved == [{"name": "Alder", "aliases": ["Alder", "Birch"]}, second]


def test_a_metro_with_a_line_break_is_kept_as_stored_and_not_shown():
    broken = {"name": "Split\nVale", "aliases": ["Split\nVale", "Rook\rEnd"]}
    alias_break = {"name": "Kestle", "aliases": ["Kestle", "Low\nMoor"]}
    plain = {"name": "Ormby", "aliases": ["Ormby"]}
    _write([broken, alias_break, plain])
    text = pe.metros_text(_stored_block())
    assert text == "Ormby"
    assert _save(text) == [broken, alias_break, plain]
    assert _save(pe.metros_text(_stored_block())) == [broken, alias_break, plain]  # no copy


# Issue 365: two metros that read as the same line differ only in what the textarea hides.
ALDER_X = {"name": "Alder", "aliases": ["Alder"], "state": "XX"}
ALDER_Z = {"name": "Alder", "aliases": ["Alder"], "state": "ZZ"}
BIRCH = {"name": "Birch", "aliases": ["Birch"], "state": "BB"}
CORBY = {"name": "Corby", "aliases": ["Corby"], "state": "CC"}


def test_deleting_a_line_above_keeps_the_hidden_fields_of_a_same_looking_metro():
    _write([ALDER_X, BIRCH, ALDER_Z])
    assert _save("Birch\nAlder") == [BIRCH, ALDER_Z]


def test_adding_a_line_above_keeps_the_hidden_fields_of_same_looking_metros():
    _write([ALDER_X, BIRCH, ALDER_Z])
    saved = _save("Hollins Bay\nAlder\nBirch\nAlder")
    assert saved == [{"name": "Hollins Bay", "aliases": ["Hollins Bay"]}, ALDER_X, BIRCH, ALDER_Z]


def test_deleting_two_lines_above_does_not_match_a_metro_by_its_row_number():
    _write([BIRCH, ALDER_X, CORBY, ALDER_Z])
    assert _save("Corby\nAlder") == [CORBY, ALDER_Z]


def test_a_moved_line_keeps_its_hidden_fields():
    _write([ALDER_X, BIRCH, CORBY])
    assert _save("Corby\nAlder\nBirch") == [CORBY, ALDER_X, BIRCH]


def test_deleting_any_one_line_loses_nothing_else_and_changes_no_other_metro():
    stored = [ALDER_X, NUMBER, BIRCH, ALDER_Z, MAPPING, CORBY, QUARRY, ALDER_X]
    _write(stored)
    lines = pe.metros_text(_stored_block()).splitlines()
    assert lines == ["Alder", "Birch", "Alder", "Corby", "Quarrytown: Mossgate", "Alder"]
    for gone in range(len(lines)):
        _write(stored)
        saved = _save("\n".join(ln for i, ln in enumerate(lines) if i != gone))
        rest = list(saved)
        missing = [m for m in stored if m not in rest or rest.remove(m)]
        # Exactly one entry went, it reads as the deleted line, and every other one is as stored.
        assert len(missing) == 1 and len(saved) == len(stored) - 1, gone
        assert pe.metros_text({"geo_rules": {"onsite_metros": missing}}) == lines[gone], gone
        assert [m for m in saved if m in (NUMBER, MAPPING)] == [NUMBER, MAPPING], gone


def test_a_moved_line_and_a_retyped_line_in_one_save_keep_the_right_same_looking_metro():
    _write([ALDER_X, BIRCH, CORBY, ALDER_Z])  # the first Alder moved down, the last one retyped
    saved = _save("Birch\nAlder\nCorby\nZedwick")
    assert saved == [BIRCH, ALDER_X, CORBY, {"name": "Zedwick", "aliases": ["Zedwick"]}]


def test_retyping_the_lines_around_a_same_looking_metro_keeps_the_one_between_them():
    middle = {"name": "Alder", "aliases": ["Alder"], "state": "YY"}
    _write([ALDER_X, middle, ALDER_Z])
    saved = _save("Birch\nAlder\nCorby")
    assert saved[1] == middle and [m["name"] for m in saved] == ["Birch", "Alder", "Corby"]


def test_deleting_one_of_two_same_looking_neighbors_keeps_the_earlier_one():
    _write([ALDER_X, ALDER_Z, BIRCH])
    assert _save("Alder\nBirch") == [ALDER_X, BIRCH]


def test_a_long_run_of_same_looking_metros_still_matches_in_order():
    alders = [{"name": "Alder", "aliases": ["Alder"], "state": f"S{i}"} for i in range(9)]
    _write([alders[0], BIRCH, *alders[1:]])  # more pairings than one save tries
    assert _save("\n".join(["Birch", *["Alder"] * 8])) == [BIRCH, *alders[1:]]


def _one_edit(lines: tuple, names: str):
    """Every list one edit away: a line deleted, added, retyped or moved. A line is
    (name, the stored entry's number or None for a line typed new)."""
    n = len(lines)
    for k in range(n):
        yield lines[:k] + lines[k + 1:]
        rest = lines[:k] + lines[k + 1:]
        yield from (rest[:to] + (lines[k],) + rest[to:] for to in range(n) if to != k)
        yield from (lines[:k] + ((c, None),) + lines[k + 1:] for c in names if c != lines[k][0])
    yield from (lines[:k] + ((c, None),) + lines[k:] for k in range(n + 1) for c in names)


@pytest.mark.parametrize(("names", "longest"), [("ABC", 4), ("AB", 5)])
def test_every_save_with_one_clear_reading_of_up_to_two_edits_keeps_those_metros(names, longest):
    """Brute force (issue 365, review round 1): every stored list, every save one or two edits
    away. When one reading takes the fewest edits and keeps every line that reads as a stored
    metro, the save keeps exactly that reading's entries, on that reading's lines."""
    checked, wrong = 0, []
    for keys in (k for n in range(longest + 1) for k in itertools.product(names, repeat=n)):
        start = tuple((k, i) for i, k in enumerate(keys))
        steps, frontier = {start: 0}, [start]
        for step in (1, 2):
            reached = []
            for cur in frontier:
                for lines in _one_edit(cur, names + "Z"):
                    if lines not in steps:
                        steps[lines] = step
                        reached.append(lines)
            frontier = reached
        readings: dict = {}
        for lines, step in steps.items():
            readings.setdefault(tuple(k for k, _ in lines), []).append((step, lines))
        stored = [{"name": k, "aliases": [k], "state": i} for i, k in enumerate(keys)]
        for text, found in readings.items():
            fewest = [lines for step, lines in found if step == min(s for s, _ in found)]
            want = [i for _, i in fewest[0]]
            kept = [keys[i] for i in want if i is not None]
            if len(fewest) != 1 or any(
                    kept.count(k) != min(keys.count(k), text.count(k)) for k in set(text)):
                continue
            got = pe.keep_metros(stored, pe.parse_metros("\n".join(text)))
            checked += 1
            if [m.get("state") for m in got] != want or [m["name"] for m in got] != list(text):
                wrong.append((keys, text, [m.get("state") for m in got], want))
    assert checked > 5000 and not wrong, (len(wrong), checked, wrong[:5])
