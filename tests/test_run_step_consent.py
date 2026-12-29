"""Run now and Score again ask before an online step, whichever step it is (D-UI-40200).

One table over every mix of (quick screen, full review, signals step, the choice) x (on this
computer, online): the question the dialog asks equals the server's refusal, the confirm step
names the steps that go online and no other, and what the dialog posts is accepted. Both sides
are read from the real pages and routes. Names, models and addresses are invented; nothing
reaches the network."""

from __future__ import annotations

import itertools

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import select

from kestrel.db.models import Opportunity, Setting, Source, Task
from tests.test_run_mode import _app_db, _fresh_app, _rows

USUAL = "vendor/usual-model"
PICK = "vendor/picked-model"
OTHER = "vendor/other-model"
LOCAL = "kestrel-tier2:latest"
HX = {"HX-Request": "true"}
TIERS = ("tier1", "tier2", "trigger")
CHOICES = ("usual", "local", "hosted")


def _online(*tiers: str, model: str = USUAL) -> dict:
    rows = {}
    for tier in tiers:
        rows[f"llm.tiers.{tier}.backend"] = "frontier"
        rows[f"llm.tiers.{tier}.model"] = model
    return rows


def _put(rows: dict) -> None:
    async def go(s):
        for key, value in rows.items():
            await s.merge(Setting(key=key, value=value))

    _app_db(go)


@pytest.fixture
def app(monkeypatch):
    """The app with online models accepted, a key, two online models and one local one to pick,
    one search of each sort and one scored role. Every step starts on this computer."""
    from kestrel.llm import providers as prov
    from kestrel.services import hosted_balance as hb
    from kestrel.services import hosted_models as hm
    from kestrel.web.pages import rescore, sources

    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")

    async def models(name, backend, *, refresh=False):
        return [prov.ModelInfo(id=m, name=m, context_length=128000, structured_outputs=True,
                               json_mode="schema") for m in (PICK, OTHER)]

    async def no_balance(backend):
        return hb.Reading(False)

    async def ran(*a, **k):
        ran.calls.append((a, k))
        return "Ran."

    ran.calls = []
    monkeypatch.setattr(hm, "fetch_models", models)
    monkeypatch.setattr(hb, "_fetch", no_balance)
    monkeypatch.setattr(rescore, "_local_models", lambda settings: ([LOCAL], None))
    monkeypatch.setattr(sources, "_trigger_run", ran)
    client = _fresh_app()

    async def seed(s):
        for key, value in _rows(tiers=()).items():
            await s.merge(Setting(key=key, value=value))
        board = Source(name="Board", track="employment", kind="greenhouse", enabled=True,
                       config={"token": "x"})
        feed = Source(name="Feed", track="consulting", kind="rss", enabled=True,
                      config={"url": "https://example.org/feed"})
        role = Opportunity(track="employment", opp_type="job_posting", title="Engineer",
                           stage="t1_pass", description_md="Invented posting text.")
        s.add_all([board, feed, role])
        await s.flush()
        return board.id, role.id

    board, role = _app_db(seed)
    client.ran = ran.calls
    client.where = {
        "scan": ("/scan/choose", "/scan/start"),
        "source": (f"/sources/{board}/run-now/choose", f"/sources/{board}/run-now"),
        "score-again": (f"/rescore/choose?opp_ids={role}", "/rescore"),
    }
    with client:
        yield client


def _dialog(client, which: str, *, page: bool = False):
    url = client.where[which][0]
    if page:
        url += ("&" if "?" in url else "?") + "page=1"
    return BeautifulSoup(client.get(url, headers={} if page else HX).text, "html.parser")


def _form(soup, choice: str) -> dict:
    """What the dialog's own form posts for `choice`, without the yes."""
    form = soup.select_one("form[data-score-again-form]")
    data = {i["name"]: i.get("value", "") for i in form.select('input[type="hidden"][name]')
            if i["name"] not in ("confirmed", "model")}
    first = form.select_one('input[name="model_choice"]')["value"]
    data["model_choice"] = first if choice == "usual" else "other"
    if choice != "usual":
        data["model"] = LOCAL if choice == "local" else f"hosted:{PICK}"
    elif first == "same":
        data["model"] = "same"
    return data


def _asks(soup) -> set[str]:
    return set(soup.select_one("form[data-score-again-form]").get("data-asks", "").split())


def _named(soup, choice: str) -> set[str]:
    """The steps the confirm step names for `choice`."""
    part = soup.select_one(f'[data-sf-confirm] [data-steps][data-sf-ask="{choice}"]')
    return set(part["data-steps"].split()) if part else set()


def _queued() -> int:
    async def read(s):
        kinds = ("scrape", "t1", "t2")
        return len((await s.execute(select(Task).where(Task.type.in_(kinds)))).scalars().all())

    return _app_db(read)


REFUSED, STARTED = ("refused", 0), ("taken", 1)


def _post(client, which: str, data: dict) -> tuple[str, int]:
    """Post it: whether the answer is a refusal, and whether anything was queued or run."""
    before = _queued() + len(client.ran)
    text = client.post(client.where[which][1], data=data, headers=HX).text
    started = _queued() + len(client.ran) > before
    return "refused" if "nothing was sent" in text.lower() else "taken", int(started)


def _goes_online(which: str, choice: str, online: set[str]) -> set[str]:
    """Written from the spec, not from the code: a pick runs the full review; in Score again it
    runs the quick screen too. The signals step belongs to a whole scan."""
    steps = {"tier1", "tier2"} | ({"trigger"} if which == "scan" else set())
    picked = {"tier1", "tier2"} if which == "score-again" else {"tier2"}
    if choice == "usual":
        return steps & online
    return (steps - picked) & online | (picked if choice == "hosted" else set())


@pytest.mark.parametrize("choice", CHOICES)
@pytest.mark.parametrize("which", ["scan", "source", "score-again"])
@pytest.mark.parametrize("online", [
    set(c) for n in range(4) for c in itertools.combinations(TIERS, n)
], ids=lambda c: "+".join(sorted(c)) or "none")
def test_the_question_is_the_servers_refusal_and_names_each_step(app, online, which, choice):
    _put(_online(*online))
    want = _goes_online(which, choice, online)
    soup, page = _dialog(app, which), _dialog(app, which, page=True)
    assert (choice in _asks(soup)) == (choice in _asks(page)) == bool(want)
    assert _named(soup, choice) == want
    data = _form(soup, choice)
    first = _post(app, which, data)
    assert first == (REFUSED if want else STARTED)
    # The yes the dialog posts is taken.
    assert first == STARTED or _post(app, which, {**data, "confirmed": "1"}) == STARTED


@pytest.mark.parametrize("which", ["scan", "score-again"])
def test_the_question_names_a_service_once_when_every_choice_goes_there(app, which):
    """The usual models and the pick both go to OpenRouter; the name was said once for each."""
    _put(_online("tier1", "tier2"))
    soup = _dialog(app, which)
    assert {"usual", "hosted"} <= _asks(soup)  # two choices, one service
    words = " ".join(soup.select_one("[data-sf-confirm]").get_text().split())
    assert "Send this to OpenRouter?" in words


@pytest.mark.parametrize(("which", "choice", "before", "after"), [
    # Only the quick screen was named; the full review is online by the time Send is pressed.
    ("scan", "usual", ("tier1",), ("tier2",)),
    ("source", "usual", ("tier1",), ("tier2",)),
    ("score-again", "usual", ("tier1",), ("tier2",)),
    # Only the pick was named; the quick screen is online now.
    ("scan", "hosted", (), ("tier1",)),
    ("source", "hosted", (), ("tier1",)),
    ("scan", "local", ("tier1",), ("trigger",)),
])
def test_a_step_switched_online_while_the_dialog_is_open_is_not_sent_under_the_old_yes(
        app, which, choice, before, after):
    _put(_online(*before))
    data = {**_form(_dialog(app, which), choice), "confirmed": "1"}
    _put(_online(*after, model=PICK))  # a model the open dialog offers, so its approval names it
    assert _post(app, which, data) == REFUSED
    again = _dialog(app, which)  # opened again it names the new step, and that yes is taken
    assert _named(again, choice) >= {*before, *after}
    assert _post(app, which, {**_form(again, choice), "confirmed": "1"}) == STARTED


@pytest.mark.parametrize("which", ["scan", "source", "score-again"])
def test_another_usual_model_while_the_dialog_is_open_is_not_sent_under_the_old_yes(app, which):
    _put(_online("tier2", model=PICK))
    data = {**_form(_dialog(app, which), "usual"), "confirmed": "1"}
    _put(_online("tier2", model=OTHER))
    assert _post(app, which, data) == REFUSED


@pytest.mark.parametrize("which", ["scan", "source", "score-again"])
def test_a_step_that_came_back_to_this_computer_does_not_ask_again(app, which):
    _put(_online("tier1", "tier2"))
    data = {**_form(_dialog(app, which), "usual"), "confirmed": "1"}
    _put({"llm.tiers.tier2.backend": "local", "llm.tiers.tier2.model": LOCAL})
    assert _post(app, which, data) == STARTED


@pytest.mark.parametrize("junk", ["", "nonsense", "[]", '{"usual": "all"}', "{}"])
def test_an_unreadable_record_of_what_was_shown_is_refused(app, junk):
    _put(_online("tier1"))
    data = {**_form(_dialog(app, "scan"), "usual"), "confirmed": "1", "asked": junk}
    assert _post(app, "scan", data) == REFUSED


@pytest.mark.parametrize("which", ["scan", "source", "score-again"])
def test_with_only_the_quick_screen_online_no_local_model_is_said_to_use_the_key(app, which):
    _put(_online("tier1"))
    soup = _dialog(app, which)
    line = soup.select_one("[data-sf-confirm] [data-sf-model]").find_parent(class_="sf-ln")
    assert line["data-sf-ask"].split() == ["hosted"]
    part = soup.select_one('[data-sf-confirm] [data-steps][data-sf-ask="usual"]')
    sent = part.get_text(" ", strip=True)
    assert "The quick screen goes to OpenRouter" in sent and USUAL in sent
    assert "full review" not in sent


@pytest.mark.parametrize("which", ["scan", "source", "score-again"])
def test_the_page_forms_box_says_when_it_is_needed(app, which):
    def box():
        soup = _dialog(app, which, page=True)
        tick = soup.select_one("[data-consent-box]")
        return tick, " ".join(tick.find_parent("label").get_text(" ").split())

    tick, text = box()
    assert tick["data-consent-field"] == "model"
    assert "Only needed if you picked an online model." in text
    _put(_online("tier1"))
    tick, text = box()
    assert not tick.has_attr("data-consent-field")
    assert "Only needed" not in text and "The quick screen goes to OpenRouter" in text
    assert "If you pick an online model, the full review goes to OpenRouter" in text
