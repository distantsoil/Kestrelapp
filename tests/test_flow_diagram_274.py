"""The "What leaves this machine" picture, always shown, on both pages (#274).

INVARIANT: the picture on Settings > Online models and on Settings > This computer says the same
thing in every state, and what it says comes from the client's own send rules (tier_is_hosted and
the out-of-credit hold, through the send gate), never from a copy: lit only while a step really
sends, each step named under where it goes. The This computer step list says where each step
runs from the same rules, and a deeper read always reads "Online, asks first" while it names an
online service, whatever the run choice (it is sent on its own confirmation). Owner wording, item
79 (2026-11-26). Invented values only; nothing touches the network."""

from __future__ import annotations

import html
import re

import pytest

from tests.test_run_switches_227 import (
    ACKED_TERMS,
    _client,
    _online_rows,
    _put,
)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

LEAD = "Your computer sends text over HTTPS, under your own key, to the provider you choose. "
LOCAL_SAYS = ("Scoring stays on this computer. A deeper read is sent only if you confirm it for "
              "that role.")
HELD = "Held: On this computer is chosen under Settings > This computer. " + LOCAL_SAYS
ALL_HERE = ["Stays on this computer: Quick screen, Full review, Research and drafts, Document "
            "selection and Signals."]
SCORING_ONLINE = ["Goes online: Quick screen and Full review.",
                  "Stays on this computer: Research and drafts, Document selection and Signals."]
EVERY_STEP_ONLINE = ["Goes online: Quick screen, Full review, Research and drafts, Document "
                     "selection and Signals."]

# The states, written out: (name, setup) -> (lit, note on the picture, label after the lead,
# where each step goes, This computer's three steps).
ONLINE, ASKS, HERE = "Online", "Online, asks first", "This computer"
STATES = {
    "not connected": (False, "Off until you connect", "Off until you connect.", ALL_HERE,
                      (HERE, HERE, ASKS)),
    "off": (False, "Off until you turn it on", "Off until you turn it on.", ALL_HERE,
            (HERE, HERE, ASKS)),
    "paused": (False, "Paused", "Paused.", ALL_HERE, (HERE, HERE, ASKS)),
    "on, this computer chosen": (False, "Held", HELD, ALL_HERE, (HERE, HERE, ASKS)),
    "on, both chosen": (False, None, LOCAL_SAYS, ALL_HERE, (HERE, HERE, ASKS)),
    "on, online chosen": (True, None, "Sending now.", SCORING_ONLINE, (ONLINE, ONLINE, ASKS)),
}


def _set_up(state: str) -> None:
    if state == "not connected":
        _online_rows(enabled=False, assigned=False)
    elif state == "off":
        _online_rows(enabled=False)
    elif state == "paused":
        _online_rows(enabled=True)
        _put({ACKED_TERMS: {"tier1_head_tokens": 1, "sends": {}}})
    elif state == "on, this computer chosen":
        _online_rows(enabled=True, choice="local", mode="local")
    elif state == "on, both chosen":
        _online_rows(enabled=True, choice="both", mode="local")
    else:
        _online_rows(enabled=True, choice="hosted", mode="hosted")


def _figure(page: str) -> str:
    found = re.findall(r'<figure class="ho-flow[^"]*" data-testid="hosted-flow">.*?</figure>',
                       page, flags=re.S)
    assert len(found) == 1, len(found)
    return found[0]


def _read(figure: str) -> tuple[bool, str | None, str, list[str]]:
    lit = 'class="ho-flow is-on"' in figure
    assert lit == ("ho-f-line--on" in figure)
    notes = {html.unescape(n) for n in re.findall(r'<text class="ho-f-note"[^>]*>([^<]*)</text>',
                                                  figure)}
    assert len(notes) <= 1, notes
    labels = {html.unescape(x) for x in re.findall(r'aria-label="([^"]*)"', figure)}
    assert len(labels) == 1, labels
    label = labels.pop()
    assert label.startswith(LEAD), label
    where = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", li)).split()) for li in
             re.findall(r'<li data-testid="hosted-flow-(?:online|local)">(.*?)</li>', figure,
                        flags=re.S)]
    return lit, (notes.pop() if notes else None), label[len(LEAD):], where


def _steps(section: str) -> tuple[str, ...]:
    pills = re.findall(r'<div class="st-step"><b>([^<]*)</b>.*?<span class="k-pill[^"]*">'
                       r'(.*?)</span>', section, flags=re.S)
    assert [name for name, _ in pills] == ["Quick sort", "Fit score", "Deep read"]
    return tuple(" ".join(html.unescape(re.sub(r"<[^>]+>", " ", p)).split()) for _, p in pills)


def _without_folds(text: str) -> str:
    """TEXT with every <details> element taken out whole, nested ones included."""
    out, depth, at = [], 0, 0
    for m in re.finditer(r"<details[\s>]|</details>", text):
        if m.group(0) == "</details>":
            depth -= 1
            if depth == 0:
                at = m.end()
        else:
            if depth == 0:
                out.append(text[at:m.start()])
            depth += 1
    assert depth == 0
    out.append(text[at:])
    return "".join(out)


def _pages(c) -> tuple[str, str]:
    return c.get("/settings/hosted").text, c.get("/settings/section/computer").text


@pytest.mark.parametrize("state", list(STATES))
def test_the_picture_says_the_same_true_thing_on_both_pages(state):
    lit, note, label, where, steps = STATES[state]
    with _client() as c:
        _set_up(state)
        panel, computer = _pages(c)
    assert _read(_figure(panel)) == (lit, note, label, where)
    assert _read(_figure(computer)) == (lit, note, label, where)
    assert _steps(computer) == steps


@pytest.mark.parametrize("state", list(STATES))
def test_the_picture_is_always_shown_without_a_click(state):
    with _client() as c:
        _set_up(state)
        panel, computer = _pages(c)
    card = panel[panel.index('data-testid="hosted-disclosure-section"'):]
    card = card[:card.index("</section>")]
    # Not inside any fold of the card: with every fold taken out, the picture is still there.
    _figure(_without_folds(card))
    # This computer: under the three run choices, above the Online model sub-card.
    assert (computer.index('class="st-modes"') < computer.index('data-testid="hosted-flow"')
            < computer.index('id="st-online"'))


def test_the_picture_follows_the_client_s_own_rule_not_a_copy(monkeypatch):
    """Same source: when the client's rule says every step goes online, both pages say so."""
    from kestrel.web import hosted_flow

    monkeypatch.setattr(hosted_flow, "tier_is_hosted", lambda _settings, _tier: True)
    with _client() as c:
        _set_up("off")
        panel, computer = _pages(c)
    for page in (panel, computer):
        lit, _note, label, where = _read(_figure(page))
        assert lit and label == "Sending now." and where == EVERY_STEP_ONLINE


# A step whose own call goes to an online service but is refused (its provider held as out of
# credit, or the send gate closed while the step's own row names an online service) does not run
# on this computer either: it is in neither line of the picture, and This computer's list says
# "Online" for it (where its call goes, the word the list already uses). Round 1 review: the
# first version of this table listed a held Full review under "Stays on this computer" and gave
# it the "This computer" pill, which is false: nothing about that step runs here.
# A hold is on the provider (D-LLM-8): Quick screen and Full review share it here, so both wait.
BOTH_HELD = ["Stays on this computer: Research and drafts, Document selection and Signals."]
HELD_LEGACY = ["Stays on this computer: Quick screen, Research and drafts, Document selection and "
               "Signals."]
# Round 2 (owner, item 79, 2026-11-26: "Yes, fix that way (no 3rd review)"): a held step's pill
# reads "Held", and with both scoring steps held the picture says scoring is on hold, not that it
# stays on this computer (it runs nowhere).
HELD_PILL = "Held"
ON_HOLD = ("Scoring is on hold until online models can be used again. A deeper read is sent only "
           "if you confirm it for that role.")
GATE_HELD_ON_HOLD = "Held: On this computer is chosen under Settings > This computer. " + ON_HOLD
BLOCKED = {
    # (choice, mode row, stored rows, provider held):
    #     (where, This computer's three steps, the picture's label after its lead)
    ("hosted", "hosted", "none", True): (BOTH_HELD, (HELD_PILL, HELD_PILL, ASKS), ON_HOLD),
    ("both", "local", "old row", True): (HELD_LEGACY, (HERE, HELD_PILL, ASKS), LOCAL_SAYS),
    ("local", "local", "old row", False): (HELD_LEGACY, (HERE, HELD_PILL, ASKS), HELD),
    # Rows the old switch left: On this computer chosen, the mode row hosted. Both scoring calls
    # name the online service and the gate refuses them: scoring runs nowhere.
    ("local", "hosted", "none", False): (BOTH_HELD, (HELD_PILL, HELD_PILL, ASKS),
                                         GATE_HELD_ON_HOLD),
}


@pytest.mark.parametrize("case", list(BLOCKED), ids=lambda c: "-".join(map(str, c)))
def test_a_step_whose_online_call_is_refused_is_never_shown_as_local(case, monkeypatch):
    from kestrel.config import load_settings
    from kestrel.llm import credit
    from kestrel.llm import providers as prov
    from tests.test_run_switches_227 import LEGACY_ROW

    key = "sk-or-invented"
    monkeypatch.setenv(prov.external_backends(load_settings())["frontier"].api_key_env, key)
    choice, mode, rows, hold = case
    where, steps, label = BLOCKED[case]
    with _client() as c:
        _online_rows(enabled=True, choice=choice, mode=mode)
        if rows == "old row":
            # Full review only: the old row is on the local tier set's own Full review step.
            _put({**LEGACY_ROW, "llm.hosted_tiers.tier1.backend": "local",
                  "llm.hosted_tiers.tier1.model": "invented/local"})
        credit.clear()
        if hold:
            credit.mark_out_of_credit("frontier", "frontier", key)
        try:
            panel, computer = _pages(c)
        finally:
            credit.clear()
    for page in (panel, computer):
        _lit, _note, said, drawn = _read(_figure(page))
        assert (said, drawn) == (label, where)
    assert _steps(computer) == steps


def test_the_live_line_is_drawn_only_inside_the_block_that_asks_the_gate():
    from importlib import resources

    source = resources.files("kestrel").joinpath(
        "web", "templates", "partials", "hosted_flow.html").read_text(encoding="utf-8")
    lines = source.splitlines()
    on = [at for at, line in enumerate(lines) if "ho-f-line--on" in line]
    assert len(on) == 2  # the wide and the narrow drawing
    for at in on:
        assert lines[at - 1].strip() == "{% if runs_online %}", at


def test_the_online_card_says_it_asks_before_a_deeper_read_not_before_every_send():
    """Owner, item 79: under Online model every scoring step sends with no ask of its own (the
    probe of 2026-11-26); only a deeper read asks."""
    with _client() as c:
        _set_up("off")
        computer = html.unescape(c.get("/settings/section/computer").text)
    card = computer[computer.index('data-testid="st-mode-online"'):]
    card = card[:card.index("</button>")]
    assert "Asks before a deeper read" in card
    assert "Asks before sending" not in computer
