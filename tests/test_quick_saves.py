"""Two saves at the same moment (D-UI-39963): neither fails and neither is lost or doubled, for
the prep notes and Pipeline's saved views. The first save is held open, as a slow disk would hold
it, until the second one has started; no test depends on which request happens to win."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from kestrel.db.models import Setting
from kestrel.interview import notes
from kestrel.services import saved_views


async def _overlap(first, second):
    """Commit FIRST's open session only after SECOND has begun and is waiting for it."""
    task = asyncio.create_task(second)
    await asyncio.sleep(0.3)
    assert not task.done()
    await first.commit()
    return await task


async def _notes(sm) -> str:
    async with sm() as s:
        return await notes.get_notes(s, 7)


async def test_two_first_saves_of_the_same_notes_both_succeed(sm):
    async def later():
        async with sm() as s:
            return await notes.save_notes(s, 7, "Ask about the night shift and the budget.")

    async with sm() as first:
        first.add(Setting(key=notes.notes_key(7), value="Ask about the night shift."))
        await first.flush()
        saved = await _overlap(first, later())
    assert saved == await _notes(sm) == "Ask about the night shift and the budget."


async def test_notes_typed_while_the_box_was_being_cleared_are_saved(sm):
    async with sm() as s:
        await notes.save_notes(s, 7, "Old text.")

    async def later():
        async with sm() as s:
            return await notes.save_notes(s, 7, "New text.")

    async with sm() as first:
        await first.delete(await first.get(Setting, notes.notes_key(7)))
        await first.flush()
        await _overlap(first, later())
    assert await _notes(sm) == "New text."


async def test_notes_are_still_replaced_and_cleared(sm):
    """What must not change: the last save stands with its time, and an empty box has no row."""
    async with sm() as s:
        await notes.save_notes(s, 7, "  One.  ")
    async with sm() as s:
        await notes.save_notes(s, 7, "Two.")
    async with sm() as s:
        [(oid, text, at)] = await notes.all_notes(s)
        assert (oid, text) == (7, "Two.") and at
        assert await notes.save_notes(s, 7, "   ") == ""
        assert await notes.save_notes(s, 8, "") == ""
    async with sm() as s:
        assert (await s.execute(select(Setting).where(
            Setting.key.like(f"{notes.NOTES_PREFIX}%")))).scalars().all() == []


async def _views(sm) -> list[tuple[str, dict, bool]]:
    async with sm() as s:
        rows = await saved_views.list_views(s, "employment")
        return [(v.name, v.filters, v.is_default) for v in rows]


@pytest.mark.parametrize("filters", [{"q": "analyst"}, {"q": "lead"}], ids=["same", "changed"])
async def test_a_double_press_makes_one_view_with_the_last_filters(sm, filters):
    async def later():
        async with sm() as s:
            await saved_views.save_view(s, "employment", "Mine", filters)
            await s.commit()

    async with sm() as first:
        await saved_views.save_view(first, "employment", "Mine", {"q": "analyst"})
        await _overlap(first, later())
    assert await _views(sm) == [("Mine", filters, False)]


async def test_a_view_saved_again_while_it_is_removed_is_kept(sm):
    async with sm() as s:
        view = await saved_views.save_view(s, "employment", "Mine", {"q": "analyst"})
        await s.commit()

    async def later():
        async with sm() as s:
            await saved_views.save_view(s, "employment", "Mine", {"q": "lead"})
            await s.commit()

    async with sm() as first:
        assert await saved_views.delete_view(first, view.id)
        await first.flush()
        await _overlap(first, later())
    assert await _views(sm) == [("Mine", {"q": "lead"}, False)]


async def test_make_default_on_a_view_that_is_being_removed_says_it_is_gone(sm):
    async with sm() as s:
        gone = await saved_views.save_view(s, "employment", "Gone", {})
        await s.commit()
        kept = await saved_views.save_view(s, "employment", "Kept", {})
        await s.commit()
    async with sm() as s:
        await saved_views.set_default(s, kept.id)
        await s.commit()

    async def later():
        async with sm() as s:
            ok = await saved_views.set_default(s, gone.id)
            await s.commit()
            return ok

    async with sm() as first:
        await saved_views.delete_view(first, gone.id)
        await first.flush()
        assert await _overlap(first, later()) is False
    assert await _views(sm) == [("Kept", {}, True)]


async def test_different_names_and_tracks_stay_separate_views(sm):
    """What must not change."""
    async with sm() as s:
        for track, name in (("employment", "A"), ("employment", "B"), ("consulting", "A")):
            await saved_views.save_view(s, track, name, {"q": name})
            await s.commit()
    assert [v[0] for v in await _views(sm)] == ["A", "B"]
