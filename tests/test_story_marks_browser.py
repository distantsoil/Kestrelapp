"""Issue #93: the inline marks on a draft story sheet, in a real browser, light and dark. The marks
sit under the field they belong to, read "Kestrel will not rewrite your story", and never overlap
or run past the sheet. A story the person wrote shows none.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests import prep_seed
from tests.browser import launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_FLAGS = [
    {"kind": "style", "rule": "banned_word", "field": "situation", "phrase": "robust"},
    {"kind": "ungrounded", "field": "result", "phrase": "$9M"},
    {"kind": "question", "field": "", "phrase": "What pushback did you get?"},
]


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = prep_seed.seed(with_pack=True)
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


def _add(title: str, edited: bool) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Story

    async def go():
        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine)() as session:
            session.add(Story(
                title=title, situation="A robust start.", action="We acted.",
                result="Saved $9M.", is_canonical=True, operator_edited=edited,
                style_flags=_FLAGS,
            ))
            await session.commit()
        await engine.dispose()

    with ThreadPoolExecutor(max_workers=1) as ex:
        ex.submit(asyncio.run, go()).result()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_a_draft_sheet_shows_marks_under_its_fields_and_nothing_overlaps(live, theme):
    base, browser, _ = live
    _add("Draft with marks", edited=False)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.add_init_script(f"try{{localStorage.setItem('kestrel-theme','{theme}')}}catch(e){{}}")
    page.goto(base + "/stories")
    page.wait_for_selector('[data-testid="pp-merge-go"]')
    page.click('[data-testid="pp-merge-go"]')
    page.wait_for_selector("#pp-story-sheet.is-open")
    wait_for_layout(page)
    marks = page.query_selector_all('[data-testid="pp-style-mark"]')
    assert len(marks) == 3
    text = page.inner_text("#pp-story-sheet")
    assert "robust" in text and "$9M" in text and "What pushback did you get?" in text
    assert "Kestrel will not rewrite your story" in text
    boxes = page.evaluate(
        """() => Array.from(document.querySelectorAll(
             '#pp-story-sheet [data-testid="pp-style-mark"]'))
             .map(e => e.getBoundingClientRect().toJSON())"""
    )
    sheet = page.eval_on_selector("#pp-story-sheet", "e => e.getBoundingClientRect().toJSON()")
    for i, a in enumerate(boxes):
        assert a["left"] >= sheet["left"] - 1 and a["right"] <= sheet["right"] + 1
        for b in boxes[i + 1:]:
            assert a["bottom"] <= b["top"] + 1 or b["bottom"] <= a["top"] + 1 \
                or a["right"] <= b["left"] or b["right"] <= a["left"]
    page.close()


def test_a_story_the_person_wrote_shows_no_marks(live):
    base, browser, _ = live
    _add("Mine", edited=True)
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.goto(base + "/stories")
    page.wait_for_selector('[data-testid="pp-story-card"]')
    page.click('[data-testid="pp-story-card"] .pp-scard__open')
    page.wait_for_selector("#pp-story-sheet.is-open")
    assert page.query_selector('[data-testid="pp-style-mark"]') is None
    page.close()


# ------------------------------------------ issue #216: every field, the sentence and theme marks
_SUGG_FLAGS = [
    {"kind": "suggestion", "field": "action", "phrase": "Then I negotiated a better rate."},
    {"kind": "suggestion", "field": "reflection",
     "phrase": "This prepared me to open new clinics quickly."},
    {"kind": "theme", "field": "themes", "phrase": "failure"},
]


def _add_suggested_draft() -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Story

    async def go() -> int:
        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            story = Story(
                title="Payroll move", situation="Payroll ran on an old provider.",
                task="Move it without a missed run.",
                action="Moved payroll to a new provider over two months. "
                       "Then I negotiated a better rate.",
                result="Every run since has been on time.",
                reflection="This prepared me to open new clinics quickly.",
                themes=["technical_judgment", "failure"], is_canonical=True,
                operator_edited=False, style_flags=_SUGG_FLAGS,
            )
            session.add(story)
            await session.commit()
            sid = story.id
        await engine.dispose()
        return sid

    with ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, go()).result()


def _shot(page, name: str) -> None:
    from pathlib import Path

    out = os.environ.get("KESTREL_SHOT_DIR")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("width", [1280, 480])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_sheet_shows_every_field_and_the_suggestion_marks_without_overlap(live, theme, width):
    base, browser, _ = live
    sid = _add_suggested_draft()
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.add_init_script(f"try{{localStorage.setItem('kestrel-theme','{theme}')}}catch(e){{}}")
    page.goto(base + "/stories")
    page.wait_for_selector(f'[data-testid="pp-merge-go"][hx-get*="story={sid}"]')
    page.click(f'[data-testid="pp-merge-go"][hx-get*="story={sid}"]')
    page.wait_for_selector("#pp-story-sheet.is-open")
    wait_for_layout(page)
    assert page.input_value('[data-testid="pp-sheet-task"]') == "Move it without a missed run."
    assert page.input_value('[data-testid="pp-sheet-reflection"]') == (
        "This prepared me to open new clinics quickly."
    )
    marks = page.locator('[data-testid="pp-suggestion-mark"]')
    assert marks.count() == 2
    assert [marks.nth(i).get_attribute("data-field") for i in range(2)] == ["action", "reflection"]
    assert "Kestrel's suggestion" in marks.nth(1).inner_text()
    assert page.locator('[data-testid="pp-sheet-themes"] input[name="themes"]').count() == 8
    assert page.locator('[data-testid="pp-theme-failure"].is-suggested').is_visible()
    assert page.locator('[data-testid="pp-theme-suggestion"]').is_visible()
    sel = ('#pp-story-sheet [data-testid="pp-suggestion-mark"], '
           '#pp-story-sheet [data-testid="pp-theme-suggestion"], '
           '#pp-story-sheet .pp-tpick__chip span, #pp-story-sheet .pp-wpl')
    boxes = page.evaluate(
        "s => Array.from(document.querySelectorAll(s))"
        ".map(e => e.getBoundingClientRect().toJSON())",
        sel,
    )
    sheet = page.eval_on_selector("#pp-story-sheet", "e => e.getBoundingClientRect().toJSON()")
    for i, a in enumerate(boxes):
        assert a["left"] >= sheet["left"] - 1 and a["right"] <= sheet["right"] + 1
        for b in boxes[i + 1:]:
            assert a["bottom"] <= b["top"] + 1 or b["bottom"] <= a["top"] + 1 \
                or a["right"] <= b["left"] + 1 or b["right"] <= a["left"] + 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    _shot(page, f"story-sheet-216-{theme}-{width}")
    # Save sends the picker with the fields, and the sheet closes.
    page.click('[data-testid="pp-sheet-save"]')
    page.wait_for_selector("#pp-story-sheet.is-open", state="detached")
    page.close()


def _add_saved_with_kept_theme() -> int:
    """A story saved with only its Situation, so its theme mark was kept (D-STORY-220)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Story

    async def go() -> int:
        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            story = Story(
                title="Payroll move, partly saved", situation="Payroll was slow.",
                action="Moved payroll to a new provider over two months.",
                themes=["technical_judgment", "failure"], is_canonical=True,
                operator_edited=True,
                style_flags=[{"kind": "theme", "field": "themes", "phrase": "failure",
                              "kept": True}],
            )
            session.add(story)
            await session.commit()
            sid = story.id
        await engine.dispose()
        return sid

    with ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, go()).result()


@pytest.mark.parametrize("width", [1280, 480])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_bank_card_shows_a_kept_theme_as_suggested(live, theme, width):
    base, browser, _ = live
    sid = _add_saved_with_kept_theme()
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.add_init_script(f"try{{localStorage.setItem('kestrel-theme','{theme}')}}catch(e){{}}")
    page.goto(base + "/stories")
    card = page.locator(f"#story-{sid}")
    card.wait_for()
    card.scroll_into_view_if_needed()
    wait_for_layout(page)
    chip = card.locator('[data-testid="pp-card-suggested"]')
    assert chip.is_visible() and chip.inner_text() == "failure · suggested"
    assert card.locator(".k-tag", has_text="technical judgment").is_visible()
    boxes = card.locator(".pp-scard__meta > *").evaluate_all(
        "es => es.map(e => e.getBoundingClientRect().toJSON())"
    )
    outer = card.evaluate("e => e.getBoundingClientRect().toJSON()")
    for i, a in enumerate(boxes):
        assert a["left"] >= outer["left"] - 1 and a["right"] <= outer["right"] + 1
        for b in boxes[i + 1:]:
            assert a["bottom"] <= b["top"] + 1 or b["bottom"] <= a["top"] + 1 \
                or a["right"] <= b["left"] + 1 or b["right"] <= a["left"] + 1
    out = os.environ.get("KESTREL_SHOT_DIR")
    if out:
        from pathlib import Path

        Path(out).mkdir(parents=True, exist_ok=True)
        card.screenshot(path=str(Path(out) / f"bank-card-216-{theme}-{width}.png"))
    page.close()
