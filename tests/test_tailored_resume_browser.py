"""The suggested tailored resume in a real browser (issue #242): the role page after Shortlist
(its status line and the sheet), the online ask-first dialog (the send held until the box is
ticked), and the Tailor page's Suggested lines panel (Edit, Use this line), at 390 and 1280 px in
light and dark, with nothing overlapping, nothing clipped and no sideways scroll. The model is
faked and no request leaves this computer. Screenshots go to KESTREL_SCREENSHOT_DIR when it is
set (the deliverable), else to the test's temporary folder.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from tests import role_seed
from tests.browser import launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

SIZES = [("light", 1280, 900), ("dark", 1280, 900), ("light", 390, 844), ("dark", 390, 844)]
GOOD_LINE = "Rebuilt the model after forecasts missed by a third."

# What the person can see inside `root`: no two text boxes overlap, nothing is clipped, and the
# page has no sideways scroll (the cover letter sheet's check, scoped to one element).
OVERLAP = """(sel) => {
  const root = document.querySelector(sel);
  if (!root) return {bad: ['missing ' + sel], sideways: false};
  const els = [...root.querySelectorAll('h3,p,li,span,a,button,label,b,mark,div,textarea')]
    .filter(e => e.offsetParent !== null && e.getBoundingClientRect().width > 0
      && getComputedStyle(e).display !== 'inline' && getComputedStyle(e).visibility !== 'hidden'
      && [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())
      // The content of a closed <details> is not drawn (only its summary is).
      && !(e.closest('details:not([open])') && !e.closest('summary')));
  const bad = [];
  for (const e of els) {
    const ox = getComputedStyle(e).overflowX;
    if (e.scrollWidth > e.clientWidth + 1 && !['auto', 'scroll'].includes(ox))
      bad.push('clip ' + e.textContent.trim().slice(0, 30));
  }
  const seen = e => {
    const R = e.getBoundingClientRect();
    let left = R.left, top = R.top, right = R.right, bottom = R.bottom;
    for (let p = e.parentElement; p && p !== document.body; p = p.parentElement) {
      const s = getComputedStyle(p);
      if (/(auto|scroll|hidden|clip)/.test(s.overflowX + s.overflowY)) {
        const q = p.getBoundingClientRect();
        left = Math.max(left, q.left); top = Math.max(top, q.top);
        right = Math.min(right, q.right); bottom = Math.min(bottom, q.bottom);
      }
    }
    return right > left && bottom > top ? {left, top, right, bottom} : null;
  };
  const r = els.map(e => [e, seen(e)]).filter(x => x[1]);
  for (let i = 0; i < r.length; i++) for (let j = i + 1; j < r.length; j++) {
    const [a, A] = r[i], [b, B] = r[j];
    if (a.contains(b) || b.contains(a)) continue;
    if (Math.min(A.right, B.right) - Math.max(A.left, B.left) > 2
        && Math.min(A.bottom, B.bottom) - Math.max(A.top, B.top) > 2)
      bad.push(a.textContent.trim().slice(0, 25) + ' <> ' + b.textContent.trim().slice(0, 25));
  }
  return {bad, sideways: document.documentElement.scrollWidth > window.innerWidth + 1};
}"""


def _off_loop(fn):
    """Run `fn` on its own thread: sync Playwright holds an event loop on this one, so a
    database step (asyncio.run) or a TestClient cannot run here."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:
        return pool.submit(fn).result()


def _shots(tmp_path: Path) -> Path:
    out = Path(os.environ.get("KESTREL_SCREENSHOT_DIR") or tmp_path)
    out.mkdir(parents=True, exist_ok=True)
    return out


def _clean(page, sel: str) -> None:
    wait_for_layout(page)
    assert page.evaluate(OVERLAP, sel) == {"bad": [], "sideways": False}


def _fake_model(monkeypatch, sent: list[str]) -> None:
    """Every model call answers from the call's own schema (P18 with a line built only from the
    seeded story's words, P3 with its first choices); each call is recorded."""
    import json

    from kestrel.llm.client import ChatResult, LLMClient
    from tests.test_resume_suggest_specblind import _fill

    async def complete(self, *, tier, messages, schema=None, **kw):
        sent.append(tier)
        props = (schema or {}).get("properties", {})
        if "lines" in props:
            item = props["lines"]["items"]["properties"]
            body = {"lines": [{"story": item["story"]["enum"][0],
                               "section": item["section"]["enum"][0],
                               "sentences": list(item["sentences"]["items"]["enum"]),
                               "text": GOOD_LINE}]}
        else:
            body = _fill(schema or {"type": "object"})
        return ChatResult(content=json.dumps(body), model="fake")

    monkeypatch.setattr(LLMClient, "complete", complete)


def _go_online() -> None:
    from kestrel.config import HostedMode
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Setting

    async def go():
        rows = {
            "llm.hosted_mode.enabled": True,
            "llm.hosted_mode.acknowledged_at": "2026-10-01T00:00:00+00:00",
            "llm.hosted_mode.acknowledged_terms": HostedMode().disclosure_terms(),
            "setup.run_choice": "hosted", "llm.mode": "hosted",
        }
        for tier in ("tier1", "tier2", "tier3", "trigger", "docsel"):
            rows[f"llm.hosted_tiers.{tier}.backend"] = "frontier"
            rows[f"llm.hosted_tiers.{tier}.model"] = "vendor/invented-resume-model"
        async with get_sessionmaker()() as s:
            for key, value in rows.items():
                await s.merge(Setting(key=key, value=value))
            await s.commit()

    _off_loop(lambda: asyncio.run(go()))


@pytest.fixture
def live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = asyncio.run(role_seed.seed_async())
    sent: list[str] = []
    _fake_model(monkeypatch, sent)
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids, sent
        browser.close()


def _page(browser, scheme: str, width: int, height: int):
    ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    return ctx, page, errors


@pytest.mark.parametrize(("scheme", "width", "height"), SIZES)
def test_shortlist_shows_the_drafting_line_and_the_sheet(live, scheme, width, height, tmp_path):
    base, browser, ids, sent = live
    ctx, page, errors = _page(browser, scheme, width, height)
    try:
        page.goto(f"{base}/opportunities/{ids['second']}")
        page.wait_for_selector('[data-testid="add-to-list"]')
        page.locator('[data-testid="add-to-list"]').click()
        page.wait_for_selector('[data-testid="tailored-line"]')
        line = page.locator('[data-testid="tailored-line"]')
        assert "Drafting a tailored resume." in line.inner_text()
        line.scroll_into_view_if_needed()
        _clean(page, "#rl-side")
        line.screenshot(path=str(_shots(tmp_path) / f"role-line-{scheme}-{width}.png"))
        page.screenshot(path=str(_shots(tmp_path) / f"role-shortlisted-{scheme}-{width}.png"))
        # The sheet from More: it watches the queued task; nothing was asked of a model.
        page.locator('[data-testid="more"]').click()
        page.locator('[data-testid="generate-tailored"]').click()
        page.wait_for_selector('#rl-letter.is-open [data-testid="tailored-drafting"]')
        _clean(page, "#rl-letter.is-open")
        page.screenshot(path=str(_shots(tmp_path) / f"role-sheet-{scheme}-{width}.png"))
        assert sent == []
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize(("scheme", "width", "height"), SIZES)
def test_online_the_dialog_lists_what_is_sent_and_holds_until_ticked(
    live, scheme, width, height, tmp_path
):
    base, browser, ids, sent = live
    _go_online()
    ctx, page, errors = _page(browser, scheme, width, height)
    try:
        page.goto(f"{base}/opportunities/{ids['second']}")
        page.locator('[data-testid="add-to-list"]').click()
        page.wait_for_selector('[data-testid="tailored-line-confirm"]')
        assert "Confirm what is sent first." in page.locator(
            '[data-testid="tailored-line"]').inner_text()
        _clean(page, "#rl-side")
        page.locator('[data-testid="tailored-line-confirm"]').click()
        page.wait_for_selector('#rl-letter.is-open [data-testid="tailored-ask"]')
        sheet = page.locator("#rl-letter.is-open")
        text = sheet.inner_text()
        assert "Story sentences" in text and "From the posting" in text
        assert "Rebuilt the model." in text
        wait_for_layout(page)
        page.screenshot(path=str(_shots(tmp_path) / f"role-ask-{scheme}-{width}.png"))
        _clean(page, "#rl-letter.is-open")
        posts: list[str] = []
        page.on("request", lambda rq: posts.append(rq.url) if rq.method == "POST" else None)
        page.locator('[data-testid="tailored-send"]').click()
        page.wait_for_selector("[data-cl-tick].is-on")
        assert posts == [] and sent == []
        _clean(page, "#rl-letter.is-open")
        assert not errors, errors
    finally:
        ctx.close()


def _drafted(ids) -> int:
    """Shortlist the role and run the queued task with the faked model: the render id."""
    from fastapi.testclient import TestClient

    from kestrel.services.resume_suggest import drain, latest_task
    from kestrel.web.app import build_app

    async def run() -> int:
        from kestrel.db.engine import get_sessionmaker

        await drain(get_sessionmaker())
        async with get_sessionmaker()() as s:
            task = await latest_task(s, ids["second"])
            return int(task.payload["render_id"])

    def go() -> int:
        with TestClient(build_app(worker=False)) as c:
            c.post(f"/opportunities/{ids['second']}/role/shortlist",
                   headers={"HX-Request": "true"})
        return asyncio.run(run())

    return _off_loop(go)


@pytest.mark.parametrize(("scheme", "width", "height"), SIZES)
def test_the_tailor_panel_edits_and_uses_a_line(live, scheme, width, height, tmp_path):
    base, browser, ids, sent = live
    render_id = _drafted(ids)
    assert "tier3" in sent
    ctx, page, errors = _page(browser, scheme, width, height)
    try:
        page.goto(f"{base}/renders/{render_id}")
        page.wait_for_selector('[data-testid="tl-story-lines"]')
        panel = page.locator('[data-testid="tl-story-lines"]')
        panel.scroll_into_view_if_needed()
        assert GOOD_LINE in panel.text_content()
        frame_text = page.evaluate(
            "document.querySelector('#tl-frame').contentDocument.body.innerText")
        assert GOOD_LINE not in frame_text  # pending: never in the preview
        _clean(page, "#tl-sug")
        panel.screenshot(path=str(_shots(tmp_path) / f"tailor-panel-{scheme}-{width}.png"))
        page.locator('[data-testid="tl-story-line-edit"]').click()
        page.wait_for_selector("[data-tl-sug-form]:not([hidden])")
        _clean(page, "#tl-sug")
        panel.screenshot(path=str(_shots(tmp_path) / f"tailor-edit-{scheme}-{width}.png"))
        page.locator("[data-tl-sug-cancel]").click()
        page.wait_for_selector("[data-tl-sug-acts]:not([hidden])")
        page.locator('[data-testid="tl-story-line-use"]').click()
        page.wait_for_selector('[data-testid="tl-story-lines-none"]')
        page.wait_for_function(
            "t => document.querySelector('#tl-frame').contentDocument.body.innerText.includes(t)",
            arg=GOOD_LINE)
        _clean(page, "#tl-sug")
        page.locator('[data-testid="tl-story-lines"]').screenshot(
            path=str(_shots(tmp_path) / f"tailor-used-{scheme}-{width}.png"))
        assert not errors, errors
    finally:
        ctx.close()


async def test_the_apps_own_order_of_browsers_starts_one(browser_fallback):
    """The PDF code tries Edge, Chrome, then the bundled Chromium; one of them starts here."""
    from playwright.async_api import async_playwright

    from kestrel.docs import render

    async with async_playwright() as p:
        browser = await render.launch_browser(p)
        assert browser.is_connected()
        await browser.close()
