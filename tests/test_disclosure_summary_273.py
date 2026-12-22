"""The short "What leaves this machine" text on Settings > Online models (#273).

INVARIANT: the short text names every kind of thing an online model is sent (one line per send
the acknowledgement record lists, no line for anything else), the full disclosure stays on the
page byte for byte in its own fold, and the acknowledgement record is unchanged, so nobody who
accepted it has to tick again and nothing about what is sent changes. Wording approved by the
owner (2026-11-24 and item 79, 2026-11-26). Invented values only; nothing touches the network.

0.7.9 (issue #363) changed the record itself: the Quick screen and Full review lines now name
everything those steps send, so a tick given under the 0.7.8 record (TERMS_BEFORE) is no longer
current and the page asks for a new one. The short text still follows the record line by line."""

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
# The record as 0.7.9 renders it (default install): only the Quick screen and Full review lines
# differ from 0.7.8, written out.
TERMS_NOW = {
    **TERMS_BEFORE,
    "sends": {
        **TERMS_BEFORE["sends"],
        "tier1": (
            "the title, organization, location, employment type, posted pay and posted date of "
            "the job, and the first 1200 tokens of the description; a short form of your profile "
            "(your headline and level, target and excluded titles, work modes, where you will "
            "work, remote and relocation, work authorization, must haves and must avoids, and "
            "your pay floor and target when the posted pay can be compared with them); and, for "
            "the consulting track, the sector, size and ownership of the organization, the kinds "
            "of signals Kestrel has seen on it, the trigger event with its quoted evidence and "
            "the need it implies, and your practice details (service lines, target organization "
            "size and sectors, excluded sectors, day rate floor and target, minimum "
            "engagement)"),
        "tier2": (
            "the description slice (up to 16000 tokens in hosted mode) with the title, "
            "organization, location, employment type, posted pay, posted date, source and link "
            "of the job; the history of the job in Kestrel (how often and when it was seen, how "
            "many times its description changed, and its ghost score); the pay Kestrel has "
            "recorded on similar "
            "jobs; the organization context Kestrel has gathered; for the consulting track, the "
            "trigger event with its quoted evidence and source link; your confirmed labels used "
            "as examples, your full profile, lines from your current resume (your skills groups "
            "and up to 20 of your bullets, as you wrote them), and the corrections you made to "
            "how Kestrel read a requirement, with their notes; and, only when you click Assess "
            "on Profile > Documents or Suggest again on Profile, your resume text"),
        "tier3": (
            "the opportunity, the research gathered on it, and your profile, for cover letters, "
            "engagement outlines, research summaries, contact finding and negotiation prep; for a "
            "follow-up, also the application's stage, dates and next-action note"),
        "frontier": (
            "the Tier 2 prompt for one opportunity, and lines from your current resume (your "
            "skills groups and up to 20 of your bullets, as you wrote them), only after you "
            "preview and confirm it"),
    },
}
_FULL_REVIEW_SHORT = (
    "the job description and its title, company, location, type, pay, posted date, source and "
    "link, how often Kestrel has seen it and its ghost score, pay Kestrel recorded on similar "
    "jobs, what Kestrel has gathered about the company (and, for consulting, the trigger "
    "event), your profile, your corrections and labeled examples")

LEAD = ("With online models on, Kestrel sends job and profile text to the provider you pick, "
        "under your own key. With Online model chosen, most steps send on their own as you work. "
        "Deeper reads always ask first. Local models send nothing on their own.")
STEPS = [
    ("Quick screen", "the job's title, company, location, type, pay, posted date and the start "
                     "of its description, and a short form of your profile (your titles, level, "
                     "pay floor and target, work preferences, work authorization, must haves and "
                     "must avoids). For consulting, also the company's sector, size and "
                     "ownership, the signals Kestrel has seen on it, the trigger event and your "
                     "practice details."),
    ("Full review", _FULL_REVIEW_SHORT + ", and some lines from your resume (your skills groups "
                    "and up to 20 bullets)."),
    ("Research and drafts", "the job, the research on it and your profile, for cover letters, "
                            "outlines, summaries, contact finding and negotiation prep. For a "
                            "follow-up, also the application's stage, dates and next-action "
                            "note."),
    ("Document selection", "your resume versions and the job summary."),
    ("Signals", "the public filing or feed item being checked (SEC EDGAR, RSS, PE portfolio "
                "pages)."),
    ("Deeper reads", "the Full review request for one job, and some lines from your resume "
                     "(your skills groups and up to 20 bullets), only after you preview it and "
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


def test_the_record_names_what_is_sent_and_a_0_7_8_tick_is_no_longer_current():
    hm = HostedMode()
    assert hm.disclosure_terms() == TERMS_NOW
    before = HostedMode(enabled=True, acknowledged_at="2026-10-01T00:00:00+00:00",
                        acknowledged_terms=TERMS_BEFORE)
    assert not before.acknowledgement_current and not before.active
    now = HostedMode(enabled=True, acknowledged_at="2026-12-17T00:00:00+00:00",
                     acknowledged_terms=TERMS_NOW)
    assert now.acknowledgement_current and now.active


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
    assert [_text(x) for x in line] == [f"Full review: {_FULL_REVIEW_SHORT}."]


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
    for line in TERMS_NOW["sends"].values():
        assert line in full
    assert TERMS_NOW["provider_reads"] in full
    assert "Keys stay on this machine and are never sent anywhere but the provider." in full


def test_a_tick_given_under_0_7_8_asks_for_a_new_tick_on_the_page():
    with _client() as c:
        _online_rows(enabled=True, choice="hosted", mode="hosted")
        _put({ACKED_TERMS: TERMS_BEFORE})
        before = html.unescape(_panel(c))
        # The banners give this release's reason, not only the 0.7.7 one.
        review = html.unescape(c.get("/settings/hosted/review").text)
        models = html.unescape(c.get("/models").text)
        _put({ACKED_TERMS: TERMS_NOW})
        now = html.unescape(_panel(c))
    assert "Paused: disclosure changed" in before
    assert "your profile on the Quick screen" in review
    assert "names more of what each step sends" in models
    assert "Paused: disclosure changed" not in now
    assert "Online models on" in now
