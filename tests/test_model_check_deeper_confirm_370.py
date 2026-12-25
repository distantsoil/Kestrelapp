"""Review round 1 of issue 370 (addendum to D-PRIV-36803): an online Deeper read is sent only
when the confirmation the person ticked said it would be.

Invariant: nothing is sent online without a current confirmation that named it. The card posts
the words it showed for Deeper read; the check records a confirmation only when those words are
"the same as for Rating" and that is still what the page would say. A check confirmed while the
page said nothing is sent, or a page opened then and posted later, sends no online Deeper read,
whatever the scoring instructions are by the time it runs. Through the real routes and
`drain_checks`, with a fake model client and no network."""

from __future__ import annotations

import asyncio
import html
import json
import re

import pytest
import respx

from kestrel.bench import check
from kestrel.db.engine import get_sessionmaker
from tests.test_bench import FakeBenchClient, _consulting_rows, _employment_rows, _write_goldset
from tests.test_hosted_mode import _db_settings
from tests.test_hosted_overrides import _connect
from tests.test_model_check_deeper_read_370 import _queued, _set_version, _with_tier3_on
from tests.test_model_check_online_gates import (  # noqa: F401 (_world is autouse)
    PROVIDER,
    _approved_app,
    _tasks,
    _world,
)
from tests.test_model_check_version import Runner, _settings

SAME = "the same as for Rating"
NOTHING = "nothing: Deeper read is not checked with an online model for now"


def _page_fields(client) -> dict[str, str]:
    """What the Advanced form of the card would post: its approval, and the words it shows."""
    page = client.get("/bench").text
    form = page[page.index('hx-post="/bench/run"'):]
    form = form[:form.index("</form>")]
    fields: dict[str, str] = {}
    for name in ("online_approval", "deeper_sends"):
        found = re.search(rf"name=\"{name}\" value=(['\"])(.*?)\1", form)
        if found:  # a form without the field posts nothing for it
            fields[name] = html.unescape(found.group(2))
    return fields


def _shown(client) -> str:
    """The words the Advanced confirm shows after "for Deeper read"."""
    page = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", client.get("/bench").text)))
    return re.search(r"for Deeper read (.*?)\. It uses my credit\.", page).group(1)


def _model(fields: dict[str, str]) -> str:
    for destinations in json.loads(fields["online_approval"]).values():
        for d in destinations:
            if d.startswith(PROVIDER + "|"):
                return d.split("|")[-1]
    raise AssertionError(fields)


def _post(client, fields: dict[str, str], **over):
    data = {"tier": "tier3", "model": "hosted:" + _model(fields), "confirm": PROVIDER, **fields}
    data.update(over)
    return client.post("/bench/run", data={k: v for k, v in data.items() if v is not None})


def _switch_to(client, version: str) -> None:
    """The scoring instructions change and the person accepts the disclosure as it then reads."""
    _set_version(version)
    with respx.mock as router:
        _connect(client, router)


def _drain(tmp_path, monkeypatch) -> list[tuple[str, str]]:
    """Run the queued check as the worker does; every request, as (backend, model)."""
    _write_goldset(tmp_path, "employment", _employment_rows())
    _write_goldset(tmp_path, "consulting", _consulting_rows())
    sent: list[tuple[str, str]] = []

    class Client(FakeBenchClient):
        async def complete(self, *, tier, messages, **kw):
            cfg = self.settings.llm.tiers[tier]  # where this request goes, as the client routes it
            sent.append((cfg.backend, cfg.model))
            return await super().complete(tier=tier, messages=messages, **kw)

    async def answering(_settings):
        return True

    monkeypatch.setattr("kestrel.pipeline.worker.ollama_answering", answering)
    settings = _db_settings()
    asyncio.run(check.drain_checks(
        get_sessionmaker(), settings, make_client=Client, installed=lambda s: [],
        gold_dir=tmp_path,
    ))
    return sent


def _online(sent) -> list[tuple[str, str]]:
    return [x for x in sent if x[0] == PROVIDER]


def test_a_check_confirmed_while_the_page_said_nothing_sends_nothing_after_the_switch(
    tmp_path, monkeypatch
):
    client = _approved_app()  # the shipped instructions add resume lines
    assert _shown(client) == NOTHING
    fields = _page_fields(client)
    _post(client, fields)
    assert len(_tasks()) == 1
    _switch_to(client, "v3")
    sent = _drain(tmp_path, monkeypatch)
    assert _online(sent) == []
    held = _tasks()[0].payload.get("held") or []
    assert held and {h["step"] for h in held} == {"Deeper read"}
    assert _model(fields) in {h["model"] for h in held}
    assert _tasks()[0].payload["deeper_read_confirmed"] is False
    assert fields["deeper_sends"] == NOTHING  # the form posted the words it showed


def test_a_page_opened_while_it_said_nothing_and_posted_after_the_switch_sends_nothing(
    tmp_path, monkeypatch
):
    client = _approved_app()
    assert _shown(client) == NOTHING
    fields = _page_fields(client)
    _switch_to(client, "v3")
    _post(client, fields)  # the old page's fields, tick included
    assert len(_tasks()) == 1
    assert _online(_drain(tmp_path, monkeypatch)) == []
    assert _tasks()[0].payload["deeper_read_confirmed"] is False


@pytest.mark.parametrize("posted", [None, "", "anything else", SAME.upper()])
def test_a_missing_or_unknown_value_is_never_a_confirmation(tmp_path, monkeypatch, posted):
    client = _approved_app()
    _switch_to(client, "v3")
    fields = _page_fields(client)
    _post(client, fields, deeper_sends=posted)
    assert len(_tasks()) == 1
    assert _online(_drain(tmp_path, monkeypatch)) == []
    assert _tasks()[0].payload["deeper_read_confirmed"] is False


def test_posting_the_sending_words_while_the_page_says_nothing_confirms_nothing(
    tmp_path, monkeypatch
):
    """The posted value never widens what may be sent: it must match what the page says now."""
    client = _approved_app()
    fields = _page_fields(client)
    _post(client, fields, deeper_sends=SAME)
    assert len(_tasks()) == 1
    _switch_to(client, "v3")
    assert _online(_drain(tmp_path, monkeypatch)) == []
    assert _tasks()[0].payload["deeper_read_confirmed"] is False


def test_an_honest_confirmation_still_sends(tmp_path, monkeypatch):
    client = _approved_app()
    _switch_to(client, "v3")
    assert _shown(client) == SAME
    fields = _page_fields(client)
    _post(client, fields)
    assert len(_tasks()) == 1
    sent = _drain(tmp_path, monkeypatch)
    # The picked model and the step's own model in use, which the form checks beside it.
    assert (PROVIDER, _model(fields)) in set(_online(sent))
    assert not (_tasks()[0].payload.get("held") or [])
    assert _tasks()[0].payload["deeper_read_confirmed"] is True
    assert fields["deeper_sends"] == SAME


def test_the_card_form_posts_the_words_it_shows_too():
    client = _approved_app()
    page = client.get("/bench").text
    form = page[page.index('hx-post="/bench/start"'):]
    form = form[:form.index("</form>")]
    assert f'name="deeper_sends" value="{NOTHING}"' in html.unescape(form)


async def test_the_queue_records_a_confirmation_only_for_the_words_the_page_says_now(
    sm, monkeypatch
):
    monkeypatch.setattr(check, "online_refusal", lambda *a, **k: None)
    for version, shown, want in (
        ("v3", SAME, True), ("v3", NOTHING, False), ("v3", None, False),
        ("v5", SAME, False), ("v5", NOTHING, False),
    ):
        settings = _with_tier3_on(_settings(version), "frontier")
        assert check.deeper_read_confirmed(settings, shown) is want, (version, shown)


@pytest.mark.parametrize("version", ["v3", "v4", "v5"])
async def test_a_deeper_read_on_a_network_server_runs_and_is_never_held(sm, monkeypatch, version):
    """A server on the person's own network is not online: nothing is sent to a provider."""
    settings = _settings(version)
    settings.llm.backends["lan"] = settings.llm.backends["local"].model_copy(
        update={"base_url": "http://192.168.9.9:11434/v1"}
    )
    settings = _with_tier3_on(settings, "lan")
    task = await _queued(sm, settings, monkeypatch, "lan")
    run = Runner()
    out = await check.run_check(sm, task, settings, run, [])
    assert {("deeper_read", "cur-deep", None), ("deeper_read", "deep-model", "lan")} <= set(
        run.calls
    )
    assert not out.check["held"]
