"""Settings > Preferences and the saves every section shares (D-UI-106, D-UI-109, D-UI-112).

  POST /settings/ui                  one interface-owned key (scene, touches, text size, region,
                                     sound, quiet hours ...), validated by kestrel.ui_settings
  POST /settings/sound/preview       Play: Kestrel's own alert sound, played by the app
  POST /settings/prefs/tracks        Employment and Consulting switches (at least one stays on)
  POST /settings/prefs/scheme        the color scheme every browser sees first
  POST /settings/prefs/notify        a "Tell me about" kind, or Computer notifications
  POST /settings/prefs/avatar/photo  Upload a photo (kept on this computer, resized)
  POST /settings/prefs/avatar/photo/remove
  POST /settings/undo                take one change back, only if nothing changed it since
  POST /settings/prefs/page-limit    Resume page limit: a whole number 1 to 5, blank means 2

A save may carry `was`, the values it is meant to replace. When the setting holds another one (a
second open tab, or a save that arrives after the page gave it up), it is refused and nothing is
written (D-UI-39621).

Every save answers JSON (settings_io.reply) that the page turns into a message with Undo. A
refusal is a plain sentence, never a stack trace, and writes nothing. Nothing here sends
anything anywhere."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel import ui_settings as u
from kestrel.config import UI_SCHEMES, Settings
from kestrel.errors import error_code
from kestrel.services import alert_sound, profile_photo, ui_state
from kestrel.services import tracks as tracks_svc
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web import settings_io as io
from kestrel.web import settings_view as sv
from kestrel.web.auth import is_loopback
from kestrel.web.deps import sessionmaker, set_ui_scheme_cache, templates
from kestrel.web.errors import authored_error, fixed_reason

log = structlog.get_logger()
router = APIRouter()

# The interface's own words for each key, as the message under the control reads (SPEC-INTERFACES
# 2.6, matching the locked mockup).
_TEXT_SIZE = {"small": "small", "default": "default", "large": "large"}


# What a refused value says, one sentence per key (D-SEC-4). The check in kestrel.ui_settings raises
# a ValueError; its text goes to the log and the person reads the sentence for the key, so the
# refusal is always one of these constants. A key added later reads the fallback until it has one.
_ON_OFF = "This setting is on or off."
REFUSED_VALUE: dict[str, str] = {
    "ui.scene": "Choose one of the scenes shown.",
    "ui.scene_daily": _ON_OFF,
    "ui.scene_rotation": "Keep at least one scene checked.",
    "ui.scene_animate": _ON_OFF,
    "ui.touches_enabled": _ON_OFF,
    "ui.touches_off": "Choose touches from the list shown.",
    "ui.touch_groups_off": "Choose touch groups from the list shown.",
    "ui.avatar": "Choose one of the pictures shown.",
    "ui.text_size": "Text size must be one of: small, default, large.",
    "ui.reduce_motion": _ON_OFF,
    "ui.classic_nav": _ON_OFF,
    "ui.support_details": _ON_OFF,
    "notify.sound": _ON_OFF,
    "notify.sound_name": "Choose one of the sounds shown.",
    "notify.sound_volume": "Volume must be a number from 0 to 1.",
    "notify.quiet_hours": "Quiet hours need a start and an end, each written HH:MM, like 21:00.",
    "region.date_format": "Choose one of the date formats shown.",
    "region.time_format": "Choose 12-hour or 24-hour time.",
}
REFUSED_FALLBACK = "That value is not one this setting accepts."
# Two keys are refused for more than one reason, and the one sentence above is right for only one
# of them. The cause is found by comparing the checker's message with its own constants
# (kestrel.ui_settings); what the person reads is always one of these sentences.
SCENES_NOT_LISTED = "Choose scenes from the list shown."
QUIET_NOT_ON_OFF = "Quiet hours must be on or off."


def _refusal(key: str, exc: ValueError) -> str:
    """The sentence for a refused value of `key`, by cause. Never the text of the exception."""
    cause = str(exc)  # compared with the checker's own sentences, never shown (D-SEC-4)
    if key == "ui.scene_rotation" and cause != u.NO_SCENE_LEFT:
        return SCENES_NOT_LISTED
    if key == "notify.quiet_hours" and cause == u.NOT_ON_OFF:
        return QUIET_NOT_ON_OFF
    return REFUSED_VALUE.get(key, REFUSED_FALLBACK)
PHOTO_REFUSED = "That picture could not be kept. Choose another one."


def _scene_name(value: str) -> str:
    return value.replace("_", " ").title()


def message_for(key: str, value: Any) -> str:
    if key == "ui.scene":
        return "Scene off." if value == u.NO_SCENE else f"{_scene_name(value)} scene on."
    if key == "ui.scene_daily":
        return ("The scene will change every day." if value
                else "The scene will stay as you picked it.")
    if key == "ui.scene_animate":
        return "The scene is moving." if value else "The scene is still."
    if key == "ui.scene_rotation":
        n = len(value)
        return f"Rotation has {n} scene{'' if n == 1 else 's'}."
    if key == "ui.touches_enabled":
        return "Seasonal touches are on." if value else "Seasonal touches are off."
    if key in ("ui.touches_off", "ui.touch_groups_off"):
        return "Seasonal touches updated."
    if key == "ui.avatar":
        return "Picture updated."
    if key == "ui.text_size":
        return f"Text size set to {_TEXT_SIZE.get(value, value)}."
    if key == "ui.reduce_motion":
        return "Motion reduced." if value else "Motion back on."
    if key == "ui.classic_nav":
        return "Pages now load the classic way." if value else "Pages now change in place."
    if key == "ui.support_details":
        return ("Details for support are on." if value
                else "Details for support are off.")
    if key == "notify.sound":
        return "Sounds are on." if value else "Sounds are off."
    if key == "notify.sound_name":
        label = dict(sv.SOUND_LABELS).get(value, value)
        return f"{label} selected."
    if key == "notify.sound_volume":
        return ""  # dragging a slider is not worth a message each time
    if key == "notify.quiet_hours":
        return "Quiet hours are on." if value.get("enabled") else "Quiet hours are off."
    if key == "region.date_format":
        label = dict(sv.date_format_options()).get(value, value)
        return f"Dates show as {label}."
    if key == "region.time_format":
        return "Times show as 12-hour." if value == "12h" else "Times show as 24-hour."
    return "Saved."


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


NOT_SAVED = "Could not save that. Try again."  # the page then shows the value that is saved


async def _held(s: AsyncSession) -> Settings:
    """The settings as they stand, with SQLite's write lock taken first (as settings_io.switch_rule
    does): nothing changes them between this read and the commit. First statement of `s`."""
    await s.execute(text("BEGIN IMMEDIATE"))
    return await load_settings_with_db(s)


def _stale(body: dict[str, Any], now: Any, value: Any,
           clean: Callable[[Any], Any] = lambda v: v) -> bool:
    """Whether the save was made from a value that is no longer the setting's (`now`). Never for a
    save without `was`, or for one that asks for what is already there."""
    if "was" not in body or now == value:
        return False
    was = body["was"]
    for one in was if isinstance(was, list) else ():
        try:
            if clean(one) == now:
                return False
        except (ValueError, TypeError):
            continue
    log.info("settings_save_stale")
    return True


@router.post("/settings/ui")
async def save_ui_key(request: Request) -> Response:
    """Save one key the interface owns. Unknown key: 404 text. A value that is not allowed is
    refused with the plain sentence from kestrel.ui_settings and nothing is written."""
    body = await _json(request)
    key = str(body.get("key") or "")
    if key not in ui_state.OWNED_KEYS:
        return io.refuse("That setting is not one Kestrel can change here.")
    try:
        clean = ui_state.validate(key, body.get("value"))
    except ValueError as exc:
        log.info("settings_ui_refused", key=key, error=str(exc))
        return io.refuse(_refusal(key, exc))
    quiet = bool(body.get("quiet"))
    io.refuse_remote(request, key, clean)
    async with sessionmaker()() as s:
        try:
            now: Any = await _held(s)
            for part in key.split("."):
                now = getattr(now, part)
            prev = await io.read(s, key)
            if prev == clean:
                return io.reply("", noop=True, value=clean)
            if _stale(body, now, clean, ui_state.OWNED_KEYS[key]):
                return io.refuse(NOT_SAVED)
            await ui_state.set_value(s, key, clean)
            await s.commit()
        except SQLAlchemyError as exc:
            await s.rollback()
            log.warning("settings_ui_save_failed", key=key, error=f"{type(exc).__name__}: {exc}")
            return io.refuse(f"Could not save that: {fixed_reason(exc)}")
    extra: dict[str, Any] = {"value": clean}
    if key.startswith("region."):
        async with sessionmaker()() as s:
            st = await load_settings_with_db(s)
        extra["preview"] = sv.region_preview(st.region.date_format, st.region.time_format)
    msg = "" if quiet else message_for(key, clean)
    return io.reply(msg, undo=io.undo_url(key, prev, clean) if msg else None, **extra)


SOUND_LOCAL_ONLY = "Play works on the computer running Kestrel."
SOUND_OFF_VOLUME = "The volume is turned all the way down."
SOUND_NO_PLAYER = "Kestrel could not play a sound on this computer."


@router.post("/settings/sound/preview")
async def preview_sound(request: Request) -> Response:
    """Play (the Play button): Kestrel's own alert sound, `name` at `volume` exactly as the
    controls stand, saved or not, through the same path a delivered alert uses
    (kestrel.services.alert_sound), so what the person hears here is what an alert sounds like.
    The app process plays it on THIS computer, so a request from another device (a phone using
    LAN access) is refused rather than sounding on a computer nobody is looking at. A press while
    a sound is still on is skipped quietly: repeated presses never pile players up. Quiet hours do
    not apply: the person pressed Play."""
    if not is_loopback(request):
        return io.refuse(SOUND_LOCAL_ONLY)
    body = await _json(request)
    try:
        name = u.sound_name(body.get("name"))
    except ValueError as exc:
        log.info("settings_sound_preview_refused", key="notify.sound_name", error=str(exc))
        return io.refuse(REFUSED_VALUE["notify.sound_name"])
    try:
        volume = u.sound_volume(body.get("volume"))
    except ValueError as exc:
        log.info("settings_sound_preview_refused", key="notify.sound_volume", error=str(exc))
        return io.refuse(REFUSED_VALUE["notify.sound_volume"])
    if volume <= 0:
        return io.refuse(SOUND_OFF_VOLUME)
    if await alert_sound.play_async(name, volume, exclusive=True):
        return io.reply("", played=True)
    if alert_sound.is_playing():  # an earlier press is still sounding: nothing to add
        return io.reply("", played=False, busy=True)
    return io.refuse(SOUND_NO_PLAYER)


# ------------------------------------------------------------------------------- tracks
@router.post("/settings/prefs/tracks")
async def save_tracks(request: Request) -> Response:
    """What you're looking for: Employment and Consulting. At least one stays on; turning one off
    hides it everywhere and deletes nothing (D-UI-26, D-UI-28)."""
    from kestrel.ingest.generated import rebuild_generated_sources

    body = await _json(request)
    picked = [t for t in sv.TRACKS if bool(body.get(t))]
    if not picked:
        return io.refuse("Keep at least one on.")
    async with sessionmaker()() as s:
        await _held(s)
        before = tuple(await tracks_svc.load_enabled(s))
        if _stale(body, list(before), picked):
            return io.refuse(NOT_SAVED)
        after = tuple(await tracks_svc.save_enabled(s, picked))
        await s.commit()
        try:
            await rebuild_generated_sources(s)
            await s.commit()
        except (SQLAlchemyError, OSError, ValueError) as exc:  # saved; the searches catch up
            await s.rollback()
            log.warning("generated_sources_rebuild_failed", error=str(exc))
    msgs = {
        ("employment", True): "Employment is on.",
        ("employment", False): "Employment is off and hidden.",
        ("consulting", True): "Consulting and contract work is on.",
        ("consulting", False): "Consulting and contract work is off and hidden.",
    }
    changed = [t for t in sv.TRACKS if (t in before) != (t in after)]
    message = msgs[(changed[0], changed[0] in after)] if changed else "Saved."
    undo = ("/settings/prefs/tracks/undo?was=" + ",".join(before) + "&now=" + ",".join(after))
    return io.reply(message, undo=undo if changed else None, reload=bool(changed),
                    tracks=list(after))


@router.post("/settings/prefs/tracks/undo")
async def undo_tracks(request: Request) -> Response:
    """Undo for the track switches: put back the tracks as they were, only while the choice is
    still the one the save wrote (a track switched since is never overwritten)."""
    from kestrel.ingest.generated import rebuild_generated_sources

    q = request.query_params
    want = [t for t in sv.TRACKS if t in (q.get("was") or "").split(",")]
    now = [t for t in sv.TRACKS if t in (q.get("now") or "").split(",")]
    if not want:
        return io.refuse(io.NO_UNDO)
    async with sessionmaker()() as s:
        if list(await tracks_svc.load_enabled(s)) != now:
            return io.refuse(io.NO_UNDO)
        await tracks_svc.save_enabled(s, want)
        await s.commit()
        try:
            await rebuild_generated_sources(s)
            await s.commit()
        except (SQLAlchemyError, OSError, ValueError):
            await s.rollback()
    return io.reply("Put back.", reload=True)


# ------------------------------------------------------------------------------- scheme
@router.post("/settings/prefs/scheme")
async def save_scheme(request: Request) -> Response:
    """The color scheme every browser sees first (`ui.scheme`). Only the schemes in
    config.UI_SCHEMES are accepted."""
    body = await _json(request)
    scheme = str(body.get("scheme") or "").strip().lower()
    if scheme not in UI_SCHEMES:
        return io.refuse("Choose one of the color schemes shown.")
    async with sessionmaker()() as s:
        if _stale(body, (await _held(s)).ui.scheme, scheme):
            return io.refuse(NOT_SAVED)
        prev = await io.read(s, "ui.scheme")
        await io.write(s, "ui.scheme", scheme)
        await s.commit()
    set_ui_scheme_cache(scheme)
    names = dict(sv.SCHEMES)
    return io.reply(f"{names.get(scheme, scheme.title())} selected.",
                    undo=io.undo_url("ui.scheme", prev, scheme))


# --------------------------------------------------------------------------- notifications
@router.post("/settings/prefs/notify")
async def save_notify(request: Request) -> Response:
    """A "Tell me about" kind (one switch per group of notification kinds) or Computer
    notifications. Kinds not listed are on, so turning one off writes `false` for each of the
    group's kinds and turning it back on removes those rows."""
    body = await _json(request)
    group = str(body.get("group") or "")
    on = bool(body.get("on"))
    if group == "desktop":
        async with sessionmaker()() as s:
            if _stale(body, (await _held(s)).notify.toast, on):
                return io.refuse(NOT_SAVED)
            prev = await io.read(s, "notify.toast")
            await io.write(s, "notify.toast", on)
            await s.commit()
        return io.reply(
            "Computer notifications are on." if on else "Computer notifications are off.",
            undo=io.undo_url("notify.toast", prev, on),
        )
    if group not in sv.NOTIFY_KINDS:
        return io.refuse("That kind of alert is not one Kestrel has.")
    kinds = sv.NOTIFY_KINDS[group][2]
    async with sessionmaker()() as s:
        if _stale(body, sv.notify_on(await _held(s), group), on):
            return io.refuse(NOT_SAVED)
        was = {k: await io.read(s, f"notify.events.{k}") for k in kinds}
        for k in kinds:
            await io.write(s, f"notify.events.{k}", io.ABSENT if on else False)
        await s.commit()
    words = {
        "matches": ("You will hear about new roles worth a look.",
                    "No more alerts for new roles worth a look."),
        "followups": ("You will hear about follow-ups due.", "No more alerts for follow-ups."),
        "stories": ("You will hear about new story drafts.",
                    "No more alerts for new story drafts."),
        "runs": ("You will hear when a run finishes.", "No more alerts when a run finishes."),
        "attention": ("You will hear when something needs attention.",
                      "No more alerts for problems."),
    }[group]
    # One Undo for the group: the first kind's token restores that kind, and the others follow
    # because the page asks for each; here the group is undone as one by repeating the switch.
    undo = ("/settings/prefs/notify/undo?" + "&".join(
        f"{k}={io.dumps(was[k])}" for k in kinds) + f"&now={'on' if on else 'off'}")
    return io.reply(words[0] if on else words[1], undo=undo)


@router.post("/settings/prefs/notify/undo")
async def undo_notify(request: Request) -> Response:
    q = request.query_params
    now = q.get("now")
    keys = [k for k in q.keys() if k != "now"]
    async with sessionmaker()() as s:
        for k in keys:
            if k not in {x for g in sv.NOTIFY_KINDS.values() for x in g[2]}:
                return io.refuse(io.NO_UNDO)
        # Only while every kind still reads as the save left it.
        for k in keys:
            cur = await io.read(s, f"notify.events.{k}")
            expect = io.ABSENT if now == "on" else False
            if cur != expect:
                return io.refuse(io.NO_UNDO)
        try:
            values = {k: io.loads(q.get(k) or "absent") for k in keys}
        except ValueError:
            return io.refuse(io.NO_UNDO)
        if not all(v is io.ABSENT or isinstance(v, bool) for v in values.values()):
            return io.refuse(io.NO_UNDO)
        for k, value in values.items():
            await io.write(s, f"notify.events.{k}", value)
        await s.commit()
    return io.reply("Put back.", reload=True)


# ------------------------------------------------------------------------------------ undo
@router.post("/settings/undo")
async def undo_setting(request: Request) -> Response:
    """Put one setting back to what it was before a save, but only while it still holds exactly
    what that save wrote."""
    q = request.query_params
    key = q.get("key") or ""
    if not io.undoable(key):
        return io.refuse(io.NO_UNDO)
    try:
        prev = io.loads(q.get("prev") or "absent")
        now = io.loads(q.get("now") or "absent")
    except ValueError:
        return io.refuse(io.NO_UNDO)
    # Undo must not reach a key its own route guards, whatever the link carries: the guard comes
    # before the value check, so a key holder is refused the same way for any value.
    io.refuse_remote(request, key, prev)
    if not io.plausible(key, prev):
        return io.refuse(io.NO_UNDO)
    async with sessionmaker()() as s:
        if await io.read(s, key) != now:
            return io.refuse(io.NO_UNDO)
        await io.write(s, key, prev)
        await s.commit()
    await _after_undo(key)
    return io.reply("Put back.", key=key)


async def _after_undo(key: str) -> None:
    if key == "ui.scheme":
        async with sessionmaker()() as s:
            row = await io.read(s, "ui.scheme")
        set_ui_scheme_cache(row if isinstance(row, str) else None)
    if key.startswith("tier0.rules_off."):
        track = key.rsplit(".", 1)[-1]
        from kestrel.web.pages.settings_roles import queue_rule_recheck

        await queue_rule_recheck(track)


# ------------------------------------------------------------------------------- the photo
@router.post("/settings/prefs/avatar/photo")
async def avatar_photo(request: Request) -> Response:
    """Keep a chosen picture as the photo and show it as the picture. It stays on this computer,
    is resized when stored, and never reaches a resume or any export (D-UI-112, D-UI-117)."""
    form = await request.form()
    upload = form.get("photo")
    if upload is None or not hasattr(upload, "read"):
        return io.refuse("Choose a picture first.")
    from kestrel.web.uploads import closing_upload

    async with closing_upload(upload):
        data = await upload.read(profile_photo.MAX_BYTES + 1)
    try:
        await profile_photo.save_async(data)
    except profile_photo.PhotoError as exc:
        log.info("profile_photo_refused", error=str(exc))
        # The sentence and its kind's code from the same refusal (KF-038).
        return io.refuse(authored_error(exc, profile_photo.REFUSALS, PHOTO_REFUSED),
                         code=error_code(exc))
    async with sessionmaker()() as s:
        prev = await io.read(s, "ui.avatar")
        await ui_state.set_value(s, "ui.avatar", "photo")
        await s.commit()
    return io.reply("Picture updated.", undo=io.undo_url("ui.avatar", prev, "photo"),
                    value="photo", photo=f"/profile/photo?v={profile_photo.version()}")


@router.post("/settings/prefs/avatar/photo/remove")
async def avatar_photo_remove(request: Request) -> Response:
    profile_photo.remove()
    async with sessionmaker()() as s:
        await ui_state.set_value(s, "ui.avatar", "initial")
        await s.commit()
    return io.reply("Photo removed.", value="initial")



# ------------------------------------------------------------------------ Resume page limit
PAGE_LIMIT_KEY = "docs.max_pages"
PAGE_LIMIT_DEFAULT = 2
PAGE_LIMIT_REFUSED = "Resume page limit must be a whole number from 1 to 5."
_PAGE_LIMIT_OK = re.compile(r"[1-5]")  # ASCII only: no other digit, sign, space or fraction


PAGE_LIMIT_MAX_BODY = 2048  # bytes; the real form posts about 12
PAGE_LIMIT_MAX_FIELD = 32  # characters before trimming; room for padding around one digit
_NO_VALUE = object()  # the body did not carry exactly one `value`


async def _bounded_body(request: Request) -> bytes | None:
    """The request body, or None when it is longer than PAGE_LIMIT_MAX_BODY. Reads no further
    than the cap, so a huge body is never held."""
    declared = request.headers.get("content-length")
    if declared and declared.isascii() and declared.isdigit() \
            and int(declared) > PAGE_LIMIT_MAX_BODY:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > PAGE_LIMIT_MAX_BODY:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def _page_limit_body(request: Request) -> Any:
    """The one posted `value`, from a urlencoded form or a JSON object; _NO_VALUE when the body
    is anything else (missing field, a duplicated field, another content type, malformed JSON, a
    list, an oversize body). Only an explicit empty string is a blank; nothing here picks one of
    two values or turns a missing value into a reset."""
    raw = await _bounded_body(request)
    if raw is None:
        return _NO_VALUE
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    try:
        if kind == "application/json":
            body = json.loads(raw.decode("utf-8"))
            return body["value"] if isinstance(body, dict) and "value" in body else _NO_VALUE
        if kind == "application/x-www-form-urlencoded":
            values = parse_qs(raw.decode("utf-8"), keep_blank_values=True,
                              strict_parsing=False).get("value", [])
            return values[0] if len(values) == 1 else _NO_VALUE
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _NO_VALUE
    return _NO_VALUE


def parse_page_limit(raw: Any) -> int | None:
    """The limit a posted value stands for: an explicit empty (or whitespace-only) string is the
    default, 1 to 5 is itself, trimmed the way the Within (miles) route trims. Anything else (no
    value, null, a float, a bool, a list, a long string, another script's digit) is None, which
    the route refuses. Never raises."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = str(raw)  # a JSON number
    if not isinstance(raw, str) or len(raw) > PAGE_LIMIT_MAX_FIELD:
        return None
    text = raw.strip()
    if not text:
        return PAGE_LIMIT_DEFAULT
    return int(text) if _PAGE_LIMIT_OK.fullmatch(text) else None


def _page_limit_card(request: Request, value: int, *, error: str | None = None,
                     headers: dict | None = None) -> HTMLResponse:
    ctx = {"pl": {"value": value, "error": error, "error_code": None}}
    return templates().TemplateResponse(
        request, "partials/st_page_limit.html", ctx, headers=headers or {}
    )


@router.post("/settings/prefs/page-limit", response_class=HTMLResponse)
async def save_page_limit(request: Request) -> HTMLResponse:
    """Save the Resume page limit as the `docs.max_pages` row. A refusal swaps the card with the
    sentence under the box and writes nothing. Blank stores 2, so a hand-edited value in
    settings.yml no longer applies. A value already stored is not written again."""
    value = parse_page_limit(await _page_limit_body(request))
    async with sessionmaker()() as s:
        current = (await load_settings_with_db(s)).docs.max_pages
        if value is None:
            return _page_limit_card(request, current, error=PAGE_LIMIT_REFUSED)
        if value == current:
            return _page_limit_card(request, current)
        try:
            await io.write(s, PAGE_LIMIT_KEY, value)
            await s.commit()
        except SQLAlchemyError as exc:
            await s.rollback()
            log.warning("page_limit_save_failed", error=f"{type(exc).__name__}: {exc}")
            return _page_limit_card(request, current,
                                    error=f"Could not save that: {fixed_reason(exc)}")
    message = f"Resume page limit set to {value}."
    toast = json.dumps({"k-toast": {"message": message}}, ensure_ascii=True)
    return _page_limit_card(request, value, headers={"HX-Trigger": toast})
