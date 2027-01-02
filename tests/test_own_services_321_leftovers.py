"""What was left of several online services of your own (issue 321, D-UI-37601 to D-UI-37608):
every page names the service that would really be used, held work says it waits and never spends
a try, two saves at once are both answered, and no address or key reaches a log. Invented names,
addresses and keys."""

from __future__ import annotations

import asyncio
import logging
from html import unescape

import httpx
import pytest
import respx
from sqlalchemy import select

from kestrel.db.models import Org, Setting, Task
from kestrel.llm import consent
from kestrel.llm import providers as prov
from kestrel.llm.client import LLMClient
from kestrel.queue.queue import TaskQueue, in_flight, release_holds
from kestrel.research import org_summary as osum
from kestrel.services import other_service as svc
from tests.test_disclosure_names_what_is_sent_363 import (  # noqa: F401 - _profile is a fixture
    _profile,
    _reply,
    _write_consent,
)
from tests.test_own_services_held import (
    KEY,
    URL,
    _drain,
    _held_role,
    _old_install,
    _queued,
    _rows,
    _settings,
    _steps_on_the_first_service,
)

NOT_SENT = f"Nothing was sent. {consent.SERVICE_NOT_ACCEPTED}"
NAMED = "Garden models"


def _named():
    """The first service with a name of the person's own, as a save on Models stores it."""
    import base64

    _old_install()
    prov.write_secret("OTHER_SERVICE_NAME_SECRET",
                      base64.urlsafe_b64encode(NAMED.encode()).decode().rstrip("="))


async def _switch_off(sm):
    """The person turns online models off while a client with the old settings is at work."""
    async with sm() as s:
        await s.merge(Setting(key=consent.ENABLED_KEY, value=False))
        await s.commit()


async def _untick(sm):
    """The stored tick is gone while a client with the old settings is at work."""
    async with sm() as s:
        await s.merge(Setting(key=consent.ACKED_AT_KEY, value=None))
        await s.commit()


# ------------------------------------------------------------------ 1. the name on every page
async def test_the_model_card_names_the_service_the_full_review_uses(sm):
    """Today and Runs read this card. It took the first online backend there is."""
    from kestrel.web.pages.runs_page import _model_card

    _named()
    st = _settings()
    async with sm() as s:
        assert (await _model_card(s, st, None, True))["provider"] == NAMED


def test_the_sidebar_names_the_service_in_use_not_another_saved_key():
    from kestrel.web.routes_control import _hosted_row

    _named()
    st = _settings()
    st.llm.backends["frontier"].api_key = "invented-other-key-000111"
    row = _hosted_row(st)
    assert (row["provider"], row["key_present"]) == (NAMED, True)


@pytest.mark.parametrize(("backend", "shown"), [
    ("frontier", "OpenRouter"), ("openmodel", "OpenModel"),
    ("anthropic", "Anthropic"), ("openai", "OpenAI"),
])
def test_the_sidebar_names_a_shipped_service_never_by_its_id(backend, shown):
    """OpenRouter's backend is called "frontier", and the sidebar said "Frontier key"."""
    from kestrel.web.routes_control import _hosted_row

    st = _settings()
    st.llm.tiers["tier2"].backend = backend
    st.llm.backends[backend].api_key = "invented-key-000111"
    row = _hosted_row(st)
    assert row["provider"] == shown
    assert row["label"] == f"Online key present · {shown}"


def test_the_deeper_read_text_names_the_service(monkeypatch):
    from kestrel.pipeline.tier3 import EscalationPreview
    from kestrel.web.pages import escalate
    from tests.test_settings_page import _client

    _named()

    async def preview(s, settings, opp_id):
        return EscalationPreview(
            opportunity_id=opp_id, model="custom-chat", prompt_tokens_estimate=10, base_url=URL,
            provider="other", messages=[{"role": "user", "content": "x"}], confidential=False,
            confirmation_token="invented")

    monkeypatch.setattr(escalate, "build_escalation_preview", preview)
    with _client() as c:
        page = unescape(c.post("/opportunities/1/escalate").text)
    assert f"on {NAMED} ({URL}), off this computer" in page
    assert f"profile to {NAMED}, using the model" in page


def test_the_history_line_names_the_service_and_the_address_it_went_to():
    from kestrel.web.queries import provider_display

    _named()
    assert provider_display(URL, "other") == f"{NAMED} ({URL})"
    assert provider_display("https://openrouter.ai/api/v1", "frontier") == "OpenRouter"


def test_the_bench_text_names_the_service_and_its_address(monkeypatch):
    from typer.testing import CliRunner

    from kestrel import cli
    from kestrel.bench import harness

    _named()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()

    async def settings():
        return st

    ran = []

    async def no_run(**kw):
        ran.append(kw)
        raise harness.BenchArgError("stopped by the test")

    def bench(*extra):
        out = CliRunner().invoke(cli.app, ["bench", "--models", "some-model", *extra])
        return " ".join(out.output.split())

    monkeypatch.setattr(cli, "_db_settings", settings)
    monkeypatch.setattr(harness, "run_bench", no_run)
    why = bench()
    assert f"{NAMED} ({URL})" in why and f'--allow-online "{NAMED}"' in why
    # The host alone may be shared by two services, so it does not name one.
    assert "Nothing was sent." in bench("--allow-online", "old-models.example")
    assert ran == []
    assert f"{NAMED} ({URL})" in bench("--allow-online", NAMED) and len(ran) == 1


# ------------------------------------------------------------- 2. waiting is not working
def _tasks_in_flight() -> int:
    from kestrel.db.base import utcnow_iso
    from kestrel.db.engine import get_sessionmaker

    async def go():
        async with get_sessionmaker()() as s:
            return len((await s.execute(select(Task.id).where(in_flight(utcnow_iso())))).all())

    return asyncio.run(go())


def test_work_that_only_waits_for_the_service_is_not_shown_as_working():
    """The sidebar and Runs said Working, and Models said Ready, for as long as it waited."""
    from kestrel.analytics.run_summary import run_summary
    from kestrel.db.engine import get_sessionmaker
    from kestrel.web.routes_control import _worker_row, readout
    from tests.test_settings_page import _client

    _old_install()

    async def read():
        async with get_sessionmaker()() as s:
            summary = await run_summary(s, None)
            return summary, await _worker_row(s, {}, "hosted", None, summary)

    with _client() as c:
        _steps_on_the_first_service()
        _held_role(consent.SERVICE_NOT_ACCEPTED)
        assert _tasks_in_flight() == 0
        summary, worker = asyncio.run(read())
        assert summary["active"] is False
        assert readout({"worker": worker})["state"]["word"] == "Idle"
        head = c.get("/models").text.split('Online with your key')[1].split("</h3>")[0]
        assert "On hold" in head and "Ready" not in head
        consent.accept_service(svc.KEY_ENV, URL)
        head = c.get("/models").text.split('Online with your key')[1].split("</h3>")[0]
        assert "Ready" in head and "On hold" not in head


def test_a_score_again_that_waits_for_the_service_stays_on_the_role():
    """Leaving the count of running work must not make a held Score again disappear."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.web.queries import live_scoring_exists
    from kestrel.web.rescoring import rescoring_states
    from tests.test_settings_page import _client

    with _client():
        job = _held_role(consent.SERVICE_NOT_ACCEPTED)

        async def read():
            from kestrel.db.models import Opportunity

            async with get_sessionmaker()() as s:
                live = (await s.execute(select(Opportunity.id).where(live_scoring_exists()))).all()
                return await rescoring_states(s, [job]), [i for (i,) in live]

        states, live = asyncio.run(read())
    assert states[job].stalled and live == [job]


# ------------------------------------------------------------------- 3. the company summary
async def _summary_task(sm, st, **more) -> tuple[int, int]:
    async with sm() as s:
        org = Org(name="Harbor Ledger", normalized_name="harbor ledger")
        s.add(org)
        await s.flush()
        task = Task(type=osum.TASK_TYPE, max_attempts=3, payload={
            "org_id": org.id, "reason": "refresh", osum.CONFIRMED_ONLINE_KEY: True,
            osum.CONFIRMED_MODEL_KEY: "custom-chat",
            osum.CONFIRMED_DEST_KEY: consent.destination_id(st, "tier2"),
            consent.APPROVAL_KEY: consent.approval_for(st, ("tier2",)), **more})
        s.add(task)
        await s.commit()
        return org.id, task.id


@pytest.fixture
def _stored(monkeypatch):
    """Every reload of the settings reads the steps `_settings` sets."""
    from kestrel.services import setting_overrides

    async def load(session, **kwargs):
        return _settings()

    monkeypatch.setattr(setting_overrides, "load_settings_with_db", load)


async def _task(sm, tid) -> Task:
    async with sm() as s:
        return await s.get(Task, tid)


async def _drain_summaries(sm, st, acquire) -> None:
    async with httpx.AsyncClient() as http:
        await osum.drain_org_summaries(sm, LLMClient(st, http=http), st, acquire=acquire)


@pytest.mark.usefixtures("_stored")
async def test_a_held_company_summary_waits_and_runs_after_connect(sm):
    _old_install()
    st = _settings()
    await _write_consent(sm, st)
    org_id, tid = await _summary_task(sm, st)
    ran = []

    async def excerpts(session, org, settings):
        ran.append(org.id)
        return []

    for _pass in range(4):
        await _drain_summaries(sm, st, excerpts)
    held = await _task(sm, tid)
    assert (held.status, held.attempts, ran) == ("pending", 0, [])
    assert held.payload["defer_reason"] == "service"
    assert held.last_error == f"held: {consent.SERVICE_NOT_ACCEPTED}"
    assert await release_holds(sm, st) == 0
    consent.accept_service(svc.KEY_ENV, URL)
    assert await release_holds(sm, st) == 1
    await _drain_summaries(sm, st, excerpts)  # nobody pressed anything
    assert (await _task(sm, tid)).status == "done" and ran == [org_id]


@pytest.mark.usefixtures("_stored")
async def test_a_service_removed_while_the_public_pages_are_read_holds_the_summary(sm):
    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()
    await _write_consent(sm, st)
    _org, tid = await _summary_task(sm, st)

    async def removed_meanwhile(session, org, settings):
        assert svc.remove("other", st)["ok"]
        return []

    await _drain_summaries(sm, st, removed_meanwhile)
    held = await _task(sm, tid)
    assert (held.status, held.attempts) == ("pending", 0)
    assert held.last_error == f"held: {consent.SERVICE_GONE}"


def test_the_summary_card_says_to_connect_the_service():
    from kestrel.db.engine import get_sessionmaker
    from tests.test_org_summary import _seed_org_sync
    from tests.test_settings_page import _client

    _old_install()

    async def queue(org_id):
        async with get_sessionmaker()() as s:
            assert await osum.refresh_summary(s, org_id)
            await s.commit()

    with _client() as c:
        _steps_on_the_first_service()
        org_id = _seed_org_sync()
        asyncio.run(queue(org_id))
        card = unescape(c.get(f"/orgs/{org_id}/summary").text)
        assert f"On hold. {consent.SERVICE_NOT_ACCEPTED}" in card
        assert "Nothing was sent" not in card  # a first request may already have gone out
        assert 'hx-trigger="every 4s"' not in card  # it waits for the person: nothing to watch
        consent.accept_service(svc.KEY_ENV, URL)
        card = unescape(c.get(f"/orgs/{org_id}/summary").text)
        assert "Nothing was sent" not in card and 'hx-trigger="every 4s"' in card


def test_the_summary_dialog_names_the_service_it_would_send_to():
    from tests.test_org_summary import _seed_org_sync
    from tests.test_settings_page import _client

    _named()
    consent.accept_service(svc.KEY_ENV, URL)
    with _client() as c:
        _steps_on_the_first_service()
        org_id = _seed_org_sync()
        ask = unescape(c.post(f"/orgs/{org_id}/summary/refresh").text)
    assert 'data-testid="co-ask"' in ask and f"to {NAMED} ({URL}), using your own credit" in ask


# ------------------------------------------------------------------------ 4. the letter
def test_a_held_letter_says_to_connect_the_service():
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services.online_consent import APPROVAL_HOLD
    from tests import role_seed
    from tests.test_settings_page import _client

    _old_install()
    ids = asyncio.run(role_seed.seed_async())
    changed = "The model or online service changed"

    async def hold():
        async with get_sessionmaker()() as s:
            for key, value in consent.assign_step_rows(
                    "tier3", "other", "custom-chat", online=True).items():
                await s.merge(Setting(key=key, value=value))
            s.add(Task(type="letter_draft", status="pending", last_error=APPROVAL_HOLD,
                       payload={"opportunity_id": ids["strong"], "kind": "cover_letter",
                                "deferred": 1, consent.CONSENT_KEY: "custom-chat",
                                consent.CONSENT_DEST_KEY: "other|elsewhere|custom-chat"}))
            await s.commit()

    async def confirm_this_destination():
        from kestrel.services.setting_overrides import load_settings_with_db

        async with get_sessionmaker()() as s:
            dest = consent.destination_id(await load_settings_with_db(s), "tier3")
            row = (await s.execute(select(Task).where(Task.type == "letter_draft"))).scalar_one()
            row.payload = {**row.payload, consent.CONSENT_DEST_KEY: dest}
            await s.commit()

    with _client() as c:
        _steps_on_the_first_service()
        asyncio.run(hold())
        sheet = unescape(c.get(f"/opportunities/{ids['strong']}/role/cover-letter").text)
        held = sheet.split('data-testid="cover-letter-held">')[1].split("</p>")[0]
        assert consent.SERVICE_NOT_ACCEPTED in held and changed not in held
        role = unescape(c.get(f"/opportunities/{ids['strong']}/documents").text)
        assert f"On hold. {NOT_SENT}" in role and changed not in role
        consent.accept_service(svc.KEY_ENV, URL)
        sheet = unescape(c.get(f"/opportunities/{ids['strong']}/role/cover-letter").text)
        assert changed in sheet  # connected, and confirmed for another destination
        asyncio.run(confirm_this_destination())
        sheet = unescape(c.get(f"/opportunities/{ids['strong']}/role/cover-letter").text)
        assert "cover-letter-held" not in sheet  # confirmed for this one: it goes on by itself


def test_a_held_tailored_resume_says_to_connect_the_service():
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import resume_suggest as rs
    from kestrel.services.setting_overrides import load_settings_with_db
    from tests import role_seed
    from tests.test_settings_page import _client

    _old_install()
    ids = asyncio.run(role_seed.seed_async())

    async def hold():
        async with get_sessionmaker()() as s:
            for tier in rs.TIERS:
                for key, value in consent.assign_step_rows(
                        tier, "other", "custom-chat", online=True).items():
                    await s.merge(Setting(key=key, value=value))
            await s.commit()
            approval = consent.approval_for(await load_settings_with_db(s), rs.TIERS)
            s.add(Task(type=rs.TASK_TYPE, status="pending", last_error=rs.APPROVAL_HOLD,
                       payload={"opportunity_id": ids["strong"], "deferred": 1,
                                consent.APPROVAL_KEY: approval}))
            await s.commit()

    with _client() as c:
        _steps_on_the_first_service()
        asyncio.run(hold())
        sheet = unescape(c.get(f"/opportunities/{ids['strong']}/role/tailored-resume").text)
    held = sheet.split('data-testid="tailored-held">')[1].split("</p>")[0]
    assert consent.SERVICE_NOT_ACCEPTED in held
    assert "The model or online service changed" not in held


# -------------------------------------------------------------- 5. two saves at one moment
async def _edit(sm, base_url, key):
    async with sm() as s:
        return await svc.key_action("save", base_url, key, s, _settings(), service="other")


async def test_two_edits_of_one_service_at_once_are_both_answered(sm, monkeypatch):
    """Both wrote the same new setting row, and the second one was an IntegrityError page."""
    from kestrel.services import hosted_models

    monkeypatch.setattr(hosted_models, "STATE_LOCK", asyncio.Lock())
    _old_install()
    real = consent.clear_tick

    async def slowly(session):  # the other edit gets its turn before this one is committed
        await real(session)
        await asyncio.sleep(0.2)

    monkeypatch.setattr(consent, "clear_tick", slowly)
    both = await asyncio.gather(
        _edit(sm, "https://moved-one.example/v1", "invented-key-one-111"),
        _edit(sm, "https://moved-two.example/v1", "invented-key-two-222"))
    assert [r["ok"] for r in both] == [True, True]
    pair = (svc.services()[0].address, prov.secret_value(svc.KEY_ENV))
    assert pair in (("https://moved-one.example/v1", "invented-key-one-111"),
                    ("https://moved-two.example/v1", "invented-key-two-222"))


async def test_an_edit_while_connect_writes_waits_and_leaves_online_models_off(sm, monkeypatch):
    """The edit lands between Connect's last check and its commit. Whichever is last, no step
    is left ticked for a service at an address nobody approved."""
    from kestrel.services import hosted_connect, hosted_models
    from kestrel.services.setting_overrides import load_settings_with_db

    monkeypatch.setattr(hosted_models, "STATE_LOCK", asyncio.Lock())
    _old_install()
    real, edits = hosted_models.apply_connect, []

    async def apply(*args, **kwargs):
        edits.append(asyncio.create_task(
            _edit(sm, "https://moved-one.example/v1", "invented-key-one-111")))
        await asyncio.sleep(0.2)
        return await real(*args, **kwargs)

    monkeypatch.setattr(hosted_models, "apply_connect", apply)
    with respx.mock(assert_all_called=False) as router:
        router.get(URL + "/models").respond(200, json={"data": [
            {"id": "custom-chat", "context_length": 128000}]})
        async with sm() as s:
            out = await hosted_connect.connect_provider(
                s, await load_settings_with_db(s), provider="other", api_key="", acknowledged=True,
                free_only=False, switch=True, profile=None, shown_address=URL)
    assert out.ok, out.detail
    assert (await edits[0])["ok"]
    async with sm() as s:
        assert not (await s.get(Setting, consent.ENABLED_KEY)).value or not (
            await s.get(Setting, consent.ACKED_AT_KEY)).value
    assert not svc.services()[0].accepted


# ----------------------------------------------------------------------------- 6. the logs
def test_a_removed_services_address_and_key_stay_out_of_the_logs(caplog):
    """A request that was under way when the service was removed still logs its address."""
    _old_install()
    st = _settings()
    assert svc.remove("other", st)["ok"]
    _settings()
    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info("HTTP Request: POST %s/chat/completions %s", URL, KEY)
    assert "HTTP Request" in caplog.text
    assert KEY not in caplog.text and "old-models.example" not in caplog.text


def test_an_address_stored_in_another_spelling_stays_out_of_the_logs(caplog):
    """The address is used in one normal form; the store may hold an older spelling of it."""
    prov.write_secret(svc.URL_ENV, "https://Büro-Models.example:443/team-nine/v1/")
    prov.write_secret(svc.KEY_ENV, KEY)
    used = _settings().llm.backends["other"].base_url
    assert used
    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info("HTTP Request: GET %s/models", used)
    assert "HTTP Request" in caplog.text
    assert "team-nine" not in caplog.text and "ro-Models" not in caplog.text
    assert httpx.URL(used).host not in caplog.text


# --------------------------------------- 7 and 8. switched off, or removed, while it runs
@pytest.mark.usefixtures("_profile")
@pytest.mark.parametrize("change", [_switch_off, _untick])
async def test_scoring_waits_when_online_goes_off_under_a_running_cycle(sm, change):
    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()
    await _write_consent(sm, st)
    _job, _trig, t1, t2 = await _queued(sm)
    await change(sm)
    for _pass in range(4):
        for kind in ("t1", "t2"):
            assert await _drain(sm, st, kind) == 0
    tasks, _stages, quarantined = await _rows(sm)
    assert (tasks[t1].attempts, tasks[t2].attempts) == (1, 0) and quarantined == []
    for held in (tasks[t1], tasks[t2]):
        assert held.status == "pending" and held.payload.get("defer_reason") == "approval"


@pytest.mark.usefixtures("_profile")
async def test_scoring_waits_when_online_goes_off_after_its_own_check(sm):
    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()
    await _write_consent(sm, st)
    _job, _trig, _t1, t2 = await _queued(sm)

    async def off_meanwhile(sm_, client, settings, **kwargs):
        await _switch_off(sm)
        raise RuntimeError("invented refusal")

    for _pass in range(4):
        assert await _drain(sm, st, "t2", off_meanwhile) == 0
    tasks, _stages, quarantined = await _rows(sm)
    assert (tasks[t2].status, tasks[t2].attempts) == ("pending", 0) and quarantined == []
    assert tasks[t2].payload.get("defer_reason") == "approval"


KINDS = ["build_stories", "interview_questions", "title_suggestions", osum.TASK_TYPE]


def _failing(monkeypatch, kind, happens):
    """`kind`'s own work, replaced by `happens` and then the refusal the client would raise."""
    from kestrel.interview import question_task, stories, story_task
    from kestrel.services import title_suggest

    async def work(*args, **kwargs):
        await happens()
        raise RuntimeError("invented refusal")

    if kind == "build_stories":
        monkeypatch.setattr(stories, "consolidate_stories", work)
        return story_task.drain_story_builds
    if kind == "interview_questions":
        monkeypatch.setattr(question_task, "generate_question_set", work)
        return question_task.drain_interview_questions
    if kind == "title_suggestions":
        monkeypatch.setattr(title_suggest, "generate", work)
        return title_suggest.drain_title_suggestions
    monkeypatch.setattr(osum, "summarize", work)

    async def drain(sm, client, settings):
        async def none(session, org, settings_):
            return []

        return await osum.drain_org_summaries(sm, client, settings, acquire=none)

    return drain


@pytest.mark.usefixtures("_stored")
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("change", ["removed", "off"])
async def test_every_other_kind_waits_when_the_send_is_stopped_under_it(
    sm, monkeypatch, kind, change
):
    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()
    await _write_consent(sm, st)
    _org, tid = await _summary_task(sm, st)
    async with sm() as s:
        row = await s.get(Task, tid)
        row.type = kind
        row.payload = {**row.payload, consent.CONSENT_KEY: "custom-chat",
                       consent.CONSENT_DEST_KEY: consent.destination_id(st, "tier2")}
        await s.commit()

    done = []

    async def happens():
        if change == "removed":
            done.append(svc.remove("other", st)["ok"])
        else:
            await _switch_off(sm)
            done.append(True)

    drain = _failing(monkeypatch, kind, happens)
    async with httpx.AsyncClient() as http:
        await drain(sm, LLMClient(st, http=http), st)
    held = await _task(sm, tid)
    assert done == [True]
    assert (held.status, held.attempts, held.retry_at) == ("pending", 0, None)
    assert held.payload["defer_reason"] == ("service" if change == "removed" else "approval")


async def test_a_story_build_whose_groups_were_refused_is_not_closed_as_done(sm, monkeypatch):
    """A refused group comes back as a failed group, not as an error: the build ended as done."""
    from kestrel.interview import stories
    from kestrel.interview.story_task import drain_story_builds

    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()
    await _write_consent(sm, st)
    async with sm() as s:
        task = Task(type="build_stories", max_attempts=3, payload={
            consent.CONSENT_KEY: "custom-chat",
            consent.CONSENT_DEST_KEY: consent.destination_id(st, "tier2")})
        s.add(task)
        await s.commit()

    async def refused(*args, **kwargs):
        assert svc.remove("other", st)["ok"]
        return stories.ConsolidationResult(sketches=2, failed_ids=[1, 2])

    monkeypatch.setattr(stories, "consolidate_stories", refused)
    async with httpx.AsyncClient() as http:
        assert await drain_story_builds(sm, LLMClient(st, http=http), st) == 0
    held = await _task(sm, task.id)
    assert (held.status, held.attempts) == ("pending", 0)
    assert held.payload["defer_reason"] == "service"


async def test_a_real_failure_still_spends_its_try(sm):
    """The hold is only for a send that is stopped now, never a cover for a failure."""
    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()
    await _write_consent(sm, st)
    tid = await TaskQueue(sm).enqueue("t2", {"opportunity_id": 1})

    async def broken(*args, **kwargs):
        raise RuntimeError("invented failure")

    await _drain(sm, st, "t2", broken)
    task = await _task(sm, tid)
    assert task.attempts == 1 and "defer_reason" not in (task.payload or {})


# ------------------------------------------------------------------- 9. the home country
def test_a_contact_phone_follows_the_chosen_home_country_not_the_computer(monkeypatch):
    from kestrel.web import company_view
    from tests.test_settings_page import _client

    monkeypatch.setenv("LC_ALL", "en_GB.UTF-8")
    with _client() as c:
        c.post("/profile/employment/about", data={
            "first_name": "Pat", "phone": "(555) 555 0123", "phone_country": "US"})
    assert company_view._phone_shown("+1 555 555 0123") == "555-555-0123"
