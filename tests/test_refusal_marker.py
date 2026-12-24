"""Every refusal whose answer fills a dialog, drawer or panel is marked (D-UI-20313).

INVARIANT: `data-k-refused` tells the page a refusal from its answer alone, so it is told even when
the dialog it was written for is closed. An accepted answer carries no mark. Real routes; no
network, no model."""

from __future__ import annotations

import asyncio
import re

import pytest

from kestrel.web.deps import templates
from tests import test_pipeline_view as T

pytestmark = pytest.mark.usefixtures("example_operator_profile")
HX = {"HX-Request": "true"}


def _marked(html: str) -> str:
    """The words of the marked element, without its tags."""
    found = re.search(r"<(\w+)[^>]*\sdata-k-refused\b[^>]*>(.*?)</\1>", html, re.DOTALL)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", found.group(2))).strip() if found else ""


# Request, form, and part of the words that must be in the marked element.
REFUSED = [
    ("/sources/add/ats", {}, ""),
    ("/sources/{source}", {"drawer": "1", "name": "Invented", "kind": "greenhouse",
                           "track": "employment", "cadence_hours": "24", "config": "{not json"},
     "JSON"),
    ("/offers", {}, "Choose which application this offer is for."),
    ("/offers/nowhere/1/edit", {}, "Unknown track."),
    ("/rescore", {}, "Pick at least one role to score again."),
    ("/documents/999999/delete", {}, "That document is already gone."),
    ("/settings/scoring/forget", {}, "Nothing was forgotten. Type RESET"),
    ("/settings/scoring/forget", {"confirm": "RESET"}, "Nothing was forgotten. Tick at least"),
    ("/settings/restore", {}, "Choose a backup .zip file first."),
    ("/pursuits/999999/follow-up", {}, "That application is no longer available."),
    ("/models/change/tier2", {}, "Pick a model first."),
    ("/opportunities/{b}/role/applied", {"applied_on": "not a date"}, "That was not recorded."),
]


@pytest.mark.parametrize("url,form,words", REFUSED, ids=[r[0] + "-" + r[2][-12:] for r in REFUSED])
def test_a_refusal_is_marked(url, form, words):
    ids = asyncio.run(T._seed())
    with T._client() as c:
        r = c.post(url.format(source=1, **ids), data=form, headers=HX)
    assert r.status_code == 200, r.text[:300]
    assert _marked(r.text), r.text[:600]
    assert words in _marked(r.text)


def test_a_refused_check_is_marked_and_a_good_one_is_not(monkeypatch):
    from kestrel.web.pages import sources as pg

    said = ["queued, but the run failed: invented reason", "ran"]

    async def ran(_id, *_a, **_k):
        return said.pop(0)

    monkeypatch.setattr(pg, "_trigger_run", ran)
    asyncio.run(T._seed())
    with T._client() as c:
        refused = c.post("/sources/1/check", headers=HX).text
        accepted = c.post("/sources/1/check", headers=HX).text
    assert "invented reason" in _marked(refused)
    assert "data-k-refused" not in accepted


def test_a_saved_edit_is_not_marked():
    asyncio.run(T._seed())
    form = {"drawer": "1", "name": "Invented", "kind": "greenhouse", "track": "employment",
            "cadence_hours": "24", "config": '{"token": "invented"}'}
    with T._client() as c:
        r = c.post("/sources/1", data=form, headers=HX)
    assert "Saved." in r.text
    assert "data-k-refused" not in r.text


# The answers a model step gives later, drawn from their own templates.
LATER = [
    ("role_letter_failed.html", {"noun": "cover letter", "reason": "Invented reason.", "opp_id": 1},
     "No cover letter this time."),
    ("role_tailored_failed.html", {"reason": "Invented reason.", "opp_id": 1},
     "No tailored resume this time."),
    ("role_tailored_waiting.html", {"waiting_note": "Invented reason.", "opp_id": 1,
                                    "texts": {"S7": "Invented heading"}}, None),
]


@pytest.mark.parametrize("name,ctx,lead", LATER, ids=[r[0] for r in LATER])
def test_a_step_that_failed_later_is_marked_with_its_heading(name, ctx, lead):
    html = templates().get_template(f"partials/{name}").render(**ctx)
    assert _marked(html) == "Invented reason."
    assert (f'data-k-refused="{lead}"' in html) is (lead is not None)


def test_the_follow_up_draft_marks_a_refusal_and_a_failed_draft():
    follow = templates().get_template("partials/follow_up.html")
    base = {"pid": 1, "pending": False, "result": None, "eligible": False, "facts": {}}
    assert _marked(follow.render(error="Invented reason.", task=None, **base)) == "Invented reason."
    failed = _marked(follow.render(error=None, task={"status": "dead"}, **base))
    assert failed.startswith("The draft could not be written.")
    assert "data-k-refused" not in follow.render(error=None, task=None, **base)
