"""A choice about an update is kept while a check runs (D-UPD-39902)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from kestrel.services import updater

FEED = json.loads(
    (Path(__file__).parent / "fixtures" / "updates" / "latest.json").read_text(encoding="utf-8")
)
CURRENT = "0.3.0"


@pytest.fixture(autouse=True)
def _notices_go_to_the_test_db(sm, monkeypatch):
    monkeypatch.setattr(updater, "get_sessionmaker", lambda: sm)


async def _load(sm) -> updater.UpdateState:
    async with sm() as s:
        return await updater.load_state(s)


async def _press(sm, choice: str) -> None:
    async with sm() as s:
        if choice == "skip":
            await updater.skip_version(s, FEED["version"])
        else:
            await updater.remind_later(s)


def _kept(state: updater.UpdateState, choice: str) -> bool:
    return bool(state.skipped_version if choice == "skip" else state.remind_after)


async def _check(sm, handler) -> updater.UpdateState:
    async with sm() as s:
        return await updater.check_now(
            s, current=CURRENT, transport=httpx.MockTransport(handler)
        )


@pytest.mark.parametrize("choice", ["skip", "remind"])
@pytest.mark.parametrize("status", [200, 304, 404])
async def test_a_choice_made_while_the_website_answers_is_kept(sm, choice, status):
    await _check(sm, lambda _r: httpx.Response(200, json=FEED))  # the banner is already showing

    async def answers_late(_request):
        await _press(sm, choice)
        return httpx.Response(status, json=FEED if status == 200 else None)

    returned = await _check(sm, answers_late)
    stored = await _load(sm)
    assert _kept(stored, choice) and _kept(returned, choice)
    assert updater.banner_version(stored, CURRENT, updater.utcnow_iso()) is None
    assert stored.latest_version == FEED["version"] and stored.last_checked_at


@pytest.mark.parametrize("choice", ["skip", "remind"])
async def test_a_choice_made_while_the_notice_is_sent_is_kept(sm, choice, monkeypatch):
    real = updater.NotificationService.notify

    async def slow_notice(self, *a, **k):
        await _press(sm, choice)
        return await real(self, *a, **k)

    monkeypatch.setattr(updater.NotificationService, "notify", slow_notice)
    await _check(sm, lambda _r: httpx.Response(200, json=FEED))
    stored = await _load(sm)
    assert _kept(stored, choice)
    assert stored.notified_version == FEED["version"]  # the notice is still sent once


async def test_two_choices_at_the_same_moment_are_both_kept(sm, monkeypatch):
    await _check(sm, lambda _r: httpx.Response(200, json=FEED))
    real = updater.load_state

    async def slow_read(session):
        state = await real(session)
        await asyncio.sleep(0.1)  # long enough for the other press to read too
        return state

    monkeypatch.setattr(updater, "load_state", slow_read)
    await asyncio.gather(_press(sm, "skip"), _press(sm, "remind"))
    stored = await _load(sm)
    assert _kept(stored, "skip") and _kept(stored, "remind")


async def test_a_newer_version_still_ends_an_older_skip(sm):
    async with sm() as s:
        await updater.skip_version(s, "0.3.5")
    stored = await _check(sm, lambda _r: httpx.Response(200, json=FEED))
    assert stored.skipped_version is None
    assert updater.banner_version(stored, CURRENT, updater.utcnow_iso()) == FEED["version"]
