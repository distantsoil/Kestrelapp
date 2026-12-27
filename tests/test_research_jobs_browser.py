"""Background research in place, in both themes at the two supported widths."""

from __future__ import annotations

import os

import pytest

from tests import test_role_browser as role_browser
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)


@pytest.fixture
def live(monkeypatch):
    yield from role_browser.live.__wrapped__(monkeypatch)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
def test_queue_progress_cancel_and_reload_fit(live, theme, width):
    ctx, page, errors = role_browser._page(live, theme, width, "/organization")
    try:
        page.get_by_test_id("org-research-btn").click()
        page.get_by_test_id("research-jobs").wait_for()
        page.get_by_test_id("org-contacts-btn").click()
        page.wait_for_function(
            "document.querySelectorAll('[data-testid=research-job]').length === 2"
        )
        page.reload()
        page.get_by_test_id("research-jobs").wait_for()
        assert page.get_by_test_id("research-job").count() == 2
        assert page.get_by_test_id("research-cancel").count() == 2
        assert "resumes after a restart" in page.get_by_test_id("research-jobs").inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for selector in (".rl-research-job h4", ".rl-research-job button"):
            for element in page.locator(selector).all():
                assert element.evaluate(role_browser._LINES) == 1
        for element in page.locator(".rl-research-job").all():
            boxes = element.evaluate("""el => Array.from(el.children).map(child => {
                const box = child.getBoundingClientRect();
                return {l: box.left, r: box.right, tp: box.top, bt: box.bottom};
            })""")
            assert not role_browser._overlaps(*boxes)
        page.get_by_test_id("research-cancel").first.click()
        page.wait_for_function(
            "document.querySelectorAll('[data-testid=research-cancel]').length === 1"
        )
        assert "Canceled." in page.get_by_test_id("research-jobs").inner_text()
        page.get_by_test_id("research-cancel").click()
        page.wait_for_function(
            "document.querySelectorAll('[data-testid=research-cancel]').length === 0"
        )
        assert page.locator("#rl-orgtab").get_attribute("hx-get") is None
        assert "Pat Lee" in page.get_by_test_id("contacts").inner_text()
        assert not errors, errors
    finally:
        ctx.close()


# Presses a control the moment htmx has put it on the page, before htmx binds it (its settle step,
# 20 ms later, or longer on a busy computer). No timing: the press runs inside the swap itself.
_PRESS_AS_SWAPPED = """sel => document.addEventListener('htmx:afterSwap', function once() {
    document.removeEventListener('htmx:afterSwap', once);
    document.querySelector(sel).click();
})"""


def test_a_press_right_after_a_swap_is_sent(live):
    """Issue 371: Find contacts pressed as the first job's answer redrew the tab was lost."""
    ctx, page, errors = role_browser._page(live, "light", 1280, "/organization")
    sent: list[str] = []
    page.on("request", lambda r: sent.append(r.post_data)
            if r.method == "POST" and r.url.endswith("/role/research") else None)
    try:
        page.evaluate(_PRESS_AS_SWAPPED, "[data-testid=org-contacts-btn]")
        page.get_by_test_id("org-research-btn").click()
        page.wait_for_function(
            "document.querySelectorAll('[data-testid=research-job]').length === 2"
        )
        assert sent == ["kind=company", "kind=contacts"]
        role_browser.wait_for_layout(page)
        with page.expect_response("**/role/research"):
            page.get_by_test_id("org-contacts-btn").click()
        assert sent == ["kind=company", "kind=contacts", "kind=contacts"]  # bound once, not twice
        assert not errors, errors
    finally:
        ctx.close()


def test_a_form_submitted_right_after_a_swap_goes_through_htmx(live):
    """The same moment on a form: unbound, its button would leave the page instead of sending."""
    ctx, page, errors = role_browser._page(live, "light", 1280, "/organization")
    try:
        page.route("**/swapped-form", lambda r: r.fulfill(body="ok", content_type="text/html"))
        page.evaluate(_PRESS_AS_SWAPPED, "#swapped-go")
        with page.expect_request("**/swapped-form") as got:
            page.evaluate("""() => { window.__same = 1;
                htmx.swap(document.getElementById('rl-orgtab'),
                '<form hx-post="/swapped-form" hx-swap="none">' +
                '<button id="swapped-go">Go</button></form>',
                {swapStyle: 'afterbegin', swapDelay: 0, settleDelay: 20}); }""")
        assert got.value.headers.get("hx-request") == "true"
        assert page.evaluate("window.__same") == 1
        assert not errors, errors
    finally:
        ctx.close()


def _seed_cut_off(opp_id: int) -> dict[str, int]:
    """Each kind's newest task closed by the queue because its online send was cut off."""
    import asyncio
    from datetime import date

    from kestrel.db import send_mark
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Opportunity, Pursuit, Task
    from kestrel.services import follow_up

    async def go():
        async with get_sessionmaker()() as s:
            opp = await s.get(Opportunity, opp_id)
            pursuit = Pursuit(opportunity_id=opp_id, track="employment", status="applied",
                              applied_at="2026-10-01", next_action="Follow up",
                              next_action_at=date.today().isoformat())
            s.add(pursuit)
            await s.flush()
            both = {"opportunity_id": opp_id, "org_id": opp.org_id, send_mark.KEY: True,
                    "destination": {"external": True}}
            facts = await follow_up.facts_for(s, pursuit)
            kinds = {"org_research": both, "interview_questions": both, "org_summary": both,
                     "title_suggestions": {}, "build_stories": {},
                     "follow_up": {"pursuit_id": pursuit.id, "facts": facts}}
            for kind, payload in kinds.items():
                s.add(Task(type=kind, status="dead", last_error=send_mark.STOPPED,
                           payload={**payload, send_mark.KEY: True}))
            s.add(Task(type="org_contacts", payload=both))
            await s.commit()
            return {"org": opp.org_id, "pursuit": pursuit.id}

    return asyncio.run(go())


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1280])
def test_a_send_that_was_cut_off_reads_as_stopped_and_fits(
    live, tmp_path, monkeypatch, theme, width
):
    from kestrel.research import org_summary
    from tests.test_tailored_resume_browser import _clean, _off_loop, _shots

    async def not_now(*_a, **_k):  # opening the company would queue a summary on this computer
        return False

    monkeypatch.setattr(org_summary, "request_if_needed", not_now)
    base, _browser, ids = live
    seeded = _off_loop(lambda: _seed_cut_off(ids["strong"]))
    ctx, page, errors = role_browser._page(live, theme, width, "/organization")
    shots = _shots(tmp_path)

    def check(name: str, box, words: str) -> None:
        box.wait_for()
        assert words in box.inner_text()
        assert "othing was sent" not in box.inner_text()
        box.evaluate("el => el.scrollIntoView({block: 'center'})")
        page.screenshot(path=str(shots / f"stopped-{name}-{theme}-{width}.png"))

    try:
        jobs = page.get_by_test_id("research-jobs")
        check("research", jobs, "Could not finish. Start again to try another pass.")
        assert "Runs in the background." in jobs.inner_text()
        _clean(page, "[data-testid=research-jobs]")
        page.goto(f"{base}/opportunities/{ids['strong']}")
        check("questions", page.get_by_test_id("questions-card"),
              "The list stopped partway. Write it again to try once more.")
        _clean(page, "#questions-card")
        page.goto(f"{base}/orgs/{seeded['org']}")
        check("summary", page.locator("#co-sum"),
              "The summary stopped partway. Refresh to try once more.")
        _clean(page, "#co-sum")
        page.goto(f"{base}/stories")
        check("stories", page.locator("main").first, "it stopped before it finished")
        page.goto(f"{base}/pursuits")
        page.locator(f'[data-follow-up="{seeded["pursuit"]}"]').first.click()
        check("follow-up", page.locator("#ap-follow-up-body"),
              "The draft stopped partway. Draft again to try once more.")
        assert not errors, errors
    finally:
        ctx.close()
