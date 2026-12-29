"""Issue #72 / D-UI-229 and D-UI-230 on screen: where the import panel and the preview sit on
Profile > Documents at each width, in both themes. The order in the page's HTML is held by
tests/test_documents_import_placement.py."""

from __future__ import annotations

import os

import pytest

from tests import profile_seed

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)
THEMES = pytest.mark.parametrize("theme", ["light", "dark"])


def _measured(width: int, theme: str) -> dict:
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server
    from tests.browser import launch_sync, wait_for_layout

    master_id = profile_seed.seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        page = browser.new_page(viewport={"width": width, "height": 1300}, color_scheme=theme)
        page.goto(f"{base}/documents?master_id={master_id}")
        page.wait_for_selector("#pf-import")
        wait_for_layout(page)
        m = page.evaluate("""() => {
          const r = s => document.querySelector(s).getBoundingClientRect();
          const imp = document.querySelector('#pf-import');
          const clipped = [...imp.querySelectorAll('h3, p, label, button, select, textarea')]
            .filter(e => e.getBoundingClientRect().right > imp.getBoundingClientRect().right + 1)
            .map(e => e.tagName);
          const wide = [...document.querySelectorAll('.pf-dmain *')]
            .filter(e => e.offsetParent && !e.closest('.pf-seg') &&
              e.getBoundingClientRect().width > 0 &&
              e.getBoundingClientRect().right > document.querySelector('.pf-dmain')
                .getBoundingClientRect().right + 1).map(e => e.tagName + '.' + e.className);
          const kind = document.querySelector('[data-testid=doc-delete-btn]');
          return {imp: r('#pf-import'), opt: r('#optional-sections'), main: r('.pf-dmain'),
                  prev: r('.pf-dprev'),
                  seg: [...document.querySelectorAll('.pf-seg')]
                    .map(e => e.scrollWidth - e.clientWidth), wide,
                  del: kind && kind.getBoundingClientRect().height,
                  clipped, sx: document.documentElement.scrollWidth - innerWidth}; }""")
        browser.close()
    return m


@THEMES
@pytest.mark.parametrize("width", [390, 1000, 1200, 1280, 1680, 1920])
def test_import_panel_sits_under_optional_sections_in_the_left_column(width, theme):
    m = _measured(width, theme)
    assert abs(m["imp"]["left"] - m["main"]["left"]) <= 1
    assert abs(m["imp"]["width"] - m["main"]["width"]) <= 1
    assert m["imp"]["top"] >= m["opt"]["bottom"] - 1  # below Optional sections
    assert m["imp"]["bottom"] <= m["main"]["bottom"] + 1  # inside the left column
    assert m["clipped"] == [] and m["sx"] <= 1
    assert m["wide"] == [], m["wide"]  # nothing in the editor column sticks out of it


@THEMES
@pytest.mark.parametrize("width", [1000, 1200, 1280, 1680, 1920])
def test_the_look_pickers_fit_without_their_own_sideways_scroll(width, theme):
    m = _measured(width, theme)
    assert m["seg"] and all(d <= 1 for d in m["seg"]), m["seg"]


@THEMES
@pytest.mark.parametrize("width", [1200, 1280, 1680, 1920])
def test_a_wide_window_has_the_preview_beside_the_editor(width, theme):
    m = _measured(width, theme)  # D-UI-230: editor left, live preview right, tops aligned
    assert m["prev"]["left"] >= m["main"]["right"], (width, m["prev"], m["main"])
    assert abs(m["prev"]["top"] - m["main"]["top"]) <= 4


@THEMES
@pytest.mark.parametrize("width", [390, 1000])
def test_a_narrow_window_has_the_preview_under_the_editor(width, theme):
    m = _measured(width, theme)
    assert m["prev"]["top"] >= m["main"]["bottom"] - 1
    assert abs(m["prev"]["left"] - m["main"]["left"]) <= 1
