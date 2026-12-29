"""Being scored again in a real browser (issue #74): press Score again, see the notice with the
earlier score kept, watch it go from waiting to scoring now, and see the new score arrive on the
role page, the Pipeline row and panel, and the Today card with no reload and no blank frame.
The worker is the test: it writes the task, leases it and lands the evaluation straight in the
database. The role page polls only while the notice is on screen, through the page's own timers.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest

from tests import rescoring_helpers as rh
from tests import role_seed, today_seed
from tests.browser import TIMER_PROBE_JS, assert_page_remounts_clean, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("_isolate_data_home"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]

# Every animation frame: is the thing still there, drawn, and not faded out? `key` names what
# to watch, `score` where its number is. A frame with the card missing, empty or near-invisible
# is a blank frame.
_SAMPLER = """([cardSel, scoreSel]) => { window.__frames = []; window.__sample = true;
  const tick = () => {
    const card = document.querySelector(cardSel);
    const sc = card && card.querySelector(scoreSel);
    let op = 0;
    if (card) { op = 1; for (let e = card; e && e !== document.body; e = e.parentElement)
      op *= +getComputedStyle(e).opacity; }
    const r = card ? card.getBoundingClientRect() : {height: 0};
    window.__frames.push({has: !!card, h: r.height, op, score: sc ? sc.textContent.trim() : ''});
    if (window.__sample) requestAnimationFrame(tick); };
  requestAnimationFrame(tick); }"""


def _no_blank_frames(frames):
    assert len(frames) > 10, len(frames)
    bad = [f for f in frames if not f["has"] or f["h"] < 20 or f["op"] < 0.45
           or not f["score"].strip()]
    assert not bad, (len(bad), bad[:3])


@pytest.fixture
def role_live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.pipeline import profile as profile_mod
    from kestrel.web.serve import running_server

    real = profile_mod.load_profile

    def fake(track):
        base = real(track)
        if track == "employment":
            return SimpleNamespace(
                employment_terms=SimpleNamespace(comp_floor_usd=100000, comp_target_usd=125000)
            )
        return base

    monkeypatch.setattr(profile_mod, "load_profile", fake)
    ids = asyncio.run(role_seed.seed_async())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


@pytest.fixture
def today_live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    today_seed.pin_today(monkeypatch)  # the seed's day stays today (D-TEST-880)
    ids = asyncio.run(today_seed.seed())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


def test_the_role_page_shows_the_wait_then_the_new_score_in_place(role_live):
    base, browser, ids = role_live
    oid = ids["strong"]
    task = rh.queue(oid)
    ctx = browser.new_context(viewport={"width": 1400, "height": 1000}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(TIMER_PROBE_JS)
    try:
        page.goto(f"{base}/opportunities/{oid}")
        page.wait_for_selector("#rl-body")
        wait_for_layout(page)
        page.evaluate("window.__same_page = true")
        note = page.get_by_test_id("rescoring")
        assert "Being scored again" in note.inner_text()
        assert "Waiting for its turn" in note.inner_text()
        before = page.get_by_test_id("score-holistic").inner_text()
        assert before != "4.9"
        assert page.get_by_test_id("earlier-score").inner_text() == "Earlier score"
        # One ctx timer while the notice is up; leaving and coming back holds the same set.
        first = assert_page_remounts_clean(page, "role", "role.js", settle_ms=600)
        assert first["timers"] == 1, first
        # The worker picks it up: the line changes in place, nothing is redrawn.
        rh.lease(task)
        page.wait_for_function(
            "document.querySelector('[data-testid=rescoring]').dataset.rescoring === 'running'")
        assert "Scoring now." in page.get_by_test_id("rescoring-hint").inner_text()
        assert page.get_by_test_id("score-holistic").inner_text() == before
        # The new evaluation lands: the card updates itself.
        page.evaluate(_SAMPLER, ['[data-testid="score-card"]', '[data-testid="score-holistic"]'])
        rh.land(oid, task, score=4.9)
        page.wait_for_function(
            "document.querySelector('[data-testid=score-holistic]')?.textContent.trim() === '4.9'")
        page.wait_for_timeout(700)
        frames = page.evaluate("window.__sample = false; window.__frames")
        _no_blank_frames(frames)
        assert page.evaluate("window.__same_page") is True  # no reload
        assert page.get_by_test_id("rescoring").count() == 0
        assert page.get_by_test_id("earlier-score").count() == 0
        # Nothing polls any more.
        assert page.evaluate("KUI.page._stats().timers") == 0
        assert not errors, errors
    finally:
        ctx.close()


SHOTS_FIXD = os.environ.get("KESTREL_SHOTS", "")  # screenshots only when a folder is given


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 1024)])
def test_a_score_landing_does_not_discard_an_open_correction_and_its_note(
    role_live, theme, width
):
    base, browser, ids = role_live
    oid = ids["strong"]
    task = rh.queue(oid)
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/opportunities/{oid}")
        page.wait_for_selector("#rl-body")
        wait_for_layout(page)
        row = page.locator(".rl-mrow", has_text="Process improvement across distribution").first
        row.scroll_into_view_if_needed()
        row.get_by_test_id("match-pencil").click()
        row.get_by_test_id("pick-not_me").click()
        row.locator("[data-rl-note]").fill("I never ran carriers, only the depot.")
        rh.lease(task)
        rh.land(oid, task, score=4.9)
        # the poll sees the task gone: it says so and waits instead of swapping the pane
        page.wait_for_function(
            "document.querySelector('[data-testid=rescoring-hint]')?.textContent"
            ".includes('close or save')")
        page.wait_for_timeout(600)
        assert "is-open" in row.get_attribute("class")
        assert row.locator("[data-rl-note]").input_value() == (
            "I never ran carriers, only the depot.")
        if SHOTS_FIXD:
            page.screenshot(path=f"{SHOTS_FIXD}/rescore-landed-panel-open-{theme}-{width}.png")
        # closing the panel lets the new score in
        row.locator("[data-rl-mcancel]").click()
        page.wait_for_function(
            "document.querySelector('[data-testid=score-holistic]')?.textContent.trim() === '4.9'")
        assert page.get_by_test_id("rescoring").count() == 0
        if SHOTS_FIXD:
            page.screenshot(path=f"{SHOTS_FIXD}/rescore-landed-after-close-{theme}-{width}.png")
        assert not errors, errors
    finally:
        ctx.close()


def test_leaving_the_role_page_stops_the_poll(role_live):
    base, browser, ids = role_live
    rh.queue(ids["strong"])
    ctx = browser.new_context(viewport={"width": 1400, "height": 1000})
    page = ctx.new_page()
    page.add_init_script(TIMER_PROBE_JS)
    try:
        page.goto(f"{base}/opportunities/{ids['strong']}")
        page.wait_for_selector("#rl-body")
        # The body element exists before the page script mounts; the timer count is the
        # mounted page's, so wait for the mount, not for the markup.
        page.wait_for_function("KUI.page.current() === 'role'")
        assert page.evaluate("KUI.page._stats().timers") == 1
        # Another tab has no notice; no timer is left running for it. The posting pane's own
        # element is the swap condition: "#rl-pane" alone matched before the swap ever landed,
        # so the 4 s below was spent on the click-request-swap round trip under load and the
        # timer had not had its afterSwap yet.
        page.get_by_test_id("tab-posting").click()
        page.wait_for_selector("#rl-tab-posting")
        page.wait_for_function("KUI.page._stats().timers === 0")
    finally:
        ctx.close()


def test_the_pipeline_row_and_panel_update_when_the_score_lands(today_live):
    base, browser, ids = today_live
    oid = ids["strong"]
    task = rh.queue(oid)
    ctx = browser.new_context(viewport={"width": 1500, "height": 1000}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/opportunities?open={oid}")
        page.wait_for_selector(f"#row-{oid}")
        page.wait_for_selector("#pl-panel .pl-panel__in[data-id]")
        wait_for_layout(page)
        page.evaluate("window.__same_page = true")
        row = page.locator(f"#row-{oid}")
        assert row.get_by_test_id("row-rescoring").inner_text() == "Being scored again"
        assert row.get_by_test_id("row-earlier").count() == 1
        panel = page.locator("#pl-panel")
        assert panel.get_by_test_id("panel-rescoring").is_visible()
        assert "Waiting for its turn" in panel.inner_text()
        old = row.locator("[data-fit-score]").inner_text().split("/")[0].strip()
        # Running: the list poll (10 s) redraws the row, and the open panel follows it.
        rh.lease(task)
        page.wait_for_function(
            f"document.getElementById('row-{oid}').dataset.rescoring === 'running'")
        page.wait_for_function(
            "document.querySelector('#pl-panel .pl-panel__in').dataset.rescoring === 'running'")
        assert "Scoring now." in panel.inner_text()
        page.evaluate(_SAMPLER, [f"#row-{oid}", "[data-fit-score]"])
        rh.land(oid, task, score=4.9)
        page.wait_for_function(
            f"!document.getElementById('row-{oid}').dataset.rescoring")
        page.wait_for_function(
            "!document.querySelector('#pl-panel .pl-panel__in').dataset.rescoring")
        page.wait_for_timeout(500)
        frames = page.evaluate("window.__sample = false; window.__frames")
        _no_blank_frames([{**f, "score": f["score"] or ""} for f in frames])
        assert row.locator("[data-fit-score]").inner_text().startswith("4.9")
        assert old != "4.9"
        assert "4.9" in panel.inner_text()
        assert page.get_by_test_id("row-rescoring").count() == 0
        assert page.evaluate("window.__same_page") is True
        assert not errors, errors
    finally:
        ctx.close()


def test_the_today_card_updates_when_the_score_lands(today_live):
    base, browser, ids = today_live
    oid = ids["strong"]
    task = rh.queue(oid)
    ctx = browser.new_context(viewport={"width": 1500, "height": 1000}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/")
        page.wait_for_selector(f'.td-card[data-id="{oid}"]')
        wait_for_layout(page)
        page.evaluate("window.__same_page = true")
        card = page.locator(f'.td-card[data-id="{oid}"]')
        assert "Being scored again" in card.get_by_test_id("td-rescoring").inner_text()
        assert card.get_by_test_id("td-earlier").count() == 1
        rh.lease(task)
        page.wait_for_function(
            f"document.querySelector('.td-card[data-id=\"{oid}\"]')"
            ".dataset.rescoring === 'running'",
            timeout=40000)
        page.evaluate(_SAMPLER, [f'.td-card[data-id="{oid}"]', '[data-testid="td-score"]'])
        rh.land(oid, task, score=4.9)
        page.wait_for_function(
            f"!document.querySelector('.td-card[data-id=\"{oid}\"]').dataset.rescoring",
            timeout=40000)
        page.wait_for_timeout(500)
        frames = page.evaluate("window.__sample = false; window.__frames")
        _no_blank_frames(frames)
        assert card.get_by_test_id("td-score").inner_text().startswith("4.9")
        assert page.evaluate("window.__same_page") is True
        assert not errors, errors
    finally:
        ctx.close()


# --------------------------------------------------------------------- issue #143: after a press
def _shot(page, name: str) -> None:
    """Screenshots for review, only when KESTREL_SHOT_DIR names a folder (never in the gate)."""
    out = os.environ.get("KESTREL_SHOT_DIR")
    if out:
        os.makedirs(out, exist_ok=True)
        page.screenshot(path=os.path.join(out, name))


_NO_OVERLAP = """() => {
  const bad = [];
  const parts = '.pl-notice__t, .pl-row .pl-main, .pl-score, .pl-delta';
  for (const el of document.querySelectorAll(parts)) {
    const clipped = getComputedStyle(el).overflow !== 'visible';
    if (el.scrollWidth > el.clientWidth + 1 && clipped) bad.push(el.className);
  }
  const rows = [...document.querySelectorAll('.pl-row')].map(r => r.getBoundingClientRect());
  for (let i = 1; i < rows.length; i++) {
    if (rows[i].top < rows[i - 1].bottom - 1) bad.push('rows overlap ' + i);
  }
  return bad;
}"""


@pytest.mark.parametrize(("scheme", "width", "tag"), [
    ("light", 1440, "light"), ("dark", 1440, "dark"), ("light", 700, "narrow"),
])
def test_back_from_score_again_names_outcomes_ticks_roles_and_shows_state(
        today_live, scheme, width, tag):
    base, browser, ids = today_live
    oid = ids["strong"]
    rh.queue(oid)
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=scheme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/opportunities?outcome=queued&n=1&a=1&rules=1&sel={oid}")
        page.wait_for_selector(f"#row-{oid}")
        wait_for_layout(page)
        note = page.get_by_test_id("pl-notice")
        assert note.inner_text().strip().startswith(
            "1 queued. 1 already waiting. 1 set aside by your rules.")
        row = page.locator(f"#row-{oid}")
        assert "is-picked" in (row.get_attribute("class") or "")  # still ticked
        assert page.locator("#pl-bcount").inner_text() == "1 selected"
        assert row.get_by_test_id("row-rescoring").is_visible()  # its state on first render
        assert "outcome=" not in page.url and "sel=" not in page.url  # one-time
        assert page.evaluate(_NO_OVERLAP) == []
        _shot(page, f"back-from-score-again-{tag}.png")
        note.get_by_role("button", name="Dismiss").click()
        page.wait_for_selector("[data-testid=pl-notice]", state="detached")
        assert not errors, errors
    finally:
        ctx.close()


# The delay of the timer that takes the cue down, read where the page asks for it.
_DELTA_HELD_JS = """(() => {
  const real = window.setTimeout;
  window.setTimeout = function (fn, ms, ...rest) {
    if (typeof fn !== 'function') return real.call(window, fn, ms, ...rest);
    return real.call(window, function (...args) {
      const on = document.querySelector('.pl-delta.is-in');
      fn.apply(this, args);
      if (on && !on.classList.contains('is-in')) window.__deltaHeld = ms;
    }, ms, ...rest);
  };
})()"""


@pytest.mark.parametrize("reduce", [False, True])
def test_a_finished_rescore_shows_old_and_new_once_then_settles(today_live, reduce):
    base, browser, ids = today_live
    oid = ids["strong"]
    task = rh.queue(oid)
    ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, color_scheme="light",
                              reduced_motion="reduce" if reduce else "no-preference")
    page = ctx.new_page()
    try:
        page.add_init_script(_DELTA_HELD_JS)
        page.goto(f"{base}/opportunities")
        page.wait_for_selector(f"#row-{oid}[data-rescoring]")
        wait_for_layout(page)
        old = page.locator(f"#row-{oid}").get_attribute("data-score")
        rh.lease(task)
        page.wait_for_function(
            f"document.getElementById('row-{oid}').dataset.rescoring === 'running'")
        rh.land(oid, task, score=4.9)
        cue = page.locator(f"#row-{oid}").get_by_test_id("row-delta")
        cue.wait_for(state="visible")
        assert cue.inner_text() == f"{old} to 4.9"
        assert page.locator("[data-testid=row-delta]").count() == 1  # once
        dur = page.evaluate(
            "(s) => getComputedStyle(document.querySelector(s)).transitionDuration",
            f"#row-{oid} .pl-delta")
        assert (dur == "0s") is reduce  # reduced motion shows it without animation
        _shot(page, f"finished-rescore-{'reduced' if reduce else 'motion'}.png")
        page.wait_for_selector("[data-testid=row-delta]", state="detached")
        assert page.evaluate("window.__deltaHeld") <= 8500  # a few seconds, then it settles
        assert page.locator(f"#row-{oid} [data-fit-score]").inner_text().startswith("4.9")
    finally:
        ctx.close()


def test_a_row_held_for_the_online_ok_says_so_with_a_confirm_link(today_live):
    from kestrel.services.online_consent import APPROVAL_HOLD

    base, browser, ids = today_live
    oid = ids["strong"]
    rh.queue(oid, held=APPROVAL_HOLD)
    ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, color_scheme="light")
    page = ctx.new_page()
    try:
        page.goto(f"{base}/opportunities")
        row = page.locator(f"#row-{oid}")
        row.wait_for()
        wait_for_layout(page)
        assert row.get_by_test_id("row-rescoring").inner_text() == "Waiting for your OK"
        link = row.get_by_test_id("row-confirm")
        assert link.get_attribute("href").startswith(f"/rescore/choose?opp_ids={oid}")
        assert page.evaluate(_NO_OVERLAP) == []
        _shot(page, "held-for-ok.png")
    finally:
        ctx.close()


@pytest.mark.parametrize(("scheme", "width", "tag"), [
    ("light", 1440, "light"), ("dark", 1440, "dark"), ("light", 700, "narrow"),
])
def test_the_today_card_held_for_the_online_ok_does_not_poll_or_pulse(
        today_live, scheme, width, tag):
    from kestrel.services.online_consent import APPROVAL_HOLD

    base, browser, ids = today_live
    oid = ids["strong"]
    rh.queue(oid, held=APPROVAL_HOLD)
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=scheme)
    page = ctx.new_page()
    polls: list[str] = []
    page.on("request", lambda r: polls.append(r.url) if "/today/matches/new" in r.url else None)
    try:
        page.goto(f"{base}/")
        card = page.locator(f'.td-card[data-id="{oid}"]')
        card.wait_for()
        wait_for_layout(page)
        note = card.get_by_test_id("td-rescoring")
        assert "Waiting for your OK" in note.inner_text()
        link = card.get_by_test_id("td-confirm")
        assert link.get_attribute("href").startswith(f"/rescore/choose?opp_ids={oid}")
        # No pulsing dot for a hold, and no 6 second poll: a hold waits for the person.
        assert note.locator(".k-dot--live").count() == 0
        polls.clear()
        page.wait_for_timeout(8500)
        assert polls == [], polls
        assert page.evaluate(_NO_OVERLAP) == []
        _shot(page, f"today-card-held-{tag}.png")
    finally:
        ctx.close()
