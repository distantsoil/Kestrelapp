"""The benchmark harness (SPEC.md 8.6; SPEC-INTERFACES.md 7 `kestrel bench`, also a UI page at
kestrel/web/pages/bench.py).

Runs the tier-2 evaluation prompt (P2 employment / P2C consulting -- the same prompt tier2.py runs
in production) against the operator's gold set, for one or more Ollama models at a FIXED prompt
version, or for one model across several prompt versions -- **exactly one variable changes per
comparison** (`validate_bench_args` rejects a call that would vary both). Reports, per model and
per track: first-attempt JSON validity rate, mean tokens in/out, mean latency, items/minute at the
configured concurrency, exact-verdict agreement with the gold set, mean absolute score error, and a
projected wall-clock for a 500-item run.

Structured output or failure (hard rule 3): every gold item goes through `llm.guard.run_prompt`,
never a raw client call. A parse failure is a datapoint (first_attempt_valid=False, possibly
quarantined), never a crash and never silently counted as valid.

The harness never calls a live job board, ATS, or SEC endpoint: each gold entry is already a fully
formed synthetic opportunity read from `evals/goldset.<track>.jsonl` (kestrel.paths.evals_dir()),
and the only network call this module makes is the model completion itself. No database session is
opened: the operator's real profile (kestrel.pipeline.profile.load_profile) is read from config, but
comp-corpus intelligence and org history are deliberately omitted (comp_intel=None, org=None) so a
bench run has zero dependency on the app database.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict

from kestrel import paths
from kestrel.config import Settings, apply_profile_concurrency
from kestrel.db.enums import TRACKS
from kestrel.llm.client import LLMClient
from kestrel.llm.guard import run_prompt
from kestrel.llm.prompts import PromptSpec, load_prompt
from kestrel.llm.schemas import P2CEval, P2Eval
from kestrel.pipeline import scoring
from kestrel.pipeline.context import build_tier2_values, render_user
from kestrel.pipeline.profile import load_profile

log = structlog.get_logger(__name__)

# The prompt id each track's gold set is benchmarked against by default: the v3 baseline
# (kestrel.pipeline.tier2._VERSION). The app scores with v4 by default (D-SCORE-32); a bench run
# names another version with --prompt-version.
DEFAULT_PROMPT_VERSION: dict[str, str] = {
    "employment": "evaluate/v3",
    "consulting": "evaluate_consulting/v3",
}
# Consulting comp figures in the gold set are day rates; employment figures are annual salary.
_COMP_INTERVAL: dict[str, str] = {"employment": "year", "consulting": "day"}
_PROJECTED_N = 500
_MIN_SAMPLE = 5  # hard rule 6: fewer than five observations is stated as insufficient, never solid


# ============================================================================= errors
class BenchArgError(ValueError):
    """A `--models`/`--prompt-version` combination the harness refuses (SPEC.md 8.6: exactly one
    variable changes per comparison), or a prompt version bench cannot use."""


class GoldSetError(ValueError):
    """A gold-set file exists but a line failed to parse. Distinct from GoldSetMissing (absent
    file) so the CLI can report the two failure modes distinctly."""


class GoldSetMissing(FileNotFoundError):
    """No usable gold set for a track. Never crashes the harness -- the caller reports this
    message and moves on to the other track (a SIBLING build step may not have shipped this file,
    or a fresh checkout has not run `kestrel goldset regen` yet)."""

    def __init__(self, track: str, searched: Path) -> None:
        self.track = track
        self.searched = searched
        super().__init__(
            f"no gold set for track '{track}': {searched} does not exist. "
            f"Run `kestrel goldset regen --track {track}` once you have real labels, or ship the "
            f"evals/goldset.{track}.jsonl placeholder (SPEC.md 8.6)."
        )


# ============================================================================= gold set
class GoldEntry(BaseModel):
    """One line of evals/goldset.<track>.jsonl. Extra keys are ignored so the gold set (shipped
    placeholder or `kestrel goldset regen` output) can evolve without breaking the loader."""

    model_config = ConfigDict(extra="ignore")

    track: str
    title: str
    org: str
    description_md: str
    location: str = ""
    comp_min: float | None = None
    comp_max: float | None = None
    # The pay record of the role the line came from (D-SCORE-920). A line without these keys (an
    # older regenerated file) has none: unknown, never stated dollars.
    comp_currency: str | None = None
    comp_currency_known: bool | None = None
    comp_interval: str | None = None
    comp_interval_known: bool | None = None
    comp_source: str | None = None
    remote_type: str = "unknown"
    gold_verdict: str
    gold_score: float
    placeholder: bool = False


def _packaged_goldset(track: str) -> Traversable | None:
    """The placeholder gold set shipped as package data (kestrel/resources/evals), or None."""
    res = resources.files("kestrel").joinpath("resources", "evals", f"goldset.{track}.jsonl")
    return res if res.is_file() else None


def goldset_source(
    track: str, *, gold_dir: Path | str | None = None
) -> tuple[str, Path | Traversable]:
    """Pick the answer key for TRACK. Returns (kind, location); kind is "regenerated" (the
    operator's own labels), "placeholder" (the invented examples in evals_dir) or "packaged"
    (the same examples shipped inside the app). Order: regenerated, placeholder, packaged. The
    packaged fallback applies only when `gold_dir` is not given (tests pass it explicitly).
    Raises GoldSetMissing when none exists."""
    directory = Path(gold_dir) if gold_dir is not None else paths.evals_dir()
    regenerated = directory / f"goldset.{track}.regenerated.jsonl"
    if regenerated.is_file():
        return "regenerated", regenerated
    placeholder = directory / f"goldset.{track}.jsonl"
    if placeholder.is_file():
        return "placeholder", placeholder
    if gold_dir is None:
        packaged = _packaged_goldset(track)
        if packaged is not None:
            return "packaged", packaged
    raise GoldSetMissing(track, placeholder)


def goldset_label(track: str, *, gold_dir: Path | str | None = None) -> str:
    """Plain-words name of the answer key in use: "your labels" or "the shipped examples"."""
    try:
        kind, _ = goldset_source(track, gold_dir=gold_dir)
    except GoldSetMissing:
        return "no answer key"
    return "your labels" if kind == "regenerated" else "the shipped examples"


def load_goldset(track: str, *, gold_dir: Path | str | None = None) -> list[GoldEntry]:
    """Load the gold set for TRACK (one JSON object per line), looking in order for
    goldset.<track>.regenerated.jsonl then goldset.<track>.jsonl in kestrel.paths.evals_dir(), then
    the placeholder copy shipped as package data. `gold_dir` replaces the evals_dir lookup for
    tests (no packaged fallback). Raises GoldSetMissing if none exists -- the caller must catch
    this, never let it crash a bench run -- and GoldSetError on a line that is not valid JSON or
    does not carry the required gold-entry fields."""
    _kind, path = goldset_source(track, gold_dir=gold_dir)

    entries: list[GoldEntry] = []
    with path.open("r", encoding="utf-8") as f:
        for lineno, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError as exc:
                raise GoldSetError(f"{path}:{lineno}: invalid JSON ({exc})") from exc
            try:
                entries.append(GoldEntry.model_validate(data))
            except Exception as exc:  # pydantic.ValidationError, kept generic to avoid a 2nd import
                raise GoldSetError(f"{path}:{lineno}: {exc}") from exc
    return entries


# ============================================================================= variants
@dataclass(frozen=True)
class BenchVariant:
    """One thing being benchmarked for one track: a model at a prompt version. A comparison run is
    a list of variants that differ in EXACTLY one of (model, prompt_version)."""

    track: str
    model: str
    prompt_version: str

    @property
    def label(self) -> str:
        return f"{self.model} [{self.prompt_version}]"


def validate_bench_args(models: Sequence[str], prompt_versions: Sequence[str]) -> None:
    """SPEC.md 8.6: exactly one variable changes per comparison. Multiple models AND multiple
    prompt versions in the same call is rejected with a clear error; either alone (or neither, a
    single-model/default-version smoke run) is fine."""
    if not models:
        raise BenchArgError("--models is required: at least one Ollama model name to benchmark.")
    if len(models) > 1 and len(prompt_versions) > 1:
        raise BenchArgError(
            "Pass multiple --models OR multiple --prompt-version values, never both in the same "
            "run -- exactly one variable must change per comparison (SPEC.md 8.6)."
        )


# Models configured for a tier OTHER than the one bench measures. Benchmarking one of these and
# reporting its number beside a real tier-2 candidate is the exact error AFTERACTION 3.2 records:
# kestrel-tier1 is a fast triage model, and its 70% structured-output rate was read as a tier-1
# "quality signal" when it was really an off-label model on a placeholder gold set.
def model_roles(settings: Settings) -> dict[str, set[str]]:
    """Model name -> every role it serves. One model can serve several (docsel shares
    kestrel-tier2, D-LLM-10), so a plain model -> role map would let the later role win."""
    out: dict[str, set[str]] = {}
    for role, tier in settings.llm.tiers.items():
        if role != "embed" and tier.model:
            out.setdefault(tier.model, set()).add(role)
    return out


def off_tier_models(settings: Settings) -> dict[str, str]:
    """Model name -> a tier role it is configured for, for every model that does NOT serve tier2.

    A model that serves tier2 among other roles is a real tier-2 candidate and is never flagged;
    it is off-tier only if none of its roles is the one being benched."""
    out: dict[str, str] = {}
    for model, roles in model_roles(settings).items():
        if "tier2" not in roles:
            out[model] = sorted(roles)[0]
    return out


@dataclass
class ModelWarning:
    """One reason a model's numbers are not comparable to a real tier-2 candidate."""

    model: str
    kind: str  # "off_tier" | "under_provisioned" | "unknown_context"
    detail: str


def check_model_fitness(
    models: Sequence[str], settings: Settings, *, client: LLMClient | None = None
) -> list[ModelWarning]:
    """Flag models whose bench numbers must NOT be read as comparable (AFTERACTION 3.2).

    Two failure modes, both of which previously produced a number that looked like a result:
      * off-tier: the model is configured for a different role (tier1 triage, docsel, trigger).
        Its prompt budget and its job are different, so a lower structured-output rate says nothing
        about its fitness and nothing about tier 2.
      * under-provisioned: its effective num_ctx is below tier 2's computed budget, so the input is
        silently truncated and the evaluation is quietly wrong (the platform trap in CLAUDE.md).

    Returns warnings rather than raising: the operator may deliberately want to see an off-tier
    number, they just must not be allowed to mistake it for a comparable one. The CLI refuses to
    print a comparison table without surfacing these first.
    """
    warnings: list[ModelWarning] = []
    off_tier = off_tier_models(settings)
    required = None
    try:
        from kestrel.doctor import required_num_ctx

        required = required_num_ctx("tier2", settings)
    except Exception:  # noqa: BLE001 - a missing budget must not block the bench
        required = None

    for model in models:
        role = off_tier.get(model) or off_tier.get(model.split(":")[0])
        if role:
            warnings.append(
                ModelWarning(
                    model,
                    "off_tier",
                    f"configured as the {role} model, not a tier-2 candidate: its numbers are not "
                    f"comparable to a tier-2 model and must not be reported as if they were",
                )
            )
        if client is None or required is None:
            continue
        try:
            effective = client.effective_num_ctx(model)
        except Exception as exc:  # noqa: BLE001 - report, never abort the run
            warnings.append(
                ModelWarning(model, "unknown_context", f"could not read num_ctx: {exc}")
            )
            continue
        if effective is None:
            warnings.append(
                ModelWarning(
                    model,
                    "unknown_context",
                    "no explicit num_ctx: Ollama will apply the model default, which is far below "
                    "what tier 2 sends. Build a derived model with PARAMETER num_ctx (SPEC 8.2)",
                )
            )
        elif effective < required:
            warnings.append(
                ModelWarning(
                    model,
                    "under_provisioned",
                    f"num_ctx {effective} is below tier 2's budget of {required}: long inputs are "
                    f"silently truncated, so the evaluation is wrong rather than merely worse",
                )
            )
    return warnings


def _track_of_version(version: str) -> str:
    """Which track's schema a prompt version belongs to, so --prompt-version can be routed without
    guessing. Raises BenchArgError for an unknown version or one that is not a tier-2 evaluation
    prompt (P2/P2C) -- bench only ever compares evaluation prompts."""
    try:
        spec = load_prompt(version)
    except FileNotFoundError as exc:
        raise BenchArgError(f"unknown --prompt-version '{version}': no such prompt file.") from exc
    cls = spec.model_cls
    if isinstance(cls, type) and issubclass(cls, P2Eval):  # v4's P2EvalV4 too
        return "employment"
    if isinstance(cls, type) and issubclass(cls, P2CEval):
        return "consulting"
    raise BenchArgError(
        f"--prompt-version '{version}' is not a tier-2 evaluation prompt (P2/P2C); bench only "
        "compares evaluate/evaluate_consulting versions."
    )


def build_variants(
    models: Sequence[str],
    prompt_versions: Sequence[str] | None,
    *,
    tracks: Sequence[str] = TRACKS,
) -> dict[str, list[BenchVariant]]:
    """The variants to run, keyed by track. Raises BenchArgError via validate_bench_args /
    _track_of_version on a bad combination -- never silently drops an operator-specified axis."""
    prompt_versions = list(prompt_versions or [])
    validate_bench_args(models, prompt_versions)
    out: dict[str, list[BenchVariant]] = {t: [] for t in tracks}

    # Branch on which axis actually VARIES, not merely on whether a version was given: with 2+
    # models and a single fixed version, the models are the axis and every model must run (the
    # earlier bug chose the version branch on any prompt_versions and dropped models[1:]).
    if len(prompt_versions) > 1:
        # Comparing prompt versions on exactly one model (validated above).
        model = models[0]
        for pv in prompt_versions:
            track = _track_of_version(pv)
            if track in out:
                out[track].append(BenchVariant(track=track, model=model, prompt_version=pv))
    else:
        # Comparing models (0 or 1 explicit version). Apply a single explicit version to its own
        # track; every other track uses its default version. NEVER drop a model.
        explicit = prompt_versions[0] if prompt_versions else None
        explicit_track = _track_of_version(explicit) if explicit else None
        for t in tracks:
            pv = explicit if explicit_track == t else DEFAULT_PROMPT_VERSION.get(t)
            if pv is None:
                continue
            for m in models:
                out[t].append(BenchVariant(track=t, model=m, prompt_version=pv))
    return out


# ============================================================================= synthetic context
def _location_shape(entry: GoldEntry) -> dict[str, Any]:
    """Country, state and city from the gold item's location text, parsed the way ingestion
    parses a posting (`ingest.location.parse_location`), so the location check can uphold or
    reject on a v4 run."""
    from kestrel.ingest.location import parse_location

    country, state, city = parse_location(entry.location or "")
    return {"country": country, "state": state, "city": city}


def _synthetic_opportunity(entry: GoldEntry) -> SimpleNamespace:
    """A bench gold entry rendered into exactly the attributes build_tier2_values reads off a real
    Opportunity row (kestrel.pipeline.context). Never touches the database."""
    return SimpleNamespace(
        track=entry.track,
        opp_type="posting",
        org_name=entry.org,
        title=entry.title,
        location_raw=entry.location or "(unspecified)",
        remote_type=entry.remote_type or "unknown",
        employment_type=None,
        url="(bench harness synthetic entry)",
        description_md=entry.description_md,
        comp_min=entry.comp_min,
        comp_max=entry.comp_max,
        comp_currency=entry.comp_currency,
        comp_currency_known=entry.comp_currency_known,
        comp_interval_known=entry.comp_interval_known,
        comp_source=entry.comp_source,
        **_location_shape(entry),
        # The period's value keeps its old fallback so an older line prints the period it always
        # did; whether the period was stated is never defaulted (`comp_interval_known` above).
        comp_interval=entry.comp_interval or _COMP_INTERVAL.get(entry.track, "year"),
        date_posted=None,
        event_date=None,
        trigger_data=None,
        seen_count=1,
        first_seen_at="unknown",
        last_seen_at="unknown",
        version=1,
        ghost_score=0.0,
    )


def _build_messages(
    spec: PromptSpec, entry: GoldEntry, profile: Any, settings: Settings, digest: str = ""
) -> list[dict]:
    opp = _synthetic_opportunity(entry)
    values = build_tier2_values(
        opp=opp,
        org=None,
        profile=profile,
        source_name="bench-harness",
        max_jd_tokens=settings.pipeline.max_jd_tokens,
        few_shot="",  # no operator labels to draw few-shot examples from for a synthetic gold item
        comp_intel=None,  # no DB comp corpus; the harness never touches the app database
        # The caller reads the operator's resume digest (D-SCORE-25); only v4 places it.
        resume_digest=digest,
    )
    user = render_user(
        spec.user,
        values,
        trigger_event=False,
        posted=True,
        org_signals="(no accumulated signals on this organization yet)",
    )
    return [{"role": "system", "content": spec.system}, {"role": "user", "content": user}]


# ============================================================================= results
@dataclass
class ItemResult:
    index: int
    ok: bool
    first_attempt_valid: bool
    quarantined: bool
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    verdict: str | None
    score: float | None
    gold_verdict: str
    gold_score: float
    verdict_match: bool | None
    abs_score_error: float | None
    error: str | None = None


@dataclass
class VariantReport:
    track: str
    model: str
    prompt_version: str
    n_items: int
    n_parsed: int
    n_quarantined: int
    first_attempt_validity_rate: float
    mean_prompt_tokens: float | None
    mean_completion_tokens: float | None
    mean_latency_ms: float | None
    items_per_minute: float | None
    exact_verdict_agreement_rate: float | None
    mean_absolute_score_error: float | None
    sufficient_for_agreement: bool
    projected_minutes_for_500: float | None
    wall_clock_seconds: float
    items: list[ItemResult] = field(default_factory=list)


@dataclass
class BenchReport:
    variants: list[VariantReport]
    skipped_tracks: dict[str, str] = field(default_factory=dict)


ClientFactory = Callable[[Settings], Any]


def _default_client_factory(settings: Settings) -> LLMClient:
    return LLMClient(settings)


# ============================================================================= per-item run
async def _run_item(
    client: Any, spec: PromptSpec, entry: GoldEntry, profile: Any, *, index: int,
    digest: str = "", redaction: Any = None, plan: Any, app_post: bool = False,
) -> ItemResult:
    messages = _build_messages(spec, entry, profile, client.settings, digest)
    # Confidential mode, as Tier 2 applies it: the employer's names become codes for the send
    # and come back in the reply (D-PRIV-1, D-SCORE-30). `plan` is this client's send plan
    # (_run_variant); it codes and seals the send, with the caller's own map (`redaction`) only
    # where the plan has none.
    messages, seal = plan.seal(messages, also=redaction)
    result = await run_prompt(client, spec, messages, seal=seal)  # never raises

    verdict = score = None
    verdict_match = abs_err = None
    if result.ok and result.value is not None:
        value = result.value
        dim_fields = type(value.dimensions).model_fields
        dim_scores = {
            name: getattr(value.dimensions, name).score for name in dim_fields
        }
        blockers = [{"kind": b.kind, "detail": b.detail} for b in value.blockers]
        work_auth = getattr(value, "work_auth_signal", None)
        requires_sponsorship = bool(getattr(profile, "requires_sponsorship", False))
        post = scoring.post_process(
            track=entry.track,
            dimension_scores=dim_scores,
            holistic=value.holistic,
            model_verdict=value.verdict,
            blockers=blockers,
            legitimacy_status=value.legitimacy.status,
            work_auth_signal=work_auth,
            requires_sponsorship=requires_sponsorship,
            settings=client.settings,
            opp=_synthetic_opportunity(entry),
            profile=profile,
            # The blocker and legitimacy checks belong to v4 and v5 runs (v5 renders a role with
            # pay Kestrel cannot compare without the floor, and the check still refuses a pay
            # blocker there, D-SCORE-921); a v3 run post-processes as before #208. The model
            # check (`app_post`) post-processes as the app does, which always checks (D-SCORE-924).
            check=app_post or spec.version.rsplit("/", 1)[-1] in ("v4", "v5"),
            legitimacy=value.model_dump().get("legitimacy"),
        )
        verdict = post.verdict
        score = post.displayed_score
        verdict_match = verdict == entry.gold_verdict
        abs_err = abs(score - entry.gold_score)

    return ItemResult(
        index=index,
        ok=result.ok,
        first_attempt_valid=result.ok and not result.repaired,
        quarantined=result.quarantined,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        latency_ms=result.latency_ms,
        verdict=verdict,
        score=score,
        gold_verdict=entry.gold_verdict,
        gold_score=entry.gold_score,
        verdict_match=verdict_match,
        abs_score_error=abs_err,
        error=result.error,
    )


def _mean(values: list[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def _summarize(
    variant: BenchVariant, items: list[ItemResult], wall_seconds: float
) -> VariantReport:
    n = len(items)
    n_first_valid = sum(1 for it in items if it.first_attempt_valid)
    n_quarantined = sum(1 for it in items if it.quarantined)
    parsed = [it for it in items if it.verdict is not None]
    n_parsed = len(parsed)
    matches = sum(1 for it in parsed if it.verdict_match)
    errs = [it.abs_score_error for it in parsed if it.abs_score_error is not None]

    items_per_minute = (n / (wall_seconds / 60.0)) if wall_seconds > 0 and n else None
    return VariantReport(
        track=variant.track,
        model=variant.model,
        prompt_version=variant.prompt_version,
        n_items=n,
        n_parsed=n_parsed,
        n_quarantined=n_quarantined,
        first_attempt_validity_rate=(n_first_valid / n) if n else 0.0,
        mean_prompt_tokens=_mean([float(it.prompt_tokens) for it in items]),
        mean_completion_tokens=_mean([float(it.completion_tokens) for it in items]),
        mean_latency_ms=_mean([float(it.latency_ms) for it in items]),
        items_per_minute=items_per_minute,
        exact_verdict_agreement_rate=(matches / n_parsed) if n_parsed else None,
        mean_absolute_score_error=_mean(errs) if errs else None,
        sufficient_for_agreement=(n_parsed >= _MIN_SAMPLE),
        projected_minutes_for_500=(_PROJECTED_N / items_per_minute) if items_per_minute else None,
        wall_clock_seconds=wall_seconds,
        items=items,
    )


async def _run_variant(
    make_client: ClientFactory,
    base_settings: Settings,
    variant: BenchVariant,
    entries: list[GoldEntry],
    profile: Any,
    concurrency: int,
    digest: str = "",
    redaction: Any = None,
    sm: Any = None,
    app_post: bool = False,
) -> VariantReport:
    settings_v = base_settings.model_copy(deep=True)
    settings_v.llm.tiers["tier2"] = settings_v.llm.tiers["tier2"].model_copy(
        update={"model": variant.model}
    )
    client = make_client(settings_v)
    spec = load_prompt(variant.prompt_version)
    # What hides the current employer is decided from THIS client, the one that sends (issue
    # #218, D-PRIV-800), never from a plan the caller made on other settings. A caller's own map
    # (`redaction`) can only add hiding where the client's plan has none.
    from kestrel.pipeline._shared import plan_client_send

    plan = await plan_client_send(client, spec.tier, sm=sm)
    if plan.refuse:
        raise BenchArgError(f"{plan.refuse}. Nothing was sent.")
    redaction = plan.mapping or redaction
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def _bounded(i: int, entry: GoldEntry) -> ItemResult:
        async with semaphore:
            return await _run_item(client, spec, entry, profile, index=i, digest=digest,
                                   redaction=redaction, plan=plan, app_post=app_post)

    t0 = time.perf_counter()
    items = list(await asyncio.gather(*(_bounded(i, e) for i, e in enumerate(entries))))
    wall = time.perf_counter() - t0
    return _summarize(variant, items, wall)


# ============================================================================= orchestration
async def run_bench(
    *,
    settings: Settings,
    models: Sequence[str],
    prompt_versions: Sequence[str] | None = None,
    tracks: Sequence[str] = TRACKS,
    gold_dir: Path | str | None = None,
    make_client: ClientFactory = _default_client_factory,
    resume_digests: dict[str, str] | None = None,
    redaction: Any = None,
    sm: Any = None,
    app_post: bool = False,
) -> BenchReport:
    """Run every (model, gold entry) pair for every requested track and report per-variant metrics
    (SPEC.md 8.6). Raises BenchArgError for a bad --models/--prompt-version combination (a config
    problem, surfaced before any model is called); a missing gold set for one track is recorded in
    `BenchReport.skipped_tracks` and the run continues with whatever tracks DO have a gold set.
    `resume_digests` (track to RESUME_DIGEST block, read by the caller) reaches v4 prompts only.
    `app_post` post-processes every version as the app does (the model check, D-SCORE-924).
    """
    variants_by_track = build_variants(models, prompt_versions, tracks=tracks)

    reports: list[VariantReport] = []
    skipped: dict[str, str] = {}
    for track in tracks:
        variants = variants_by_track.get(track, [])
        if not variants:
            continue
        try:
            entries = load_goldset(track, gold_dir=gold_dir)
        except GoldSetMissing as exc:
            skipped[track] = str(exc)
            continue
        if not entries:
            skipped[track] = f"gold set for '{track}' is empty."
            continue

        profile = load_profile(track)
        # A local candidate does not take the online step's count (D-LLM-39403).
        run = settings.model_copy(deep=True)
        apply_profile_concurrency(run)
        concurrency = run.concurrency.tier2
        for variant in variants:
            reports.append(
                await _run_variant(make_client, settings, variant, entries, profile, concurrency,
                                   (resume_digests or {}).get(track, ""), redaction, sm,
                                   app_post)
            )
    return BenchReport(variants=reports, skipped_tracks=skipped)


# ============================================================================= reporting
def _fmt_pct(x: float | None) -> str:
    return f"{x * 100:.0f}%" if x is not None else "n/a"


def _fmt_num(x: float | None, digits: int = 0) -> str:
    return f"{x:.{digits}f}" if x is not None else "n/a"


def render_table(reports: list[VariantReport]) -> str:
    """The comparison table (SPEC.md 8.6): one row per (track, model, prompt_version). Sample
    sizes under five are always labeled insufficient, never presented as a solid comparison
    (hard rule 6)."""
    if not reports:
        return "(no bench variants ran)"

    headers = [
        "track", "model", "prompt", "n", "valid%", "tok_in", "tok_out", "latency_ms",
        "items/min", "agree%", "MAE", "proj_500(min)",
    ]
    rows: list[list[str]] = []
    for r in reports:
        agree = _fmt_pct(r.exact_verdict_agreement_rate) if r.sufficient_for_agreement else (
            f"insufficient (n={r.n_parsed})"
        )
        mae = (
            _fmt_num(r.mean_absolute_score_error, 2)
            if r.sufficient_for_agreement
            else "insufficient"
        )
        rows.append([
            r.track, r.model, r.prompt_version, str(r.n_items),
            _fmt_pct(r.first_attempt_validity_rate),
            _fmt_num(r.mean_prompt_tokens), _fmt_num(r.mean_completion_tokens),
            _fmt_num(r.mean_latency_ms), _fmt_num(r.items_per_minute, 1),
            agree, mae, _fmt_num(r.projected_minutes_for_500, 1),
        ])

    widths = [max(len(h), *(len(row[i]) for row in rows)) for i, h in enumerate(headers)]
    lines = [
        "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)),
        "  ".join("-" * w for w in widths),
    ]
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return "\n".join(lines)


# ============================================================================ online consent
def online_bench_refusal(settings: Settings, *, allow: str | None, interactive: bool,
                         confirm: Callable[[str], bool], show: Callable[[str], object],
                         prompt_versions: Sequence[str] = ()) -> str | None:
    """Why `kestrel bench` must not run, or None (D-SCORE-30). A local tier 2 needs nothing. An
    online one is the app's rule in the terminal: the operator is shown exactly what goes to which
    service and confirms this run; without a terminal to ask in, only `--allow-online <service>`
    naming that same service lets it run, and the same disclosure is still shown (through `show`)
    and logged before anything is sent (round 5). The answer is never remembered."""
    from kestrel.llm import providers as prov
    from kestrel.llm.consent import tier_goes_online
    from kestrel.llm.service_name import service_name

    if not tier_goes_online(settings, "tier2"):
        return None
    tcfg = settings.llm.tiers.get("tier2")
    backend = settings.llm.backends.get(tcfg.backend) if tcfg is not None else None
    name = service = service_name(getattr(backend, "base_url", None)) or "the online service"
    # A service of the person's own by the name they gave it, with its exact address in the text:
    # two of them may share a host (D-UI-37601).
    if tcfg is not None and backend is not None and tcfg.backend not in prov.PRESETS:
        own = prov.presets(settings).get(tcfg.backend)
        if own is not None:
            name, service = own["label"], f"{own['label']} ({backend.base_url})"
    flag = f'--allow-online "{name}"' if " " in name else f"--allow-online {name}"
    # What this run sends, from the prompt versions it actually runs (never the app setting):
    # a v4 run sends resume lines even while the app scores with v3 (D-SCORE-30, round 4).
    from kestrel.config import sends_resume_lines

    resume = any(sends_resume_lines(v) for v in prompt_versions)
    hm = settings.llm.hosted_mode.model_copy(update={"resume_lines": resume})
    sends = hm.disclosure_terms()["sends"]["tier2"]
    what = (f"kestrel bench sends each gold posting, once per model and prompt version, to "
            f"{service}, with {sends}.")
    if allow is not None:
        if allow.strip().lower() != name.lower():
            return (f"--allow-online names {allow!r}, but tier 2 sends to {service}. "
                    "Nothing was sent.")
        # Named on the command line, so nobody is asked; the person still sees, and the log
        # still records, exactly what goes where before the first send (round 5).
        notice = f"Sending ({flag}): {what}"
        show(notice)
        log.info("bench_online_disclosure", service=name, resume_lines=resume,
                 disclosure=notice)
        return None
    text = f"{what} Send it?"
    if not interactive:
        return (f"Tier 2 is online ({service}). Run kestrel bench in a terminal to confirm, or "
                f"pass {flag}. Nothing was sent.")
    if not confirm(text):
        return "Not confirmed. Nothing was sent."
    log.info("bench_online_disclosure", service=name, resume_lines=resume,
             disclosure=text, confirmed=True)
    return None
