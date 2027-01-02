"""Interview prep in a real browser (UI overhaul parity check against the locked mockup,
the locked design mockup (kept privately)). Light and dark at 1280 and 1680: no overlap, no
wrapped titles or buttons, no horizontal scroll, on every tab and in the empty state; then the
story sheet, the swap menu and the PDF preview.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. Set KESTREL_PREP_SHOTS to a
directory to also save a screenshot of every state."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

from kestrel import paths
from tests import prep_seed
from tests.browser import (
    LINES_JS,
    TIMER_PROBE_JS,
    _wrap_browser,
    assert_page_remounts_clean,
    default_timeout_ms,
    launch_sync,
    wait_for_layout,
)
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_LINES = LINES_JS
_BOXES = """sel => Array.from(document.querySelectorAll(sel)).filter(e => e.offsetParent !== null)
  .map(e => { const b = e.getBoundingClientRect();
    return {t: (e.textContent || '').trim().slice(0, 30), l: b.left, r: b.right, tp: b.top,
            bt: b.bottom}; })"""
_BG = ("() => getComputedStyle(document.body).backgroundColor.match(/[\\d.]+/g)"
       ".slice(0, 3).map(Number)")
_SHOTS = os.environ.get("KESTREL_PREP_SHOTS")


def _shot(page, name: str) -> None:
    # Not on WebKit: its screenshot injects a style element the page policy refuses (D-TEST-31104).
    if _SHOTS and page.context.browser.browser_type.name != "webkit":
        Path(_SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(_SHOTS) / f"{name}.png"), full_page=True)


def _overlaps(a, b) -> bool:
    return a["l"] < b["r"] - 1 and b["l"] < a["r"] - 1 and a["tp"] < b["bt"] - 1 \
        and b["tp"] < a["bt"] - 1


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = prep_seed.seed(with_pack=True)
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


@pytest.fixture(params=["chromium", "webkit"])
def both_live(request, monkeypatch):
    """`live` on each engine. `live` itself takes no arguments: other files call it directly."""
    if request.param == "webkit":
        if sys.platform == "win32":
            pytest.skip("WebKit is not run on Windows in this file (D-TEST-3327, #355)")
        monkeypatch.setattr(sys.modules[__name__], "launch_sync",
                            lambda p: _wrap_browser(p.webkit.launch()))
    yield from live.__wrapped__()


def _check(page, label: str) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), label
    for sel in (".pp-page h1", ".pp-tabacts .k-btn", ".pp-q__btns .k-btn",
                ".pp-th b"):
        for el in page.query_selector_all(sel):
            if el.is_visible() and sel != ".pp-th b":
                assert page.evaluate(_LINES, el) == 1, (label, sel, el.inner_text()[:40])
    for sel in (".pp-tab, .pp-tabacts .k-btn", ".pp-ready .pp-tile", ".pp-q__btns .k-btn"):
        boxes = page.evaluate(_BOXES, sel)
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                assert not _overlaps(a, b), (label, sel, a["t"], b["t"])


def _check_layout_1280(page, label: str) -> None:
    """The locked mockup's @container rules at 1280: the main column and the side cards stay
    side by side (it stacks only at 1000px of content or less), and the four readiness tiles sit
    in one row on the pack tab."""
    grid = page.query_selector(".pp-grid, .pp-pgrid")
    if grid is not None and grid.is_visible():
        kids = [b for b in page.evaluate(
            """el => Array.from(el.children).filter(c => c.offsetParent !== null)
                 .map(c => { const b = c.getBoundingClientRect(); return {l: b.left, r: b.right,
                   tp: b.top}; })""", grid)]
        assert len(kids) >= 2, label
        assert kids[1]["l"] >= kids[0]["r"] - 1 and abs(kids[1]["tp"] - kids[0]["tp"]) < 40, \
            (label, "main column and side cards stack at 1280", kids)
    tiles = page.evaluate(_BOXES, ".pp-ready .pp-tile")
    if tiles:
        assert len(tiles) == 4 and len({round(t["tp"]) for t in tiles}) == 1, \
            (label, "the four tiles are not in one row", tiles)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
def test_every_tab_fits_in_both_themes_and_widths(live, theme, width):
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.add_init_script(f"try{{localStorage.setItem('kestrel-theme','{theme}')}}catch(e){{}}")
    for tab in ("pack", "practice", "bank"):
        page.goto(f"{base}/prep/{opp}?tab={tab}")
        page.wait_for_selector("#pp-layout")
        # The theme really applied: the page background is light or dark, so a wrong storage
        # key can never turn the dark runs into light ones again.
        assert page.evaluate("document.documentElement.getAttribute('data-theme')") == theme
        r, g, b = page.evaluate(_BG)
        assert ((r + g + b) / 3 > 128) == (theme == "light"), (theme, (r, g, b))
        if width == 1280:
            _check_layout_1280(page, f"{tab} {theme}")
        _check(page, f"{tab} {theme} {width}")
        _shot(page, f"{tab}-{theme}-{width}")
    page.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
def test_keep_separate_and_undo_restore_the_proposal_in_place(live, theme, width):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Story

    async def proposal():
        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine)() as session:
            session.add(Story(title="Undo this proposal", is_canonical=True))
            await session.commit()
        await engine.dispose()

    base, browser, _ = live
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, proposal()).result()
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem('kestrel-theme','{theme}')")
    page.goto(base + "/stories")
    page.wait_for_selector('[data-testid="pp-proposal"]')
    _check(page, f"before {theme} {width}")
    page.click('[data-testid="dismiss-story"]')
    page.wait_for_selector('[data-testid="pp-proposal"]', state="hidden")
    page.click(".k-toast__undo")
    page.wait_for_selector('[data-testid="pp-proposal"]')
    assert "Undo this proposal" in page.inner_text('[data-testid="pp-proposal"]')
    assert "tab=bank" not in page.url
    _check(page, f"restored {theme} {width}")
    page.close()


def test_the_sheet_the_swap_menu_and_the_preview_open_centered(live):
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/prep/{opp}")
    page.wait_for_selector("#pp-layout")
    page.click("[data-pp-open]")  # a story opens to its words
    assert page.is_visible(".pp-star")
    page.click('[data-testid="pp-swap"]')
    assert page.is_visible(".pp-menuwrap .pp-menu")
    page.keyboard.press("Escape")
    page.click('[data-testid="pp-have-story"]')
    page.wait_for_selector("#pp-story-sheet.is-open")
    # Measured once its opening motion is over. wait_for_layout flushes style first, so a
    # transition that has not started yet (a loaded machine) is not mistaken for a finished one.
    wait_for_layout(page)
    box = page.eval_on_selector("#pp-story-sheet", "e => e.getBoundingClientRect().toJSON()")
    assert abs((box["top"] + box["bottom"]) / 2 - 450) < 12  # vertically centered
    _shot(page, "sheet")
    page.fill('textarea[name="situation"]', "A short situation.")
    page.click('[data-testid="pp-sheet-save"]')
    page.wait_for_selector("#pp-story-sheet", state="hidden")
    assert "4/5" in page.inner_text("#pp-ready")
    page.click('[data-testid="pp-pdf"]')
    page.wait_for_selector("#pp-preview.is-open")
    wait_for_layout(page)
    widths = page.eval_on_selector_all(
        ".pp-sheet-wrap", "els => els.map(e => Math.round(e.getBoundingClientRect().width))")
    assert widths and all(w < 816 for w in widths)  # scaled to fit, never reflowed
    _shot(page, "preview")
    page.close()


def test_a_long_story_keeps_its_buttons_inside_a_short_window(live):
    """#98: the form around the sheet's head, body and foot pushed Save story off the window."""
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    page = browser.new_page(viewport={"width": 1280, "height": 600})
    page.goto(f"{base}/prep/{opp}")
    page.wait_for_selector("#pp-layout")
    page.click('[data-testid="pp-have-story"]')
    page.wait_for_selector("#pp-story-sheet.is-open")
    long = "A long sentence about what happened at the sites. " * 30
    for name in ("situation", "action", "result"):
        page.fill(f'textarea[name="{name}"]', long)
    wait_for_layout(page)
    for tid in ("pp-sheet-save", "pp-sheet-cancel"):
        b = page.eval_on_selector(
            f'[data-testid="{tid}"]', "e => e.getBoundingClientRect().toJSON()")
        assert 0 <= b["top"] and b["bottom"] <= 600, (tid, b)
    assert page.eval_on_selector(
        "#pp-story-sheet .k-modal__body", "e => e.scrollHeight > e.clientHeight")
    page.close()


def test_the_practice_tab_keeps_its_place_when_a_mode_is_picked(live):
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/prep/{opp}?tab=practice")
    page.click('[data-testid="pp-mode-technical_leadership"]')
    assert page.input_value("#pp-mode") == "technical_leadership"
    page.close()


def test_a_failed_practice_answer_is_still_in_the_box(both_live, monkeypatch):
    """D-UI-39961: the reason is shown, the text stays, and a reload keeps it."""
    async def boom(*_a, **_k):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("kestrel.web.pages.mock.submit_answer", boom)
    base, browser, ids = both_live
    opp = ids["Larkspur Logistics"]["opp"]
    typed = "I moved the late orders first.\nThen the rule held for a year."
    for theme, width in (("light", 1280), ("dark", 1280), ("light", 390), ("dark", 390)):
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.add_init_script(f"try{{localStorage.setItem('kestrel-theme','{theme}')}}catch(e){{}}")
        page.goto(f"{base}/prep/{opp}?tab=practice")
        page.wait_for_selector("#pp-layout")
        if page.query_selector('[data-testid="pp-begin"]'):
            page.click('[data-testid="pp-begin"]')
        page.wait_for_selector("#pp-ans")
        page.fill("#pp-ans", typed)
        page.click('[data-testid="pp-send"]')
        page.wait_for_selector('[data-testid="pp-error"]')
        assert page.input_value("#pp-ans") == typed
        assert page.inner_text("#pp-wc") == "13 words"
        wait_for_layout(page)
        _check(page, f"failed answer {theme} {width}")
        _shot(page, f"failed-answer-{browser.browser_type.name}-{theme}-{width}")
        page.reload()
        page.wait_for_selector("#pp-ans")
        assert page.input_value("#pp-ans") == typed
        page.close()


def test_ending_the_session_keeps_the_answer_that_got_no_feedback(both_live, monkeypatch):
    """D-UI-39961: what is in the box when the session ends is in its review."""
    from tests.test_prep_screen import _fake_submit

    async def boom(*_a, **_k):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("kestrel.web.pages.mock.submit_answer", _fake_submit)
    base, browser, ids = both_live
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/prep/{ids['Larkspur Logistics']['opp']}?tab=practice")
    page.click('[data-testid="pp-begin"]')
    page.wait_for_selector("#pp-ans")
    page.fill("#pp-ans", "The first answer.")
    page.click('[data-testid="pp-send"]')
    page.click('[data-testid="pp-next"]')
    assert page.input_value("#pp-ans") == ""
    monkeypatch.setattr("kestrel.web.pages.mock.submit_answer", boom)
    page.fill("#pp-ans", "I cut the queue in half.")
    page.click('[data-testid="pp-send"]')
    page.wait_for_selector('[data-testid="pp-error"]')
    page.fill("#pp-ans", "I cut the queue by a third.")
    page.click('[data-testid="pp-end"]')
    page.click('[data-testid="pp-review"]')
    page.wait_for_selector('[data-testid="pp-kept"]')
    assert page.inner_text('[data-testid="pp-kept"]') == "I cut the queue by a third."
    for theme, width in (("light", 1280), ("dark", 1280), ("light", 390), ("dark", 390)):
        page.set_viewport_size({"width": width, "height": 900})
        page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
        wait_for_layout(page)
        _check(page, f"kept answer {theme} {width}")
        _shot(page, f"kept-answer-{theme}-{width}")
    page.close()


def test_a_skipped_question_keeps_the_text_typed_for_it(both_live, monkeypatch):
    """D-UI-39964: the box is empty for the new question, and the text is under the skipped one,
    in the session and in its review."""
    from tests.test_prep_screen import _fake_submit

    monkeypatch.setattr("kestrel.web.pages.mock.submit_answer", _fake_submit)
    base, browser, ids = both_live
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/prep/{ids['Larkspur Logistics']['opp']}?tab=practice")
    page.click('[data-testid="pp-begin"]')
    page.wait_for_selector("#pp-ans")
    skipped = page.inner_text(".pp-qtext")
    page.fill("#pp-ans", "I cut the queue in half.")
    page.click('[data-testid="pp-skip"]')
    page.wait_for_function("q => document.querySelector('.pp-qtext').innerText !== q", arg=skipped)
    assert page.input_value("#pp-ans") == ""
    assert page.inner_text('[data-testid="pp-kept"]') == "I cut the queue in half."
    page.fill("#pp-ans", "The next answer.")
    page.click('[data-testid="pp-send"]')
    page.wait_for_selector('[data-testid="pp-feedback"]')
    page.click('[data-testid="pp-end"]')
    page.click('[data-testid="pp-review"]')
    page.wait_for_selector('[data-testid="pp-kept"]')
    bubbles = page.locator("#pp-chat .pp-bub").all_inner_texts()
    assert skipped in bubbles[0] and bubbles[1] == "I cut the queue in half."
    assert bubbles[3] == "The next answer."
    assert page.locator("text=You skipped this question.").count() == 1
    for theme, width in (("light", 1280), ("dark", 1280), ("light", 390), ("dark", 390)):
        page.set_viewport_size({"width": width, "height": 900})
        page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
        wait_for_layout(page)
        _check(page, f"skipped answer {theme} {width}")
        _shot(page, f"skipped-answer-{theme}-{width}")
    page.close()


def test_text_changed_while_the_answer_is_judged_is_in_the_review(both_live, monkeypatch):
    """D-UI-39964: End session while the model works, with other text in the box by then."""
    from tests.test_interview_mock import _CapturingClient

    go = threading.Event()
    go.set()

    class Slow(_CapturingClient):
        def __init__(self, *_a, **_k):
            super().__init__()

        async def complete(self, **kw):
            await asyncio.to_thread(go.wait, 30)
            return await super().complete(**kw)

    def answers() -> int:
        with closing(sqlite3.connect(paths.db_path(), timeout=5)) as con:
            return con.execute("select question_count from mock_session").fetchone()[0]

    monkeypatch.setattr("kestrel.llm.client.LLMClient", Slow)
    base, browser, ids = both_live
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base}/prep/{ids['Larkspur Logistics']['opp']}?tab=practice")
        page.click('[data-testid="pp-begin"]')
        page.fill("#pp-ans", "The first answer.")
        page.click('[data-testid="pp-send"]')
        page.wait_for_selector('[data-testid="pp-feedback"]')
        page.reload()  # the box and End session together
        go.clear()
        page.fill("#pp-ans", "I cut the queue in half.")
        page.click('[data-testid="pp-send"]')
        page.wait_for_selector('[data-testid="pp-send"][disabled]')
        page.fill("#pp-ans", "I cut the queue in half, and it stayed there for a year.")
        page.click('[data-testid="pp-end"]')
        page.wait_for_selector('[data-testid="pp-start"]')
        go.set()
        for _ in range(100):
            if answers() == 2:
                break
            page.wait_for_timeout(100)
        assert answers() == 2
        page.click('[data-testid="pp-review"]')
        page.wait_for_selector('[data-testid="pp-kept"]')
        bubbles = page.locator("#pp-chat .pp-bub--a").all_inner_texts()
        assert bubbles == ["The first answer.", "I cut the queue in half.",
                           "I cut the queue in half, and it stayed there for a year."]
        assert page.locator("text=This answer got no feedback.").count() == 1
        for theme, width in (("light", 1280), ("dark", 1280), ("light", 390), ("dark", 390)):
            page.set_viewport_size({"width": width, "height": 900})
            page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
            wait_for_layout(page)
            _check(page, f"changed answer {theme} {width}")
            _shot(page, f"changed-answer-{theme}-{width}")
    finally:
        go.set()
        page.close()


def test_skip_waits_while_the_answer_is_judged(both_live, monkeypatch):
    """D-UI-39964: Skip and a second press are off until the feedback is there; End is not."""
    from tests.test_prep_screen import _fake_submit

    go = threading.Event()

    async def slow(*a, **k):
        await asyncio.to_thread(go.wait, 30)
        return await _fake_submit(*a, **k)

    monkeypatch.setattr("kestrel.web.pages.mock.submit_answer", slow)
    base, browser, ids = both_live
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        page.goto(f"{base}/prep/{ids['Larkspur Logistics']['opp']}?tab=practice")
        page.click('[data-testid="pp-begin"]')
        page.wait_for_selector("#pp-ans")
        assert page.is_enabled('[data-testid="pp-skip"]')
        page.fill("#pp-ans", "I cut the queue in half.")
        page.click('[data-testid="pp-send"]')
        page.wait_for_selector('[data-testid="pp-send"][disabled]')
        assert page.is_disabled('[data-testid="pp-skip"]')
        assert page.input_value("#pp-ans") == "I cut the queue in half."
        go.set()
        page.wait_for_selector('[data-testid="pp-feedback"]')
        page.click('[data-testid="pp-next"]')
        assert page.is_enabled('[data-testid="pp-skip"]')
        assert page.input_value("#pp-ans") == ""
    finally:
        go.set()
        page.close()


def test_a_sheet_opened_during_the_page_arrival_opens_in_the_window(live):
    """2026-10-29: a section still playing its staggered arrival (a transform) became the
    containing block of the fixed sheet inside it, which opened below the window. Opening an
    overlay now finishes those arrivals first."""
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.goto(f"{base}/prep/{opp}")
    page.wait_for_selector("#pp-layout")
    page.click('[data-testid="pp-have-story"]')  # straight away, during the arrival
    page.wait_for_selector("#pp-story-sheet.is-open")
    top = page.eval_on_selector("#pp-story-sheet", "e => e.getBoundingClientRect().top")
    assert 0 <= top < 900, top
    page.close()


def test_the_page_mounts_unmounts_and_mounts_again_with_one_set_of_everything(live):
    """The page lifecycle (D-UI-210): Prep unmounted and mounted again in place starts exactly
    what it started on the document load and leaves no timer running in between. After it, one
    click on a story chip opens the story and leaves it open (a doubled listener opens and shuts
    it in the same click), a sheet's scale timers run and stop with the page, and an unmounted
    page no longer answers the chip."""
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(TIMER_PROBE_JS)
    try:
        page.goto(f"{base}/prep/{opp}")
        page.wait_for_selector("#pp-layout")
        wait_for_layout(page)
        first = assert_page_remounts_clean(page, "prep", "prep.js", settle_ms=600)
        assert first["timers"] == 0 and first["observers"] == 0, first
        page.click("[data-pp-open]")
        assert page.is_visible(".pp-star")
        page.click("[data-pp-open]")
        assert page.is_hidden(".pp-star")
        page.click('[data-testid="pp-swap"]')
        assert page.is_visible(".pp-menuwrap .pp-menu")
        page.keyboard.press("Escape")
        assert page.is_hidden(".pp-menuwrap .pp-menu")
        # A sheet opens through the swap handler, whose scale timers belong to the page.
        page.click('[data-testid="pp-have-story"]')
        page.wait_for_selector("#pp-story-sheet.is-open")
        page.keyboard.press("Escape")
        page.wait_for_selector("#pp-story-sheet", state="hidden")
        wait_for_layout(page)  # settled, not slept
        # The swap handler's last rescale (one-shot, 420 ms after the sheet settled) can still be
        # due when a fast close settles first; wait for the page's own timers to run out, bounded,
        # so a timer that never ends (an interval, a re-arming chain) still fails here.
        page.wait_for_function("KUI.page._stats().timers === 0")
        assert page.evaluate("KUI.page._stats().timers") == 0
        page.evaluate("KUI.page.unmount()")
        page.click("[data-pp-open]")
        assert page.is_hidden(".pp-star")
        assert errors == []
    finally:
        ctx.close()


# ---- #125: a tab change leaves the tab row alone, and the story bank poll is quiet -----------
_TAB_PROBE = """() => {
  const row = document.querySelector('[data-testid="pp-tabs"]');
  window.__row = row;
  window.__tabEls = Array.from(row.querySelectorAll('.pp-tab'));
  window.__rowMutations = 0;
  new MutationObserver(list => {
    for (const m of list) if (m.type === 'childList') window.__rowMutations += 1;
  }).observe(row, {childList: true, subtree: true});
  window.__cap = null;
  const names = el => el.getAnimations()
    .map(a => a.animationName || ('transition:' + a.transitionProperty));
  document.addEventListener('htmx:afterSwap', e => {
    if (!e.detail.target || e.detail.target.id !== 'pp-tabbody') return;
    setTimeout(() => {   // one tick after the swap: the animations it started are running
      const help = Array.from(document.querySelectorAll('.k-help-col > *'));
      window.__cap = {
        pane: names(document.querySelector('#pp-pane')),
        tiles: Array.from(document.querySelectorAll('.pp-ready')).map(names),
        help: help.map(el => ({names: names(el),
          delay: el.getAnimations().length
            ? el.getAnimations()[0].effect.getTiming().delay : null})),
        bar: names(document.querySelector('.k-tabink')),
        rowAnimations: row.getAnimations({subtree: true}).filter(a => a.animationName).length,
      };
    }, 0);
  });
}"""
_SAME_ROW = """() => ({same: window.__row === document.querySelector('[data-testid="pp-tabs"]')
    && window.__row.isConnected,
  tabs: window.__tabEls.every(a => a.isConnected && a.parentElement.closest('.pp-tabs')),
  mutations: window.__rowMutations,
  on: Array.from(document.querySelectorAll('.pp-tab.is-on')).map(a => a.dataset.testid),
  selected: Array.from(document.querySelectorAll('.pp-tab[aria-selected=true]'))
    .map(a => a.dataset.testid)})"""


def _switch(page, tab: str) -> dict:
    page.evaluate("window.__cap = null")
    page.click(f'[data-testid="pp-tab-{tab}"]')
    page.wait_for_selector(f'#pp-layout[data-tab="{tab}"]')
    page.wait_for_function("window.__cap !== null")
    return page.evaluate("window.__cap")


def test_a_tab_change_leaves_the_tab_row_in_place_and_eases_in_the_pane_and_help(live):
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/prep/{opp}?tab=pack")
        page.wait_for_selector("#pp-layout")
        wait_for_layout(page)
        page.evaluate(_TAB_PROBE)
        for tab in ("practice", "bank", "pack"):
            cap = _switch(page, tab)
            got = page.evaluate(_SAME_ROW)
            # The tab row is the very same element, with no child added or removed.
            assert got["same"] and got["tabs"] and got["mutations"] == 0, (tab, got)
            assert got["on"] == [f"pp-tab-{tab}"] == got["selected"], (tab, got)
            # The pane eases in, the help cards arrive one after another, nothing else moves.
            assert "k-inUp" in cap["pane"], (tab, cap)
            delays = [h["delay"] for h in cap["help"]]
            assert len(delays) >= 3 and all(d is not None for d in delays), (tab, cap)
            assert delays[0] < delays[1] < delays[2], (tab, delays)
            assert all("k-inUp" in h["names"] for h in cap["help"]), (tab, cap)
            assert cap["rowAnimations"] == 0, (tab, cap)  # no entrance replay on the tab row
            # the ink bar slides to the new tab by a transition on its own box
            assert any(n.startswith("transition:") for n in cap["bar"]), (tab, cap)
            tiles_fade = any("k-inFade" in t for t in cap["tiles"])
            assert tiles_fade == (tab == "pack"), (tab, cap)  # the tiles exist on the pack only
        # once its slide has finished the bar sits under the active tab
        page.wait_for_function("""() => { const b = document.querySelector('.k-tabink');
          const on = document.querySelector('.pp-tab.is-on');
          return b.getAnimations().length === 0 && Math.abs(b.offsetLeft - on.offsetLeft) < 1
            && Math.abs(b.offsetWidth - on.offsetWidth) < 1; }""")
        assert not errors, errors
    finally:
        ctx.close()


def test_reduced_motion_turns_the_tab_change_motion_off_and_the_row_still_stays(live):
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    page = ctx.new_page()
    try:
        page.goto(f"{base}/prep/{opp}?tab=pack")
        page.wait_for_selector("#pp-layout")
        wait_for_layout(page)
        page.evaluate(_TAB_PROBE)
        cap = _switch(page, "practice")
        assert cap["pane"] == [] and all(h["names"] == [] for h in cap["help"]), cap
        assert cap["bar"] == [], cap  # no slide either
        got = page.evaluate(_SAME_ROW)
        assert got["same"] and got["on"] == ["pp-tab-practice"], got
    finally:
        ctx.close()


def _insert_building_task(opp_db) -> None:
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(str(opp_db))) as con:
        con.execute(
            "INSERT INTO task (type, payload, status, priority, attempts, max_attempts, "
            "created_at, updated_at) VALUES ('build_stories', '{}', 'pending', 0, 0, 3, "
            "'2026-11-05T00:00:00+00:00', '2026-11-05T00:00:00+00:00')")
        con.commit()


def _add_story(title: str) -> None:
    import sqlite3
    from contextlib import closing

    from kestrel import paths

    with closing(sqlite3.connect(str(paths.db_path()))) as con:
        cols = [r[1] for r in con.execute("PRAGMA table_info(story)")]
        row = con.execute("SELECT * FROM story WHERE is_canonical = 1 LIMIT 1").fetchone()
        values = dict(zip(cols, row, strict=True))
        values.pop("id")
        values["title"] = title
        names = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        con.execute(f"INSERT INTO story ({names}) VALUES ({marks})", list(values.values()))
        con.commit()


def test_the_story_bank_poll_changes_nothing_when_nothing_changed(live):
    """While a build runs the bank asks every 5 s. A poll with nothing new is answered 204: no
    swap, the same elements, the same open details; a new story is then swapped in once."""
    from kestrel import paths

    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    _insert_building_task(paths.db_path())
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/prep/{opp}?tab=bank")
        page.wait_for_selector('[data-testid="pp-bank"]')
        wait_for_layout(page)
        page.evaluate("""() => { window.__bank = document.querySelector('[data-testid="pp-bank"]');
          window.__layout = document.querySelector('#pp-layout');
          window.__swaps = 0;
          document.addEventListener('htmx:afterSwap', e => {
            const t = e.detail.target;
            if (t && t.id === 'pp-tabbody') window.__swaps += 1; }); }""")
        with page.expect_response(lambda r: "tab=bank&version=" in r.url,
                                  timeout=default_timeout_ms()) as one:
            pass
        assert one.value.status == 204
        with page.expect_response(lambda r: "tab=bank&version=" in r.url,
                                  timeout=default_timeout_ms()) as two:
            pass
        assert two.value.status == 204
        got = page.evaluate("""() => ({swaps: window.__swaps,
          sameBank: window.__bank === document.querySelector('[data-testid="pp-bank"]'),
          sameLayout: window.__layout === document.querySelector('#pp-layout')})""")
        assert got == {"swaps": 0, "sameBank": True, "sameLayout": True}, got
        # Something new arrives: the next poll swaps it in, exactly once.
        _add_story("A story that arrived during the build")
        page.wait_for_function(
            "document.body.innerText.includes('A story that arrived during the build')",
            timeout=default_timeout_ms())
        assert page.evaluate("window.__swaps") == 1
        with page.expect_response(lambda r: "tab=bank&version=" in r.url,
                                  timeout=default_timeout_ms()) as three:
            pass
        assert three.value.status == 204
        assert page.evaluate("window.__swaps") == 1
        assert not errors, errors
    finally:
        ctx.close()


# The nearest ancestor that is a size container is the box the story list's @container rule asks
# about; its content width is what the 760 px breakpoint is compared with.
_SLIST = """() => {
  const l = document.querySelector('.pp-slist');
  let c = l.parentElement;
  while (c && getComputedStyle(c).containerType === 'normal') c = c.parentElement;
  const cs = getComputedStyle(c);
  const room = c.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
  const cards = Array.from(l.children).filter(e => e.offsetParent !== null)
    .map(e => Math.round(e.getBoundingClientRect().left));
  return {room, tracks: getComputedStyle(l).gridTemplateColumns.split(' ').length,
          lefts: new Set(cards).size, cards: cards.length}; }"""


@pytest.mark.parametrize("width", [390, 800, 1000, 1100, 1280, 1680])
def test_the_story_list_is_one_column_where_its_container_is_760_or_less(live, width):
    base, browser, ids = live
    opp = ids["Larkspur Logistics"]["opp"]
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.goto(f"{base}/prep/{opp}?tab=bank")
    page.wait_for_selector(".pp-slist")
    wait_for_layout(page)
    got = page.evaluate(_SLIST)
    assert got["cards"] >= 2, got
    narrow = got["room"] <= 760
    assert got["tracks"] == (1 if narrow else 2), (width, got)
    assert got["lefts"] == (1 if narrow else 2), (width, got)
    page.close()
