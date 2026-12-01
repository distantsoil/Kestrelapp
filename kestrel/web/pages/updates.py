"""Update checker UI (SPEC-INTERFACES 1.5, D-UPD-1..5): the banner, the release-notes dialog, the
manual check, the one-time "what changed" and disclosure cards.

Two public promises bind this module. Kestrel asks and tells; it never downloads or installs
anything, so the download button is a plain link (this platform's installer on the GitHub release
when the feed's entry passes updater.release_download, else the download page) and the operator
does the rest. And nothing about the user leaves the machine: the link carries no query string.
Every fragment is rendered by Jinja with autoescape on; the only value marked safe is the output
of updater.render_notes_html, which escapes its input first."""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from markupsafe import Markup
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

import kestrel
from kestrel.db.base import utcnow_iso
from kestrel.db.models import Setting
from kestrel.services import updater
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web.auth import LOCAL_ONLY
from kestrel.web.deps import sessionmaker, templates

log = structlog.get_logger()
router = APIRouter()

ENABLED_KEY = "updates.enabled"
CHANGED_EVENT = "updates-changed"


def format_last_checked(iso: str | None) -> str:
    """'never' or a short local time. An unreadable stamp reads as never, not as an error."""
    if not iso:
        return "never"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "never"
    local = (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone()
    from kestrel.date_display import format_display

    return format_display(local, "short_year", kind="datetime", time_style="24h", separator=" at ")


def relative_last_checked(iso: str | None, *, now: datetime | None = None) -> str:
    """About's wording (about-mockup-locked.html doUpdate): "just now", "5 minutes ago",
    "3 days ago", or "never". An unreadable stamp reads as never."""
    if not iso:
        return "never"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "never"
    dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    secs = max(0, int(((now or datetime.now(UTC)) - dt).total_seconds()))
    if secs < 60:
        return "just now"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if secs >= size:
            n = secs // size
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"  # unreachable; keeps the function total


SITE_LABEL = "Get it from kestrelapp.co"


def _download_page(state: updater.UpdateState) -> str:
    """Validated again at render time (defense in depth: old rows predate the check)."""
    return updater.safe_download_page(state.download_page) or updater.DOWNLOAD_PAGE


def download_link(state: updater.UpdateState) -> dict:
    """What every update surface links to (D-UPD-8, D-UPD-9): the rebuilt release-asset URL with
    the label "Download Kestrel X.Y.Z" when the cached feed has a valid entry for this platform,
    else the validated download page with the site label. One value, computed here, so the banner,
    the dialog, the check results and the bell never disagree."""
    page = _download_page(state)
    found = updater.release_download(_feed(state))
    if found is None:
        return {"url": page, "label": SITE_LABEL, "direct": False, "page": page}
    return {
        "url": found.url,
        "label": f"Download Kestrel {found.version}",
        "direct": True,
        "page": page,
        "file": found.file,
        "version": found.version,
        "sha256": found.sha256,
    }


def _feed(state: updater.UpdateState) -> updater.LatestFeed | None:
    if not state.cached_feed:
        return None
    try:
        return updater.LatestFeed.model_validate(state.cached_feed)
    except ValidationError:
        return None


def _notes(releases: list[updater.ReleaseNote]) -> list[dict]:
    # render_notes_html escapes first, so Markup here is not an injection path.
    return [
        {
            "version": r.version,
            "date": r.date,
            "html": Markup(updater.render_notes_html(r.notes_md)),  # noqa: S704  escaped by render_notes_html first
        }
        for r in releases
    ]


def _fragment(request: Request, name: str, ctx: dict, *, trigger: bool = False) -> HTMLResponse:
    resp = templates().TemplateResponse(request, f"partials/{name}", ctx)
    if trigger:
        resp.headers["HX-Trigger"] = CHANGED_EVENT
    return resp


async def _enabled(s: AsyncSession) -> bool:
    return (await load_settings_with_db(s)).updates.enabled


async def _set_row(s: AsyncSession, key: str, value) -> None:
    row = await s.get(Setting, key)
    if row is None:
        s.add(Setting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = utcnow_iso()


async def _available(s: AsyncSession) -> tuple[str | None, updater.UpdateState]:
    state = await updater.load_state(s)
    if not await _enabled(s):
        return None, state
    return updater.banner_version(state, kestrel.__version__, utcnow_iso()), state


@router.get("/updates/banner", response_class=HTMLResponse)
async def banner(request: Request):
    async with sessionmaker()() as s:
        version, state = await _available(s)
    ctx = {
        "version": version,
        "current": kestrel.__version__,
        "download": download_link(state),
    }
    return _fragment(request, "update_banner.html", ctx)


@router.get("/updates/details", response_class=HTMLResponse)
async def details(request: Request):
    async with sessionmaker()() as s:
        version, state = await _available(s)
    feed = _feed(state)
    releases = updater.pending_releases(feed, kestrel.__version__) if feed else []
    ctx = {
        "version": version or state.latest_version,
        "current": kestrel.__version__,
        "notes": _notes(releases),
        "download": download_link(state),
    }
    return _fragment(request, "update_details.html", ctx)


@router.post("/updates/check", response_class=HTMLResponse)
async def check(request: Request, surface: str = Form("")):
    """Operator-triggered check. Never shows exception text: check_now already logs the cause.
    `surface=about` answers in About's own words and markup; every other caller gets the shared
    result. Either way Kestrel only says a version exists and where to get it."""
    current = kestrel.__version__
    outcome, version = "unreachable", None
    last_checked = "never"
    download = download_link(updater.UpdateState())
    try:
        async with sessionmaker()() as s:
            cfg = (await load_settings_with_db(s)).updates
            state = await updater.check_now(s, feed_url=cfg.feed_url, current=current)
        last_checked = (relative_last_checked if surface == "about" else format_last_checked)(
            state.last_checked_at
        )
        download = download_link(state)
        if state.last_check_ok:
            latest = state.latest_version
            if latest and updater.is_newer(latest, current):
                outcome, version = "available", latest
            else:
                outcome = "current"
    except Exception as exc:  # a check must never 500 the page; the log keeps the cause
        log.warning(
            "update_check_ui_failed",
            error_code=updater.UPDATE_CHECK_CODE,
            error_type=type(exc).__name__,
        )
    ctx = {
        "outcome": outcome,
        "version": version,
        "current": current,
        "last_checked": last_checked,
        "download": download,
    }
    name = "about_update_result.html" if surface == "about" else "update_check_result.html"
    return _fragment(request, name, ctx, trigger=True)


@router.post("/updates/remind", response_class=HTMLResponse)
async def remind(request: Request):
    async with sessionmaker()() as s:
        await updater.remind_later(s)
    return _fragment(request, "update_banner.html", {"version": None}, trigger=True)


@router.post("/updates/skip", response_class=HTMLResponse)
async def skip(request: Request, version: str = Form("")):
    version = version.strip()
    if version and updater.parse_version(version) is not None:
        async with sessionmaker()() as s:
            await updater.skip_version(s, version)
    return _fragment(request, "update_banner.html", {"version": None}, trigger=True)


@router.get("/updates/whats-new-card", response_class=HTMLResponse)
async def whats_new_card(request: Request):
    current = kestrel.__version__
    async with sessionmaker()() as s:
        state = await updater.load_state(s)
    prev = state.upgraded_from
    if not prev or prev == current:
        return HTMLResponse("")
    feed = _feed(state)
    releases = []
    if feed:
        releases = [
            r
            for r in feed.releases
            if updater.is_newer(r.version, prev) and not updater.is_newer(r.version, current)
        ]
        releases.sort(key=lambda r: updater.parse_version(r.version) or (0, 0, 0, ()), reverse=True)
    notes_url = updater.release_notes_url(current, updater.published_version(state.cached_feed))
    ctx = {
        "current": current,
        "previous": prev,
        "notes": _notes(releases),
        "download_page": _download_page(state),
        "release_notes_url": notes_url,
        "release_notes_is_release": notes_url != updater.CHANGELOG_URL,
        "changelog_url": updater.CHANGELOG_URL,
    }
    return _fragment(request, "update_whats_new.html", ctx)


@router.post("/updates/whats-new/dismiss", response_class=HTMLResponse)
async def whats_new_dismiss():
    async with sessionmaker()() as s:
        state = await updater.load_state(s)
        state.upgraded_from = None
        await updater.save_state(s, state)
    return HTMLResponse("")


@router.get("/updates/disclosure-card", response_class=HTMLResponse)
async def disclosure_card(request: Request):
    async with sessionmaker()() as s:
        state = await updater.load_state(s)
    if state.disclosure_shown:
        return HTMLResponse("")
    return _fragment(request, "update_disclosure.html", {})


async def _ack_disclosure(*, turn_off: bool) -> None:
    async with sessionmaker()() as s:
        state = await updater.load_state(s)
        state.disclosure_shown = True
        await updater.save_state(s, state)
        if turn_off:
            await _set_row(s, ENABLED_KEY, False)
            await s.commit()


@router.post("/updates/disclosure/ok", response_class=HTMLResponse)
async def disclosure_ok():
    await _ack_disclosure(turn_off=False)
    return HTMLResponse("")


# Turning the update check off writes updates.enabled, a local-only key (D-SEC-10).
@router.post("/updates/disclosure/off", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def disclosure_off():
    await _ack_disclosure(turn_off=True)
    return HTMLResponse("")
