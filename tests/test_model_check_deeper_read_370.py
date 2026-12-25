"""Issue 370 (D-PRIV-36803): Model check says what its Deeper read step really sends.

Invariant: a person is told, before anything is sent, exactly what will be sent. The Deeper read
step of a check runs the evaluation harness, the same request Rating sends, so its confirmation
names what Rating names and never the cover letter and drafts line. While the active instructions
add lines from the resume, an online Deeper read is not sent at all, and the confirmation says
that instead. Named cases: every kind of backend the Deeper read step can run on, online and on
this computer, on both forms of the Model check card. Offline: fake clients, scripted runners."""

from __future__ import annotations

import html
import json
import re
import sqlite3

import pytest

from kestrel import paths
from kestrel.bench import check
from kestrel.services.other_service import Connection
from kestrel.setup import tier_sends
from tests.test_bench import (
    GOOD_MODEL,
    FakeBenchClient,
    _consulting_rows,
    _employment_rows,
    _write_goldset,
)
from tests.test_model_check_online_gates import _approved_app, _world  # noqa: F401 (autouse)
from tests.test_model_check_version import Runner, _held, _queued_task, _settings

ONLINE_KINDS = ("frontier", "openmodel", "anthropic", "openai", "other")
LOCAL_KINDS = ("local", "inprocess")
SAME = "the same as for Rating"
NOTHING = "nothing: Deeper read is not checked with an online model for now"
UNCONFIRMED = (
    "This check's confirmation did not say Deeper read would be sent online. Start the check "
    "again to confirm. Nothing was sent."
)


def _with_tier3_on(settings, kind: str):
    """The settings with the Deeper read step on one kind of backend, online models accepted."""
    s = settings.model_copy(deep=True)
    if kind == "other":
        s.llm.backends["other"] = Connection(
            base_url="https://invented-service.example/v1", api_key="invented-key-0123456789"
        ).backend()
    s.llm.tiers["tier3"] = s.llm.tiers["tier3"].model_copy(update={"backend": kind})
    s.confidential_mode = False
    hmode = s.llm.hosted_mode
    hmode.enabled = True
    hmode.acknowledged_at = "2026-01-01T00:00:00+00:00"
    hmode.acknowledged_terms = hmode.disclosure_terms()
    return s


async def _queued(sm, settings, monkeypatch, kind: str):
    from tests import test_model_check_version as base

    picks = {"deeper_read": [{"model": "deep-model", "backend": kind}]}
    monkeypatch.setattr(base, "ONLINE", picks)
    return await _queued_task(sm, settings, monkeypatch)


# --------------------------------------------------------------- what the step really sends
@pytest.mark.parametrize("kind", ONLINE_KINDS + LOCAL_KINDS)
async def test_deeper_read_sends_exactly_what_rating_sends(sm, tmp_path, kind):
    settings = _with_tier3_on(_settings("v3"), kind)
    _write_goldset(tmp_path, "employment", _employment_rows())
    _write_goldset(tmp_path, "consulting", _consulting_rows())
    sent: dict[str, list[tuple[str, str]]] = {"rating": [], "deeper_read": []}
    step_now = ""

    class Client(FakeBenchClient):
        async def complete(self, *, tier, messages, **kw):
            if not any(m.get("role") == "assistant" for m in messages):  # first attempts only
                sent[step_now].append(tuple(m["content"] for m in messages))
            return await super().complete(tier=tier, messages=messages, **kw)

    token = check._SEND_SM.set(sm)
    try:
        run = check.default_runner(lambda s: Client(s), gold_dir=tmp_path)
        for step_now in ("rating", "deeper_read"):
            await run(step_now, GOOD_MODEL, settings)
    finally:
        check._SEND_SM.reset(token)
    assert sent["deeper_read"] and sorted(sent["deeper_read"]) == sorted(sent["rating"])
    # So the line that names it is Rating's, and the check says so in one place.
    assert check.STEP_SENDS_LINE["deeper_read"] == check.STEP_SENDS_LINE["rating"] == "tier2"
    assert check.deeper_read_sends(settings) == SAME


# ------------------------------------------------------------- the hold and the confirmation
@pytest.mark.parametrize("kind", ONLINE_KINDS)
@pytest.mark.parametrize("version", ["v4", "v5"])
async def test_with_resume_lines_an_online_deeper_read_sends_nothing_and_says_so(
    sm, monkeypatch, kind, version
):
    settings = _with_tier3_on(_settings(version), kind)
    task = await _queued(sm, settings, monkeypatch, kind)
    run = Runner()
    out = await check.run_check(sm, task, settings, run, [])
    assert out.status == "done"
    # The step's own model runs on the same online backend here, so it is held like the pick.
    assert not [c for c in run.calls if c[0] == "deeper_read"]
    assert _held(out) == {
        ("Deeper read", "cur-deep"): check.DEEPER_READ_RESUME_HELD,
        ("Deeper read", "deep-model"): check.DEEPER_READ_RESUME_HELD,
    }
    assert check.deeper_read_sends(settings) == NOTHING  # chosen with the hold, from one reading


@pytest.mark.parametrize("kind", ONLINE_KINDS)
async def test_without_resume_lines_a_confirmed_online_deeper_read_is_sent(sm, monkeypatch, kind):
    settings = _with_tier3_on(_settings("v3"), kind)
    task = await _queued(sm, settings, monkeypatch, kind)
    run = Runner()
    out = await check.run_check(sm, task, settings, run, [])
    assert {("deeper_read", "cur-deep", None), ("deeper_read", "deep-model", kind)} <= set(
        run.calls
    )
    assert not out.check["held"]
    assert task.payload["deeper_read_confirmed"] is True
    assert check.deeper_read_sends(settings) == SAME


@pytest.mark.parametrize("kind", ONLINE_KINDS)
async def test_a_check_confirmed_under_the_old_line_sends_no_online_deeper_read_even_on_retry(
    sm, monkeypatch, kind
):
    """A check queued before this fix was confirmed under the cover letter line: its payload has
    no record that the confirmation named what Deeper read sends, so nothing goes online, on the
    first lease or on a retry of the same row."""
    from kestrel.db.models import Task

    settings = _with_tier3_on(_settings("v3"), kind)
    task = await _queued(sm, settings, monkeypatch, kind)
    for _ in range(2):
        async with sm() as s:
            row = await s.get(Task, task.id)
            row.status = "leased"
            row.payload = {
                k: v for k, v in {**row.payload, "results": [], "held": []}.items()
                if k != "deeper_read_confirmed"
            }
            await s.commit()
            await s.refresh(row)
            task = row
        run = Runner()
        out = await check.run_check(sm, task, settings, run, [])
        assert out.status == "done"
        assert not [c for c in run.calls if c[0] == "deeper_read"]
        assert _held(out) == {
            ("Deeper read", "cur-deep"): UNCONFIRMED,
            ("Deeper read", "deep-model"): UNCONFIRMED,
        }


@pytest.mark.parametrize("kind", LOCAL_KINDS)
@pytest.mark.parametrize("version", ["v3", "v4", "v5"])
async def test_a_deeper_read_on_this_computer_always_runs_and_is_never_held(
    sm, monkeypatch, kind, version
):
    from kestrel.db.models import Task

    settings = _with_tier3_on(_settings(version), kind)
    task = await _queued(sm, settings, monkeypatch, kind)
    async with sm() as s:  # even with no record of a confirmation: nothing leaves the computer
        row = await s.get(Task, task.id)
        row.payload = {k: v for k, v in row.payload.items() if k != "deeper_read_confirmed"}
        await s.commit()
        await s.refresh(row)
    run = Runner()
    out = await check.run_check(sm, row, settings, run, [])
    assert ("deeper_read", "deep-model", kind) in run.calls
    assert not out.check["held"]


# ----------------------------------------------------------------- both forms of the card
def _set_version(version: str) -> None:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        con.execute(
            "INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, '2026-12-01')",
            ("scoring.evaluate_version", json.dumps(version)),
        )
        con.commit()
    finally:
        con.close()


def _confirmations(client) -> tuple[str, str, dict[str, str]]:
    """(the card's line, the Advanced confirm's line, the disclosure lines the page drew from)."""
    from tests.test_hosted_mode import _db_settings

    page = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", client.get("/bench").text)))
    card = re.search(r"Sends to [^:]+: for Quick screen, .*? are tested\.", page)
    advanced = re.search(r"If I pick an online model: .*? It uses my credit\.", page)
    assert card and advanced
    return card.group(0), advanced.group(0), tier_sends(_db_settings())


@pytest.mark.parametrize("version", ["v4", "v5"])
def test_both_forms_say_an_online_deeper_read_sends_nothing_while_it_is_held(version):
    client = _approved_app()
    _set_version(version)
    card, advanced, sends = _confirmations(client)
    assert f"for Rating, {sends['tier2']}; and, only if you tick Deeper read, for Deeper read, " \
           f"{NOTHING}." in card
    assert f"for Rating {sends['tier2']}; for Deeper read {NOTHING}." in advanced
    for text in (card, advanced):
        assert sends["tier3"] not in text  # the cover letter and drafts line names none of it
        assert "—" not in text


def test_both_forms_name_what_rating_names_when_an_online_deeper_read_is_sent():
    client = _approved_app()
    _set_version("v3")
    card, advanced, sends = _confirmations(client)
    assert "resume" not in sends["tier2"].split("only when you click")[0]  # v3 adds no lines
    assert f"for Rating, {sends['tier2']}; and, only if you tick Deeper read, for Deeper read, " \
           f"{SAME}." in card
    assert f"for Rating {sends['tier2']}; for Deeper read {SAME}." in advanced
    for text in (card, advanced):
        assert sends["tier3"] not in text


SENDING_NOTE = "Online. Deeper read sends the whole posting"
HELD_NOTE = (
    "An online model is not checked on Deeper read while Kestrel's instructions send "
    "lines from your resume."
)


def _deeper_read_note(version: str) -> str:
    """The note beside the Also check Deeper read option, as the card shows it."""
    client = _approved_app()
    _set_version(version)
    page = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", client.get("/bench").text)))
    return re.search(r"Also check Deeper read (.*?) Include online models", page).group(1)


def test_the_deeper_read_note_says_it_is_online_when_the_confirmation_says_it_is_sent():
    note = _deeper_read_note("v3")
    assert note.startswith(SENDING_NOTE) and HELD_NOTE not in note


def test_the_deeper_read_note_never_says_online_beside_a_confirmation_that_says_nothing():
    """The option's own note agrees with the confirmation under it and with the held reason."""
    note = _deeper_read_note("v5")
    assert note.startswith(HELD_NOTE) and "Online. Deeper read sends" not in note
    assert check.DEEPER_READ_RESUME_HELD == f"{HELD_NOTE} Nothing was sent."
