"""The near-floor margin on the pay and day-rate floors (D-RULES-2, hard rule 4).

A role whose posted maximum sits a little under the operator's floor is kept, and tagged, rather
than rejected: a strong match should not be lost over a small gap, and a wrongly rejected role is
invisible. The margin is chosen from fixed stops. A role with no posted pay never reaches these
functions' "below" branch (the comparison helpers return False for a missing number)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

# Stored percent values for Exact, 2, 5, 10 and 15 percent. 0 means exact.
MARGIN_STOPS: tuple[int, ...] = (0, 2, 5, 10, 15)
DEFAULT_MARGIN_PCT = 5

# The tag a kept near-floor role carries (the soft signal id is in `SOFT_ID`, written to the
# role's stage_reason, from which `tags_from_stage_reason` reads it back).
NEAR_FLOOR_TAG = "Below your minimum"
SOFT_ID = "near_floor"


def normalize_margin(pct: Any) -> int:
    """A stored margin as one of the stops. A missing, non-numeric or off-stop value reads as
    the default, never as an error (a hand-edited profile must not break Tier 0)."""
    if isinstance(pct, bool):
        return DEFAULT_MARGIN_PCT
    try:
        value = float(pct)
    except (TypeError, ValueError):
        return DEFAULT_MARGIN_PCT
    return int(value) if value in MARGIN_STOPS else DEFAULT_MARGIN_PCT


def margin_floor(floor: Any, pct: Any) -> float | None:
    """The lowest posted maximum that still passes: `floor` less the margin. None when there is
    no floor (nothing to enforce)."""
    if floor is None or isinstance(floor, bool):
        return None
    try:
        base = float(floor)
    except (TypeError, ValueError):
        return None
    return base * (100 - normalize_margin(pct)) / 100.0


def floor_comparable(opp: Any) -> bool:
    """Whether the posted pay can be set against the operator's floor and target, which are US
    dollars, a year for a role and a day for a lead (D-UI-109, D-SCORE-920). Only pay stated in
    US dollars is: a figure in another currency, or whose currency was assumed or is unknown
    (`comp_currency_known` not True), has no read, and so does a lead's rate not stated per day (an
    hour, week or month; no period, which ingest stores as "year"; or a day the board did not state,
    `comp_interval_known` not True). Kestrel converts no currency and no period (hard rule 4,
    KF-039, issue 319). Employment pay is a year at ingest under its plausibility gate, so a
    role's period is not checked here. A row with no posted figure has no stated currency either:
    the model's own read of the posting text (d_comp.stated, or a lead's d_economics) is shown as
    written but never set against the floor (owner, 2026-12-07)."""
    if getattr(opp, "comp_min", None) is None and getattr(opp, "comp_max", None) is None:
        return False
    if getattr(opp, "comp_currency_known", None) is not True:
        return False
    if str(getattr(opp, "comp_currency", None) or "").upper() != "USD":
        return False
    if getattr(opp, "track", None) == "consulting":
        # A day the board did not state is a guess, never a day rate (review, D-SCORE-920).
        return (getattr(opp, "comp_interval", None) == "day"
                and getattr(opp, "comp_interval_known", None) is True)
    return True


def posted_pay_without_read(opp: Any) -> bool:
    """A posted figure (`comp_min` or `comp_max`) that `floor_comparable` refuses: pay in another
    currency, an assumed or unknown currency, or a lead's rate not stated per day. The scoring
    prompts leave the floor and target out for such a role and Tier 1 never kills it on pay; a
    promoted reranker never decides it, since its raw pay features would mix units (D-SCORE-921).
    A role with no posted figure is not one: it feeds no pay number anywhere."""
    has_figure = (getattr(opp, "comp_min", None) is not None
                  or getattr(opp, "comp_max", None) is not None)
    return has_figure and not floor_comparable(opp)


def _stated(opp: Any, end: str) -> Any:
    """`comp_min` or `comp_max` as the posting itself states it, or None. A job-board estimate
    (comp_source "inferred", e.g. Glassdoor) is not posted pay, and pay that is not
    `floor_comparable` cannot be set against the floor, so neither decides a pay rule: uncertainty
    escalates, never rejects (hard rule 4)."""
    if getattr(opp, "comp_source", None) == "inferred":
        return None
    if not floor_comparable(opp) and not _AS_IF_COMPARABLE.get():
        return None
    return getattr(opp, end, None)


def posted_comp_max(opp: Any) -> Any:
    """The pay ceiling the posting itself states, or None. One figure, stored as both ends, is
    not a ceiling: "from $85,000" was stored that way, so its top is unknown (D-SCORE-39662)."""
    top = _stated(opp, "comp_max")
    if top is not None and top == getattr(opp, "comp_min", None) and not _AS_IF_COMPARABLE.get():
        return None
    return top


def posted_comp_reach(opp: Any) -> Any:
    """The highest figure the posting states: its top, or its minimum when it gives no top. Pay is
    at least that much, so it may meet a target; it is never read as a ceiling."""
    top = _stated(opp, "comp_max")
    if top is None and not _AS_IF_COMPARABLE.get():
        return _stated(opp, "comp_min")
    return top


# Set only inside `as_if_comparable`, which only the one-time pre_score correction enters
# (kestrel.pipeline.prescore, D-SCORE-921). Reset on leaving the block; never set anywhere else.
_AS_IF_COMPARABLE: ContextVar[bool] = ContextVar("pay_as_if_comparable", default=False)


@contextmanager
def as_if_comparable() -> Iterator[None]:
    """Inside the block `posted_comp_max` reads a posted figure as it did before D-SCORE-920,
    whatever its currency or period, so Tier 0's pay rules fire as they did then. The pre_score
    correction evaluates a role once inside and once outside and removes the difference, which is
    the pay rules' share alone (D-SCORE-921). This task and what it awaits only."""
    token = _AS_IF_COMPARABLE.set(True)
    try:
        yield
    finally:
        _AS_IF_COMPARABLE.reset(token)


def comp_max_near_floor(opp: Any, floor: Any, pct: Any) -> bool:
    """True when the posted maximum is under the floor but inside the margin, so the role is
    kept and tagged. False for no posted pay, no floor, or exact mode (margin 0)."""
    cap = posted_comp_max(opp)
    if cap is None or floor is None:
        return False
    low = margin_floor(floor, pct)
    if low is None:
        return False
    try:
        return low <= float(cap) < float(floor)
    except (TypeError, ValueError):
        return False


def tags_from_stage_reason(stage_reason: str | None) -> list[str]:
    """The operator-facing tags a Tier 0 pass left on a role, read from its stage_reason."""
    text = stage_reason or ""
    return [NEAR_FLOOR_TAG] if SOFT_ID in _soft_ids(text) else []


def _soft_ids(stage_reason: str) -> set[str]:
    head = stage_reason.split(";")[0]
    if not head.startswith("soft:"):
        return set()
    return {part.strip() for part in head[len("soft:"):].split(",") if part.strip()}
