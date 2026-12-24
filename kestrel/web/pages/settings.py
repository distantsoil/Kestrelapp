"""Settings (SPEC-INTERFACES 2.1). Models per tier with a test button, concurrency, thresholds,
scoring weights per track with proposed recalibration to accept or reject, profile editors, the
filter-rule editor WITH the "test against the last 200 opportunities" preview (how many each rule
would reject), learning settings, model status, notifications, confidential mode, LAN binding with
a generated shared secret, and backup/restore.

The filter preview and the weight-recalibration approval both touch correctness, so this page is
built by the parent, not the fan-out. Settings changes are written to the `setting` table (the
highest-precedence config layer), so they take effect on the next worker cycle with no restart."""

from __future__ import annotations

import asyncio
import contextlib
import html

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel import config as config_mod
from kestrel import paths, startup_health
from kestrel.config import HOSTED_TIER_SENDS, UI_SCHEMES, Settings
from kestrel.db.base import utcnow_iso
from kestrel.db.models import Calibration, Opportunity, Org, Setting, Source
from kestrel.learning.calibration import accept_calibration, reject_calibration
from kestrel.pipeline.profile import load_profile
from kestrel.rules import helpers
from kestrel.services.other_service import backend_label
from kestrel.services.setting_overrides import MCP_TURNED_OFF_KEY, load_settings_with_db
from kestrel.web.auth import LOCAL_DOWNLOAD, LOCAL_ONLY
from kestrel.web.auth import SETTING_KEY as SHARED_SECRET_KEY
from kestrel.web.deps import sessionmaker, set_ui_scheme_cache, templates
from kestrel.web.errors import authored_error, code_html, fixed_reason, plain_error
from kestrel.web.uploads import closing_upload

# Settings > Appearance (docs/UI_PROPOSAL.html): the two shipped schemes with their swatches.
# Light/dark/system is a per-browser choice (localStorage) and is never stored server-side.
SCHEME_CARDS: tuple[dict, ...] = (
    {
        "id": "indigo", "name": "Paper and Indigo",
        "blurb": "Warm paper in light, true charcoal in dark, indigo accent. The default.",
        "swatches": ("#FFFFFF", "#FAF9F6", "#4F5BD5", "#1B1B1F", "#141417", "#7B86F0"),
    },
    {
        "id": "teal", "name": "Graphite and Teal",
        "blurb": "Neutral graphite with a calm teal accent. Verdict colors stay the same.",
        "swatches": ("#FFFFFF", "#F4F6F7", "#0F8F7E", "#17191D", "#111316", "#2CC4AE"),
    },
)
UI_SCHEME_KEY = "ui.scheme"


async def _filter_preview(session: AsyncSession, settings: Settings, sample: int = 200) -> dict:
    """For each hard-blocker rule, how many of the last `sample` opportunities it would reject:
    what the operator sees before changing filters.yml, the real effect on real data per rule."""
    filters = helpers.load_filters(str(paths.config_file("filters.yml")))
    opps = (
        (
            await session.execute(
                select(Opportunity).order_by(Opportunity.first_seen_at.desc()).limit(sample)
            )
        )
        .scalars()
        .all()
    )
    profiles = {t: load_profile(t) for t in ("employment", "consulting")}
    orgs: dict[int, Org] = {}
    sources: dict[int, Source] = {}
    out: dict[str, list[dict]] = {}
    for track in ("employment", "consulting"):
        track_opps = [o for o in opps if o.track == track]
        rules = (filters.get(track) or {}).get("hard_blockers", []) or []
        counts = {r.get("id", "?"): 0 for r in rules}
        for opp in track_opps:
            org = orgs.get(opp.org_id) if opp.org_id else None
            if opp.org_id and org is None:
                org = orgs[opp.org_id] = await session.get(Org, opp.org_id)
            src = sources.get(opp.source_id) if opp.source_id else None
            if opp.source_id and src is None:
                src = sources[opp.source_id] = await session.get(Source, opp.source_id)
            ev = helpers.build_evaluator(
                opp=opp, org=org, profile=profiles.get(track), source=src, settings=settings
            )
            for rule in rules:
                try:
                    if ev.eval(rule["when"]):
                        counts[rule.get("id", "?")] += 1
                except Exception as exc:  # a bad rule shows 0, never breaks the preview
                    _ = exc
        out[track] = [
            {
                "id": r.get("id", "?"),
                "reason": r.get("reason"),
                "rejects": counts[r.get("id", "?")],
                "of_n": len(track_opps),
            }
            for r in rules
        ]
    return out


async def _proposed_calibrations(session: AsyncSession) -> list[Calibration]:
    return list(
        (
            await session.execute(
                select(Calibration).where(Calibration.status == "proposed").order_by(Calibration.id)
            )
        )
        .scalars()
        .all()
    )


router = APIRouter()


async def _prefs_ctx(settings: Settings) -> dict:
    """What Preferences shows and what the scene managers start from (D-UI-106, D-UI-110)."""
    import json as _json
    from datetime import date as _date

    from kestrel import ui_settings as u
    from kestrel.date_display import format_display
    from kestrel.services import profile_photo
    from kestrel.services import tracks as tracks_svc
    from kestrel.web import settings_view as sv

    ui, notify, region = settings.ui, settings.notify, settings.region
    first = ""
    for track in ("employment", "consulting"):
        prof = load_profile(track)
        first = str(getattr(prof, "first_name", "") or "").strip()
        if first:
            break
    initial = (first[:1] or "K").upper()
    photo_v = profile_photo.version()
    quiet = dict(notify.quiet_hours)
    starts, ends = sv.quiet_choices()
    touches_off = [sv.TOUCH_JS[t] for t in ui.touches_off if t in sv.TOUCH_JS]
    data = {
        "todayLabel": format_display(_date.today(), "weekday_long"),
        "touchDays": sv.TOUCH_DAYS, "touchLabels": sv.touch_date_labels(),
        "scene": ui.scene, "daily": ui.scene_daily, "rotation": list(ui.scene_rotation),
        "order": list(u.SCENES), "animate": ui.scene_animate, "touches": ui.touches_enabled,
        "touchesOff": touches_off, "avatar": ui.avatar, "sound": notify.sound,
        "soundName": notify.sound_name, "volume": int(round(notify.sound_volume * 100)),
        "quiet": quiet, "textSize": ui.text_size, "reduceMotion": ui.reduce_motion,
        "tracks": list(tracks_svc.enabled_tracks_cached()),
        "scheme": ui.scheme,
    }
    return {
        "tracks": tuple(tracks_svc.enabled_tracks_cached()),
        "schemes": sv.SCHEMES, "scheme": ui.scheme, "avatar": ui.avatar,
        "avatar_icons": sv.AVATAR_ICONS, "avatar_names": sv.AVATAR_NAMES, "initial": initial,
        "photo": f"/profile/photo?v={photo_v}" if photo_v else "",
        "scene_animate": ui.scene_animate, "touches_enabled": ui.touches_enabled,
        "text_sizes": sv.TEXT_SIZES, "text_size": ui.text_size, "reduce_motion": ui.reduce_motion,
        "classic_nav": ui.classic_nav,
        "date_formats": sv.date_format_options(), "date_format": region.date_format,
        "time_formats": sv.time_options(), "time_format": region.time_format,
        "region_preview": sv.region_preview(region.date_format, region.time_format),
        "page_limit": {"value": settings.docs.max_pages, "error": None, "error_code": None},
        "notify_kinds": list(sv.NOTIFY_KINDS.items()),
        "notify_on": {g: sv.notify_on(settings, g) for g in sv.NOTIFY_KINDS},
        "toast": notify.toast, "sound": notify.sound, "sounds": sv.SOUND_LABELS,
        "sound_name": notify.sound_name, "volume": int(round(notify.sound_volume * 100)),
        "quiet": quiet, "quiet_starts": starts, "quiet_ends": ends,
        "data_json": _json.dumps(data).replace("<", "\\u003c"),
        "today": _date.today().isoformat(),
    }


async def _computer_ctx(request: Request) -> dict:
    from kestrel.services import updater
    from kestrel.web.pages.settings_computer import mode_ctx, option_state
    from kestrel.web.pages.updates import format_last_checked

    ctx = await mode_ctx()
    ctx["opt"] = await option_state()
    async with sessionmaker()() as s:
        state = await updater.load_state(s)
        ctx["update_last_checked"] = format_last_checked(state.last_checked_at)
    ctx["oob"] = False
    ctx["key_result"] = None
    return ctx


async def pane_ctx(pane: str, request: Request) -> dict:
    """The context one section's partial needs. The heavy sections run only when asked for."""
    if pane == "computer":
        return await _computer_ctx(request)
    if pane == "roles":
        from kestrel.web.pages.settings_roles import roles_pane_ctx

        return await roles_pane_ctx(request)
    if pane == "scoring":
        from kestrel.web.pages.settings_learn import scoring_pane_ctx

        return await scoring_pane_ctx(request)
    if pane == "privacy":
        from kestrel.web.pages.settings_privacy import access_ctx, conf_ctx, mcp_ctx

        return {**await conf_ctx(), **await access_ctx(request), **await mcp_ctx()}
    if pane == "extension":
        from kestrel.web.pages.settings_extension import extension_ctx

        return await extension_ctx(request)
    if pane == "data":
        from kestrel.web.pages.settings_data import data_pane_ctx

        return await data_pane_ctx(request)
    if pane == "preferences":
        async with sessionmaker()() as s:
            settings = await load_settings_with_db(s)
        return {"pf": await _prefs_ctx(settings)}
    raise KeyError(pane)


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    if request.headers.get("HX-Request"):
        async with sessionmaker()() as s:
            settings = await load_settings_with_db(s)
            preview = await _filter_preview(s, settings)
        return templates().TemplateResponse(
            request, "partials/filter_preview.html", {"preview": preview}
        )
    from datetime import date

    from kestrel import ui_settings as u
    from kestrel.web import settings_view as sv

    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
    ui = settings.ui
    ctx: dict = {
        "title": "Settings",
        "query": dict(request.query_params),
        "settings": settings,
        "groups": sv.GROUPS,
        "help": sv.HELP,
        "how_it_works": sv.HOW_IT_WORKS,
        "band_scene": u.scene_for_day(ui.scene, ui.scene_daily, list(ui.scene_rotation),
                                      date.today()),
        "band_animate": ui.scene_animate,
    }
    for pane in ("computer", "privacy", "extension", "data", "preferences"):
        ctx.update(await pane_ctx(pane, request))
    # Both A and the section partials read `pane` and these names; the page sets `pane` itself.
    return templates().TemplateResponse(request, "settings.html", ctx)


@router.get("/settings/section/{pane}", response_class=HTMLResponse)
async def settings_section(request: Request, pane: str):
    """One section's body, for the sections the page loads when they first open and for a swap in
    place after a track switch or an Undo."""
    from kestrel.web import settings_view as sv

    if pane not in sv.SECTION_IDS:
        return HTMLResponse("That section does not exist.", status_code=404)
    ctx = await pane_ctx(pane, request)
    ctx["pane"] = pane
    ctx.setdefault("track", request.query_params.get("track") or "")
    return templates().TemplateResponse(request, "partials/st_pane.html", ctx)


@router.get("/settings/filters/preview", response_class=HTMLResponse)
async def filters_preview(request: Request):
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        preview = await _filter_preview(s, settings)
    return templates().TemplateResponse(
        request, "partials/filter_preview.html", {"preview": preview}
    )


async def _set(session: AsyncSession, key: str, value) -> None:
    row = await session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = utcnow_iso()


async def _unset(session: AsyncSession, key: str) -> None:
    row = await session.get(Setting, key)
    if row is not None:
        await session.delete(row)


@router.post("/settings", response_class=HTMLResponse)
async def save_settings(request: Request):
    """Persist core settings to the setting table. Only known keys are written; anything else is
    ignored so a stray field can never corrupt config loading."""
    form = await request.form()
    async with sessionmaker()() as s:
        # An unchecked checkbox is not submitted, so a bare `"confidential_mode" in form` could only
        # ever turn the mode ON. The template posts a hidden "off" companion; "on" present means
        # checked, so unchecking + Save correctly writes False and the mode can be turned off.
        conf_on = "on" in form.getlist("confidential_mode")
        # The EFFECTIVE value decides (settings.yml with the setting rows on top): a mode turned
        # on in settings.yml with no row is still on, and only this computer may turn it off.
        if not conf_on and (await load_settings_with_db(s)).confidential_mode is True:
            from kestrel.web.settings_io import refuse_remote

            refuse_remote(request, "confidential_mode", False)  # OFF is this computer only
        await _set(s, "confidential_mode", conf_on)
        for key in ("concurrency.tier1", "concurrency.tier2"):
            v = form.get(key)
            if v:
                with contextlib.suppress(ValueError):
                    tier = key.split(".")[1]
                    values = config_mod.Concurrency.model_validate_strings(
                        {tier: str(v)}, strict=True,
                    )
                    await _set(s, key, getattr(values, tier))
        # The posting age rules (Tier 0 stale and stale_trigger, D-UI-73): the place a "Set
        # aside by your posting age rule" sentence sends the operator. Whole days, 1 to 3650.
        for key in ("max_posting_age_days", "consulting.max_trigger_age_days"):
            v = str(form.get(key) or "").strip()
            if v.isdigit() and 1 <= int(v) <= 3650:
                await _set(s, key, int(v))
        for key in ("thresholds.keep", "thresholds.shortlist"):
            v = form.get(key)
            if v:
                with contextlib.suppress(ValueError):
                    await _set(s, key, float(v))
        await s.commit()
    return HTMLResponse("Saved. Changes apply on the next worker cycle.")


def _appearance_ctx(settings: Settings) -> dict:
    return {
        "scheme_cards": SCHEME_CARDS,
        "scheme": settings.ui.scheme,
        "close_to_tray": settings.ui.close_to_tray,
    }


@router.post("/settings/desktop", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def save_desktop(request: Request):
    """Store `ui.close_to_tray` (D-UI-8). The desktop shell reads the row on every window close,
    so the change applies to the next close with no restart."""
    from kestrel.web.deps import CLOSE_TO_TRAY_KEY

    form = await request.form()
    on = "on" in form.getlist("close_to_tray")
    async with sessionmaker()() as s:
        await _set(s, CLOSE_TO_TRAY_KEY, on)
        await s.commit()
    return HTMLResponse(
        "Saved. Closing the window now hides Kestrel to the tray; the worker keeps running."
        if on
        else "Saved. Closing the window now quits Kestrel and stops the worker."
    )


@router.post("/settings/updates", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def save_updates(request: Request):
    """Store `updates.enabled`. The update loop re-reads it every pass, so no restart is needed."""
    form = await request.form()
    on = "on" in form.getlist("updates_enabled")
    async with sessionmaker()() as s:
        await _set(s, "updates.enabled", on)
        await s.commit()
    return HTMLResponse("Saved." if on else "Saved. Kestrel will not check for updates.")


@router.post("/settings/appearance", response_class=HTMLResponse)
async def save_appearance(request: Request):
    """Store the color scheme as `ui.scheme` so the server renders it on <html> for the first
    paint in every browser. The theme (light/dark/system) is not posted: it stays in the
    browser. An unknown scheme is refused with a 400 and nothing is written, because a bad row
    would fail every settings load (the field is a Literal)."""
    form = await request.form()
    scheme = str(form.get("scheme") or "").strip().lower()
    if scheme not in UI_SCHEMES:
        known = ", ".join(UI_SCHEMES)
        return HTMLResponse(
            f"Unknown scheme {html.escape(scheme or '(empty)')}; expected one of {known}.",
            status_code=400,
        )
    async with sessionmaker()() as s:
        await _set(s, UI_SCHEME_KEY, scheme)
        await s.commit()
    set_ui_scheme_cache(scheme)
    return HTMLResponse(f"Saved. {scheme.capitalize()} is now the default scheme on every device.")


@router.post("/settings/calibration/{calibration_id}/{action}", response_class=HTMLResponse)
async def decide_calibration(calibration_id: int, action: str):
    """Accept or reject a proposed weight recalibration. Never applied silently: only the operator's
    click here changes the live weights."""
    async with sessionmaker()() as s:
        if action == "accept":
            await accept_calibration(s, calibration_id)
            msg = "Recalibration accepted. New weights take effect next cycle."
        elif action == "reject":
            await reject_calibration(s, calibration_id)
            msg = "Recalibration rejected. Weights unchanged."
        else:
            return HTMLResponse("unknown action", status_code=400)
    return HTMLResponse(msg)


@router.post("/settings/restore", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def restore_from_upload(request: Request):
    """The 'restore from the setup window' the spec asks for: accept an uploaded backup zip and
    restore it via the same kestrel.services.backup logic the CLI uses. A bad upload never 500s --
    a missing file, a non-zip, or a zip that is not a Kestrel backup all come back as a readable
    message in the Backup section instead of a crash."""
    import html
    import shutil
    import sqlite3
    import tempfile
    import zipfile
    from pathlib import Path

    from kestrel.services import backup as backup_mod
    from kestrel.services import maintenance
    from kestrel.services.backup import (
        BACKUP_REFUSALS,
        RESTORE_FALLBACK,
        InvalidBackupError,
    )
    from kestrel.services.reset import MAINTENANCE_WAIT_S
    from kestrel.web import app as app_mod
    from kestrel.web.import_draft import new_epoch  # a restore replaces the data (D-UI-998)

    form = await request.form()
    upload = form.get("backup_file")
    if upload is None or not getattr(upload, "filename", ""):
        return HTMLResponse(
            '<div class="warnbox" data-k-refused>Choose a backup .zip file first.</div>')
    # D-SEC-11: the opt-in, unticked by default. Only this computer can restore at all (LOCAL_ONLY).
    restore_local = str(form.get("restore_local") or "") == "1"

    try:
        # `closing_upload` because the upload owns a spooled temp file that holds an OS handle
        # once it has rolled to disk. Reading it is not closing it, and nothing else will
        # (D-RR1-4). This route is also the one that later replaces kestrel.db, so a handle left
        # open here is a sharing violation against the restore itself.
        async with closing_upload(upload):
            data = await upload.read()
    except OSError as exc:
        log.warning("restore_upload_read_failed", error_type=type(exc).__name__, error=str(exc))
        return HTMLResponse(
            f'<div class="warnbox" data-k-refused>Could not read the upload: '
            f"{html.escape(fixed_reason(exc))}</div>"
        )

    # The archive's own entry names are the uploader's to choose (a rejected member may be named
    # `config/<img src=x onerror=...>/../../x.yml`), so no refusal quotes one: `InvalidBackupError`
    # carries a sentence from `backup.BACKUP_REFUSALS` and the name goes to the log (D-SEC-4).
    # The database is written through SQLite while the app's connections stay open (R1), so the
    # pool is NOT torn down here: disposing it used to leave the background loops on the old
    # engine and every new request on a second one, both open on the same file. What must stop is
    # the worker, so a cycle that read the old data does not write its results into the restored
    # data. #163 A1 (D-QUEUE-15402): "Only `maintenance.begin` closes the hold and only `_run`'s
    # `finally` reopens it. The request owns nothing after `begin`. Nothing in Kestrel cancels
    # `_run`." So a tray Resume cannot release the hold, a second restore (or a reset) is refused,
    # and a page that goes away does not stop a restore that was admitted.
    def already_running() -> HTMLResponse:
        return HTMLResponse(
            '<div class="warnbox" data-k-refused>A restore or reset is already running, so nothing '
            "was restored. Try again when it finishes.</div>"
        )

    if maintenance.owner() is not None:
        return already_running()

    def log_refusal(exc: Exception) -> None:
        if isinstance(exc, InvalidBackupError):
            log.info("restore_refused_upload", error=str(exc))
        else:
            log.warning("restore_failed", error_type=type(exc).__name__, error=str(exc))

    def refused(exc: Exception, *, logged: bool = False) -> HTMLResponse:
        if not logged:
            log_refusal(exc)
        if isinstance(exc, InvalidBackupError):
            said = authored_error(exc, BACKUP_REFUSALS, RESTORE_FALLBACK)
            return HTMLResponse(f'<div class="warnbox" data-k-refused>{html.escape(said)}</div>')
        return HTMLResponse(
            '<div class="warnbox" data-k-refused>Restore failed: '
            f"{html.escape(fixed_reason(exc))}</div>"
        )

    # The scratch folder is the request's until `begin` and the operation's after it: `_run`
    # removes it once the hold has reopened. The request removes it only when `begin` was never
    # reached (a refused upload, a cancel before it, or `begin` refused).
    tmp = Path(tempfile.mkdtemp(prefix="kestrel-upload-"))
    began = False
    try:
        tmp_zip = tmp / "uploaded-backup.zip"
        # D-QUEUE-10: the upload is checked BEFORE any loop is stopped. Stopping hands back the
        # leases of the work in flight, so a refusal found only after the stop cost that work
        # for nothing. The checks are blocking I/O, so they run in a thread.
        try:
            await asyncio.to_thread(tmp_zip.write_bytes, data)
            await asyncio.to_thread(backup_mod.check_backup, tmp_zip)
        except (InvalidBackupError, OSError, zipfile.BadZipFile, sqlite3.Error) as exc:
            return refused(exc)

        async def restore_unit() -> tuple[str, object]:
            # D-SEC-20, #163 A3: the worker AND the online lane finish the unit they hold, park,
            # and are then stopped and awaited (never cancelled, no lease handed back), so
            # nothing that read the old data writes into the restored data; they start again
            # when the restore is done.
            async with app_mod.work_loops_stopped(MAINTENANCE_WAIT_S) as stopped:
                if (
                    not stopped
                    # A quit began during the wait: change nothing (#163 A1, A4).
                    or app_mod.app_stopping()
                ):
                    return "busy", None
                try:
                    # Extraction, validation and the database write are blocking I/O on a path
                    # shared with every request on uvicorn's one loop, so they run in a thread.
                    # D-QUEUE-21: the setup loop's task-row writes wait while it runs.
                    if restore_local:  # D-SEC-11: only the ticked box passes the opt-in
                        result = await backup_mod.restore_while_running(
                            tmp_zip, restore_local_settings=True)
                    else:
                        result = await backup_mod.restore_while_running(tmp_zip)
                except (InvalidBackupError, OSError, zipfile.BadZipFile, sqlite3.Error) as exc:
                    # Logged here, in the operation, so a page that went away still leaves the
                    # line (#163 A4, review note on A1).
                    log_refusal(exc)
                    return "refused", exc
                # Process caches that would otherwise answer from the data just replaced (the
                # restored database carries its own tracks, UI scheme and status counts;
                # restore_backup put this machine's own LAN key back, but the auth cache is
                # reset all the same), and the shipped sources and layouts a backup from an
                # older Kestrel does not have yet. The same put-back the in-app reset does. A
                # restore that wrote the database returns a result even when a later part
                # failed (D-SEC-23), so this runs whenever the database was replaced.
                # Each step runs on its own: one that fails is logged, the later ones still
                # run, and SetupUnfinished is raised after the last (#163 A5, `put_back`). The
                # data changed all the same, so that is an outcome to show (M6), not a crash,
                # and the epoch goes to the tab whenever its step moved it.
                from kestrel.services import reset as reset_mod
                from kestrel.web import auth

                epochs: list[object] = []

                async def move_epoch() -> None:
                    # Drafts typed against the replaced data are stale, even when the backup
                    # carried the very epoch they were saved under. The answer names the new
                    # epoch, so the tab that ran the restore moves to it at once (D-UI-998
                    # amendment 3).
                    epochs.append(await asyncio.to_thread(new_epoch))

                try:
                    await reset_mod.put_back(
                        app_mod,
                        first=[
                            ("reset_cache", lambda: auth.reset_cache()),
                            # A restored database may hold no key (#151).
                            ("ensure_tunnel_key", lambda: auth.ensure_tunnel_key()),
                        ],
                        last=[("new_epoch", move_epoch)],
                    )
                except reset_mod.SetupUnfinished:
                    return "unfinished", (result, epochs[0] if epochs else None)
                return "restored", (result, epochs[0])

        # The stopping check and `begin` run with no await between them.
        if app_mod.app_stopping():
            return already_running()
        try:
            op = maintenance.begin("restore", restore_unit, scratch=tmp)
        except maintenance.Busy:
            return already_running()
        began = True
    finally:
        if not began:
            shutil.rmtree(tmp, ignore_errors=True)
    # A page that goes away cancels this await only; the restore carries on to its own end.
    outcome, value = await asyncio.shield(op.task)
    if outcome == "busy":
        return HTMLResponse(
            '<div class="warnbox" data-k-refused>Kestrel is in the middle of a run, so nothing was '
            "restored. Try again in a minute.</div>"
        )
    if outcome == "refused":
        return refused(value, logged=True)
    result, epoch = value
    # The data changed and a setup step failed (#163 A5, design F9 and F12): M6 leads, DAT-011.
    unfinished = outcome == "unfinished"
    m6 = ("Your data was restored, but Kestrel could not finish refreshing it. Restart Kestrel "
          "to try again.")
    code = code_html("DAT-011") if unfinished else ""

    # Escaped: the restored config and document file names come from the archive, which the
    # uploader controls (the same reason no refusal above quotes an entry name).
    if form.get("from_settings"):
        # Settings > Your data: one plain sentence and a message, not the file-by-file summary.
        import json as _json

        name = html.escape(str(getattr(upload, "filename", "") or "the backup"))
        before = html.escape(
            Path(str(result.pre_restore_backup)).name if result.pre_restore_backup
            else "the Kestrel-backups folder"
        )
        # A crafted or cross-machine backup can name files outside the data folder (issue #150)
        # or a model file the uploader wants Kestrel to load (issue #173), and carries tables,
        # views and queued work that are never imported (D-SEC-20); the restore neutralized each,
        # and this page says so: a count, never a path or a value.
        notes = result.notes()
        # D-SEC-23: a part that failed after the database write is said in plain words, and the
        # line leads with what was restored, not "Restored from" (the result's own first note
        # says the same for the CLI, so it is not repeated here).
        if result.parts_failed:
            parts = " and ".join(f"the {p}" for p in result.parts_failed)
            lead = (f"Restored the database from {name}, but {parts} could not be restored. "
                    "Restore the same backup again to try them once more.")
            notes = notes[1:]
        else:
            lead = "" if unfinished else f"Restored from {name}."
        if unfinished:
            lead = f"{m6} {lead}" if lead else m6
        note = (" " + " ".join(notes)) if notes else ""
        partial = unfinished or bool(result.parts_failed)
        tone = "st-note--bad" if partial else "st-note--good"
        text = f"{lead}{note} Earlier data saved as {before}."
        toast: dict[str, object] = {"message": html.unescape(text), "timeout": 9000}
        if partial:
            toast["tone"] = "warn"
        trigger: dict[str, object] = {"k-toast": toast}
        if epoch is not None:  # None only when the epoch's own step failed: it did not move
            trigger["kestrel-data-epoch"] = epoch
        return HTMLResponse(
            f'<p class="st-note {tone}" role="status" data-testid="st-restored">{text}{code}</p>',
            headers={"HX-Trigger": _json.dumps(trigger)},
        )
    lines = "<br>".join(html.escape(line) for line in result.summary_lines())
    if unfinished:
        head = m6
    elif result.parts_failed:
        head = "Restore partly complete. Kestrel is using the restored database now."
    else:
        head = "Restore complete. Kestrel is using the restored data now."
    return HTMLResponse(f'<div class="muted">{head}<br>{lines}{code}</div>')


@router.post("/settings/restore/preview", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def restore_preview(request: Request):
    """Step one of the restore opt-in (D-SEC-11): read the uploaded backup and list the AI and
    connection settings it would set, without applying anything and without sending anything.
    The confirmation shows this list beside the unticked box."""
    import html
    import sqlite3
    import tempfile
    import zipfile
    from pathlib import Path

    from starlette.datastructures import UploadFile

    from kestrel.services.backup import (
        BACKUP_REFUSALS,
        RESTORE_FALLBACK,
        InvalidBackupError,
    )
    from kestrel.services.backup_preview import preview_backup

    form = await request.form()
    upload = form.get("backup_file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return HTMLResponse("")
    try:
        async with closing_upload(upload):
            data = await upload.read()
    except OSError as exc:
        log.warning("restore_preview_read_failed", error_type=type(exc).__name__)
        return HTMLResponse(
            f'<p class="st-dsm">Could not read the upload: {html.escape(fixed_reason(exc))}</p>')
    try:
        with tempfile.TemporaryDirectory(prefix="kestrel-preview-up-") as tmp:
            tmp_zip = Path(tmp) / "uploaded-backup.zip"
            tmp_zip.write_bytes(data)
            preview = await asyncio.to_thread(preview_backup, tmp_zip)
    except InvalidBackupError as exc:
        said = authored_error(exc, BACKUP_REFUSALS, RESTORE_FALLBACK)
        return HTMLResponse(f'<p class="st-dsm" data-testid="st-restore-preview-bad">'
                            f"{html.escape(said)}</p>")
    except (OSError, zipfile.BadZipFile, sqlite3.Error) as exc:
        log.warning("restore_preview_failed", error_type=type(exc).__name__)
        return HTMLResponse(
            f'<p class="st-dsm">The settings could not be read: {html.escape(fixed_reason(exc))}'
            "</p>")
    return templates().TemplateResponse(
        request, "partials/st_restore_preview.html", {"pv": preview})


def _copy_row(value: str, *, code_testid: str, button_testid: str, label: str) -> str:
    """A value shown as selectable text with a one-click Copy beside it (#26). Escaped for both
    the text and the attribute. Deliberately not an anchor: the join URL carries the secret, and a
    click would land it in the desktop browser's history (D-UI-79)."""
    safe = html.escape(value, quote=True)
    return (
        '<div class="copyrow">'
        f'<code class="mono" data-testid="{code_testid}">{safe}</code>'
        f'<button type="button" class="btn ghost small" data-testid="{button_testid}" '
        f'data-path="{safe}" @click="navigator.clipboard.writeText($el.dataset.path)" '
        f'title="Copy {label}">Copy</button></div>'
    )


def _lan_partial(request: Request, lan, note: str | None = None, *, ok: bool = True):
    return templates().TemplateResponse(
        request, "partials/lan_bind.html", {"lan": lan, "lan_note": note, "lan_ok": ok}
    )


@router.post("/settings/lan/bind", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def lan_bind(request: Request):
    """Turn LAN access on or off (#27, D-SEC-3) by writing server.bind_all to the user's
    settings.yml, where the bind address and both browser guards read it. It takes effect after a
    restart. Only a request from this machine may change it, even one carrying the shared key;
    enabling needs an existing shared secret and the acknowledgement; every refusal is a line on the
    panel and changes nothing."""
    from kestrel.services import lan_access

    form = await request.form()
    want_on = str(form.get("bind_all") or "") == "on"
    async with sessionmaker()() as s:
        secret_row = await s.get(Setting, SHARED_SECRET_KEY)
    has_secret = bool(secret_row and isinstance(secret_row.value, str) and secret_row.value)
    running = getattr(request.app.state, "bind_all", None)

    def view():
        return lan_access.state(running_on=running, has_secret=has_secret)

    if want_on:
        if not has_secret:
            return _lan_partial(
                request, view(),
                "Generate the shared secret first.", ok=False,
            )
        if str(form.get("ack") or "") != "on":
            return _lan_partial(
                request, view(),
                "Tick the box to turn it on.", ok=False,
            )
    try:
        lan_access.set_bind_all(want_on)
    except lan_access.LanAccessError as exc:
        return _lan_partial(request, view(), plain_error(exc), ok=False)
    after = view()
    note = "Takes effect after restart."
    if after.env_name and after.effective_on != want_on:
        note += (
            f" The environment variable {after.env_name} is set to {after.env_value} and wins "
            "over this switch until you remove it."
        )
    return _lan_partial(request, after, note)


@router.post("/settings/lan/secret", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def generate_secret(request: Request):
    """Generate (or rotate) the LAN shared secret and show the QR a phone can scan to join.

    The secret is now genuinely enforced: kestrel/web/auth.py requires it on every non-loopback
    request. Rotating it here takes effect immediately, with no restart, and instantly locks out any
    device holding the previous key, which is the only revocation mechanism a single shared
    credential can offer.
    """
    from kestrel.web.auth import generate_key, set_cached_key

    token = generate_key()
    async with sessionmaker()() as s:
        await _set(s, SHARED_SECRET_KEY, token)
        await s.commit()
    set_cached_key(token)  # the middleware reads the cache, so rotation is live at once

    # Everything past this point is presentation. The rotation is already committed, so a failure
    # here must still show the operator the new secret: 500ing after a commit would lock out every
    # joined device AND withhold the key needed to rejoin.
    return HTMLResponse(_lan_join_html(token, request))


def _lan_join_html(token: str, request: Request) -> str:
    """The secret block: QR, secret with Copy, join link as text with Copy. One renderer for the
    Settings page on load and for the Generate/Rotate response, so the two always match (#26)."""
    from kestrel.web.auth import join_url, lan_host_ip, qr_svg

    try:
        host = lan_host_ip()
        port = request.url.port or 8765
    except (ValueError, OSError):
        host, port = None, 8765
    secret_row = _copy_row(
        token, code_testid="lan-secret", button_testid="copy-secret", label="the secret"
    )
    if host is None:
        return (
            f"{secret_row}"
            '<p class="muted">No LAN address was detected, so there is no join link to show. '
            "Pass the key as the X-Kestrel-Key header.</p>"
        )
    url = join_url(host, port, token)
    svg = qr_svg(url)
    qr_block = (
        f'<div class="qr" data-testid="lan-qr">{svg}</div>'
        if svg
        else '<p class="muted">QR rendering is unavailable; use the link below.</p>'
    )
    url_row = _copy_row(
        url, code_testid="join-url", button_testid="copy-join-url", label="the join link"
    )
    return (
        f"{secret_row}"
        f"{qr_block}"
        '<p class="muted">Scan with a phone on the same network, or paste the link into its '
        "browser once.</p>"
        f"{url_row}"
    )


# ------------------------------------------------------------------ hosted provider (BYOK)
# The one place a hosted key is entered, and the one place Hosted mode (SPEC 6.4) is turned on:
# an explicit, acknowledged opt-in that lets any tier use an external backend. The key goes to
# the data-home .env; everything else is a setting-table row.
import structlog  # noqa: E402

from kestrel.llm import consent  # noqa: E402
from kestrel.llm import providers as prov  # noqa: E402
from kestrel.services.hosted_connect import FREE_PROVIDERS, provider_order, tier_label  # noqa: E402

log = structlog.get_logger()

# What each hostable tier transmits once it is routed to a hosted backend. Shown in the
# disclosure and beside each row of the per-tier table; keep it exact.
_TIER_SENDS: dict[str, str] = HOSTED_TIER_SENDS


def _tier_sends(settings: Settings) -> dict[str, str]:
    # One source with the acknowledgement record (config.HostedMode.disclosure_terms), so
    # the text shown is the text an acknowledgement is checked against.
    return dict(settings.llm.hosted_mode.disclosure_terms()["sends"])


def _local_model_hint(tier: str) -> str | None:
    """The active hardware profile's base model for a local tier, so the operator sees what the
    derived `kestrel-<tier>` model is built from. None when no profile was chosen."""
    from kestrel.llm import profiles

    active = profiles.load_active_profile()
    if active is None:
        return None
    try:
        return profiles.load_catalog().profile(active.profile).models.for_tier(tier)
    except (KeyError, AttributeError, OSError, ValueError):
        return None


def _active_profile_name() -> str | None:
    from kestrel.llm import profiles

    active = profiles.load_active_profile()
    return active.profile if active else None


async def _mode_cards(session: AsyncSession, settings: Settings) -> dict:
    """What the two switch buttons say under themselves. The Local card reads the LOCAL tier set
    (settings resolved with mode local, since under mode hosted `tiers` is already overlaid);
    the Hosted card reads the hosted assignments."""
    from kestrel.config import hosted_mode_problem
    from kestrel.llm.client import tier_credit_hold
    from kestrel.llm.consent import tier_is_hosted
    from kestrel.web import hosted_flow

    local = await load_settings_with_db(session, mode="local")
    local_models = {
        t: local.llm.tiers[t].model for t in ("tier1", "tier2", "docsel") if t in local.llm.tiers
    }
    # The backend each local-set tier actually names, so a legacy external row (llm.tiers.<tier>
    # .backend=frontier, written before D-HOSTED-2) is visible on the Local card, not hidden.
    local_backends = {t: local.llm.tiers[t].backend for t in local_models}
    assignments = prov.assignment_status(settings)
    hosted_rows = [r for r in assignments if r.external and r.tier != prov.FRONTIER_TIER]
    providers = {backend_label(r.backend) for r in hosted_rows}
    return {
        "mode": settings.llm.mode,
        "hosted_problem": hosted_mode_problem(settings),
        "local_profile": _active_profile_name(),
        "local_models": local_models,
        "local_backends": local_backends,
        "hosted_models": {r.tier: r.model for r in hosted_rows},
        "hosted_providers": sorted(providers),
        "assignment_rows": assignments,
        # The steps whose calls go to an online service NOW, by the rules the client itself
        # applies before a request (the step's backend is external and the one send gate is
        # open; the provider is not held as out of credit, D-PRIV-893), never by the mode row:
        # a step whose own stored row names an online backend sends on a local run too
        # (D-PRIV-889). Deeper reads is not listed: it asks first for each one.
        # One source with the picture on both pages (#274): kestrel/web/hosted_flow.py.
        "steps_sending": hosted_flow.steps_sending(settings),
        # Online calls refused now (a credit hold, a closed gate): drawn as neither (#274 r1).
        "steps_blocked": hosted_flow.steps_blocked(settings),
        # The backend each step's OWN row names in the local tier set, for every step the
        # per-step table shows (local_backends above covers only the three on the Local card):
        # a row from before the Local and Online choice is seen on any of them, held or
        # sending (D-PRIV-891).
        "own_backends": {
            t: local.llm.tiers[t].backend
            for t in prov.HOSTED_TIERS
            if t != prov.FRONTIER_TIER and t in local.llm.tiers
        },
        # The steps a LOCAL run would send through their own row: the same two rules of the
        # client's, asked of the local resolution (the row's backend is external and the gate
        # is open; that provider is not held as out of credit). The row's warning and the
        # status line's sentence are claims about a local run, so they read this list and not
        # steps_sending, which says what the stored mode's route does now (D-PRIV-895).
        "local_run_sending": [
            t for t in prov.HOSTED_TIERS
            if t != prov.FRONTIER_TIER and tier_is_hosted(local, t)
            and tier_credit_hold(local, t) is None
        ],
        # The model beside it, for the warning that names such a row on any step (D-PRIV-892).
        "own_models": {
            t: local.llm.tiers[t].model
            for t in prov.HOSTED_TIERS
            if t != prov.FRONTIER_TIER and t in local.llm.tiers
        },
    }


async def _hosted_ctx(session: AsyncSession, settings: Settings, **extra) -> dict:

    status = prov.provider_status(settings)
    backends = {
        name: {
            "label": next(
                (p["label"] for p in prov.presets(settings).values() if p["backend"] == name), name
            ),
            "provider": b.provider,
            "protocol": b.protocol,
            "base_url": b.base_url,
            "env": b.api_key_env,
            "key_present": bool(b.api_key) or prov.secret_present(b.api_key_env),
            "key_tail": key_tail(b),
            "inline_key": bool(b.api_key),
            "hosted": b.hosted,
        }
        for name, b in prov.external_backends(settings).items()
    }
    tier_rows = prov.tier_status(settings)
    local_hints = {t: _local_model_hint(t) for t in prov.HOSTED_TIERS if t != prov.FRONTIER_TIER}
    models = extra.get("models") or []
    extra.setdefault("free_ids", {m.id for m in prov.free_models(models)})
    # The checkbox shows the standing choice (the last Connect's), not an empty box each time.
    extra.setdefault("free_only", settings.llm.hosted_mode.free_only)
    # #29: the Always show my OpenRouter balance choice, offered only with an OpenRouter key saved.
    from kestrel.services import hosted_balance

    extra["show_balance"] = await hosted_balance.show_balance_enabled(session)
    extra["openrouter_key_present"] = any(
        b["provider"] == "openrouter" and b["key_present"] for b in backends.values()
    )
    # "setup" when the operator came from the Setup page's step 6 (D-UI-11): the partial then
    # carries the value through its forms and offers "Return to setup" once connected.
    extra["return_to"] = _return_to(extra.get("return_to"))
    return {
        "hosted": status,
        "hosted_backends": backends,
        "effort_levels": prov.EFFORT_LEVELS,
        "presets": prov.presets(settings),
        "preset_order": [*provider_order(), *(p for p in prov.presets(settings)
                                              if p not in prov.PRESETS)],
        "free_providers": FREE_PROVIDERS,
        "system_keys_ignored": sorted(
            b["env"] for b in backends.values() if config_mod.system_secret_ignored(b["env"])
        ),
        "kestrel_keys": sorted(
            b["env"] for b in backends.values() if config_mod.secret_saved_in_kestrel(b["env"])
        ),
        "use_system_keys": config_mod.use_system_keys(),
        "settings_file": paths.config_file("settings.yml"),
        "connect_default": next(
            (pid for pid, p in prov.presets(settings).items()
             if p["backend"] == status.backend_name),
            "openrouter",
        ),
        "hosted_mode": settings.llm.hosted_mode,
        # Read only: what the one send gate says now, so the page shows a held send as held
        # (D-PRIV-798, #224 r2). Decides nothing; every send still asks the gate itself.
        "send_held": consent.online_send_held(settings),
        "tier_rows": tier_rows,
        "tier_sends": _tier_sends(settings),
        # The short form above the full text (#273); not part of the acknowledgement record.
        "disclosure_summary_data": config_mod.disclosure_summary(settings.llm.hosted_mode),
        "local_hints": local_hints,
        "confidential_mode": settings.confidential_mode,
        **(await _mode_cards(session, settings)),
        **extra,
    }


def key_tail(backend) -> str:
    """The last four characters of a saved key, the only part ever rendered (release round R1).
    Empty when no key is saved or it is too short to show any of it safely."""
    value = backend.api_key or prov.secret_value(backend.api_key_env)
    if not value or len(value) <= 8:
        return ""
    return value[-4:]


def _hosted_partial(request: Request, ctx: dict) -> HTMLResponse:
    return templates().TemplateResponse(request, "partials/hosted_status.html", ctx)


def _return_to(value: object) -> str:
    """Only "setup" is a known origin; anything else is dropped rather than echoed into a link."""
    return "setup" if value == "setup" else ""


@router.get("/settings/hosted", response_class=HTMLResponse)
async def hosted_status(request: Request):
    back = request.query_params.get("return_to")
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        ctx = await _hosted_ctx(s, settings, return_to=back)
    return _hosted_partial(request, ctx)


@router.get("/settings/hosted/review", response_class=HTMLResponse)
async def hosted_review(request: Request):
    """Settings > Hosted as a whole page (D-PRIV-795): the way back to the updated disclosure from
    the provider-reads notice and the Models page. Whether online is paused is read from the
    stored rows here, never from the request. Makes no provider request."""
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        ctx = await _hosted_ctx(s, settings)
    ctx["reaccept"] = config_mod.disclosure_reaccept_needed(settings)
    ctx["title"] = "Online models"
    return templates().TemplateResponse(request, "settings_hosted.html", ctx)


@router.post("/settings/hosted/key", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_save_key(request: Request):
    """Store (or clear, when blank) one provider's key in the data-home .env. The value is never
    echoed back and never logged; the partial shows only that a key is present."""
    form = await request.form()
    backend_name = str(form.get("backend") or "")
    value = str(form.get("api_key") or "").strip()
    back = form.get("return_to")
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        backend = prov.external_backends(settings).get(backend_name)
        if backend is None or not backend.api_key_env:
            ctx = await _hosted_ctx(
                s, settings, message="Unknown online service.", ok=False, return_to=back
            )
            return _hosted_partial(request, ctx)
        from kestrel.services.other_service import is_service

        if value and is_service(backend_name):
            # This form has no address field, and a key of a service of the person's own is
            # only ever kept for the address it was entered for (issue 321).
            ctx = await _hosted_ctx(s, settings, message=OWN_KEY_PLACE, ok=False, return_to=back)
            return _hosted_partial(request, ctx)
        shape = prov.key_shape_problem(value)
        if shape:
            ctx = await _hosted_ctx(s, settings, message=f"{shape}. Nothing was saved.", ok=False,
                                    return_to=back)
            return _hosted_partial(request, ctx)
        try:
            consent.save_key(backend.api_key_env, value)
        except ValueError as exc:
            ctx = await _hosted_ctx(s, settings, message=plain_error(exc), ok=False, return_to=back)
            return _hosted_partial(request, ctx)
        settings = await load_settings_with_db(s)
        label = _backend_label(backend_name)
        msg = (
            f"{label} key saved. Test it below."
            if value
            else f"{label} key removed."
        )
        ctx = await _hosted_ctx(s, settings, message=msg, ok=True, return_to=back)
    return _hosted_partial(request, ctx)


def _backend_label(name: str) -> str:
    return backend_label(name)


OWN_KEY_PLACE = ("Enter or test this service's key in Settings > This computer, beside its "
                 "address.")


@router.post("/settings/hosted/keybox", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_keybox(request: Request):
    """Your keys (release round R1): Test a pasted key (or the saved one when the box is blank)
    with one cheap authenticated call, Save it, or Remove it. The key value is never echoed,
    never logged and never rendered back; the page shows only its last four characters. Test
    writes nothing."""
    form = await request.form()
    pid = str(form.get("provider") or "")
    op = str(form.get("op") or "test")
    value = str(form.get("api_key") or "").strip()
    back = form.get("return_to")
    preset = prov.PRESETS.get(pid)
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        backend = prov.external_backends(settings).get(preset["backend"]) if preset else None
        if preset is None or backend is None or not backend.api_key_env:
            from kestrel.services.other_service import is_service

            # A service of the person's own keeps its key beside its address (issue 321).
            why = OWN_KEY_PLACE if is_service(pid) else "Choose a provider."
            ctx = await _hosted_ctx(s, settings, return_to=back,
                                    key_result={"ok": False, "text": why})
            return _hosted_partial(request, ctx)
        label = preset["label"]
        result = await _keybox_op(op, backend, label, value)
        log.info("hosted_key_action", provider=pid, op=op, ok=result["ok"],
                 pasted=bool(value))
        settings = await load_settings_with_db(s)
        ctx = await _hosted_ctx(s, settings, return_to=back, key_result=result)
    return _hosted_partial(request, ctx)


async def _keybox_op(op: str, backend, label: str, value: str) -> dict:
    """Run one Your keys button. Returns {"ok", "text"}; the text never holds the key or a key
    name."""
    saved = bool(backend.api_key) or prov.secret_present(backend.api_key_env)
    if op == "remove":
        try:
            consent.remove_key(backend.api_key_env)
        except ValueError as exc:
            return {"ok": False, "text": f"The {label} key was not removed: {plain_error(exc)}."}
        return {"ok": True, "text": f"{label} key removed."}
    if not value and not saved:
        return {"ok": False, "text": f"Paste your {label} key first."}
    if op == "save":
        if not value:
            return {"ok": False, "text": f"Paste your {label} key first. The saved one is "
                    "unchanged."}
        shape = prov.key_shape_problem(value)
        if shape:
            return {"ok": False, "text": f"{shape}. Nothing was saved."}
        try:
            consent.save_key(backend.api_key_env, value)
        except ValueError as exc:
            return {"ok": False, "text": f"The {label} key was not saved: {plain_error(exc)}."}
        tail = key_tail(backend.model_copy(update={"api_key": value}))
        ending = f", ending in {tail}" if tail else ""  # a key of 8 or fewer shows none of it
        return {"ok": True, "text": f"{label} key saved{ending}. Press Test "
                "to check it, or connect below to pick models."}
    candidate = backend.model_copy(update={"api_key": value}) if value else backend
    status = await prov.verify_key(candidate, purpose="key_check")
    which = "This key" if value else "Your saved key"
    if status.ok:
        tail = " Press Save to keep it." if value else ""
        extra = " It is on OpenRouter's free tier (daily limits apply)." if status.is_free_tier \
            else ""
        return {"ok": True, "text": f"{which} works with {label}.{extra}{tail}"}
    detail = _scrub(str(status.detail or "rejected"), value)
    return {"ok": False, "text": f"{label} did not accept {which.lower()}: {detail}. Nothing was "
            "saved."}


def _scrub(text: str, value: str) -> str:
    """Belt and braces: never let a pasted key ride back in a provider's error text."""
    if value and len(value) >= 4:
        text = text.replace(value, "****")
    return text[:300]


# Test while online is paused by the changed disclosure: nothing is sent (D-REL-41, round 2).
TEST_PAUSED = (
    "Nothing was sent. Online models are paused because the disclosure changed since you accepted "
    "it; accept the updated disclosure first, then test the key."
)


@router.post("/settings/hosted/test", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_test(request: Request):
    """Verify the key with the provider and fetch the models that can honor a JSON schema. This is
    the only network call on the page, it sends no operator data, and it is operator-triggered."""
    form = await request.form()
    backend_name = str(form.get("backend") or "")
    free_only = "on" in form.getlist("free_only")
    back = form.get("return_to")
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        backend = prov.external_backends(settings).get(backend_name)
        if backend is None:
            ctx = await _hosted_ctx(
                s, settings, message="Unknown online service.", ok=False, return_to=back
            )
            return _hosted_partial(request, ctx)
        # The pause holds for a button press too (D-REL-41, round 2): the key check and the model
        # list go to the provider only while online models are in use, the same rule as the
        # balance and model-list reads. Otherwise say why and send nothing.

        why_not = await consent.online_not_in_use_now(s, settings)
        if why_not is not None:
            paused = config_mod.disclosure_reaccept_needed(settings)
            ctx = await _hosted_ctx(
                s, settings, ok=False, return_to=back, review_link=paused,
                message=(TEST_PAUSED if paused else f"Nothing was sent. {why_not}"),
            )
            return _hosted_partial(request, ctx)
        why_service = consent.service_held(backend)  # an own service, at its accepted address
        if why_service is not None:
            ctx = await _hosted_ctx(s, settings, ok=False, return_to=back,
                                    message=f"Nothing was sent. {why_service}")
            return _hosted_partial(request, ctx)
        key = await prov.verify_key(backend, purpose="provider_read")
        models: list = []
        model_error = None
        if key.ok:
            try:
                models = prov.models_fit_for_tier3(
                    await prov.list_models(backend, purpose="provider_read"), backend)
            except (RuntimeError, ValueError, KeyError) as exc:
                log.info("hosted_models_list_failed", backend=backend_name,
                         error_type=type(exc).__name__)
                model_error = plain_error(exc)
        if free_only:
            # Zero-priced for both prompt and completion. Only OpenRouter reports pricing, so
            # on any other backend this filter empties the list and the partial says so.
            models = prov.free_models(models)
        models.sort(key=lambda m: m.id)
        ctx = await _hosted_ctx(
            s,
            settings,
            key=key,
            models=models,
            model_error=model_error,
            tested_backend=backend_name,
            free_only=free_only,
            message=key.detail,
            ok=key.ok,
            return_to=back,
        )
    return _hosted_partial(request, ctx)


@router.post("/settings/hosted/connect", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_connect(request: Request):
    """The one-form path (D-UI-7): kestrel.services.hosted_connect.connect_provider verifies the
    key, picks a model per tier and writes the rows; the onboarding model step calls the same
    service (D-UI-30). Nothing is written until the provider accepts the key."""
    from kestrel.services.hosted_connect import connect_provider

    form = await request.form()
    provider = str(form.get("provider") or "")
    free_only = "on" in form.getlist("free_only")
    back = form.get("return_to")
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        out = await connect_provider(
            s,
            settings,
            provider=provider,
            api_key=str(form.get("api_key") or ""),
            acknowledged="on" in form.getlist("ack"),
            free_only=free_only,
            switch="on" in form.getlist("switch"),
            profile=_active_profile_name(),
            allow_training="on" in form.getlist("allow_training"),
        )
        if out.ok:
            settings = await load_settings_with_db(s)
        extra = {"key": out.key} if out.key is not None else {}
        ctx = await _hosted_ctx(
            s,
            settings,
            message=out.message,
            ok=out.ok,
            connect_result=out,
            connect_provider=provider,
            free_only=free_only,
            return_to=back,
            **extra,
        )
    return _hosted_partial(request, ctx)


@router.post("/settings/hosted/balance", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_balance_toggle(request: Request):
    """Always show my OpenRouter balance (#29, D-BYOK-12): a stored choice that lets the sidebar
    ask OpenRouter for the key's remaining credit even when free models only is on. Off by
    omission: an unticked box posts nothing."""
    from kestrel.services import hosted_balance

    form = await request.form()
    on = str(form.get("show_balance") or "") == "on"
    from sqlalchemy.exc import SQLAlchemyError

    async with sessionmaker()() as s:
        try:
            await hosted_balance.set_show_balance(s, on)
            await s.commit()
            ok = True
            msg = (
                "The sidebar will show your OpenRouter balance."
                if on
                else "The sidebar shows your balance only when you are not on free models only."
            )
        except SQLAlchemyError as exc:  # a write path never 500s
            log.warning("show_balance_save_failed", error_type=type(exc).__name__, error=str(exc))
            await s.rollback()
            ok, msg = False, f"Could not save that choice: {plain_error(exc)}"
        settings = await load_settings_with_db(s)
        ctx = await _hosted_ctx(s, settings, ok=ok, message=msg)
    return _hosted_partial(request, ctx)


@router.post("/settings/hosted/mode", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_mode_toggle(request: Request):
    """Turn Hosted mode on (only with the disclosure acknowledged; writes enabled AND
    acknowledged_at) or off (clears enabled; the acknowledgement stays as a record). Which tiers
    go hosted is the per-tier table's job. The run choice is never written here by hand (#227):
    off goes through its one writer (setup_state.set_run_mode), and on only completes an Online
    model choice the person already made on the run card (apply_pending_hosted_mode), so both
    pages read the same rows the moment this answers."""
    from kestrel.llm import consent
    from kestrel.services import setup_state
    from kestrel.web.pages.setup import _rows as _card_rows

    form = await request.form()
    action = str(form.get("action") or "")
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        if action == "on":
            if "on" not in form.getlist("ack"):
                ctx = await _hosted_ctx(
                    s, settings, ok=False,
                    message="Tick \"I understand\" after reading the disclosure to turn on "
                    "online models.",
                )
                return _hosted_partial(request, ctx)
            now = utcnow_iso()
            # What was accepted is stored too, so a later change to the disclosure voids it.
            await consent.turn_on(s, now, settings.llm.hosted_mode.disclosure_terms())
            # Online model chosen on the run card before this tick: its mode row is written
            # now, in this transaction, not by whichever page is opened next (D-PRIV-882). With
            # any other choice stored nothing more is written: this never chooses for the person.
            await s.flush()
            fresh, card = await load_settings_with_db(s), await _card_rows(s)
            await setup_state.apply_pending_hosted_mode(s, fresh, card)
            chosen = consent.run_choice(fresh, card)[0] in ("hosted", "both")
            msg = (ACCEPTED_ON if chosen else ACCEPTED_ON_CHOOSE).format(date=now)
        elif action == "off":
            await consent.turn_off(s)
            # The off switch is the person's run choice too (Settings > This computer reads it).
            await setup_state.set_run_mode(s, "local", settings)
            msg = (
                "Online models are off and Kestrel is back on local models. Your online "
                "assignments are kept; they are not used until you turn them back on."
            )
        else:
            ctx = await _hosted_ctx(s, settings, message="Unknown action.", ok=False)
            return _hosted_partial(request, ctx)
        await s.commit()
        settings = await load_settings_with_db(s)
        ctx = await _hosted_ctx(s, settings, ok=True, message=msg)
    return _hosted_partial(request, ctx)


@router.post("/settings/hosted/switch", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_switch(request: Request):
    """The Local / Hosted switch. "hosted" is refused, with what is missing, until the
    disclosure is acknowledged and tier1 and tier2 have hosted assignments
    (config.hosted_mode_problem, the same rule the CLI and Run now apply). The local tier set
    is never touched by either choice, so switching back costs nothing.

    It is the run card's choice said from this page, so it is stored by the card's one writer
    (setup_state.set_run_mode, #227): hosted is the Online model choice, local is On this
    computer. A stored Both already runs the everyday steps on this computer, so local leaves it
    Both (D-PRIV-880). The rows are checked as written before the commit, like the card's own
    (settings_computer._written_refusal): online models switched off in between stores nothing."""
    from kestrel.config import MODES, hosted_mode_problem
    from kestrel.services import setup_state
    from kestrel.web.pages import settings_computer
    from kestrel.web.pages.setup import _rows as _card_rows

    form = await request.form()
    mode = str(form.get("mode") or "")
    tier = str(form.get("tier") or "")
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        if mode not in MODES:
            ctx = await _hosted_ctx(s, settings, message="Unknown mode.", ok=False)
            return _hosted_partial(request, ctx)
        if tier:
            # The fix button of ONE warning (D-PRIV-893): it takes away the row that warning
            # names and nothing else. The run choice, the mode and every other step's row stay
            # as they are; a step with no such row is left alone.
            moved, stuck = await _unroute_legacy_external_tiers(s, only=tier)
            await s.commit()
            settings = await load_settings_with_db(s)
            ctx = await _hosted_ctx(
                s, settings, ok=not stuck, message=_row_moved_message(moved, stuck))
            return _hosted_partial(request, ctx)
        if mode == "hosted":
            problem = hosted_mode_problem(settings)
            if problem is not None:
                ctx = await _hosted_ctx(
                    s, settings, ok=False, message=f"Still on local models: {problem}."
                )
                return _hosted_partial(request, ctx)
        stored = (await _card_rows(s)).get(consent.CHOICE_KEY)
        choice = "both" if mode == "local" and stored == "both" else mode
        await setup_state.set_run_mode(s, choice, settings)
        why = await settings_computer._written_refusal(s)
        if why is not None:
            await s.rollback()
            settings = await load_settings_with_db(s)
            ctx = await _hosted_ctx(
                s, settings, ok=False, message=f"Still on local models: {why}"
            )
            return _hosted_partial(request, ctx)
        moved: list[str] = []
        stuck: list[str] = []
        if mode == "local":
            moved, stuck = await _unroute_legacy_external_tiers(s)
        await s.commit()
        settings = await load_settings_with_db(s)
        msg = (
            "Kestrel now runs on online models: every run and the next cycle use the online "
            "assignments below and send automatically. No restart needed."
            if mode == "hosted"
            else "Kestrel now runs on local models. Online assignments are kept and not used "
            "until you switch back or choose online for one run."
        )
        if moved:
            msg += (
                " Also moved back to the local model: " + ", ".join(moved) + " (a setting row "
                "from before the Local and Online choice pointed that step at an online service; "
                "it was removed so nothing sends on a local run)."
            )
        if stuck:
            msg += (
                " Still on an online service: " + ", ".join(stuck) + " (named in settings.yml "
                "itself; edit it or pick a local backend there)."
            )
        ctx = await _hosted_ctx(s, settings, ok=not stuck, message=msg)
    return _hosted_partial(request, ctx)


# Owner, item 84 (#228 N2): after the disclosure is accepted and online models are turned on.
# The middle sentence is shown only while no online run choice is made (it would be untrue once
# Online model or Both is chosen).
ACCEPTED_ON = "Disclosure accepted ({date}). Online models are on. No restart needed."
ACCEPTED_ON_CHOOSE = (
    "Disclosure accepted ({date}). Online models are on. Choose Online model or Both under "
    "Settings > This computer to use them; nothing is sent until then. No restart needed."
)


ROW_MOVED_BACK = (
    "Moved back to the local model: {rows} (a setting row from before the Local and Online "
    "choice pointed that step at an online service; it was removed)."
)
ROW_STILL_HOSTED = (
    "Still on an online service: {rows} (named in settings.yml itself; edit it or pick a local "
    "backend there)."
)


def _row_moved_message(moved: list[str], stuck: list[str]) -> str:
    """What one warning's fix button answers: a cut of the switch's own sentence, without the
    claims that the run changed and that nothing sends on a local run (D-PRIV-893)."""
    parts = []
    if moved:
        parts.append(ROW_MOVED_BACK.format(rows=", ".join(moved)))
    if stuck:
        parts.append(ROW_STILL_HOSTED.format(rows=", ".join(stuck)))
    return " ".join(parts)


async def _unroute_legacy_external_tiers(
    s: AsyncSession, only: str | None = None
) -> tuple[list[str], list[str]]:
    """Rows written before D-HOSTED-2 named the effective tier directly (`llm.tiers.<tier>.backend
    = frontier`), so a plain `llm.mode = local` left that tier sending. Drop those override rows so
    the YAML (the profile's local model) applies again; the frontier tier is hosted by design and is
    never touched. Returns (tiers moved back, tiers still external after the rows are gone)."""
    local = await load_settings_with_db(s, mode="local")
    legacy = [
        r.tier
        for r in prov.tier_status(local)
        if r.external and r.tier != prov.FRONTIER_TIER
    ]
    if only is not None:  # one warning's button: that step's row, when it is such a row
        legacy = [t for t in legacy if t == only]
    for tier in legacy:
        await consent.unassign_step(s, tier, online=False)
    if not legacy:
        return [], []
    await s.flush()
    after = await load_settings_with_db(s, mode="local")
    still = {r.tier for r in prov.tier_status(after) if r.external and r.tier in legacy}
    moved = [f"{t}: {after.llm.tiers[t].backend}/{after.llm.tiers[t].model}" for t in legacy
             if t not in still]
    return moved, sorted(still)


@router.post("/settings/hosted/tiers", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_save_tiers(request: Request):
    """Write each tier's HOSTED assignment (`llm.hosted_tiers.<tier>.backend` and `.model`,
    setting-table rows, no restart). A tier set to "stay local" loses its assignment rows and
    runs locally in either mode; the local tier set (`llm.tiers`) is never written here. The
    frontier tier is hosted in both modes and is written under `llm.tiers` as before.

    The form posts every tier, so only a tier whose posted value differs from what it runs now
    is a change: an untouched row (a "Set elsewhere" tier included) is neither rewritten nor
    turned into an override because another row was saved."""
    from kestrel.config import hosted_mode_problem
    from kestrel.services.hosted_models import STATE_LOCK, note_manual_assignments

    form = await request.form()
    async with STATE_LOCK, sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        externals = prov.external_backends(settings)
        now = {st.tier: st for st in prov.assignment_status(settings)}
        problems: list[str] = []
        changed: list[str] = []
        manual: dict[str, tuple[str, str] | None] = {}
        for tier in prov.HOSTED_TIERS:
            backend_name = str(form.get(f"backend.{tier}") or "").strip()
            model = str(form.get(f"model.{tier}") or "").strip()[:200]
            if not backend_name:
                continue
            cur = now.get(tier)
            if cur is not None and (
                (backend_name == "local" and not cur.external)
                or (cur.external and (backend_name, model) == (cur.backend, cur.model))
            ):
                continue  # unchanged: leave the row and its Default/Override state alone
            if backend_name == "local":
                if tier == prov.FRONTIER_TIER:
                    problems.append("deeper reads must stay on an online model service")
                    continue
                await consent.unassign_step(s, tier, online=True)
                changed.append(f"{tier}: stays local")
                manual[tier] = None
                continue
            if backend_name not in externals:
                problems.append(f"{tier_label(tier)}: unknown online service {backend_name!r}")
                continue
            if not model:
                problems.append(f"{tier_label(tier)}: a model id is required")
                continue
            await consent.assign_step(s, tier, backend_name, model, online=True)
            # A service of the person's own is shown by their name for it, never its id.
            shown = prov.presets(settings)[backend_name]["label"] if consent.service_stem(
                externals[backend_name].api_key_env) else backend_name
            changed.append(f"{tier}: {shown}/{model}")
            manual[tier] = (backend_name, model)
        # A pick here that differs from Connect's default counts as an override, so connecting
        # again keeps it, exactly as one made on the Models page (D-UI-42).
        await note_manual_assignments(s, settings, manual)
        await s.commit()
        settings = await load_settings_with_db(s)
        parts = []
        if changed:
            parts.append("Saved: " + "; ".join(changed) + ".")
            problem = hosted_mode_problem(settings)
            if settings.llm.mode == "hosted":
                parts.append("Kestrel is on online models, so this applies to the next cycle.")
            elif problem is not None:
                parts.append(f"Online models cannot be chosen yet: {problem}.")
            else:
                parts.append(
                    "Kestrel is on local models; switch above, or choose online for one run, "
                    "to use these."
                )
        if problems:
            parts.append("Not saved: " + "; ".join(problems) + ".")
        ctx = await _hosted_ctx(
            s, settings, ok=not problems, message=" ".join(parts) or "Nothing to save."
        )
    return _hosted_partial(request, ctx)


# ------------------------------------------------------------------ learning ledger
# Settings > Learning (D-UI-5): what Agree / Adjust / Override and the Calibrate queue teach,
# where it lives, and the one place to view, export and reset it. All reads and writes go
# through kestrel.learning.ledger; this is presentation plus the typed-confirmation gate.
from kestrel.learning import ledger  # noqa: E402
from kestrel.web.redact import confidential  # noqa: E402

LEDGER_PAGE = 50
RESET_WORD = "RESET"


def _page_arg(request: Request) -> int:
    try:
        return max(1, int(request.query_params.get("page") or 1))
    except ValueError:
        return 1


def _track_arg(value: str | None) -> str | None:
    return value if value in ledger.TRACKS else None


async def _labels_ctx(session: AsyncSession, *, track: str | None, page: int) -> dict:
    rows, total = await ledger.recent_labels(
        session, track=track, limit=LEDGER_PAGE, offset=(page - 1) * LEDGER_PAGE
    )
    pages = max(1, -(-total // LEDGER_PAGE))
    if page > pages:  # a stale pager link after deletes lands on the last page, never on empty
        page = pages
        rows, total = await ledger.recent_labels(
            session, track=track, limit=LEDGER_PAGE, offset=(page - 1) * LEDGER_PAGE
        )
    return {
        "rows": rows, "total": total, "page": page, "pages": pages,
        "track": track, "tracks": ledger.TRACKS, "page_size": LEDGER_PAGE,
    }


async def _ledger_ctx(session: AsyncSession, settings: Settings, **extra) -> dict:
    return {
        "summary": await ledger.summary(session, settings),
        "reset_word": RESET_WORD,
        **(await _labels_ctx(session, track=None, page=1)),
        **extra,
    }


def _ledger_partial(request: Request, ctx: dict) -> HTMLResponse:
    return templates().TemplateResponse(request, "partials/learning_ledger.html", ctx)


@router.get("/settings/models", response_class=HTMLResponse)
async def models_panel(request: Request):
    """Settings > Models (#36): the effective model per tier, the hardware profile select and a
    loader for the hosted overrides panel. Read-only: every change posts to a route the Models or
    System page already owns (/setup/profile, /models/hosted/overrides)."""
    from kestrel.llm import profiles

    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
    effective = []
    for tier, cfg in sorted(settings.llm.tiers.items()):
        backend = settings.llm.backends.get(cfg.backend)
        external = bool(backend and backend.external)
        label = backend_label(cfg.backend)
        effective.append(
            {"tier": tier, "model": cfg.model, "external": external, "provider": label}
        )
    ctx = {
        "effective": effective,
        "profile_names": profiles.load_catalog().names(),
        "active_profile": _active_profile_name(),
    }
    return templates().TemplateResponse(request, "partials/settings_models.html", ctx)


@router.get("/settings/learning", response_class=HTMLResponse)
async def learning_ledger(request: Request):
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        ctx = await _ledger_ctx(s, settings)
    return _ledger_partial(request, ctx)


@router.get("/settings/learning/labels", response_class=HTMLResponse)
async def learning_labels(request: Request):
    """One page of the ledger table, filtered by track, redacted under confidential mode."""
    track = _track_arg(request.query_params.get("track"))
    async with sessionmaker()() as s:
        ctx = await _labels_ctx(s, track=track, page=_page_arg(request))
    return _ledger_partial(request, {"only_table": True, **ctx})


@router.post("/settings/learning/labels/{label_id}/delete", response_class=HTMLResponse)
async def learning_delete_label(label_id: int, request: Request):
    """Delete one decision. `kind` says which table (label: Calibrate queue; override: Agree /
    Adjust / Override). The table re-renders on the same track and page."""
    form = await request.form()
    kind = str(form.get("kind") or "label")
    track = _track_arg(str(form.get("track") or "") or None)
    try:
        page = max(1, int(form.get("page") or 1))
    except ValueError:
        page = 1
    async with sessionmaker()() as s:
        removed = await ledger.delete_label(s, label_id, kind=kind)
        ctx = await _labels_ctx(s, track=track, page=page)
    msg = "Deleted." if removed else "Nothing deleted: that decision no longer exists."
    return _ledger_partial(request, {"only_table": True, "message": msg, "ok": removed, **ctx})


@router.get("/settings/learning/export", dependencies=[LOCAL_DOWNLOAD])
async def learning_export():
    """Every decision as a JSON download. Redacted when Confidential mode is on."""
    import json
    from datetime import UTC, datetime

    from fastapi.responses import Response

    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        redact = bool(settings.confidential_mode)
        if redact and not (await confidential(s))[1]:
            return Response(
                content=("Confidential mode is on but no employer is set, so nothing could be "
                         "hidden. Add your current employer in Profile, then export again."),
                media_type="text/plain", status_code=409,
                headers={"Cache-Control": "no-store"},
            )
        rows = await ledger.export_labels(s, redact=redact)
    body = json.dumps(
        {"exported_at": utcnow_iso(), "n": len(rows), "redacted": redact, "labels": rows},
        indent=2,
    )
    name = f"kestrel-labels-{datetime.now(UTC).date().isoformat()}.json"
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.post("/settings/learning/reset", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def learning_reset(request: Request):
    """Reset the chosen parts. Refused unless the confirmation field holds exactly RESET and at
    least one part is ticked; the refusal re-renders the tab with the reason and deletes nothing."""
    form = await request.form()
    parts = {p: "on" in form.getlist(p) for p in ("labels", "reranker", "calibrations")}
    confirm = str(form.get("confirm") or "").strip()
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        if confirm != RESET_WORD:
            ctx = await _ledger_ctx(
                s, settings, ok=False,
                message=f"Nothing was reset. Type {RESET_WORD} in capitals to confirm.",
            )
            return _ledger_partial(request, ctx)
        if not any(parts.values()):
            ctx = await _ledger_ctx(
                s, settings, ok=False, message="Nothing was reset. Tick at least one part."
            )
            return _ledger_partial(request, ctx)
        result = await ledger.reset_learning(s, settings, **parts)
        settings = await load_settings_with_db(s)
        ctx = await _ledger_ctx(s, settings, ok=True, message=_reset_message(result))
    return _ledger_partial(request, ctx)


def _reset_message(result: dict) -> str:
    bits = [
        f"{result['labels_deleted']} Calibrate-queue label(s) and "
        f"{result['overrides_deleted']} Agree / Adjust / Override decision(s) deleted"
        if result["labels_deleted"] or result["overrides_deleted"]
        else None,
        f"{result['ml_models_deleted']} reranker record(s) deleted and "
        f"{len(result['ml_files_removed'])} file(s) removed"
        + (f" ({', '.join(result['ml_files_removed'])})" if result["ml_files_removed"] else "")
        if result["ml_models_deleted"] or result["ml_files_removed"]
        else None,
        f"{result['calibrations_reset']} calibration(s) marked rejected and "
        f"{len(result['weight_overrides_removed'])} weight override(s) removed; shipped weights "
        "apply on the next cycle"
        if result["calibrations_reset"] or result["weight_overrides_removed"]
        else None,
    ]
    done = [b for b in bits if b]
    if not done:
        return "Reset ran, and there was nothing to remove in the parts you ticked."
    return (
        "Reset complete: " + "; ".join(done) + ". Opportunities, evaluations, pursuits and "
        "documents were not touched."
    )


@router.post("/settings/hosted/model", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def hosted_save_model(request: Request):
    """Point the frontier tier at one external backend and model, and store that backend's privacy
    options. Only the frontier tier is written here; the other tiers are the per-tier table."""
    form = await request.form()
    backend_name = str(form.get("backend") or "")
    model = str(form.get("model") or "").strip()
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        backend = prov.external_backends(settings).get(backend_name)
        if backend is None or not model:
            ctx = await _hosted_ctx(
                s, settings, message="Pick an external backend and a model id.", ok=False
            )
            return _hosted_partial(request, ctx)
        await consent.assign_step(s, prov.FRONTIER_TIER, backend_name, model[:200], online=True)
        from kestrel.services.hosted_models import CAPS_KEY, caps_for_picks

        # How the model takes JSON, looked up now (or "unknown", the safe JSON mode) so the
        # escalation never sends a strict schema to a model that cannot route one (D-UI-48).
        await _set(
            s, CAPS_KEY,
            await caps_for_picks(s, settings, {"frontier": (backend_name, model[:200])}),
        )
        protocol = str(form.get("protocol") or "")
        if backend.provider == "openmodel" and protocol in ("messages", "responses"):
            await consent.set_backend_option(s, backend_name, "protocol", protocol)
        if backend.provider == "openrouter":
            await consent.set_backend_option(
                s, backend_name, "zdr", "on" in form.getlist("zdr")
            )
            await consent.set_backend_option(
                s, backend_name, "data_collection",
                "allow" if form.get("data_collection") == "allow" else "deny",
            )
        # Reasoning effort is one row per external backend that has a control (providers.
        # EFFORT_LEVELS); a value outside that provider's list is stored as the model default
        # rather than sent and refused on every call.
        for name, b in prov.external_backends(settings).items():
            levels = prov.EFFORT_LEVELS.get(b.provider)
            if not levels or f"reasoning_effort.{name}" not in form:
                continue
            effort = str(form.get(f"reasoning_effort.{name}") or "")
            await consent.set_backend_option(
                s, name, "reasoning_effort", effort if effort in levels else None
            )
        await s.commit()
        settings = await load_settings_with_db(s)
        # The service by its own name (its host), never the backend key ("frontier").
        from kestrel.llm.service_name import service_name

        chosen = settings.llm.backends.get(backend_name)
        service = service_name(chosen.base_url) if chosen else "your online model service"
        ctx = await _hosted_ctx(
            s,
            settings,
            ok=True,
            message=f"Deeper reads now use {model} on {service}. No restart needed.",
        )
    return _hosted_partial(request, ctx)


# ------------------------------------------------- Settings > Privacy and access > MCP server
MCP_ENABLED_KEY = "mcp.enabled"


async def _mcp_ctx(s: AsyncSession, *, message: str | None = None, ok: bool = True) -> dict:
    """The MCP switch panel (D-MCP-1): on or off, the port, the address to paste into an MCP
    client, whether it is serving now, and the shared-secret note when bind_all is on. Off by
    default; the switch writes the `mcp.enabled` setting row, no YAML edit."""
    from kestrel.mcp import runtime as mcp_runtime

    settings = await load_settings_with_db(s)
    bind_all = config_mod.get_settings().server.bind_all
    secret_row = await s.get(Setting, SHARED_SECRET_KEY)
    off_row = await s.get(Setting, MCP_TURNED_OFF_KEY)
    return {
        "mcp_turned_off_note": (off_row.value if off_row and isinstance(off_row.value, str)
                                and not settings.mcp.enabled else None),
        "mcp_safe_mode": startup_health.safe_mode(),
        "mcp_enabled": settings.mcp.enabled,
        "mcp_port": settings.mcp.port,
        "mcp_address": mcp_runtime.address(settings.mcp.port, bind_all),
        "mcp_running": mcp_runtime.running(),
        "mcp_stopped_reason": mcp_runtime.stopped_reason(),
        "mcp_stopped_detail": mcp_runtime.stopped_detail(),
        "mcp_live": mcp_runtime.is_live(),
        "mcp_bind_all": bind_all,
        "mcp_has_secret": bool(secret_row and isinstance(secret_row.value, str)
                               and secret_row.value),
        "mcp_message": message,
        "mcp_ok": ok,
    }


@router.get("/settings/mcp", response_class=HTMLResponse)
async def mcp_panel(request: Request):
    from kestrel.web.pages.settings_privacy import mcp_ctx

    return templates().TemplateResponse(request, "partials/st_mcp.html", await mcp_ctx())


@router.post("/settings/mcp", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def mcp_switch(request: Request):
    """Turn the MCP server on or off. Saved as a setting row; in the running app it starts or
    stops at once (kestrel.mcp.runtime), with the same Host/Origin pinning and shared-secret
    rule as ever (kestrel.mcp.server.sse_app). A process that cannot host it says the change
    applies when Kestrel next starts. MCP tools never act externally (SPEC-INTERFACES 4)."""
    from kestrel.mcp import runtime as mcp_runtime

    form = await request.form()
    on = str(form.get("enabled") or "") in ("1", "on", "true")
    async with sessionmaker()() as s:
        await _set(s, MCP_ENABLED_KEY, on)
        if on:
            await _unset(s, MCP_TURNED_OFF_KEY)  # the person chose again: the old reason is stale
        await s.commit()
        settings = await load_settings_with_db(s)
        message, ok = None, True
        # Starting or stopping never turns into a 500 (review finding 4): the panel comes back
        # with a plain error instead.
        try:
            if not mcp_runtime.is_live():
                message = "Saved. Restart Kestrel to apply."
            elif on:
                problem = await mcp_runtime.start(
                    settings.mcp.port, bind_all=config_mod.get_settings().server.bind_all
                )
                message, ok = ((problem, False) if problem
                               else ("On. The MCP server is running.", True))
            else:
                await mcp_runtime.stop()
                message = "Off. The MCP server has stopped."
        except Exception as exc:
            log.warning("mcp_switch_failed", on=on, error=f"{type(exc).__name__}: {exc}")
            message, ok = ("The MCP server could not be "
                           f"{'started' if on else 'stopped'}: "
                           f"{mcp_runtime.plain_start_reason(exc)}"), False
    from kestrel.web.pages.settings_privacy import mcp_ctx

    return templates().TemplateResponse(
        request, "partials/st_mcp.html", await mcp_ctx(message=message, ok=ok)
    )
