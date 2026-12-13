"""The careers-page measurement (#219 slice 11, D-SRC-661): of the employers behind the person's own
roles, how many have a page the careers-page reader can read.

Read only and polite. Per employer: one GET of the address of its newest stored role (the
person's own data, nothing else), through the shared client with robots.txt checked, the
public-address guard on and one request a second. No page of the list is followed, no model is
used, nothing is written, and nothing about the person is sent. Every employer lands in exactly
one of four outcomes:

  readable       a hiring system Kestrel has a reader for, or a page carrying JobPosting data or
                 links to job pages (the reader's own tests)
  JavaScript only  the page answered but shows no job data and no job links
  robots.txt blocked  the site's rules ask programs not to read it
  no page        no usable address, a private address, an error, or any other answer

Run by scripts/careers_page_report.py on a copy of the data file; there is no screen for it."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from kestrel.ingest import board_discovery
from kestrel.ingest import jobposting as jp
from kestrel.ingest.adapters.careers_page import job_links
from kestrel.ingest.empty_bodies import MIN_SAMPLE
from kestrel.ingest.http import GlobalPacer, HttpClient, UnsafeURLError

DEFAULT_RATE = 1.0  # requests a second to one site, the reader's own pace
RATE = DEFAULT_RATE
GLOBAL_RATE = 1.0  # and at most this many a second across all sites, robots.txt reads included
MAX_EMPLOYERS = 200
# Two requests an employer at most (robots.txt, then the page), one a second in all: a full run
# takes at least this long, plus the time each site takes to answer.
WORST_CASE_SECONDS = MAX_EMPLOYERS * 2 / GLOBAL_RATE


class Outcome(StrEnum):
    READABLE = "readable"
    JS_ONLY = "JavaScript only"
    ROBOTS_BLOCKED = "robots.txt blocked"
    NO_PAGE = "no page"


def _usable(url: object) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    parts = urlsplit(url.strip())
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def pick_addresses(rows: Iterable[tuple[int | None, str | None, bool]]) -> list[str]:
    """One address per employer from (org id, role address, org hidden) rows, newest role first:
    the first usable http or https address of each visible employer, in the order the employers
    first appear, at most MAX_EMPLOYERS."""
    out: list[str] = []
    done: set[int] = set()
    for org_id, url, hidden in rows:
        if org_id is None or hidden or org_id in done or not _usable(url):
            continue
        done.add(org_id)
        out.append(str(url).strip())
        if len(out) >= MAX_EMPLOYERS:
            break
    return out


def addresses_from_file(db_file: Path) -> list[str]:
    """The addresses from a copy of the data file, opened read-only."""
    con = sqlite3.connect(f"{Path(db_file).resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT o.org_id, o.url, g.hidden_at IS NOT NULL FROM opportunity o "
            "JOIN org g ON g.id = o.org_id WHERE o.url IS NOT NULL "
            "ORDER BY o.last_seen_at DESC, o.id DESC"
        ).fetchall()
    finally:
        con.close()
    return pick_addresses((org_id, url, bool(hidden)) for org_id, url, hidden in rows)


def make_client(user_agent: str, timeout: float, *, pacer: GlobalPacer | None = None):
    """The client the measurement uses: robots.txt respected and one global pace."""
    return HttpClient(
        user_agent=user_agent, timeout=timeout, respect_robots=True,
        pacer=pacer if pacer is not None else GlobalPacer(GLOBAL_RATE),
    )


async def classify(url: str, client) -> Outcome:
    """The outcome for one address: at most one request, and none when the link already names a
    hiring system or is refused as a private address."""
    if board_discovery.board_from_url(url) is not None:
        return Outcome.READABLE
    try:
        r = await client.request(
            "GET", url, rate_per_sec=RATE, check_robots=True, retries=1, public_only=True
        )
    except PermissionError:  # robots.txt (kestrel.errors.RobotsDisallowed)
        return Outcome.ROBOTS_BLOCKED
    except (UnsafeURLError, httpx.HTTPError):
        return Outcome.NO_PAGE
    if r.status_code != 200:
        return Outcome.NO_PAGE
    html = r.text
    if board_discovery.board_from_markup(html, url) is not None:
        return Outcome.READABLE
    if jp.job_postings(html, url) or job_links(html, url):
        return Outcome.READABLE
    return Outcome.JS_ONLY


async def measure(urls: list[str], client) -> list[Outcome]:
    """The outcome of each address, in the order given."""
    return [await classify(url, client) for url in urls]


def summary(outcomes: list[Outcome]) -> list[str]:
    """Plain lines with the sample size first; a share of fewer than MIN_SAMPLE employers is too
    few to tell (hard rule 6)."""
    n = len(outcomes)
    lines = [f"{n} employers measured"]
    if n == 0:
        return lines
    for outcome in Outcome:
        count = outcomes.count(outcome)
        share = "too few to tell" if n < MIN_SAMPLE else f"{count / n:.0%}"
        lines.append(f"{outcome.value}: {count} ({share})")
    return lines
