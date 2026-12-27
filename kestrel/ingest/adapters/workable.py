"""Workable public job-board adapter (SPEC.md Appendix A, captured 2026-10-21 by the maintainer).

List:   POST https://apply.workable.com/api/v3/accounts/{slug}/jobs, body `{}`
        -> 200 `{"results": [...], "total": N}`, no auth.
Detail: GET https://apply.workable.com/api/v2/accounts/{slug}/jobs/{shortcode}
        -> the same fields plus `description`, `requirements` and `benefits` (HTML).

GOTCHAS this adapter handles:
  - The LIST has no description, so one detail request is made per posting. A failing detail
    skips only that posting, and the run says so (BoardRead).
  - Results with `isInternal` true or a `state` other than "published" are skipped.
  - The location text is built from `location.city`, `region` and `country`; `city` can be ""
    and `region` null, and empty parts are dropped.
  - The body is `description`, `requirements` and `benefits` joined with newlines, blank
    sections skipped. The payload names no employer: `company_name` or the slug is used.
  - PAGINATION IS UNVERIFIED. The captured board had total == len(results). If a response
    carries `nextPage`, the next request POSTs `{"token": <nextPage>}`, up to _MAX_PAGES. If
    `total` exceeds what was collected and there is no token, the adapter returns what it has
    and the run says how many are missing; it never raises for that.
  - Only the API on apply.workable.com is called (its robots.txt allows everything). The
    www.workable.com `/j/` pages, which its robots.txt disallows, are never fetched.
  - The board slug is the first path segment of the public page (apply.workable.com/{slug}/).
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from kestrel.ingest.base import (
    AdapterError,
    RawPosting,
    ShapeError,
    SourceConfigError,
    rate_limited_problem,
)
from kestrel.ingest.board_read import BoardRead, Page

_BASE = "https://apply.workable.com"
_DEFAULT_MAX_RESULTS = 200
_MAX_PAGES = 20
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_SHORTCODE = re.compile(r"^[A-Za-z0-9]{1,40}$")
_RATE = 1.0  # requests/second; one detail request per posting


class WorkableAdapter:
    kind = "workable"

    def validate_config(self, config: dict) -> None:
        slug = config.get("slug")
        if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
            raise SourceConfigError(
                "workable source requires a 'slug' (the board name in "
                "apply.workable.com/{slug}/: letters, digits, '-', '_' or '.')"
            )
        max_results = config.get("max_results")
        if max_results is not None and (
            isinstance(max_results, bool) or not isinstance(max_results, int) or max_results < 1
        ):
            raise SourceConfigError("workable 'max_results' must be a positive whole number")

    async def fetch(self, config: dict, client: Any) -> list[RawPosting]:
        self.validate_config(config)
        slug = config["slug"]
        max_results = config.get("max_results") or _DEFAULT_MAX_RESULTS
        read = BoardRead("Workable", slug, max_results)
        await read.pages(
            self._pages(slug, client), _keep, lambda row: row["shortcode"], by_token=True)
        return await read.details(
            lambda row: self._detail(slug, row["shortcode"], client),
            lambda row, detail: self._to_posting(row, detail, config),
        )

    async def _pages(self, slug: str, client: Any) -> AsyncGenerator[Page, None]:
        url = f"{_BASE}/api/v3/accounts/{slug}/jobs"
        body: dict = {}
        for _page in range(_MAX_PAGES):
            data = await self._post_page(url, body, slug, client)
            results = data.get("results")
            if not isinstance(results, list):
                raise ShapeError(f"Workable list for {slug} had an unexpected shape")
            token = _str(data.get("nextPage"))
            yield results, data.get("total"), token is not None
            if token is None:
                return
            body = {"token": token}

    async def _post_page(self, url: str, body: dict, slug: str, client: Any) -> dict:
        try:
            data = await client.post_json(url, json=body, rate_per_sec=_RATE, check_robots=True)
        except (httpx.HTTPError, PermissionError) as exc:
            raise _failure("list", slug, exc) from exc
        except ValueError as exc:
            raise AdapterError(f"Workable list for {slug} was not valid JSON") from exc
        if not isinstance(data, dict):
            raise ShapeError(f"Workable list for {slug} had an unexpected shape")
        return data

    async def _detail(self, slug: str, shortcode: str, client: Any) -> dict:
        url = f"{_BASE}/api/v2/accounts/{slug}/jobs/{shortcode}"
        detail = await client.get_json(url, rate_per_sec=_RATE, check_robots=True)
        return detail if isinstance(detail, dict) else {}

    def _to_posting(self, row: dict, detail: dict, config: dict) -> RawPosting:
        slug = config["slug"]
        shortcode = row["shortcode"]
        merged = {**row, **detail}
        workplace = _str(merged.get("workplace"))
        remote = merged.get("remote") is True or (workplace or "").lower() == "remote"
        return RawPosting(
            external_id=shortcode,
            url=f"{_BASE}/{slug}/j/{shortcode}/",
            title=_strip(merged.get("title")),
            org_name=_str(config.get("company_name")) or slug,
            location_raw=_location(merged.get("location")),
            description_html=_description(detail),
            employment_type=_str(merged.get("type")),
            is_remote=True if remote else None,
            remote_hint="Remote" if remote else None,
            date_posted=_str(merged.get("published")),
            raw=merged,
        )


def _keep(row: Any) -> bool | None:
    """A published, public row with a shortcode; None for one the board does not show."""
    if not isinstance(row, dict):
        return False
    if row.get("isInternal") is True or row.get("state") not in (None, "published"):
        return None
    code = row.get("shortcode")
    return (row.get("state") == "published" and isinstance(code, str)
            and bool(_SHORTCODE.fullmatch(code)))


def _description(detail: dict) -> str | None:
    parts = [
        v.strip() for k in ("description", "requirements", "benefits")
        if isinstance(v := detail.get(k), str) and v.strip()
    ]
    return "\n".join(parts) or None


def _location(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    parts = [_strip(value.get(k)) for k in ("city", "region", "country")]
    return ", ".join(p for p in parts if p) or None


def _failure(part: str, slug: str, exc: Exception) -> AdapterError:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        return AdapterError(rate_limited_problem("Workable", 429, where=slug))
    return AdapterError(f"Workable {part} fetch failed for {slug}: {exc}")


def _strip(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _str(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None
