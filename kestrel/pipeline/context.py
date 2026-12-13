"""Assemble the shared context blocks (PROMPTS.md "Shared context blocks") and render a prompt's
USER template for one opportunity.

Rendering is deterministic string substitution, never a model call and never `eval`: a mapping of
the exact brace-delimited placeholder text to its resolved value, plus two structural passes for the
consulting templates' `{if trigger_event:}` / `{if posted:}` section markers and the P2C
`{for each org signal: ...}` line. The `{X or "default"}` placeholders are resolved in Python and
mapped under both their bare and their with-default spellings, so a wording nuance in the template
never leaks an unresolved brace to the model.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterable
from statistics import median
from types import SimpleNamespace
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.models import CompObservation, Opportunity, Org
from kestrel.ingest.tokens import count_tokens, truncate_head, truncate_middle
from kestrel.llm.fewshot import FewShotExample
from kestrel.rules.margin import posted_pay_without_read

_INTERVAL_LABEL = {"year": "year", "hour": "hour", "day": "day", "week": "week", "month": "month"}
_MIN_COMP_CORPUS = 5  # hard rule 6: fewer than five observations is "insufficient", never rendered

# Per-tier JD budgets (docs/PROMPT_BUDGETS.md). Tier 1 decides keep/kill from the structured fields
# plus the HEAD of the description (SPEC.md 6.2: first 1200 tokens) inside a 4096 num_ctx window;
# Tier 2 gets settings.pipeline.max_jd_tokens with the middle elided (SPEC.md 6.3). Tier 1 must
# always see a smaller slice than Tier 2; tests/test_prompt_budgets.py guards both.
TIER1_HEAD_TOKENS = 1200


# ---------------------------------------------------------------------------- small helpers
def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _joined(value: Any, limit: int | None = None) -> str:
    if not value:
        return "(none)"
    items = list(value)[:limit] if limit else list(value)
    return ", ".join(str(x) for x in items)


def comp_display(opp: Any) -> str:
    """The posting's stated compensation as a human string, or "" (falsy, so the template's
    `or "not stated"` fallback fires). Never fabricates: only what ingestion parsed/structured."""
    lo, hi = _get(opp, "comp_min"), _get(opp, "comp_max")
    if lo is None and hi is None:
        return ""
    est = _get(opp, "comp_source") == "inferred"
    currency = _get(opp, "comp_currency") or "USD"
    interval = _INTERVAL_LABEL.get(_get(opp, "comp_interval") or "year", "year")
    sym = {"USD": "$", "GBP": "£", "EUR": "€"}.get(currency, currency + " ")
    tail = " (a job-board estimate, not pay the employer posted)" if est else ""
    if lo is not None and hi is not None and lo != hi:
        return f"{sym}{lo:,.0f} - {sym}{hi:,.0f} / {interval}{tail}"
    one = hi if hi is not None else lo
    return f"{sym}{one:,.0f} / {interval}{tail}"


def _geo_summary(profile: Any) -> str:
    geo = _get(profile, "geo_rules")
    if geo is None:
        return "unspecified"
    states = _joined(_get(geo, "onsite_states"))
    metros = [_get(m, "name") for m in (_get(geo, "onsite_metros") or [])]
    return f"onsite {states}; metros {_joined(metros)}"


# --------------------------------------------------------------------------- PROFILE blocks
def _yes_no(value: Any) -> str:
    """A yes-or-no setting in plain words (PROMPTS.md PROFILE_COMPACT): never a program value
    like `True`, which the model would otherwise copy into text the candidate reads (O20)."""
    if value is None:
        return "unspecified"
    return "yes" if value else "no"


def _money(value: Any, unit: str = "") -> str:
    if value is None or value == "":
        return "unspecified"
    try:
        return f"${float(value):,.0f}{unit}"
    except (TypeError, ValueError):
        return f"{value}{unit}"


def profile_compact(profile: Any, *, pay_read: bool = True) -> str:
    """PROFILE_COMPACT (PROMPTS.md), under ~400 tokens, used by Tier 1 and as the head of
    PROFILE_FULL. Built per track from whichever `*_terms` block the loaded profile carries: the
    employment block renders level, target titles, anti-titles and a base-salary floor; the
    consulting block renders minimum engagement, service lines, excluded sectors, a day-rate floor,
    and the target org size and sectors that the P1C/P2C size-range rules depend on."""
    if profile is None:
        return "CANDIDATE\n(profile unavailable)"
    emp = _get(profile, "employment_terms")
    con = _get(profile, "consulting_terms")
    geo = _get(profile, "geo_rules")
    headline = _get(profile, "headline") or "n/a"
    lines = ["CANDIDATE"]
    if emp is not None or con is None:
        terms = emp or SimpleNamespace()
        lines += [
            f"Level: {_get(terms, 'seniority_floor') or 'unspecified'} and above. "
            f"Currently operating at {headline}.",
            f"Targets: {_joined(_get(terms, 'target_titles'))}",
            f"Hard no: {_joined(_get(terms, 'anti_titles'))}",
            f"Comp floor: {_money(_get(terms, 'comp_floor_usd'))} base. "
            f"Target: {_money(_get(terms, 'comp_target_usd'))}." if pay_read else
            NO_READ_PROFILE["compact_employment"],
        ]
        lines += _work_modes_line(terms)
    else:
        lines += [
            f"Practice: {headline}. Minimum engagement: "
            f"{_get(con, 'min_engagement_days') or 'unspecified'} days.",
            f"Service lines: {_joined(_get(con, 'service_lines'))}",
            f"Target orgs: size {_joined(_get(con, 'target_org_size'))}; "
            f"sectors {_joined(_get(con, 'target_sectors'))}",
            f"Excluded sectors: {_joined(_get(con, 'excluded_sectors'))}",
            f"Day rate floor: {_money(_get(con, 'day_rate_floor'), '/day')}. "
            f"Target: {_money(_get(con, 'day_rate_target'), '/day')}." if pay_read else
            NO_READ_PROFILE["compact_consulting"],
        ]
        lines += _work_modes_line(con)
    lines += [
        f"Location: {_geo_summary(profile)}. "
        f"Open to remote work: {_yes_no(_get(geo, 'remote_ok'))}. "
        f"Open to relocating: {_yes_no(_get(geo, 'relocation_acceptable'))}.",
        f"Work authorization: {_get(profile, 'work_auth') or 'unspecified'}",
        f"Must have: {_joined(_get(profile, 'must_have'), 4)}",
        f"Must avoid: {_joined(_get(profile, 'must_avoid'), 4)}",
    ]
    return "\n".join(lines)


# Model-facing text for a role whose posted pay has no read (D-SCORE-921, owner approval of the
# exact words pending). Used only by triage/v3, triage_consulting/v3, evaluate/v5 and
# evaluate_consulting/v5; for every other role those versions render byte for byte as the one
# before (triage/v2, evaluate/v4).
NO_READ_PROFILE = {
    "compact_employment": "Comp floor and target: left out for this posting, because its pay "
    "cannot be compared with them.",
    "compact_consulting": "Day rate floor and target: left out for this item, because its rate "
    "cannot be compared with them.",
    "full_employment": "Pay floor and target: left out for this posting, because its pay cannot "
    "be compared with them.",
    "full_consulting": "Day rate floor and target: left out for this opportunity, because its "
    "rate cannot be compared with them.",
}
NO_READ_NOTE = {
    ("tier1", "employment"): " (This pay cannot be compared with the candidate's floor or "
    "target, so both are left out. Do not use this pay as a reason to kill.)",
    ("tier1", "consulting"): " (This rate cannot be compared with the practitioner's day rate "
    "floor or target, so both are left out. Do not use this rate as a reason to kill.)",
    ("tier2", "employment"): " (This pay cannot be compared with the candidate's pay floor or "
    "target, so both are left out. Do not judge the pay against them, do not name pay as a "
    "blocker, and score comp_logistics on location, remote policy, travel and work "
    "authorization only. Do not let pay raise or lower the holistic score.)",
    ("tier2", "consulting"): " (This rate cannot be compared with the practitioner's day rate "
    "floor or target, so both are left out. Do not judge the rate against them, do not name the "
    "rate as a blocker, and score economics 3.0, since the rate cannot be judged. Do not let the "
    "rate raise or lower the holistic score.)",
}


def pay_values(opp: Any, profile: Any, tier: str) -> dict[str, str]:
    """The v3 and v5 pay placeholders: the profile block and the note after the posted pay. Empty
    note and the usual floor lines unless the posted pay has no read (`posted_pay_without_read`)."""
    no_read = posted_pay_without_read(opp)
    track = "consulting" if _get(opp, "track") == "consulting" else "employment"
    note = NO_READ_NOTE[(tier, track)] if no_read else ""
    if tier == "tier1":
        return {"PROFILE_COMPACT_V3": profile_compact(profile, pay_read=not no_read),
                "pay_no_read": note}
    return {"PROFILE_FULL_V5": profile_full_v4(profile, pay_read=not no_read),
            "pay_no_read": note}


def _work_modes_line(terms: Any) -> list[str]:
    """One line naming the work modes the person chose (Profile > Employment or Consulting).
    Nothing when none is chosen, so a profile that never set it reads exactly as before."""
    modes = [str(m) for m in (_get(terms, "work_modes") or []) if m]
    return [f"Work modes wanted: {', '.join(modes)}."] if modes else []


def profile_is_thin(profile: Any) -> bool:
    """True when the profile has no proof points and an empty narrative: Tier 2 then sees almost
    nothing about the operator, so every requirement comes back unverified (issue #64). A missing
    profile is thin. Works on the pydantic profile, a namespace or a dict."""
    if profile is None:
        return True
    proofs = _get(profile, "proof_points") or []
    narrative = _get(profile, "narrative") or ""
    return not list(proofs) and not str(narrative).strip()


def profile_full(profile: Any) -> str:
    """PROFILE_FULL (PROMPTS.md): PROFILE_COMPACT plus narrative, proof points, and experience
    shape. Proof points are the ONLY achievements the model may cite (hard rule 2)."""
    if profile is None:
        return profile_compact(profile)
    proofs = _get(profile, "proof_points") or []
    proof_lines = [
        f"- {_get(p, 'claim')} | evidence: {_get(p, 'evidence')} "
        f"| metric: {_get(p, 'metric') or 'n/a'}"
        for p in proofs
    ]
    parts = [
        profile_compact(profile),
        "",
        "NARRATIVE",
        (_get(profile, "narrative") or "").strip(),
        "",
        "PROOF POINTS (the only achievements you may cite; do not invent others)",
        "\n".join(proof_lines) if proof_lines else "(none provided)",
    ]
    return "\n".join(parts)


# ------------------------------------------------------------ PROFILE_FULL_V4 (evaluate/v4)
# PROMPTS.md `PROFILE_FULL_V4` (issue #208, D-SCORE-24): the floor and the target say what each
# means, and remote reads first and plainly. PROFILE_COMPACT and PROFILE_FULL above are untouched,
# so Tier 1, v3 and every other prompt render byte for byte as before.
def _remote_line(geo: Any) -> str:
    ok = _get(geo, "remote_ok")
    if ok is None:
        return "Remote: not stated."
    if not ok:
        return "Remote: no."
    countries = [str(c) for c in (_get(geo, "remote_country_allowlist") or []) if c]
    return f"Remote: yes, from anywhere in {', '.join(countries)}." if countries else (
        "Remote: yes, from anywhere.")


def _onsite_line(geo: Any) -> str:
    states = [str(x) for x in (_get(geo, "onsite_states") or []) if x]
    metros = [str(_get(m, "name")) for m in (_get(geo, "onsite_metros") or []) if _get(m, "name")]
    places = []
    if states:
        places.append(", ".join(states))
    if metros:
        places.append("metros " + ", ".join(metros))
    if not places:
        return "Onsite or hybrid: no places listed."
    return f"Onsite or hybrid: only in {'; '.join(places)}."


def _relocation_line(geo: Any) -> str:
    value = _get(geo, "relocation_acceptable")
    return "Relocation: not stated." if value is None else (
        f"Relocation: {'yes' if value else 'no'}.")


def profile_full_v4(profile: Any, *, pay_read: bool = True) -> str:
    """PROFILE_FULL_V4 (PROMPTS.md): the v4 terms and location lines, then narrative and proof
    points as PROFILE_FULL has them. Proof points and resume lines are the only achievements the
    model may cite (hard rule 2)."""
    if profile is None:
        return "CANDIDATE\n(profile unavailable)"
    emp = _get(profile, "employment_terms")
    con = _get(profile, "consulting_terms")
    geo = _get(profile, "geo_rules")
    headline = _get(profile, "headline") or "n/a"
    lines = ["CANDIDATE"]
    if emp is not None or con is None:
        terms = emp or SimpleNamespace()
        lines += [
            f"Level: {_get(terms, 'seniority_floor') or 'unspecified'} and above. "
            f"Currently operating at {headline}.",
            f"Targets: {_joined(_get(terms, 'target_titles'))}",
            f"Hard no: {_joined(_get(terms, 'anti_titles'))}",
            *([f"Pay floor: {_money(_get(terms, 'comp_floor_usd'))} base. The least you would "
               "accept; a stated band that tops out below it is a dealbreaker.",
               f"Pay target: {_money(_get(terms, 'comp_target_usd'))}. What you would like; "
               "never a dealbreaker."] if pay_read else [NO_READ_PROFILE["full_employment"]]),
        ]
    else:
        terms = con
        lines += [
            f"Practice: {headline}. Minimum engagement: "
            f"{_get(con, 'min_engagement_days') or 'unspecified'} days.",
            f"Service lines: {_joined(_get(con, 'service_lines'))}",
            f"Target orgs: size {_joined(_get(con, 'target_org_size'))}; "
            f"sectors {_joined(_get(con, 'target_sectors'))}",
            f"Excluded sectors: {_joined(_get(con, 'excluded_sectors'))}",
            *([f"Day rate floor: {_money(_get(con, 'day_rate_floor'), '/day')}. The least you "
               "would accept; a stated rate that tops out below it is a dealbreaker.",
               f"Day rate target: {_money(_get(con, 'day_rate_target'), '/day')}. What you "
               "would like; never a dealbreaker."] if pay_read else
              [NO_READ_PROFILE["full_consulting"]]),
        ]
    lines += _work_modes_line(terms)
    lines += [
        _remote_line(geo),
        _onsite_line(geo),
        _relocation_line(geo),
        f"Work authorization: {_get(profile, 'work_auth') or 'unspecified'}",
        f"Must have: {_joined(_get(profile, 'must_have'), 4)}",
        f"Must avoid: {_joined(_get(profile, 'must_avoid'), 4)}",
    ]
    proofs = _get(profile, "proof_points") or []
    proof_lines = [
        f"- {_get(p, 'claim')} | evidence: {_get(p, 'evidence')} "
        f"| metric: {_get(p, 'metric') or 'n/a'}"
        for p in proofs
    ]
    return "\n".join([
        *lines,
        "",
        "NARRATIVE",
        (_get(profile, "narrative") or "").strip(),
        "",
        "PROOF POINTS (the only achievements you may cite besides the resume lines below; do not "
        "invent others)",
        "\n".join(proof_lines) if proof_lines else "(none provided)",
    ])


# --------------------------------------------------------------- RESUME_DIGEST (evaluate/v4)
# PROMPTS.md `RESUME_DIGEST` (owner's option C, D-REL-27, D-SCORE-25). The profile and the digest
# share the 2500-token profile allowance in doctor.input_budget (SPEC.md 8.2), so the tier's
# num_ctx never changes: the digest gets what the profile leaves, at most 900 tokens.
PROFILE_ALLOWANCE_TOKENS = 2500
RESUME_DIGEST_MAX_TOKENS = 900
RESUME_DIGEST_MAX_BULLETS = 20
RESUME_DIGEST_BULLETS_PER_ROLE = 4
RESUME_DIGEST_HEADER = (
    "RESUME LINES (the candidate's own words from their current resume; you may cite them as "
    "evidence, as you cite proof points)"
)


def digest_budget(profile_block: str) -> int:
    """The digest's token cap for this profile: what the 2500-token allowance leaves after the
    profile block, never more than 900 and never below 0."""
    return max(0, min(RESUME_DIGEST_MAX_TOKENS,
                      PROFILE_ALLOWANCE_TOKENS - count_tokens(profile_block)))


def resume_digest_lines(skills: list[tuple[str, list[str]]],
                        roles: list[list[str]], budget: int) -> list[str]:
    """The digest's lines, whole, in order (skills groups, then each role's bullets, at most 4
    per role and 20 in all), stopping at the first line that would take the block past `budget`
    tokens. Every bullet is the operator's text byte for byte (hard rule 2)."""
    skill_lines = [f"- {label}: {', '.join(items)}" for label, items in skills if items]
    bullets: list[str] = []
    for role in roles:
        for text in role[:RESUME_DIGEST_BULLETS_PER_ROLE]:
            if len(bullets) == RESUME_DIGEST_MAX_BULLETS:
                break
            bullets.append(f"- {text}")
    planned: list[str] = []
    if skill_lines:
        planned += ["Skills:", *skill_lines]
    if bullets:
        planned += ["Experience:", *bullets]
    out: list[str] = []
    for line in planned:
        if line in ("Skills:", "Experience:"):
            out.append(line)
            continue
        if count_tokens("\n".join([RESUME_DIGEST_HEADER, *out, line])) > budget:
            break
        out.append(line)
    while out and out[-1] in ("Skills:", "Experience:"):
        out.pop()
    return out


def resume_digest_block(lines: list[str]) -> str:
    """The RESUME_DIGEST block, or "" when there is nothing to send. A leading blank line: it sits
    right after the profile block, as OPERATOR_CORRECTIONS does."""
    if not lines:
        return ""
    return "\n\n" + "\n".join([RESUME_DIGEST_HEADER, *lines])


# ------------------------------------------------------------------------- few-shot rendering
def few_shot_block(examples: list[FewShotExample]) -> str:
    """The PRIOR EVALUATIONS block, or "" when zero-shot (below the label threshold). Diversity and
    the label gate are handled by fewshot.select_few_shot; this only renders what it returns."""
    if not examples:
        return ""
    out = [
        "PRIOR EVALUATIONS BY THIS CANDIDATE'S OWN JUDGMENT",
        "(These are past decisions the candidate confirmed or corrected. Calibrate to them.)",
    ]
    for ex in examples:
        summary = " ".join((ex.summary or "").split()) or "(opportunity summary unavailable)"
        why = " ".join((ex.rationale or "").split())
        out.append(f"- {summary}")
        out.append(f"  Holistic: {ex.holistic}  Verdict: {ex.verdict}")
        # The caller may derive both lines from the same label text; never send it twice.
        if why and why not in summary and summary not in why:
            out.append(f"  Why: {why}")
    return "\n".join(out)


# ---------------------------------------------------------------- the operator's stated facts
# PROMPTS.md P2 User, `OPERATOR_CORRECTIONS` (D-LEARN-3, D-SCORE-1). The rows come from
# kestrel.learning.corrections.scoring_corrections, which picks them (at most 20, newest first).
OPERATOR_CORRECTIONS_HEADER = (
    "FACTS THE OPERATOR HAS STATED (treat as true about the operator; they override your own "
    "reading\nof the profile for these requirements only)"
)
OPERATOR_CORRECTIONS_MAX_LINES = 20
OPERATOR_FACT_CHARS = 200  # notes and requirement texts are cut to this many characters
# The block's own token allowance, counted in kestrel.doctor.input_budget for tier2 and tier3
# (SPEC.md 8.2). Lines past it are left out, oldest first, so text that tokenizes badly can never
# push the prompt past the tier's num_ctx (D-SCORE-1).
OPERATOR_CORRECTIONS_MAX_TOKENS = 1100
_STATE_FACT_WORDS = {"met": "has this", "part": "has some of this", "gap": "does not have this"}
_ANY_WS_RE = re.compile(r"\s+")


def _fact_text(value: object, limit: int = OPERATOR_FACT_CHARS) -> str:
    """One operator-written value as text that stays inside its quotes on one line: control
    characters dropped, every run of whitespace (line breaks included) one space, a double quote
    a single quote, braces parentheses (so it can never name a template placeholder), then cut
    to `limit` characters. The operator's words are otherwise kept as written."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
    text = _ANY_WS_RE.sub(" ", text).strip()
    text = text.replace('"', "'").replace("{", "(").replace("}", ")")
    return text[:limit].rstrip()


def stated_corrections(corrections: Iterable[object]) -> list[tuple[object, str]]:
    """(row, line) for each correction the block states, in the order given (newest first), at
    most 20 and at most OPERATOR_CORRECTIONS_MAX_TOKENS with the header (PROMPTS.md P2 User): a
    `person` row states what the operator has, a `posting` row what the operator says the posting
    means. A row with no requirement text, an unknown state, or a posting row with no note is
    left out."""
    out: list[tuple[object, str]] = []
    for c in corrections:
        req = _fact_text(_get(c, "requirement_text"))
        note = _fact_text(_get(c, "note"))
        if not req:
            continue
        if _get(c, "scope") == "posting":
            if not note:
                continue
            line = f'- (posting) "{req}": the operator says this posting means: "{note}"'
        else:
            words = _STATE_FACT_WORDS.get(str(_get(c, "operator_state") or ""))
            if words is None:
                continue
            line = f'- "{req}": {words}' + (f'. Note: "{note}"' if note else "")
        if count_tokens("\n".join([OPERATOR_CORRECTIONS_HEADER, *(x for _r, x in out), line])) > (
            OPERATOR_CORRECTIONS_MAX_TOKENS
        ):
            break
        out.append((c, line))
        if len(out) == OPERATOR_CORRECTIONS_MAX_LINES:
            break
    return out


def operator_correction_lines(corrections: Iterable[object]) -> list[str]:
    """The lines `stated_corrections` keeps. The consent dialog for an online send lists exactly
    these lines."""
    return [line for _row, line in stated_corrections(corrections)]


def stated_correction_ids(corrections: Iterable[object]) -> list[int]:
    """The ids of the rows the block states, stored on the read (D-SCORE-4)."""
    return [int(i) for row, _line in stated_corrections(corrections)
            if (i := _get(row, "id")) is not None]


def operator_corrections_block(corrections: Iterable[object]) -> str:
    """The OPERATOR_CORRECTIONS block, or "" when there is nothing to state, so a v3 prompt with
    no corrections differs from v2 only by blank lines."""
    lines = operator_correction_lines(corrections)
    if not lines:
        return ""
    # Leading blank line: the template places the block right after {PROFILE_FULL}, so an empty
    # block renders byte for byte as evaluate v2 did (no stray blank lines with no corrections).
    return "\n\n" + "\n".join([OPERATOR_CORRECTIONS_HEADER, *lines])


# ---------------------------------------------------------------------- description preprocessing
_WS_RUN_RE = re.compile(r"[ \t ]{2,}")
_TRAILING_WS_RE = re.compile(r"[ \t ]+$", re.MULTILINE)
_BLANK_RUN_RE = re.compile(r"\n{3,}")
_TIER1_TRUNCATION_MARKER = (
    "\n[... description truncated for triage; it continues beyond this point ...]"
)


def normalize_description(text: str | None) -> str:
    """Whitespace-only normalization of a description before it is budgeted: non-breaking spaces
    and runs of spaces or tabs collapse to one space, trailing whitespace is dropped, and runs of
    blank lines collapse to one. No word is removed or reordered; EEO and benefits paragraphs are
    deliberately kept because they carry work-authorization and comp statements."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS_RUN_RE.sub(" ", text)
    text = _TRAILING_WS_RE.sub("", text)
    text = _BLANK_RUN_RE.sub("\n\n", text)
    return text.strip()


def tier1_description(text: str | None, n_tokens: int = TIER1_HEAD_TOKENS) -> str:
    """The Tier 1 JD slice, never more than n_tokens in total: the head of the description, with
    an explicit marker appended ONLY when the description was actually cut (its tokens are reserved
    out of the budget), so the model knows requirement text may follow the slice."""
    text = normalize_description(text)
    if count_tokens(text) <= n_tokens:
        return text
    budget = max(0, n_tokens - count_tokens(_TIER1_TRUNCATION_MARKER))
    return truncate_head(text, budget).rstrip() + _TIER1_TRUNCATION_MARKER


def _date_only(value: str | None) -> str:
    return (value or "")[:10] or "unknown"


# ------------------------------------------------------------------------- comp corpus intel
def period_counts():
    """The condition every pay pool adds: a lead's pay counts only when its posting stated the
    period (`interval_known` True). Ingest annualizes only employment pay, so a lead's pay with no
    stated period is stored as "year"; pooled as a salary, an engagement budget would read as one.
    A salary keeps its assumed year (owner, 2026-12-07: "Consulting leads only; salaries still
    assumed yearly"). The track is the linked posting's (NOT EXISTS, so a row with no linked
    posting is never NULL here; such a row has no `currency_known` record and is left out of every
    pool by that) (D-SCORE-920)."""
    return or_(
        CompObservation.interval_known.is_(True),
        ~exists().where(
            Opportunity.id == CompObservation.opportunity_id, Opportunity.track == "consulting"
        ),
    )


def _same_unit(opp: Any) -> tuple:
    """The observations that share the floor's unit: US dollars the posting stated (assumed
    dollars, a row with no currency and a row with no record of either are left out) a year for a
    role, a day the posting stated for a lead. Pay in other currencies or periods is never pooled
    with it, so the Role page bracket's "$" figures mean what they say (D-SCORE-920, issue 319). A
    null interval is a legacy yearly row. A lead's pay whose posting stated no period is stored as
    a year and is never a salary (`period_counts`)."""
    if _get(opp, "track") == "consulting":
        unit = (CompObservation.interval == "day", CompObservation.interval_known.is_(True))
    else:
        unit = (func.coalesce(CompObservation.interval, "year") == "year",)
    return (
        CompObservation.source != "inferred",
        func.upper(CompObservation.currency) == "USD",
        CompObservation.currency_known.is_(True),
        period_counts(),
        *unit,
    )


async def comp_intel_stats(
    session: AsyncSession, opp: Opportunity, *, same_unit: bool = True
) -> dict[str, Any] | None:
    """The numbers behind the Role page bracket and comp_intel_summary: {"n", "lo", "hi",
    "median", "p25", "p75", "scope"} for the observed midpoints of this title (same geography when
    it has five, else all), or None when fewer than five observations exist (hard rule 6: the
    caller then says "too few" and draws no bracket). `same_unit` pools only the floor's unit
    (`_same_unit`); only the scoring prompt's summary passes False, because the scoring prompt's
    inputs are changed in their own change, not this one (D-SCORE-920)."""
    title = (opp.title or "").lower().strip()
    if not title:
        return None
    geo_bucket = opp.state or opp.country or opp.city or "unknown"
    pool = _same_unit(opp) if same_unit else (CompObservation.source != "inferred",)
    rows = (
        (
            await session.execute(
                select(CompObservation).where(CompObservation.normalized_title == title, *pool)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return None
    same_geo = [r for r in rows if (r.geo_bucket or "unknown") == geo_bucket]
    chosen, scope = (
        (same_geo, f"{geo_bucket}")
        if len(same_geo) >= _MIN_COMP_CORPUS
        else (rows, "all geographies")
    )
    if len(chosen) < _MIN_COMP_CORPUS:
        return None
    mids = [
        (r.min + r.max) / 2 if r.min is not None and r.max is not None else (r.max or r.min)
        for r in chosen
        if r.min is not None or r.max is not None
    ]
    mids = sorted(m for m in mids if m is not None)
    if len(mids) < _MIN_COMP_CORPUS:
        return None
    n = len(mids)

    def pct(q: float) -> float:
        pos = (n - 1) * q
        lo_i = int(pos)
        hi_i = min(lo_i + 1, n - 1)
        return mids[lo_i] + (mids[hi_i] - mids[lo_i]) * (pos - lo_i)

    return {
        "n": n, "lo": mids[0], "hi": mids[-1], "median": median(mids), "p25": pct(0.25),
        "p75": pct(0.75), "scope": scope,
    }


async def comp_intel_count(session: AsyncSession, opp: Opportunity) -> int:
    """How many same-title observations in the floor's unit exist (`_same_unit`), for the Role
    page's "Too few (n)" line (D-SCORE-920)."""
    title = (opp.title or "").lower().strip()
    if not title:
        return 0
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(CompObservation)
                .where(CompObservation.normalized_title == title, *_same_unit(opp))
            )
        ).scalar_one()
    )


async def comp_intel_summary(session: AsyncSession, opp: Opportunity) -> str | None:
    """The operator's own accumulated comp corpus for this title and geography (SPEC-MODULES 6.1),
    or None when fewer than five observations exist (hard rule 6). Prefers same-geo observations,
    falling back to title-only if same-geo is too thin; states the sample size either way. Its pool
    is unchanged by D-SCORE-920: the scoring prompt's inputs are changed in their own change."""
    stats = await comp_intel_stats(session, opp, same_unit=False)
    if stats is None:
        return None
    return (
        f"median ${stats['median']:,.0f} (n={stats['n']}, {stats['scope']}; "
        f"range ${stats['lo']:,.0f}-${stats['hi']:,.0f}), "
        "from the operator's own observed corpus"
    )


# ---------------------------------------------------------------------------- org signals text
def org_signals_lines(org: Org | None) -> str:
    signals = _get(org, "signals") or []
    if not signals:
        return "(no accumulated signals on this organization yet)"
    lines = []
    for sig in signals:
        if not isinstance(sig, dict):
            continue
        cat = sig.get("category") or sig.get("event_type") or "signal"
        stmt = sig.get("statement") or sig.get("evidence_quote") or sig.get("implied_need") or ""
        when = sig.get("event_date") or sig.get("date") or sig.get("observed_at") or "undated"
        url = sig.get("url") or sig.get("source_url") or "n/a"
        lines.append(f"- [{cat}] {stmt} ({when}) — source {url}")
    return "\n".join(lines) if lines else "(no accumulated signals on this organization yet)"


def org_signal_summary(org: Org | None) -> str:
    signals = _get(org, "signals") or []
    kinds = [s.get("category") or s.get("event_type") for s in signals if isinstance(s, dict)]
    kinds = [k for k in kinds if k]
    return _joined(kinds) if kinds else "none"


# ------------------------------------------------------------------------------ rendering
_IF_RE = re.compile(r"^\s*\{if (\w+):\}\s*$")
_FOR_ORG_SIG_RE = re.compile(r"\{for each org signal:.*\}")


def _apply_conditionals(template: str, *, trigger_event: bool, posted: bool) -> str:
    """Drop `{if COND:}` marker lines and keep each following section only when COND is true. The
    preamble before the first marker is always kept; markers partition the rest sequentially."""
    flags = {"trigger_event": trigger_event, "posted": posted}
    out: list[str] = []
    keep = True
    for line in template.split("\n"):
        m = _IF_RE.match(line)
        if m:
            keep = flags.get(m.group(1), True)
            continue
        if keep:
            out.append(line)
    return "\n".join(out)


def render_user(
    template: str,
    values: dict[str, str],
    *,
    trigger_event: bool = False,
    posted: bool = True,
    org_signals: str = "",
) -> str:
    """Render a prompt USER template: conditionals, the for-each-signal line, then flat placeholder
    substitution. `values` keys are the exact text between braces."""
    text = _apply_conditionals(template, trigger_event=trigger_event, posted=posted)
    # The template's own {RESUME_DIGEST} is reserved first, so a value that happens to contain
    # that text (a description, a note) is never expanded into the digest, and the digest's own
    # braces are never read as a placeholder (D-SCORE-25, review).
    late = {k: values[k] for k in _LATE_KEYS if k in values}
    mark = secrets.token_hex(16)  # never in any value: no value can name the reserved spot
    for key in late:
        text = text.replace("{" + key + "}", f"\x00{mark}{key}\x00")
    text = _FOR_ORG_SIG_RE.sub(lambda _: org_signals, text)
    for key, val in values.items():
        if key not in late:
            text = text.replace("{" + key + "}", val)
    for key, val in late.items():
        text = text.replace(f"\x00{mark}{key}\x00", val)
    return text


_LATE_KEYS = ("RESUME_DIGEST",)


def _dual(base_key: str, value: str, default: str) -> dict[str, str]:
    """Map both `{key}` and `{key or "default"}` to the resolved value (which is `value` when
    truthy, else `default`), so either template spelling renders correctly."""
    resolved = value if value else default
    return {base_key: resolved, f'{base_key} or "{default}"': resolved}


def build_tier1_values(
    *,
    opp: Opportunity,
    org: Org | None,
    profile: Any,
    source_name: str,
    n_tokens: int = TIER1_HEAD_TOKENS,
) -> dict[str, str]:
    """Placeholder map for P1 (employment) and P1C (consulting) USER templates. The description is
    the HEAD slice (tier1_description), always smaller than Tier 2's max_jd_tokens window."""
    desc = tier1_description(opp.description_md, n_tokens)
    values: dict[str, str] = {
        "PROFILE_COMPACT": profile_compact(profile),
        "job.title": opp.title or "(untitled)",
        "job.company": (org.name if org else None) or opp.org_name or "(unknown)",
        "job.location_raw": opp.location_raw or "(unspecified)",
        "job.remote_type": opp.remote_type or "unknown",
        "job.employment_type": opp.employment_type or "unspecified",
        "opp.opp_type": opp.opp_type or "unknown",
        "opp.title": opp.title or "(untitled)",
        "opp.location_raw": opp.location_raw or "(unspecified)",
        "opp.remote_type": opp.remote_type or "unknown",
        "opp.event_date": opp.event_date or "unknown",
        "org.name": (org.name if org else None) or opp.org_name or "(unknown)",
        "org_signal_count": str(len((org.signals if org else None) or [])),
        "signal_summary": org_signal_summary(org),
        "n": str(n_tokens),
        "description_truncated": desc or "(no description)",
        "age_days": _age_days_str(opp.event_date),
    }
    td = opp.trigger_data or {}
    values.update(
        {
            "trigger_data.event_type": str(td.get("event_type", "unknown")),
            "trigger_data.evidence_quote": str(td.get("evidence_quote", "")),
            "trigger_data.implied_need": str(td.get("implied_need", "")),
        }
    )
    values.update(_dual("comp_display", comp_display(opp), "not stated"))
    values.update(pay_values(opp, profile, "tier1"))
    values.update(_dual("job.date_posted", opp.date_posted or "", "unknown"))
    values.update(_dual("opp.date_posted", opp.date_posted or "", "unknown"))
    values.update(_dual("org.sector", (org.sector if org else "") or "", "unknown"))
    values.update(_dual("org.size_band", (org.size_band if org else "") or "", "unknown"))
    values.update(_dual("org.ownership", (org.ownership if org else "") or "", "unknown"))
    return values


def build_tier2_values(
    *,
    opp: Opportunity,
    org: Org | None,
    profile: Any,
    source_name: str,
    max_jd_tokens: int,
    few_shot: str,
    comp_intel: str | None,
    corrections: Iterable[object] = (),
    resume_digest: str = "",
) -> dict[str, str]:
    """Placeholder map for P2 (employment) and P2C (consulting) USER templates. `corrections` are
    the rows `kestrel.learning.corrections.scoring_corrections` picked for this role; a v2
    template has no `{OPERATOR_CORRECTIONS}` and ignores them. `resume_digest` is the rendered
    RESUME_DIGEST block (`resume_digest_block`); only a v4 template places it, and it is mapped
    last so a bullet's own text is never read as a placeholder."""
    desc = truncate_middle(normalize_description(opp.description_md), max_jd_tokens)
    values: dict[str, str] = {
        "PROFILE_FULL": profile_full(profile),
        "PROFILE_FULL_V4": profile_full_v4(profile),
        "OPERATOR_CORRECTIONS": operator_corrections_block(corrections),
        "FEW_SHOT_EXAMPLES": few_shot,
        "opp.seen_count": str(opp.seen_count),
        # Dates only: the time of day carries nothing the ghost/repost read needs.
        "opp.first_seen_at": _date_only(opp.first_seen_at),
        "opp.last_seen_at": _date_only(opp.last_seen_at),
        "opp.version": str(opp.version),
        "opp.ghost_score": f"{opp.ghost_score:.2f}",
        "opp.opp_type": opp.opp_type or "unknown",
        "opp.location_raw": opp.location_raw or "(unspecified)",
        "opp.event_date": opp.event_date or "unknown",
        "job.title": opp.title or "(untitled)",
        "job.company": (org.name if org else None) or opp.org_name or "(unknown)",
        "job.location_raw": opp.location_raw or "(unspecified)",
        "job.remote_type": opp.remote_type or "unknown",
        "job.employment_type": opp.employment_type or "unspecified",
        "job.url": opp.url or "(no url)",
        "org.name": (org.name if org else None) or opp.org_name or "(unknown)",
        "org.sector": (org.sector if org else None) or "unknown",
        "org.size_band": (org.size_band if org else None) or "unknown",
        "org.ownership": (org.ownership if org else None) or "unknown",
        "source.name": source_name,
        "n": str(max_jd_tokens),
        "description_truncated": desc or "(no description)",
        "description_truncated_to_max_jd_tokens": desc or "(no description)",
        "age_days": _age_days_str(opp.event_date),
    }
    td = opp.trigger_data or {}
    values.update(
        {
            "trigger_data.event_type": str(td.get("event_type", "unknown")),
            "trigger_data.evidence_quote": str(td.get("evidence_quote", "")),
            "trigger_data.source_url": str(td.get("source_url", "n/a")),
        }
    )
    values.update(_dual("comp_display", comp_display(opp), "not stated"))
    values.update(pay_values(opp, profile, "tier2"))
    values.update(_dual("job.date_posted", opp.date_posted or "", "unknown"))
    values.update(_dual("opp.date_posted", opp.date_posted or "", "unknown"))
    # Two spellings appear across P2 / P2C.
    for spelling in (
        'comp_intel_summary or "insufficient data (n<5)"',
        'comp_intel_summary or "insufficient data"',
    ):
        values[spelling] = comp_intel if comp_intel else spelling.split(' or "', 1)[1].rstrip('"')
    values["comp_intel_summary"] = comp_intel or "insufficient data (n<5)"
    values["RESUME_DIGEST"] = resume_digest  # reserved and substituted last by render_user
    return values


def _age_days_str(iso_date: str | None) -> str:
    if not iso_date:
        return "unknown"
    from datetime import date

    try:
        d = date.fromisoformat(iso_date[:10])
    except ValueError:
        return "unknown"
    return str((date.today() - d).days)
