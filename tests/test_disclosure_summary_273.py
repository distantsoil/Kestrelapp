"""The short "What leaves this machine" text on Settings > Online models (#273).

INVARIANT: the short text names every kind of thing an online model is sent (one line per send
the acknowledgement record lists, no line for anything else), the full disclosure stays on the
page byte for byte in its own fold, and the acknowledgement record is unchanged, so nobody who
accepted it has to tick again and nothing about what is sent changes. Wording approved by the
owner (2026-11-24 and item 79, 2026-11-26). Invented values only; nothing touches the network."""

from __future__ import annotations

import html
import re

import pytest

from kestrel import config as config_mod
from kestrel.config import HostedMode
from tests.test_run_switches_227 import ACKED_TERMS, _client, _online_rows, _put

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

# The acknowledgement record as it reads before this change (default install, evaluate/v4),
# written out: a person who ticked it then still has a current acknowledgement afterwards.
TERMS_BEFORE = {
    "provider_reads": ("Online models will periodically check the model list and your balance "
                       "with your provider. Nothing else is sent."),
    "sends": {
        "docsel": "your resume variant texts and the opportunity summary",
        "frontier": "the Tier 2 prompt for one opportunity, only after you preview and confirm it",
        "tier1": "title, organization, location, and the first 1200 tokens of the description",
        "tier2": (
            "the description slice (up to 16000 tokens in hosted mode), the organization context "
            "Kestrel has gathered, your confirmed labels used as examples, your full profile, "
            "lines from your current resume (your skills groups and up to 20 of your bullets, as "
            "you wrote them), and the corrections you made to how Kestrel read a requirement, "
            "with their notes; and, only when you click Assess on Profile > Documents or Suggest "
            "again on Profile, your resume text"),
        "tier3": ("the opportunity, the research gathered on it, and your profile, for cover "
                  "letters, engagement outlines, research summaries, contact finding and "
                  "negotiation prep"),
        "trigger": ("the public filing or feed item being classified for the consulting track "
                    "(SEC EDGAR, RSS, PE portfolio pages)"),
    },
    "tier1_head_tokens": 1200,
    "tier2_ceiling_tokens": 16000,
}

LEAD = ("With online models on, Kestrel sends job and profile text to the provider you pick, "
        "under your own key. With Online model chosen, most steps send on their own as you work. "
        "Deeper reads always ask first. Local models send nothing on their own.")
STEPS = [
    ("Quick screen", "the job's title, company, location and the start of its description."),
    ("Full review", "the job description, what Kestrel has gathered about the company, your "
                    "profile, your corrections and labeled examples, and some lines from your "
                    "resume (your skills groups and up to 20 bullets)."),
    ("Research and drafts", "the job, the research on it and your profile, for cover letters, "
                            "outlines, summaries, contact finding and negotiation prep."),
    ("Document selection", "your resume versions and the job summary."),
    ("Signals", "the public filing or feed item being checked (SEC EDGAR, RSS, PE portfolio "
                "pages)."),
    ("Deeper reads", "the Full review request for one job, only after you preview it and "
                     "confirm."),
    ("Your full resume text", "only when you click Assess on Profile > Documents or Suggest "
                              "again on Profile."),
]
GOOD_TO_KNOW = [
    "The provider's own rules decide how long it keeps what you send. Kestrel can't take it back.",
    "OpenRouter free models may train on what you send, unless data collection is set to deny. "
    "With deny on, there may be no free model left.",
    "Your current employer is hidden only if confidential mode is on and you have chosen it "
    "(Settings > Privacy and access). With confidential mode on and no employer chosen, nothing "
    "is sent and the job waits in quarantine.",
    "Kestrel also checks the provider's model list and your balance from time to time. Nothing "
    "else is sent.",
    "Your key stays on this computer and goes only to the provider.",
]


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _summary(panel: str) -> str:
    found = re.findall(r'<div class="ho-summary" data-testid="hosted-summary">(.*?)</div>',
                       panel, flags=re.S)
    assert len(found) == 1, len(found)
    return found[0]


def _panel(c) -> str:
    return c.get("/settings/hosted").text


def test_the_acknowledgement_record_is_unchanged_and_an_earlier_tick_stays_current():
    hm = HostedMode()
    assert hm.disclosure_terms() == TERMS_BEFORE
    accepted = HostedMode(enabled=True, acknowledged_at="2026-10-01T00:00:00+00:00",
                          acknowledged_terms=TERMS_BEFORE)
    assert accepted.acknowledgement_current and accepted.active


def test_every_send_has_one_summary_line_and_no_line_names_anything_else():
    assert list(config_mod.HOSTED_TIER_SUMMARY) == list(config_mod.HOSTED_TIER_SENDS)
    assert set(config_mod.HOSTED_TIER_SUMMARY) == set(HostedMode().disclosure_terms()["sends"])


def test_the_panel_shows_the_approved_short_text_in_separate_blocks():
    with _client() as c:
        _online_rows(enabled=False)
        panel = _panel(c)
    summary = _summary(panel)
    paras = re.findall(r'<p class="ho-summary__lead"[^>]*>(.*?)</p>', summary, flags=re.S)
    assert [_text(p) for p in paras] == [LEAD]
    lists = re.findall(r'<ul class="ho-summary__list"[^>]*>(.*?)</ul>', summary, flags=re.S)
    assert len(lists) == 2
    steps = [_text(li) for li in re.findall(r"<li>(.*?)</li>", lists[0], flags=re.S)]
    assert steps == [f"{name}: {what}" for name, what in STEPS]
    good = [_text(li) for li in re.findall(r"<li>(.*?)</li>", lists[1], flags=re.S)]
    assert good == GOOD_TO_KNOW
    heads = [_text(h) for h in re.findall(r'<h3 class="ho-summary__h"[^>]*>(.*?)</h3>', summary,
                                          flags=re.S)]
    assert heads == ["What each step sends:", "Good to know:"]


def test_without_the_resume_lines_prompt_the_full_review_line_does_not_claim_them():
    with _client() as c:
        _online_rows(enabled=False)
        _put({"scoring.evaluate_version": "v3"})
        panel = _panel(c)
    line = [li for li in re.findall(r"<li>(.*?)</li>", _summary(panel), flags=re.S)
            if _text(li).startswith("Full review:")]
    assert [_text(x) for x in line] == [
        "Full review: the job description, what Kestrel has gathered about the company, your "
        "profile, your corrections and labeled examples."]


def test_the_full_disclosure_stays_word_for_word_in_its_own_fold():
    with _client() as c:
        _online_rows(enabled=False)
        panel = _panel(c)
    folds = re.findall(r'<details class="ho-fold ho-fold--full"[^>]*data-testid="hosted-full-'
                       r'disclosure">\s*<summary[^>]*>(.*?)</summary>(.*?)</details>', panel,
                       flags=re.S)
    assert len(folds) == 1
    label, body = folds[0]
    assert _text(label) == "Full disclosure"
    full = _text(body)
    # #228 (owner, item 84): the frame's words are not part of the accepted record.
    assert full.startswith("Read before turning this on. Online models send opportunity and "
                           "profile text to a provider you choose, under your own key, "
                           "automatically.")
    for line in TERMS_BEFORE["sends"].values():
        assert line in full
    assert TERMS_BEFORE["provider_reads"] in full
    assert "Keys stay on this machine and are never sent anywhere but the provider." in full


def test_a_tick_given_before_this_change_needs_no_second_tick_on_the_page():
    with _client() as c:
        _online_rows(enabled=True, choice="hosted", mode="hosted")
        _put({ACKED_TERMS: TERMS_BEFORE})
        panel = html.unescape(_panel(c))
    assert "Paused: disclosure changed" not in panel
    assert "Online models on" in panel
