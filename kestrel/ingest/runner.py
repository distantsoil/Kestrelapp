"""Run one source end to end: create a scrape_run, fetch via the adapter, normalize+store each
posting, and enqueue an embed task (and t2 on a material change) IN THE SAME transaction as the
opportunity. Committing per posting makes the embed-for-every-opportunity invariant durable and
resumable (a crash mid-source keeps the postings already stored and their embed tasks; hard rule 5).

Any recoverable error makes the run `partial` with a clear message and NEVER aborts the batch
(SPEC.md 5.1); three consecutive failures auto-disable the source and record a notification
(SPEC.md 6.5)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kestrel.db.base import utcnow_iso
from kestrel.db.models import Notification, ScrapeRun, Source, Task
from kestrel.ingest import (
    board_discovery,
    careers_identity,
    employer_links,
    empty_bodies,
    failure_code,
    fetch_cap,
    smart_filter,
)
from kestrel.ingest.adapters import get_adapter
from kestrel.ingest.base import (
    AdapterError,
    PostingBatch,
    RawPosting,
    SourceConfigError,
    daily_limit,
)
from kestrel.ingest.http import HttpClient
from kestrel.ingest.location import parse_location
from kestrel.ingest.normalize import normalize_and_store
from kestrel.pipeline.profile import load_profile
from kestrel.pipeline.tasks import enqueue_once
from kestrel.queue.rescore import past_tier1
from kestrel.rules.helpers import value_in
from kestrel.services import run_model
from kestrel.web.errors import fixed_reason

log = structlog.get_logger()

# D-SRC-17: a small sample of titles the smart filter dropped, for the owner to check recall.
DROPPED_SAMPLE_KEY = "dropped_title_sample"
DROPPED_SAMPLE_CAP = 25
_SAMPLE_CHARS = 200


def _sample_entry(raw: RawPosting) -> dict[str, str | None]:
    """Title and org only: no posting text, no URL (D-SRC-17)."""
    title = (raw.title or "").strip()[:_SAMPLE_CHARS]
    org = (raw.org_name or "").strip()[:_SAMPLE_CHARS] or None
    return {"title": title, "org": org}


@dataclass
class RunOutcome:
    scrape_run_id: int
    status: str
    counts: dict
    error: str | None


async def run_source(
    sessionmaker: async_sessionmaker[AsyncSession],
    source_id: int,
    *,
    http: HttpClient,
    model_override: dict | None = None,
    model_label: str | None = None,
    online_approval: dict | None = None,
) -> RunOutcome:
    """`model_override` is the one-run model choice (D-UI-72, amended): recorded on this
    scrape_run, attached to each role this run stores at stage `new` (a marker Tier 0 consumes,
    kestrel.services.run_model) and put on the Tier 2 task of a posting it re-reads as changed.
    It reaches Tier 2 only; Tier 1 stays on the configured model."""
    counts: dict = {
        "fetched": 0, "new": 0, "reseen": 0, "changed": 0, "errors": 0,
        "dropped_outside_area": 0,
        "dropped_unrelated_title": 0,
    }
    run_model.stamp(counts, model_override, model_label)
    # D-SRC-17: the first titles this run drops as unrelated, kept only on the stored scrape_run
    # (never in RunOutcome.counts, which the CLI, Run now and the worker progress line print).
    dropped_sample: list[dict[str, str | None]] = []
    # Issue 182: per source (per board for a search), the new roles stored and how many had no
    # description text.
    body_tally: dict[str, list[int]] = {}
    async with sessionmaker() as session:
        source = await session.get(Source, source_id)
        if source is None:
            raise ValueError(f"source {source_id} not found")
        profile = load_profile(source.track)
        geo_rules = getattr(profile, "geo_rules", None)
        countries = getattr(geo_rules, "remote_country_allowlist", None) or []
        run = ScrapeRun(
            source_id=source.id, status="running", started_at=utcnow_iso(), counts=dict(counts)
        )
        session.add(run)
        await session.commit()  # persist the scrape_run before any posting work
        run_id = run.id
        # Plain copies for logging: a rollback below expires every loaded instance, and reading an
        # expired attribute on an AsyncSession outside a greenlet raises MissingGreenlet.
        source_name, source_kind = source.name, source.kind
        error: str | None = None
        error_code: str | None = None  # the SRC code of `error` (failure_code), stored on the run
        postings = None

        try:
            adapter = get_adapter(source_kind)
            if adapter is None:
                raise AdapterError(f"no adapter registered for kind '{source_kind}'")
            adapter.validate_config(source.config)
            cap = getattr(adapter, "daily_fetch_cap", None)
            if cap is not None and not await fetch_cap.reserve(session, source_kind, cap):
                # D-SRC-15: the provider's daily limit is enforced here, from the stored count.
                postings = PostingBatch()
                postings.add(daily_limit(source_name, cap))
            else:
                postings = await adapter.fetch(source.config, http)
                page_url = getattr(postings, "page_url", None)
                if page_url:
                    await careers_identity.keep_stored_ids(
                        session, source_id, postings, page_url)
            counts["fetched"] = len(postings)
            if not getattr(adapter, "discovery_only", False):
                # A search board that stopped early or could not start (a key not saved, a 429,
                # a 5xx) hands back what it has plus the reason: partial, not a source failure.
                stopped = getattr(postings, "partial_error", None)
                if stopped:  # the code comes from the notices' kinds, never their words
                    error_code = failure_code.code_for_notices(
                        getattr(postings, "notices", ()), fallback=failure_code.PARTIAL)
                error = stopped or error
            if getattr(adapter, "discovery_only", False):
                # A link source (RemoteRocketship, D-SRC-14): the fetch holds only employer URLs,
                # which are never stored. Boards are found through D-SRC-7; the rest are read
                # from the employer's own page, and those postings are what get stored below.
                # A fetch that stopped early with links in hand (a 429) makes the run partial
                # without counting a failure of the source.
                stopped_early = getattr(postings, "partial_error", None)
                notices = list(getattr(postings, "notices", ()))
                links, postings = postings, None  # a failing resolve must store no bare link
                postings, link_counts = await employer_links.resolve(
                    session, links, source=source, http=http
                )
                counts.update(link_counts)
                if stopped_early:
                    error = stopped_early
                    error_code = failure_code.code_for_notices(
                        notices, fallback=failure_code.PARTIAL)
            # Postings per board (JobSpy tags each with its site), so the Sources page can say
            # when a board found nothing instead of hiding it in the total (D-SRC-4).
            sites = ((p.raw or {}).get("site") for p in postings)
            by_site = Counter(site for site in sites if site)
            if by_site:
                counts["by_site"] = dict(by_site)
        except (SourceConfigError, AdapterError) as exc:  # expected recoverable failure
            # Both carry a sentence Kestrel wrote for the person; the class name is for the log.
            log.info("scrape_failed", source=source_name, kind=source_kind,
                     error_type=type(exc).__name__, error=str(exc))
            error = str(exc)
            error_code = failure_code.code_for_exception(exc)
            source.consecutive_failures += 1
        except Exception as exc:  # unexpected: never abort the batch, but LOG it (may be a bug)
            log.error(
                "scrape_unexpected_error", source=source_name, kind=source_kind,
                error_type=type(exc).__name__, error=str(exc),
            )
            error = f"The run hit {fixed_reason(exc)}."
            error_code = failure_code.code_for_exception(exc)
            source.consecutive_failures += 1

        if postings is not None:
            from kestrel.llm.consent import read_approval

            filter_ctx = await smart_filter.build_context(session, source.track, profile)
            for raw in postings:
                try:
                    if countries and _outside_area(raw.location_raw, countries):
                        counts["dropped_outside_area"] += 1
                        continue
                    if not smart_filter.keep(raw.title, filter_ctx):
                        counts["dropped_unrelated_title"] += 1
                        if len(dropped_sample) < DROPPED_SAMPLE_CAP:
                            dropped_sample.append(_sample_entry(raw))
                        continue
                    res = await normalize_and_store(session, raw, source=source, scrape_run=run)
                    await session.flush()
                    if model_override and res.opportunity.stage == "new":
                        # This run is processing the role right now: its pick goes with it.
                        await run_model.attach(
                            session, res.opportunity.id, model_override, online_approval
                        )
                    if res.enqueue_embed:
                        session.add(
                            Task(type="embed", payload={"opportunity_id": res.opportunity.id})
                        )
                    if res.requeue_t2 and past_tier1(res.opportunity.stage):
                        # Idempotent: never stack a second live t2 task on an opportunity that
                        # already has one queued. The Tier 2 handler is additionally guarded by
                        # content_version so even a duplicate can never double-evaluate.
                        await enqueue_once(
                            session,
                            "t2",
                            res.opportunity.id,
                            extra={
                                "changed": True,
                                "version": res.opportunity.version,
                                **({"model_override": dict(model_override)}
                                   if model_override else {}),
                                **({"online_approval": read_approval(online_approval)}
                                   if online_approval is not None else {}),
                            },
                        )
                    await session.commit()  # opportunity + its embed task, atomic and durable
                    key = (
                        "new"
                        if res.action == "new"
                        else "changed"
                        if res.action == "reseen_changed"
                        else "reseen"
                    )
                    counts[key] += 1
                    if key == "new":
                        tally = body_tally.setdefault(
                            str((raw.raw or {}).get("site") or "").lower()
                            or empty_bodies.WHOLE_SOURCE, [0, 0])
                        tally[0] += 1
                        tally[1] += 1 if empty_bodies.is_empty_body(raw) else 0
                    if res.suppressed:
                        # Hidden on arrival as a re-post of an applied pursuit (SPEC.md 5.6);
                        # still a stored row, so "new" counts it too.
                        counts["suppressed"] = counts.get("suppressed", 0) + 1
                except Exception as exc:  # one bad posting never fails the whole source
                    await session.rollback()
                    # The rollback expired `source` and `run`; reload them under the greenlet so
                    # the next posting (and the bookkeeping below) can read them again.
                    await session.refresh(source)
                    await session.refresh(run)
                    counts["errors"] += 1
                    error = f"One posting could not be stored ({fixed_reason(exc)})."
                    error_code = failure_code.NOT_SAVED
                    log.warning("normalize_error", source=source_name,
                                error_type=type(exc).__name__, error=str(exc))
            stored = counts["new"] + counts["reseen"] + counts["changed"]
            if stored == 0 and counts["errors"] > 0:
                # every posting failed: a failure, not a benign success
                source.consecutive_failures += 1
                if error_code == failure_code.NOT_SAVED:  # "the others were saved" is not true
                    error_code = failure_code.NONE_SAVED
            else:  # any success, an empty one included, clears the failing state (D-UI-33)
                source.consecutive_failures = 0

        if postings and source_kind == "jobspy":
            # A search's postings name company boards to watch (D-SRC-7). Finding none, or
            # failing to, never changes how the run itself went. Saved first, because following a
            # short link waits for the network and must not hold the database meanwhile.
            await session.commit()
            try:
                counts["boards_found"] = await board_discovery.discover_boards(
                    session, postings, search=source, http=http
                )
                await session.commit()
            except Exception as exc:
                await session.rollback()
                await session.refresh(source)
                await session.refresh(run)
                log.warning("board_discovery_failed", source=source_name, error=str(exc))

        status = "partial" if (error or counts["errors"]) else "ok"
        if source.consecutive_failures >= 3 and source.enabled:
            source.enabled = False
            session.add(
                Notification(
                    kind="source_disabled",
                    title=f"Source '{source.name}' auto-disabled after 3 consecutive failures",
                    severity="warning",
                    delivered_channels=[],
                )
            )
        run = await session.get(ScrapeRun, run_id)
        if run is None:  # the row this call created; only a concurrent delete can lose it
            raise ValueError(f"scrape run {run_id} not found")
        bodies = await _read_bodies(session, source_id, run_id, body_tally)
        if bodies:  # like by_site, in the shared counts, so the outcome and the row agree
            counts[empty_bodies.COUNTS_KEY] = bodies
        run.status = status
        run.error = str(error) if error else error  # a plain str, whatever type it came as
        run.counts = {
            **counts,
            **({DROPPED_SAMPLE_KEY: dropped_sample} if dropped_sample else {}),
            # A failed or partial check keeps its code; a clean one has none (D-ERR-5, D-ERR-20).
            **({failure_code.ERROR_CODE_KEY: error_code} if error and error_code else {}),
        }
        run.finished_at = utcnow_iso()
        source.last_run_at = utcnow_iso()
        await session.commit()

    return RunOutcome(run_id, status, counts, error)


def _outside_area(location_raw: str | None, countries: list) -> bool:
    """True only when every place a role names is a known country outside the operator's
    countries (D-SRC-13). A role listed in several places ("New York, NY; London, GB") stays
    when any of them is in the area; a place with no known country keeps it (hard rule 4)."""
    import re

    places = [p for p in re.split(r"\s*(?:;|\|)\s*", location_raw or "") if p.strip()]
    if not places:
        return False
    for place in places:
        country, _, _ = parse_location(place)
        if not country or value_in(country, countries):
            return False
    return True


async def _read_bodies(session: AsyncSession, source_id: int, run_id: int,
                       tally: dict[str, list[int]]) -> dict[str, dict]:
    """Each source's reading of this run's new roles without a description, judged against that
    source's own earlier runs (`empty_bodies.read_share`). Empty when nothing new was stored."""
    if not tally:
        return {}
    from sqlalchemy import select

    earlier = (await session.execute(
        select(ScrapeRun.counts).where(ScrapeRun.source_id == source_id, ScrapeRun.id < run_id)
        .order_by(ScrapeRun.id.desc()).limit(empty_bodies.HISTORY_RUNS)
    )).scalars().all()
    out: dict[str, dict] = {}
    for key, (new, empty) in tally.items():
        history = [e for c in earlier if (e := empty_bodies.stored_entry(c, key))]
        out[key] = empty_bodies.read_share(new, empty, history).as_counts()
    return out
