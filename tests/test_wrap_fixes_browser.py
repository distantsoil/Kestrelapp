"""Words that wrap instead of being cut, and controls that stay inside a narrow window (issue 195,
DIS-53, D-UI-19501). One case per fix, each at the window width where the fault showed: the text
is read whole inside its box, nothing runs past the window or its card, and nothing lies over
what is beside it. Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""
from __future__ import annotations

import asyncio
import os

import pytest

from tests.browser import default_timeout_ms, launch_sync, wait_for_app_ready, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("_isolate_data_home"),
    pytest.mark.skipif(os.environ.get("KESTREL_LIVE_BROWSER") != "1",
                       reason="launches a real browser; set KESTREL_LIVE_BROWSER=1"),
]

_HELP = """
const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
const hit = (a, b) => { const p = a.getBoundingClientRect(), q = b.getBoundingClientRect();
  return Math.min(p.right, q.right) - Math.max(p.left, q.left) > 1
    && Math.min(p.bottom, q.bottom) - Math.max(p.top, q.top) > 1; };
const all = s => [...document.querySelectorAll(s)].filter(vis);
const say = e => (e.className || e.tagName) + ' "'
  + (e.textContent || '').trim().slice(0, 40) + '"';
"""


def _cut(sel: str, box: str) -> str:
    """Each visible match is read whole: not cut inside its own box, not past the window, and not
    past the card (``box``) it sits in."""
    return "() => {" + _HELP + f"""
  return all({sel!r}).filter(e => {{ const r = e.getBoundingClientRect();
    const b = e.parentElement.closest({box!r}); const br = b && b.getBoundingClientRect();
    return e.scrollWidth > e.clientWidth + 1 || r.right > innerWidth + 0.5
      || (br && r.right > br.right + 1); }}).map(say); }}"""


_PIPE_CHIPS = "() => {" + _HELP + """
  const c = all('.pl-chips')[0];
  const sibs = [...c.parentElement.children].filter(x => x !== c && vis(x));
  const bad = [...c.children].filter(vis).filter(ch => sibs.some(s => hit(ch, s))).map(say);
  const w = Math.round(c.getBoundingClientRect().width);
  if (w < 200) bad.push('chips ' + w + ' px');
  return bad; }"""
_PREP_Q = "() => {" + _HELP + """
  return all('.pp-q').filter(q => q.children[1].getBoundingClientRect().width < 150)
    .map(q => Math.round(q.children[1].getBoundingClientRect().width) + ' px: '
      + say(q.children[1])); }"""
_BANK_HEAD = "() => {" + _HELP + """
  return all('.pp-bankgrid .k-sec-head h3').filter(h3 => { const head = h3.closest('.k-sec-head');
    return h3.scrollWidth > h3.clientWidth + 1 || [...head.querySelectorAll('*')]
      .some(o => vis(o) && !o.contains(h3) && !h3.contains(o)
      && hit(h3, o)); }).map(say); }"""
_PICKER = "() => {" + _HELP + """
  return all('.pp-addnotes .k-select').filter(s => { const r = s.getBoundingClientRect();
    const f = s.closest('form').getBoundingClientRect();
    return r.right > innerWidth + 0.5 || r.right > f.right + 0.5; })
    .map(s => Math.round(s.getBoundingClientRect().right) + ' px'); }"""
_COMPANY_CHIP = "() => {" + _HELP + """
  return all('.co-chk').filter(c => c.getBoundingClientRect().right
    > c.closest('.k-card').getBoundingClientRect().right + 1).map(say); }"""
_ROLE_TITLE = "() => {" + _HELP + """
  const h = document.querySelector('.rl-page .k-scene__title h1');
  h.textContent = 'Unbrokenroletitlewithoutanyspacesthatiswiderthanthebandis';
  const band = document.querySelector('.rl-page .k-scene').getBoundingClientRect();
  const btn = document.querySelector('.rl-postbtn').getBoundingClientRect();
  const bad = [];
  if (btn.right > band.right + 1) {
    bad.push('Open posting ends at ' + Math.round(btn.right)
      + ', band at ' + Math.round(band.right));
  }
  if (h.scrollWidth > h.clientWidth + 1) bad.push('title cut');
  return bad; }"""
_ROLE_INK = "() => {" + _HELP + """
  const a = document.querySelector('.rl-tabs a.is-on'); const r = a.getBoundingClientRect();
  const at = document.elementFromPoint(r.left + r.width / 2, r.bottom - 1);
  return a.contains(at) ? [] : ['a press on the foot of the tab lands on ' + say(at)]; }"""
_SOURCES = "() => {" + _HELP + """
  const ss = all('.src-tools .k-select');
  return ss.filter(s => s.getBoundingClientRect().width < 90)
    .map(s => Math.round(s.getBoundingClientRect().width) + ' px filter'); }"""

_CARDS = ".k-card, .panel, .of-card, .rn-mini, .pl-row, .td-item"

# (case, seed group, path, width, check)
CASES = [
    ("backup-folder-path", "today", "/backup", 740, _cut(".panel .mono", ".panel")),
    ("applications-rail-role", "applications", "/pursuits?view=board", 880,
     _cut(".ap-fu .ap-v, .ap-clip", _CARDS)),
    ("company-words", "company", "/orgs/{org}", 360,
     _cut(".co-rt b, .co-rs > span:first-child, .co-tx, .co-src, .co-pn b, .co-pn span, .co-abt,"
          " .co-ab3 b, .co-stats b", _CARDS)),
    ("company-check-chip", "company", "/orgs/{org}", 360, _COMPANY_CHIP),
    ("offers-names", "offers", "/offers", 740,
     _cut(".of-card__who b, .of-card__role, .of-cmp__who b, .of-cmp__who span", _CARDS)),
    ("pipeline-counts", "pipeline", "/opportunities", 320, _cut(".pl-counts", ".k-scene")),
    ("pipeline-meta", "pipeline", "/opportunities", 900, _cut(".pl-meta", ".pl-row")),
    ("pipeline-chips", "pipeline", "/opportunities", 320, _PIPE_CHIPS),
    ("prep-question", "prep", "/prep/{prep}?tab=pack", 360, _PREP_Q),
    ("story-bank-heading", "prep", "/prep/{prep}?tab=bank", 670, _BANK_HEAD),
    ("story-bank-role-picker", "prep", "/prep/{prep}?tab=bank", 360, _PICKER),
    ("role-long-title", "role", "/opportunities/{strong}", 740, _ROLE_TITLE),
    ("role-tab-foot", "role", "/opportunities/{strong}", 1280, _ROLE_INK),
    ("runs-tile-caption", "runs", "/runs", 701, _cut(".rn-mini b, .rn-mini__s", ".rn-mini")),
    ("today-list-rows", "today", "/", 1280,
     _cut(".td-item__t, .td-item .td-o, .td-item .td-o .k-pill", ".td-item")),
    ("sources-toolbar-1200", "today", "/sources", 1200, _SOURCES),
    ("sources-toolbar-1500", "today", "/sources", 1500, _SOURCES),
]
_WAIT = {"/opportunities": '[data-testid="pl-row"]'}


def _seed(group: str) -> dict:
    from tests import test_company_browser as company
    from tests import test_layout_crawl_browser as crawl

    if group == "pipeline":
        return crawl._pipeline_seed()
    if group == "company":
        return {"org": asyncio.run(company._seed())}
    return next(seed for name, seed, _pages in crawl._groups() if name == group)()


@pytest.mark.parametrize(("case", "group", "path", "width", "check"), CASES,
                         ids=[c[0] for c in CASES])
def test_words_and_controls_stay_whole(case, group, path, width, check, monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server
    from tests import today_seed

    today_seed.pin_today(monkeypatch)
    ids = _seed(group)
    if "{prep}" in path:
        path = path.replace("{prep}", str(ids["Larkspur Logistics"]["opp"]))
    path = path.replace("{strong}", str(ids.get("strong"))).replace("{org}", str(ids.get("org")))
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        ctx = browser.new_context(viewport={"width": width, "height": 800})
        page = ctx.new_page()
        try:
            page.goto(base + path)
            wait_for_app_ready(page)
            if path in _WAIT:
                page.wait_for_selector(_WAIT[path], timeout=default_timeout_ms())
            if path.startswith("/prep/"):
                page.wait_for_selector("#pp-layout", timeout=default_timeout_ms())
            wait_for_layout(page)
            bad = page.evaluate(check)
            wait_for_layout(page)
            assert bad == [], (case, width, bad)
        finally:
            ctx.close()
            browser.close()
