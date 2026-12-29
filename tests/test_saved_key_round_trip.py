"""A saved key reads back exactly as it was typed (D-BYOK-39994). Invented keys only."""

from __future__ import annotations

import random

import pytest

from kestrel import paths
from kestrel.config import _dotenv_state, get_secret
from kestrel.llm import providers

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

NAME, NEIGHBOR = "SAM_GOV_API_KEY", "USAJOBS_API_KEY"


@pytest.fixture(autouse=True)
def _own_key_file(monkeypatch):
    monkeypatch.setenv("INVENTED_VARIABLE", "leaked")
    path = paths.dotenv_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{NEIGHBOR}='invented neighbor'\n", encoding="utf-8")
    yield
    path.unlink(missing_ok=True)


def _after_a_restart(name: str) -> str | None:
    _dotenv_state.update(path=None, mtime=None, secrets={})
    return get_secret(name)


@pytest.mark.parametrize("key", [
    "invented-abc #tail",
    "invented-${INVENTED_VARIABLE}-xyz",
    "invented-${INVENTED_VARIABLE:-other}",
    "'invented-quoted'",
    '"invented-quoted"',
    "'invented-half",
    " invented-spaces ",
    "invented\\",
    "'invented # mix' ${INVENTED_VARIABLE} \\",
])
def test_a_key_reads_back_as_typed_now_and_after_a_restart(key):
    providers.write_secret(NAME, key)
    assert get_secret(NAME) == key
    assert _after_a_restart(NAME) == key
    assert get_secret(NEIGHBOR) == "invented neighbor"


def test_any_mix_of_the_characters_the_file_treats_specially_reads_back_as_typed():
    pick = random.Random(39994)  # noqa: S311 - test data, not a secret
    for _ in range(300):
        key = "".join(pick.choices("$${{}#' \"\\:-=\tk", k=pick.randint(1, 9)))
        providers.write_secret(NAME, key)
        assert _after_a_restart(NAME) == key
        assert get_secret(NEIGHBOR) == "invented neighbor"


@pytest.mark.parametrize("key", [
    "sk-or-v1-0123456789abcdef", "invented=eq#hash", "invented\\nslash", "invented plain",
    "$invented{x}", "invented'inside\"it",
])
def test_an_ordinary_key_is_written_to_the_file_as_it_is(key):
    providers.write_secret(NAME, key)
    assert f"{NAME}={key}\n" in paths.dotenv_path().read_text(encoding="utf-8")
    assert _after_a_restart(NAME) == key


def test_keys_already_in_the_file_read_as_before():
    """Lines an earlier version or the person wrote, a reference to a variable included."""
    paths.dotenv_path().write_text(
        "A_KEY=invented-plain\nB_KEY='invented # quoted'\nC_KEY=\"invented\\ttab\"\n"
        "D_KEY=invented # a note\nE_KEY=${INVENTED_VARIABLE}-x\nexport F_KEY=invented-f\n",
        encoding="utf-8")
    assert {n: _after_a_restart(f"{n}_KEY") for n in "ABCDEF"} == {
        "A": "invented-plain", "B": "invented # quoted", "C": "invented\ttab",
        "D": "invented", "E": "leaked-x", "F": "invented-f"}
