"""Backup page: download a backup archive, export or import the operator's profile.yml.

Everything here reuses kestrel.services.backup so the archive the browser downloads is byte-for-
byte what `kestrel backup` writes, and the same exclusions hold (never .env, never API keys).
Restore is deliberately NOT here: it lives on Settings > Your data (`POST /settings/restore`)
and this page links to it rather than duplicating a destructive route.

The archive is built in a private temp directory off the event loop, streamed with FileResponse,
and removed by a BackgroundTask once the response has been sent."""

from __future__ import annotations

import asyncio
import html

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from starlette.background import BackgroundTask

from kestrel import paths
from kestrel.errors import error_code
from kestrel.services import backup as backup_service
from kestrel.web.auth import LOCAL_DOWNLOAD, LOCAL_ONLY
from kestrel.web.deps import templates
from kestrel.web.errors import authored_error, code_html, fixed_reason
from kestrel.web.uploads import closing_upload

log = structlog.get_logger()
router = APIRouter()


@router.get("/backup", response_class=HTMLResponse)
async def page(request: Request):
    ctx = {
        "title": "Backup",
        "query": dict(request.query_params),
        "data_dir": str(paths.data_dir()),
        "config_dir": str(paths.config_dir()),
        **_profile_state(),
        "profile_bak": str(paths.config_dir() / backup_service.PROFILE_BAK),
    }
    return templates().TemplateResponse(request, "backup.html", ctx)


def _profile_state() -> dict[str, object]:
    data, why = backup_service.export_profile_why()
    return {
        "has_profile": data is not None,
        "profile_refused": backup_service.profile_not_exported(why) if why else "",
    }


@router.get("/backup/download", dependencies=[LOCAL_DOWNLOAD])
async def download_backup():
    """Stream a fresh backup zip. The build (migrations + zip) is file I/O, so it runs in a
    thread; the temp copy is deleted after the bytes have gone out."""
    try:
        archive = await asyncio.to_thread(backup_service.create_backup_to_temp)
    except backup_service.DatabaseRefused as exc:
        return HTMLResponse(
            f'<div class="warnbox">Could not build the backup: '
            f"{html.escape(backup_service.database_refused_reason(exc))}."
            f"{code_html(error_code(exc))}</div>",
            status_code=409,
        )
    except OSError as exc:
        log.warning("backup_build_failed", error_type=type(exc).__name__, error=str(exc))
        return HTMLResponse(
            f'<div class="warnbox">Could not build the backup: '
            f"{html.escape(fixed_reason(exc))}</div>",
            status_code=500,
        )
    return FileResponse(
        archive,
        media_type="application/zip",
        filename=archive.name,
        # Bound at request time (not import time) so a wrapper installed on the service module,
        # e.g. a test confirming the temp archive is gone, is what actually runs.
        background=BackgroundTask(backup_service.discard_temp_backup, archive),
    )


@router.get("/backup/export-profile", dependencies=[LOCAL_DOWNLOAD])
async def export_profile():
    """Just profile.yml. There is no separate service for the document masters, so the profile
    goes alone; the masters travel inside the full backup's database."""
    data, why = backup_service.export_profile_why()
    if data is None and why:
        return HTMLResponse(
            f"<p>{html.escape(backup_service.profile_not_exported(why))}</p>", status_code=404)
    if data is None:
        return HTMLResponse(
            "<p>No profile.yml yet. Kestrel is running on the shipped example profile, which is "
            "fiction and is not exported. Create config/profile.yml first.</p>",
            status_code=404,
        )
    return Response(
        data, media_type="application/yaml",
        headers={"Content-Disposition":
                 f'attachment; filename="{backup_service.PROFILE_NAME}"'},
    )


@router.post("/backup/import-profile", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def import_profile(request: Request):
    """Accept a profile.yml upload. A refused file leaves the previous profile untouched and
    comes back as a readable message in the page (HTMX swaps a 200 fragment; a 4xx would be
    dropped silently by the default htmx config, so the status is 200 either way)."""
    form = await request.form()
    upload = form.get("profile_file")
    if upload is None or not getattr(upload, "filename", ""):
        return HTMLResponse('<div class="warnbox">Choose a profile.yml file first.</div>')
    try:
        # `closing_upload` because the upload owns a spooled temp file that holds an OS handle
        # once it has rolled to disk. Reading it is not closing it, and nothing else will
        # (D-RR1-4); on Windows the open handle is a sharing violation.
        async with closing_upload(upload):
            data = await upload.read()
    except OSError as exc:
        log.warning("profile_upload_read_failed", error_type=type(exc).__name__, error=str(exc))
        return HTMLResponse(
            f'<div class="warnbox">Could not read the upload: '
            f"{html.escape(fixed_reason(exc))}</div>"
        )
    try:
        result = await asyncio.to_thread(backup_service.import_profile, data)
    except backup_service.InvalidProfileError as exc:
        # One of the service's own sentences, or the fallback; never the exception's text (D-SEC-4).
        said = authored_error(exc, backup_service.PROFILE_REFUSALS, backup_service.PROFILE_FALLBACK)
        return HTMLResponse(
            f'<div class="warnbox">{html.escape(said)}{code_html(error_code(exc))}</div>')
    except OSError as exc:
        log.warning("profile_import_failed", error_type=type(exc).__name__, error=str(exc))
        return HTMLResponse(
            f'<div class="warnbox">Import failed: {html.escape(fixed_reason(exc))}</div>'
        )
    kept = (
        f" The previous file is at <span class=\"mono\">{html.escape(str(result.previous_backup))}"
        "</span>."
        if result.previous_backup
        else ""
    )
    return HTMLResponse(
        f'<div class="muted">Profile imported for {html.escape(", ".join(result.tracks))}.'
        f"{kept} The next worker cycle uses it; no restart needed.</div>"
    )
