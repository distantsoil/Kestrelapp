"""Model check sends lines from the resume online only when the confirmation the person ticked
named them (D-PRIV-36804).

Invariant: lines from the resume go to an online model only when the page the person confirmed
said so and that is still true when the check runs. Both forms and the JSON route post the words
the page showed for Rating; the check records a confirmation only when those words name the
resume lines and are what the page says now. A page that named no resume lines, a missing or
unknown value, and a check queued before this record existed are held, with nothing sent, on the
first run, a retry and a restart. Through the real routes and `drain_checks`, with a fake model
client and no network."""

from __future__ import annotations

import asyncio
import html
import json
import re

import pytest
import respx

from kestrel.bench import check
from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import Task
from tests.test_bench import FakeBenchClient, _consulting_rows, _employment_rows, _write_goldset
from tests.test_hosted_mode import _db_settings
from tests.test_hosted_overrides import _connect
from tests.test_model_check_deeper_read_370 import _set_version
from tests.test_model_check_online_gates import (  # noqa: F401 (_world is autouse)
    PROVIDER,
    _approved_app,
    _tasks,
    _world,
)
from tests.test_model_check_version import Runner, _held, _online, _queued_task, _settings

MARK = "INVENTED-RESUME-LINE"
NAMES_LINES = "lines from your current resume"
ROUTES = ["advanced", "card", "json"]


def _switch_to(client, version: str) -> None:
    """The scoring instructions change and the person accepts the disclosure as it then reads."""
    _set_version(version)
    with respx.mock as router:
        _connect(client, router)


def _page(client) -> tuple[dict[str, str], str]:
    """The hidden fields the card's forms post, and the words of the Advanced confirmation."""
    raw = client.get("/bench").text
    fields = {
        name: html.unescape(value)
        for name, _q, value in re.findall(
            r'<input type="hidden" name="(online_approval|deeper_sends|rating_sends)" '
            r"value=(['\"])(.*?)\2", raw)
    }
    words = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw)))
    confirm = re.search(r"If I pick an online model: .*? It uses my credit\.", words).group(0)
    return fields, confirm


def _start(client, route: str, fields: dict[str, str], monkeypatch, **over):
    """Start a check that puts one online model on Rating, through ROUTE, posting FIELDS."""
    approval = json.loads(fields["online_approval"])
    places = sorted({d for ds in approval.values() for d in ds})
    model = next(d.split("|")[-1] for d in places if d.startswith(PROVIDER + "|"))
    posted = {k: v for k, v in fields.items() if k != "online_approval"}
    posted.update(over)
    posted = {k: v for k, v in posted.items() if v is not None}
    posted["online_approval"] = json.dumps({t: places for t in ("tier1", "tier2", "tier3")})
    picked = {"model": model, "backend": PROVIDER}
    if route == "advanced":
        return client.post("/bench/run", data={
            "tier": "tier2", "model": "hosted:" + model, "confirm": PROVIDER, **posted})
    if route == "card":
        from kestrel.web.pages import bench

        async def listed(settings, steps):
            return {s: [picked] for s in steps}, ""

        monkeypatch.setattr(bench, "_online_candidates", listed)
        return client.post("/bench/start", data={"online": PROVIDER, **posted})
    return client.post("/bench/check", json={
        "confirm": True, "online": {"rating": [picked]}, **posted})


def _drain(tmp_path, monkeypatch) -> list[bool]:
    """Run the queued check as the worker does. One entry per request sent to the provider:
    whether it carried lines from the resume."""
    from kestrel.pipeline import resume_digest

    _write_goldset(tmp_path, "employment", _employment_rows())
    _write_goldset(tmp_path, "consulting", _consulting_rows())
    sent: list[bool] = []

    async def lines(session, track, block):
        return MARK

    class Client(FakeBenchClient):
        async def complete(self, *, tier, messages, **kw):
            if self.settings.llm.tiers[tier].backend == PROVIDER:
                sent.append(MARK in json.dumps(messages))
            return await super().complete(tier=tier, messages=messages, **kw)

    async def answering(_settings):
        return True

    monkeypatch.setattr(resume_digest, "resume_digest", lines)
    monkeypatch.setattr("kestrel.pipeline.worker.ollama_answering", answering)
    asyncio.run(check.drain_checks(
        get_sessionmaker(), _db_settings(), make_client=Client, installed=lambda s: [],
        gold_dir=tmp_path,
    ))
    return sent


def _lease_again() -> None:
    """The same row handed back, as after a retry or a restart of the app."""
    task_id = _tasks()[0].id

    async def go():
        async with get_sessionmaker()() as s:
            row = await s.get(Task, task_id)
            row.status, row.worker_id, row.lease_until = "pending", None, None
            row.payload = {**row.payload, "results": [], "held": []}
            await s.commit()

    asyncio.run(go())


@pytest.mark.parametrize("route", ROUTES)
def test_a_page_that_named_no_resume_lines_never_sends_them(tmp_path, monkeypatch, route):
    """Page opened under v3, posted and run after the switch to v5: on the first run, a retry and
    a restart no online request carries lines from the resume."""
    client = _approved_app()
    _switch_to(client, "v3")
    fields, confirm = _page(client)
    assert NAMES_LINES not in confirm
    _switch_to(client, "v5")
    _start(client, route, fields, monkeypatch)
    assert len(_tasks()) == 1
    for _ in range(3):
        assert not any(_drain(tmp_path, monkeypatch))
        assert check.RESUME_LINES_UNCONFIRMED in {
            h["reason"] for h in _tasks()[0].payload["held"]}
        _lease_again()


def test_the_advanced_form_sends_nothing_online_for_a_rating_it_did_not_name(
    tmp_path, monkeypatch
):
    client = _approved_app()
    _switch_to(client, "v3")
    fields, _confirm = _page(client)
    _switch_to(client, "v5")
    _start(client, "advanced", fields, monkeypatch)
    assert len(_tasks()) == 1
    assert _drain(tmp_path, monkeypatch) == []


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("posted", [None, "", "anything else", NAMES_LINES])
def test_a_missing_or_unknown_value_confirms_no_resume_lines(
    tmp_path, monkeypatch, route, posted
):
    client = _approved_app()  # the shipped instructions add resume lines
    fields, confirm = _page(client)
    assert NAMES_LINES in confirm
    _start(client, route, fields, monkeypatch, rating_sends=posted)
    assert len(_tasks()) == 1
    assert not any(_drain(tmp_path, monkeypatch))


@pytest.mark.parametrize("route", ROUTES)
def test_a_confirmation_that_named_the_resume_lines_still_sends_them(
    tmp_path, monkeypatch, route
):
    client = _approved_app()
    fields, confirm = _page(client)
    assert NAMES_LINES in confirm and NAMES_LINES in fields["rating_sends"]
    assert f"for Rating {fields['rating_sends']}; for Deeper read" in confirm
    _start(client, route, fields, monkeypatch)
    assert len(_tasks()) == 1
    assert any(_drain(tmp_path, monkeypatch))
    assert check.RESUME_LINES_UNCONFIRMED not in {
        h["reason"] for h in _tasks()[0].payload.get("held") or []}


@pytest.mark.parametrize("route", ROUTES)
def test_without_resume_lines_an_online_rating_is_sent_and_carries_none(
    tmp_path, monkeypatch, route
):
    client = _approved_app()
    _switch_to(client, "v3")
    fields, _confirm = _page(client)
    _start(client, route, fields, monkeypatch)
    assert len(_tasks()) == 1
    sent = _drain(tmp_path, monkeypatch)
    assert sent and not any(sent)


def test_the_card_form_posts_the_words_it_shows_for_rating():
    client = _approved_app()
    raw = client.get("/bench").text
    for action in ("/bench/start", "/bench/run"):
        form = raw[raw.index(f'hx-post="{action}"'):]
        form = html.unescape(form[:form.index("</form>")])
        posted = re.search(r'name="rating_sends" value="(.*?)"', form).group(1)
        assert NAMES_LINES in posted
        assert posted in re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", form))


async def test_a_check_queued_before_this_record_sends_no_resume_lines_even_on_retry(
    sm, monkeypatch
):
    """A task from before this change holds the older mark, written from the settings and not
    from the page. It is not a confirmation: the online Rating is held on every lease."""
    now = _online(_settings("v5"))
    task = await _queued_task(sm, now, monkeypatch)
    for _ in range(2):
        async with sm() as s:
            row = await s.get(Task, task.id)
            row.status = "leased"
            row.payload = {
                **{k: v for k, v in row.payload.items() if k != "rating_lines_confirmed"},
                "resume_lines_confirmed": True, "results": [], "held": [],
            }
            await s.commit()
            task.payload = dict(row.payload)  # the check runs from the row as leased
        run = Runner()
        out = await check.run_check(sm, task, now, run, [])
        assert not [c for c in run.calls if c[2] == "hosted"]
        assert _held(out)[("Rating", "web-model")] == check.RESUME_LINES_UNCONFIRMED


def test_only_the_words_the_page_says_now_confirm_the_resume_lines():
    v5, v3 = _online(_settings("v5")), _online(_settings("v3"))
    said_v5 = v5.llm.hosted_mode.disclosure_terms()["sends"]["tier2"]
    said_v3 = v3.llm.hosted_mode.disclosure_terms()["sends"]["tier2"]
    assert NAMES_LINES in said_v5 and NAMES_LINES not in said_v3
    assert check.rating_lines_confirmed(v5, said_v5) is True
    for settings, shown in (
        (v5, said_v3), (v5, None), (v5, ""), (v5, said_v5 + " "), (v5, [said_v5]), (v5, True),
        (v3, said_v3), (v3, said_v5),
    ):
        assert check.rating_lines_confirmed(settings, shown) is False, shown
