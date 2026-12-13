"""The window of recent checks the Sources page and the health check share (item 116, D-SRC-667).

A statement builder only: no session, no page. It sits in services so the web layer, the doctor
and any later caller read one definition, and no web file runs its own query for it."""

from __future__ import annotations

from sqlalchemy import func, select

from kestrel.db.models import ScrapeRun

RECENT_RUNS = 10  # how many finished checks the page and the health check read per source


def recent_runs_stmt(source_ids, n: int = RECENT_RUNS):
    """The newest `n` finished or running checks of EACH of these sources, newest first within a
    source. One statement for the Sources page and the health check, so a quiet source reads the
    same on both: a busy source's many newer checks can no longer push a quiet one's out of a
    shared window (D-SRC-667)."""
    ranked = (
        select(
            ScrapeRun.id.label("rid"),
            func.row_number().over(
                partition_by=ScrapeRun.source_id,
                order_by=(ScrapeRun.started_at.desc(), ScrapeRun.id.desc()),
            ).label("rn"),
        )
        .where(ScrapeRun.source_id.in_(list(source_ids)))
        .subquery()
    )
    return (
        select(ScrapeRun)
        .join(ranked, ranked.c.rid == ScrapeRun.id)
        .where(ranked.c.rn <= n)
        .order_by(ScrapeRun.source_id, ScrapeRun.started_at.desc(), ScrapeRun.id.desc())
    )
