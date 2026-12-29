"""D-UI-240 in a real browser, for the four ask-first dialogs that moved to the shared "Tick the
box to send" hint without a browser test of their own: Score again, Run now, Models (change a
step's model) and Model check (Advanced).

For each one, the same four facts:
1. pressed unticked, the button sends nothing (no request is made),
2. "Tick the box to send" shows and focus moves to the box,
3. ticking the box and pressing again goes (the request is made),
4. the hint leaves by fading (opacity passes through values between 1 and 0 on animation
   frames, never a snap), and with the OS "reduce motion" setting it hides at once.

Invariant: nothing is sent to an online model without the ticked box. The model list and the
provider are invented; nothing reaches the network.

Set KESTREL_LIVE_BROWSER=1 to run (CI gate: scripts/check.py, tests/browser_map.toml)."""

from __future__ import annotations

import asyncio
import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

MODEL = "vendor/contract-model"
HINT_TEXT = "Tick the box to send"

# Samples the hint on every animation frame from now on: opacity, visibility, and the time.
# The next frame, plus one frame of slack. Counted in frames, never milliseconds (D-PROC-22,
# D-TEST-810).
HIDE_AT_ONCE_FRAMES = 2

TRACE_JS = """(sel) => {
  const el = document.querySelector(sel);
  window.__trace = [];
  window.__changeAt = null;
  // A slow computer can paint no frame inside the .3 s fade. The moment the hint loses is-on, its
  // fade is paused, read part way through, and let run.
  window.__fade = [];
  window.__faded = 0;  // seconds the fade had played when it reached its own end
  el.addEventListener('transitionend', e => {
    if (e.target === el && e.propertyName === 'opacity') window.__faded = e.elapsedTime; });
  new MutationObserver((_, seen) => {
    if (el.classList.contains('is-on')) return;
    getComputedStyle(el).opacity;  // the style update that starts the transition
    for (const a of el.getAnimations().filter(a => a.transitionProperty === 'opacity')) {
      const t = a.effect.getComputedTiming();
      a.pause();
      for (const f of [0.1, 0.25, 0.5]) {
        a.currentTime = t.duration * f;
        window.__fade.push({o: parseFloat(getComputedStyle(el).opacity), ms: t.delay + t.duration});
      }
      a.currentTime = 0;
      a.play();
    }
    seen.disconnect();
  }).observe(el, {attributes: true, attributeFilter: ['class']});
  // D-TEST-810: stamp the moment the tick reaches the page, so a test counts frames after it
  // and never reads wall-clock time that a busy machine stretches.
  document.addEventListener('change', () => {
    if (window.__changeAt === null) window.__changeAt = performance.now();
  }, {capture: true, once: true});
  const t0 = performance.now();
  const tick = () => {
    const cs = getComputedStyle(el);
    const now = performance.now();
    window.__trace.push({t: now - t0, o: parseFloat(cs.opacity), v: cs.visibility,
                         a: window.__changeAt !== null && now >= window.__changeAt});
    // D-TEST-812: stop 1200 ms after the tick, with a 10 s backstop; a fixed 900 ms from the start
    // ended before a delayed click landed.
    const after = window.__changeAt !== null ? now - window.__changeAt : 0;
    const live = now - t0 < 10000 && (window.__changeAt === null || after < 1200);
    if (live) requestAnimationFrame(tick);
    else window.__traceDone = true;
  };
  window.__traceDone = false;
  requestAnimationFrame(tick);
}"""


@pytest.fixture
def live(request, monkeypatch):
    """A server on the test's own data directory with Hosted mode accepted and a provider key,
    an invented model list, and a browser. Roles, a search and a stored check are seeded."""
    from playwright.sync_api import sync_playwright
    from sqlalchemy import select

    from kestrel.config import HostedMode
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Setting, Source
    from kestrel.llm import providers as prov
    from kestrel.llm.profiles import Hardware
    from kestrel.services import hosted_balance as hb
    from kestrel.services import hosted_models as hm
    from kestrel.services import setup_state as ss
    from kestrel.web.pages import rescore
    from kestrel.web.serve import running_server
    from tests import role_seed

    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")

    async def fake_models(name, backend, *, refresh=False):
        return [
            prov.ModelInfo(
                id=MODEL,
                name="Contract model",
                context_length=128000,
                structured_outputs=True,
                json_mode="schema",
            )
        ]

    monkeypatch.setattr(hm, "fetch_models", fake_models)

    async def no_balance(backend):  # the dialog's balance line would call the provider
        return hb.Reading(False)

    monkeypatch.setattr(hb, "_fetch", no_balance)
    monkeypatch.setattr(rescore, "_local_models", lambda settings: (["local-one:latest"], None))
    monkeypatch.setattr(
        ss,
        "detected_hardware",
        lambda: Hardware(os="windows", gpu_vendor="nvidia", vram_gb=12.0, ram_gb=32.0),
    )
    monkeypatch.setattr(
        ss, "probe_ollama", lambda settings, fresh=False: ("0.5.0", ["local-one:latest"])
    )

    async def seed() -> dict[str, int]:
        ids = await role_seed.seed_async()
        async with get_sessionmaker()() as s:
            rows = {
                "llm.hosted_mode.enabled": True,
                "llm.hosted_mode.acknowledged_at": "2026-10-15T00:00:00Z",
                "llm.hosted_mode.acknowledged_terms": HostedMode().disclosure_terms(),
            }
            for key, value in rows.items():
                await s.merge(Setting(key=key, value=value))
            source = (
                (await s.execute(select(Source).limit(1)))
                .scalars()
                .first()
            )
            await s.commit()
            ids["source"] = source.id
        return ids

    ids = asyncio.run(seed())
    with running_server(worker=False) as base, sync_playwright() as p:
        if getattr(request, "param", "chromium") == "webkit":
            from playwright.sync_api import Error

            try:
                browser = _wrap_browser(p.webkit.launch())
            except Error as exc:  # not installed: say so, never pass silently
                pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
        else:
            browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


def _steps_online(*tiers: str) -> None:
    """Point these steps at an online model, as the saved settings would. In a thread of its
    own: Playwright's sync API owns this one's event loop."""
    from concurrent.futures import ThreadPoolExecutor

    from kestrel.db.engine import forget_engine, get_sessionmaker
    from kestrel.db.models import Setting

    async def go() -> None:
        async with get_sessionmaker()() as s:
            for tier in tiers:
                await s.merge(Setting(key=f"llm.tiers.{tier}.backend", value="frontier"))
                await s.merge(Setting(key=f"llm.tiers.{tier}.model", value="vendor/usual-model"))
            await s.commit()
        forget_engine()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(lambda: asyncio.run(go())).result()


def _open(live, path: str, *, reduced: bool = False, width: int = 1280):
    base, browser, ids = live
    ctx = browser.new_context(
        viewport={"width": width, "height": 1100},
        color_scheme="light",
        reduced_motion="reduce" if reduced else "no-preference",
    )
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    page.goto(base + path.format(**ids))
    wait_for_layout(page)
    return ctx, page, errors, posts


def _unticked_press(page, send, box, hint, posts):
    """Facts 1 and 2: nothing is sent, the hint shows, focus is on the box."""
    from playwright.sync_api import expect

    before = len(posts)
    expect(send).to_be_enabled()
    assert float(send.evaluate("el => getComputedStyle(el).opacity")) == 1.0
    send.click()
    wait_for_layout(page)  # settled, not slept: the hint fades in
    assert len(posts) == before, f"an unticked press sent a request: {posts[before:]}"
    expect(hint).to_be_visible()
    assert hint.inner_text().strip() == HINT_TEXT
    assert box.evaluate("el => el === document.activeElement"), "focus did not move to the box"


def _tick_and_trace(page, box, hint_selector):
    """Fact 4: tick the box while sampling the hint on every frame; the samples."""
    page.evaluate(TRACE_JS, hint_selector)
    box.check()
    page.wait_for_function("window.__traceDone === true")
    return page.evaluate("window.__trace")


_HIDDEN_JS = """sel => { const el = document.querySelector(sel);
  return getComputedStyle(el).visibility === 'hidden' && !el.getAnimations().length
    && {o: parseFloat(getComputedStyle(el).opacity), v: 'hidden'}; }"""


def _tick_and_fade(page, box, hint_selector) -> None:
    """The hint left by fading: part way through it is between the ends, and it ends hidden."""
    trace = _tick_and_trace(page, box, hint_selector)
    # The trace stops by the clock, so on a slow computer before the fade ends: read the end too.
    trace.append(page.wait_for_function(_HIDDEN_JS, arg=hint_selector).json_value())
    # Two frames, so an end event of the frame that hid the hint has been delivered.
    faded = page.evaluate("""() => new Promise(done => requestAnimationFrame(
        () => requestAnimationFrame(() => done(window.__faded))))""")
    assert faded >= 0.1, f"the fade never played to its end, or lasted under .1 s: {faded}"
    _fades(trace, page.evaluate("window.__fade"))


def _fades(trace, fade) -> None:
    ops = [round(s["o"], 3) for s in trace]
    assert ops[-1] == 0 and trace[-1]["v"] == "hidden", ops[-5:]
    assert any(0.05 < s["o"] < 0.95 for s in fade), f"the hint snapped away: {fade}, {ops[:40]}"
    assert max(s["ms"] for s in fade) <= 1200, f"the fade takes too long: {fade}"
    assert ops == sorted(ops, reverse=True) or max(ops) > 0.5, ops[:40]


def _hides_at_once(trace) -> int:
    """With reduce motion the hint hides on the next frame, with no frame in between."""
    ops = [round(s["o"], 3) for s in trace]
    assert ops[-1] == 0, ops
    assert not any(0.02 < o < 0.98 for o in ops), f"reduce motion still animated: {ops[:40]}"
    first_hidden = next((i for i, o in enumerate(ops) if o == 0), None)
    assert first_hidden is not None, f"the hint never hid: {ops[-5:]}"
    assert trace[first_hidden]["a"], f"the hint was hidden before the tick: {trace[first_hidden]}"
    first_after = next((i for i, s in enumerate(trace) if s["a"]), None)
    assert first_after is not None, "the tick never reached the page during the trace"
    frames = first_hidden - first_after
    assert frames <= HIDE_AT_ONCE_FRAMES, (
        f"hidden {frames} frames after the tick, more than {HIDE_AT_ONCE_FRAMES}: "
        f"{trace[first_after:first_hidden + 1]}"
    )
    return frames


def _frames(opacities, tick_at, step_ms=16.0):
    """A synthetic trace: one sample per frame, `a` true from frame `tick_at` on."""
    return [
        {"t": i * step_ms, "o": o, "v": "hidden" if o == 0 else "visible", "a": i >= tick_at}
        for i, o in enumerate(opacities)
    ]


def test_hides_at_once_counts_frames_after_the_tick_not_milliseconds():
    # A busy machine: the tick lands 300 ms in and the hint is gone on the next frame. A
    # wall-clock limit failed this (D-TEST-810); the frame count passes it.
    assert _hides_at_once(_frames([1.0] * 19 + [0.0, 0.0], tick_at=19, step_ms=16.0)) == 0
    # Slow frames do not matter either: the same shape at 100 ms a frame.
    assert _hides_at_once(_frames([1.0] * 5 + [0.0, 0.0], tick_at=5, step_ms=100.0)) == 0


def test_hides_at_once_fails_when_the_hint_lingers_without_a_fade():
    # Reduce motion broken another way: no half-faded frame, but the hint stays up for ten
    # frames after the tick. The bound must catch it.
    with pytest.raises(AssertionError, match="frames after the tick"):
        _hides_at_once(_frames([1.0] * 3 + [1.0] * 10 + [0.0], tick_at=3))


# ------------------------------------------------------------------------------ Score again
SCORE_AGAIN = "/rescore/choose?opp_ids={strong}&page=1&model=" + MODEL + "&next=/"


def _score_again(live, reduced=False):
    ctx, page, errors, posts = _open(live, SCORE_AGAIN, reduced=reduced)
    dlg = page.locator('[data-testid="score-again-dialog"]')
    return (
        ctx,
        page,
        errors,
        posts,
        dlg.locator('[data-testid="score-again-go"]'),
        dlg.locator('[data-testid="score-again-ok"]'),
        "#score-again-ok-hint",
    )


def test_score_again_dialog_asks_before_an_online_pick_and_fades_the_hint(live):
    ctx, page, errors, posts, send, box, hint_sel = _score_again(live)
    try:
        hint = page.locator(hint_sel)
        _unticked_press(page, send, box, hint, posts)
        _tick_and_fade(page, box, hint_sel)
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/rescore")):
            send.click()
        assert not errors, errors
    finally:
        ctx.close()


def test_score_again_with_usual_models_online_needs_the_box_for_the_usual_pick(live):
    """The usual models are online and "Same model" is picked: the box is required, an unticked
    press shows the hint and sends nothing (no POST), as in Run now."""
    _steps_online("tier2")
    ctx, page, errors, posts = _open(live, "/rescore/choose?opp_ids={strong}&page=1&next=/")
    dlg = page.locator('[data-testid="score-again-dialog"]')
    send = dlg.locator('[data-testid="score-again-go"]')
    box = dlg.locator('[data-testid="score-again-ok"]')
    hint_sel = "#score-again-ok-hint"
    try:
        assert dlg.locator('[data-testid="score-again-same"]').is_checked()
        assert box.count() == 1, "the consent box is missing when the usual models are online"
        _unticked_press(page, send, box, page.locator(hint_sel), posts)
        assert not [u for u in posts if u.endswith("/rescore")], posts
        assert not errors, errors
    finally:
        ctx.close()


def test_score_again_hint_hides_at_once_with_reduced_motion(live):
    ctx, page, errors, posts, send, box, hint_sel = _score_again(live, reduced=True)
    try:
        _unticked_press(page, send, box, page.locator(hint_sel), posts)
        _hides_at_once(_tick_and_trace(page, box, hint_sel))
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------------------------------------------ Run now
RUN_NOW = "/sources/{source}/run-now/choose?page=1"


def _pick_hosted_model(page, testid: str) -> None:
    page.locator(f'[data-testid="{testid}-input"]').click()
    page.locator('[role="option"]', has_text="Contract model").first.click()


def _run_now(live, reduced=False):
    ctx, page, errors, posts = _open(live, RUN_NOW, reduced=reduced)
    dlg = page.locator('[data-testid="run-now-dialog"]')
    dlg.locator('[data-testid="run-now-other"]').check()
    _pick_hosted_model(page, "run-now-pick")
    return (
        ctx,
        page,
        errors,
        posts,
        dlg.locator('[data-testid="run-now-go"]'),
        dlg.locator('[data-testid="run-now-ok"]'),
        "#run-now-ok-hint",
    )


def test_run_now_dialog_asks_before_an_online_pick_and_fades_the_hint(live):
    ctx, page, errors, posts, send, box, hint_sel = _run_now(live)
    try:
        _unticked_press(page, send, box, page.locator(hint_sel), posts)
        _tick_and_fade(page, box, hint_sel)
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/run-now")):
            send.click()
        assert not errors, errors
    finally:
        ctx.close()


def test_run_now_hint_hides_at_once_with_reduced_motion(live):
    ctx, page, errors, posts, send, box, hint_sel = _run_now(live, reduced=True)
    try:
        _unticked_press(page, send, box, page.locator(hint_sel), posts)
        _hides_at_once(_tick_and_trace(page, box, hint_sel))
        assert not errors, errors
    finally:
        ctx.close()


def _tab_to(page, testid: str, key: str = "Tab") -> None:
    for _ in range(20):
        if page.evaluate("document.activeElement.getAttribute('data-testid')") == testid:
            return
        page.keyboard.press(key)
    raise AssertionError(f"{key} never reached {testid}")


def _page_tab_key(page) -> str:
    """A plain page (no script of its own) has the browser's Tab. On a Mac, WebKit's stops only
    at text fields unless the OS keyboard setting is on; Option+Tab reaches every control."""
    engine = page.context.browser.browser_type.name
    return "Alt+Tab" if engine == "webkit" and sys.platform == "darwin" else "Tab"


@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_run_now_by_keyboard_sends_nothing_until_the_box_is_ticked(live):
    ctx, page, errors, posts, send, box, hint_sel = _run_now(live)
    try:
        key = _page_tab_key(page)
        _tab_to(page, "run-now-go", key)
        page.keyboard.press("Enter")
        wait_for_layout(page)
        assert not [u for u in posts if u.endswith("/run-now")], posts
        _tab_to(page, "run-now-ok", key)
        page.keyboard.press("Space")
        assert box.is_checked()
        assert not [u for u in posts if u.endswith("/run-now")], posts
        _tab_to(page, "run-now-go", key)
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/run-now")):
            page.keyboard.press("Enter")
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_run_now_in_app_by_plain_tab_sends_nothing_before_send_and_start(live):
    """The dialog the app opens moves focus itself, so plain Tab works on every engine."""
    ctx, page, errors, posts = _open(live, "/")
    try:
        page.get_by_test_id("scan-now").click()
        page.wait_for_selector('[data-testid="run-now-dialog"][open]')
        wait_for_layout(page)
        page.get_by_test_id("run-now-other").check()
        _pick_hosted_model(page, "run-now-pick")
        _tab_to(page, "run-now-go")
        page.keyboard.press("Enter")
        page.wait_for_selector('[data-testid="run-now-confirm"]:not([hidden])')
        assert not [u for u in posts if u.endswith("/scan/start")], posts
        _tab_to(page, "run-now-back")
        _tab_to(page, "run-now-send")
        assert not [u for u in posts if u.endswith("/scan/start")], posts
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/scan/start")):
            page.keyboard.press("Enter")
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------------------------------- the confirm step (#306)
_ON_TOP = """el => { const r = el.getBoundingClientRect(); if (!r.width) return false;
  const at = document.elementFromPoint(r.left + 2, r.top + r.height / 2);
  return !!at && (at === el || el.contains(at)); }"""
_SCORE_AGAIN_SLOT = """oid => {
  const box = document.createElement('span');
  box.className = 'score-again';
  box.innerHTML = '<button class="score-again-btn" type="button">Score again</button>'
    + '<span class="score-again-slot" id="g4-slot"></span>';
  document.body.appendChild(box);
  htmx.ajax('GET', '/rescore/choose?opp_ids=' + oid, {target: '#g4-slot', swap: 'innerHTML'});
}"""


@pytest.mark.parametrize("size", [(480, 320), (360, 320), (1280, 1100)])
@pytest.mark.parametrize("which", ["run-now", "score-again"])
@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_the_confirm_step_opens_at_its_heading_and_a_second_enter_sends_nothing(live, which,
                                                                               size):
    ctx, page, errors, posts = _open(live, "/")
    try:
        if which == "run-now":
            page.get_by_test_id("scan-now").click()
        else:
            page.evaluate(_SCORE_AGAIN_SLOT, live[2]["strong"])
        dlg = page.get_by_test_id(f"{which}-dialog")
        dlg.wait_for()
        wait_for_layout(page)
        page.get_by_test_id(f"{which}-other").check()
        _pick_hosted_model(page, f"{which}-pick")
        page.set_viewport_size({"width": size[0], "height": size[1]})
        wait_for_layout(page)
        page.get_by_test_id(f"{which}-go").focus()
        before = len(posts)
        page.keyboard.press("Enter")
        confirm = page.get_by_test_id(f"{which}-confirm")
        confirm.wait_for()
        wait_for_layout(page)
        assert confirm.locator("b").first.evaluate(_ON_TOP), "heading out of view"
        assert confirm.locator("[data-sf-model]").evaluate(_ON_TOP), "model name out of view"
        assert page.evaluate("document.activeElement.tagName") != "BUTTON"
        page.keyboard.press("Enter")
        wait_for_layout(page)
        assert len(posts) == before, posts
        assert dlg.is_visible()
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------------- what each run-choice dialog sends (D-UI-40180)
# One script runs all three. (where it opens, its test ids, its first choice, where it posts, the
# fields every send of it carries)
_RUN_CHOICE = {
    "scan": ("/scan/choose", "run-now", "usual", "/scan/start", {"scope": "all"}),
    "source": ("/sources/{source}/run-now/choose", "run-now", "usual",
               "/sources/{source}/run-now", {}),
    "score-again": ("/rescore/choose?opp_ids={strong}", "score-again", "same", "/rescore",
                    {"opp_ids": "{strong}"}),
}
_RUN_CHOICE_SLOT = """url => {
  document.getElementById('rc-box')?.remove();
  const box = document.createElement('div');
  box.id = 'rc-box';
  box.innerHTML = '<div id="sources-panel"></div><span class="score-again">'
    + '<button class="score-again-btn" type="button">Open</button>'
    + '<span class="score-again-slot" id="rc-slot"></span>'
    + '<span class="score-again-status"></span></span>';
  document.body.appendChild(box);
  htmx.ajax('GET', url, {target: '#rc-slot', swap: 'innerHTML'});
}"""


class _RunChoice:
    """One dialog on Today; `sent` is (path, fields) of every POST it made."""

    def __init__(self, live, which: str):
        self.ids = live[2]
        self.url, self.tid, self.first, action, always = _RUN_CHOICE[which]
        self.action = action.format(**self.ids)
        self.always = {k: v.format(**self.ids) for k, v in always.items()}
        self.ctx, self.page, self.errors, _ = _open(live, "/")
        self.sent: list[tuple[str, dict]] = []
        self.page.on("request", self._saw)

    def _saw(self, req) -> None:
        path = urlsplit(req.url).path
        if req.method != "POST" or path not in ("/scan/start", "/rescore", self.action):
            return
        fields = parse_qs(req.post_data or "", keep_blank_values=True)
        # Values from the page the server drew: only that they ride along is asked here.
        for name in ("online_approval", "corrections_digest", "asked"):
            if name in fields:
                fields[name] = ["(as drawn)"]
        self.sent.append((path, fields))

    def at(self, name: str):
        return self.page.get_by_test_id(f"{self.tid}-{name}")

    def open(self) -> None:
        self.page.evaluate(_RUN_CHOICE_SLOT, self.url.format(**self.ids))
        self.at("dialog").wait_for()
        wait_for_layout(self.page)

    def gone(self) -> None:
        self.at("dialog").wait_for(state="detached")
        wait_for_layout(self.page)

    def expected(self, **fields) -> tuple[str, dict]:
        drawn = ["online_approval", "asked"]
        if self.tid == "score-again":
            drawn.append("corrections_digest")
        return self.action, {
            **{k: [v] for k, v in {**self.always, **fields}.items()},
            **dict.fromkeys(drawn, ["(as drawn)"]),
        }


@pytest.mark.parametrize("which", list(_RUN_CHOICE))
@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_a_run_choice_dialog_sends_a_local_choice_at_once_and_exactly(live, which):
    d = _RunChoice(live, which)
    try:
        d.open()
        d.at("go").click()
        d.gone()
        usual = {"model_choice": d.first}
        if which == "score-again":
            usual["model"] = "same"
        assert d.sent == [d.expected(**usual)]

        d.sent.clear()
        d.open()
        d.at("other").check()
        d.at("go").click()  # nothing picked: nothing goes, focus is on the picker
        wait_for_layout(d.page)
        assert d.sent == []
        assert d.at("pick-input").evaluate("el => el === document.activeElement")
        d.at("pick-input").click()
        d.page.locator('[role="option"][data-value="local-one:latest"]').click()
        d.at("go").click()
        d.gone()
        assert d.sent == [d.expected(model_choice="other", model="local-one:latest")]
        assert not d.errors, d.errors
    finally:
        d.ctx.close()


@pytest.mark.parametrize("pick", ["another-model", "usual-models-online"])
@pytest.mark.parametrize("which", list(_RUN_CHOICE))
@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_a_run_choice_dialog_sends_online_only_from_its_confirm_step(live, which, pick):
    """Not on the first press, after Back, on a second press, or after a send that failed."""
    if pick == "usual-models-online":
        _steps_online("tier2")
    d = _RunChoice(live, which)
    if pick == "another-model":
        want = d.expected(model_choice="other", model="hosted:" + MODEL, confirmed="1")
    elif which == "score-again":
        want = d.expected(model_choice="same", model="same", confirmed="1")
    else:
        want = d.expected(model_choice="usual", confirmed="1")

    def ask() -> None:
        d.open()
        if pick == "another-model":
            d.at("other").check()
            _pick_hosted_model(d.page, f"{d.tid}-pick")
        d.at("go").click()
        d.at("confirm").wait_for()
        wait_for_layout(d.page)

    try:
        ask()
        assert d.sent == []
        d.at("back").click()
        d.at("go").click()
        d.at("confirm").wait_for()
        assert d.sent == []
        d.ctx.set_offline(True)
        d.at("send").evaluate("el => { el.click(); el.click(); }")
        d.gone()
        assert d.sent == [want], "two presses of Send are one send"
        d.ctx.set_offline(False)
        ask()  # the retry asks again
        assert d.sent == [want]
        d.at("send").click()
        d.gone()
        assert d.sent == [want, want]
        assert not d.errors, d.errors
    finally:
        d.ctx.close()


LOCAL_PICK = "kestrel-tier2:latest"
QUICK, FULL, SIGNALS = ("The quick screen goes to", "The full review goes to",
                        "The signals check goes to")


@pytest.fixture
def local_pick(monkeypatch, live):
    """One local model that can run the full review, and a source run that reaches no board."""
    from kestrel.web.pages import rescore, sources

    async def ran(*_a, **_k):
        return "Ran."

    monkeypatch.setattr(sources, "_trigger_run", ran)
    monkeypatch.setattr(rescore, "_local_models", lambda settings: ([LOCAL_PICK], None))


def _choose_local(d) -> None:
    d.at("other").check()
    d.at("pick-input").click()
    d.page.locator(f'[role="option"][data-value="{LOCAL_PICK}"]').click()


# (what is online, the dialog, the choice, the steps the person must see)
_STEP_CASES = [
    *[("tier1", w, "usual", [QUICK]) for w in _RUN_CHOICE],
    *[("tier1", w, "local", [QUICK]) for w in ("scan", "source")],
    *[("tier1 tier2", w, "local", [QUICK]) for w in ("scan", "source")],
    *[("trigger", "scan", c, [SIGNALS]) for c in ("usual", "local")],
    *[("tier1 tier2", w, "usual", [QUICK, FULL]) for w in _RUN_CHOICE],
]


@pytest.mark.parametrize(("online", "which", "choice", "steps"), _STEP_CASES,
                         ids=[f"{o.replace(' ', '+')}-{w}-{c}" for o, w, c, _ in _STEP_CASES])
@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_a_run_choice_dialog_asks_for_whichever_step_goes_online(live, local_pick, online, which,
                                                                 choice, steps):
    """D-UI-40200: asked, the right steps, Back and closing send nothing, a double press is one
    send, and the server takes it."""
    _steps_online(*online.split())
    d = _RunChoice(live, which)
    answers: list = []
    d.page.on("response", lambda r: answers.append(r) if r.request.method == "POST"
              and urlsplit(r.url).path == d.action else None)

    def ask() -> None:
        d.open()
        if choice == "local":
            _choose_local(d)
        d.at("go").click()
        d.at("confirm").wait_for()
        wait_for_layout(d.page)

    try:
        ask()
        text = " ".join(d.at("confirm").inner_text().split())
        assert [s for s in (QUICK, FULL, SIGNALS) if s in text] == steps, text
        # A model on this computer is never said to use the person's key.
        assert d.page.locator("[data-sf-model]").is_visible() == (FULL in steps)
        assert "vendor/usual-model" in text and LOCAL_PICK not in text
        d.at("back").click()
        d.at("go").click()
        d.at("confirm").wait_for()
        d.page.keyboard.press("Escape")
        d.gone()
        assert d.sent == []
        ask()
        d.at("send").evaluate("el => { el.click(); el.click(); }")
        d.gone()
        assert [f["confirmed"] for _, f in d.sent] == [["1"]]
        assert "nothing was sent" not in answers[0].text().lower()
        assert not d.errors, d.errors
    finally:
        d.ctx.close()


@pytest.mark.parametrize("which", list(_RUN_CHOICE))
@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_a_step_switched_online_behind_the_open_dialog_is_refused_and_asked_again(live, local_pick,
                                                                                  which):
    _steps_online("tier1")
    d = _RunChoice(live, which)
    try:
        d.open()
        d.at("go").click()
        d.at("confirm").wait_for()
        assert FULL not in d.at("confirm").inner_text()
        _steps_online("tier2")
        with d.page.expect_response(lambda r: urlsplit(r.url).path == d.action) as got:
            d.at("send").click()
        assert "nothing was sent" in got.value.text().lower()
        d.gone()
        d.open()
        d.at("go").click()
        d.at("confirm").wait_for()
        assert FULL in d.at("confirm").inner_text()
        assert len(d.sent) == 1
        assert not d.errors, d.errors
    finally:
        d.ctx.close()


@pytest.mark.parametrize("path", [
    "/scan/choose?page=1", "/sources/{source}/run-now/choose?page=1",
    "/rescore/choose?opp_ids={strong}&page=1&next=/opportunities",
])
@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_the_page_form_asks_for_the_quick_screen_too(live, local_pick, path):
    _steps_online("tier1")
    ctx, page, errors, posts = _open(live, path)
    tid = "score-again" if "rescore" in path else "run-now"
    action = page.locator("form[data-score-again-form]").get_attribute("action")
    send, box = page.get_by_test_id(f"{tid}-go"), page.get_by_test_id(f"{tid}-ok")
    try:
        assert QUICK in page.locator(".k-consent__label").inner_text()
        title = page.locator('.sf-form > .sf-sub, [data-testid="score-again-role"]').last
        assert title.evaluate("el => el.scrollHeight <= el.clientHeight"), "the title is cut"
        _unticked_press(page, send, box, page.locator(f"#{tid}-ok-hint"), posts)
        box.check()
        with page.expect_response(lambda r: urlsplit(r.url).path == action) as got:
            send.click()
        assert got.value.status == 303
        assert "not_confirmed" not in got.value.headers["location"]
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
def test_the_page_forms_box_is_live_only_for_a_choice_that_goes_online(live, local_pick):
    """Score again on a local model sends nothing online, so no tick is asked for, and a tick
    given for one choice is not carried to another."""
    _steps_online("tier1", "tier2")
    ctx, page, errors, posts = _open(
        live, "/rescore/choose?opp_ids={strong}&page=1&next=/opportunities")
    box = page.get_by_test_id("score-again-ok")
    try:
        box.check()
        page.get_by_test_id("score-again-other").check()
        page.get_by_test_id("score-again-pick-input").click()
        page.locator(f'[role="option"][data-value="{LOCAL_PICK}"]').click()
        assert box.is_disabled() and not box.is_checked()
        page.get_by_test_id("score-again-same").check()
        assert box.is_enabled() and not box.is_checked()
        page.get_by_test_id("score-again-other").check()
        with page.expect_response(lambda r: urlsplit(r.url).path == "/rescore") as got:
            page.get_by_test_id("score-again-go").click()
        assert "outcome=queued" in got.value.headers["location"]
        # Opened with the local model already picked: not asked for either.
        page.goto(f"{live[0]}/rescore/choose?opp_ids={live[2]['strong']}&page=1&model={LOCAL_PICK}")
        assert page.get_by_test_id("score-again-other").is_checked()
        assert box.is_disabled()
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------------------------------------------ Models change
def _models_change(live, reduced=False):
    ctx, page, errors, posts = _open(live, "/models", reduced=reduced)
    page.get_by_test_id("mo-change-tier2").click()
    page.wait_for_selector("#mo-change-form")
    wait_for_layout(page)  # htmx wires swapped-in buttons when it settles, not on insert
    page.get_by_test_id("mo-where-online").click()
    page.wait_for_selector("[data-testid='mo-online-list'], [data-testid='mo-online-refused']")
    wait_for_layout(page)  # the same swap again: the form is wired once settled
    form = page.locator("#mo-change-form")
    return form, ctx, page, errors, posts


def _pick_in_change_list(page) -> None:
    page.locator("[data-testid='mo-online-list']").get_by_text("Contract model").first.click()


def test_models_change_asks_before_an_online_pick_and_fades_the_hint(live):
    form, ctx, page, errors, posts = _models_change(live)
    try:
        _pick_in_change_list(page)
        send = form.get_by_test_id("mo-change-save")
        box = form.get_by_test_id("mo-confirm-online")
        _unticked_press(page, send, box, page.locator("#mo-confirm-online-hint"), posts)
        _tick_and_fade(page, box, "#mo-confirm-online-hint")
        with page.expect_request(lambda r: r.method == "POST" and "/models/change/" in r.url):
            send.click()
        assert not errors, errors
    finally:
        ctx.close()


def test_models_change_hint_hides_at_once_with_reduced_motion(live):
    form, ctx, page, errors, posts = _models_change(live, reduced=True)
    try:
        _pick_in_change_list(page)
        send = form.get_by_test_id("mo-change-save")
        box = form.get_by_test_id("mo-confirm-online")
        _unticked_press(page, send, box, page.locator("#mo-confirm-online-hint"), posts)
        _hides_at_once(_tick_and_trace(page, box, "#mo-confirm-online-hint"))
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------------------------------------------ Model check
def _bench_advanced(live, reduced=False):
    ctx, page, errors, posts = _open(live, "/bench?hosted=1", reduced=reduced)
    adv = page.locator("#ck-advanced")
    adv.locator("summary").click()
    form = adv.locator("form", has=page.locator('[data-testid="bench-run-btn"]'))
    form.locator('select[name="backend"]').select_option("frontier")
    form.locator('select[name="tier"]').select_option("tier2")
    _pick_hosted_model(page, "bench-run-model")
    return form, ctx, page, errors, posts


def test_bench_advanced_asks_before_an_online_pick_and_fades_the_hint(live):
    form, ctx, page, errors, posts = _bench_advanced(live)
    try:
        send = form.get_by_test_id("bench-run-btn")
        box = form.get_by_test_id("ck-adv-confirm")
        _unticked_press(page, send, box, page.locator("#ck-adv-confirm-hint"), posts)
        _tick_and_fade(page, box, "#ck-adv-confirm-hint")
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/bench/run")):
            send.click()
        assert not errors, errors
    finally:
        ctx.close()


def test_bench_advanced_hint_hides_at_once_with_reduced_motion(live):
    form, ctx, page, errors, posts = _bench_advanced(live, reduced=True)
    try:
        send = form.get_by_test_id("bench-run-btn")
        box = form.get_by_test_id("ck-adv-confirm")
        _unticked_press(page, send, box, page.locator("#ck-adv-confirm-hint"), posts)
        _hides_at_once(_tick_and_trace(page, box, "#ck-adv-confirm-hint"))
        assert not errors, errors
    finally:
        ctx.close()
