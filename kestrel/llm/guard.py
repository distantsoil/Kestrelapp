"""Structured-output-or-failure (SPEC.md 0.4 / hard rule 3). Strip thinking spans unconditionally,
parse, validate against the prompt's pydantic model; on failure make ONE repair call at
temperature 0 quoting the error; on a second failure QUARANTINE with the full prompt and raw
response and return a typed failure. Never raise past the caller, and never regex-parse the model's
response for data (json.loads only; brace-extraction is a defensive locate, not field parsing)."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel, ValidationError

from kestrel.errors import SendStop, classify_model_failure
from kestrel.llm import engine_cycle
from kestrel.llm.chatgpt_plan import PlanAuthenticationError
from kestrel.llm.client import (
    LLMClient,
    ModelDeclined,
    OnlineSendHeld,
    _never_left,
    json_schema_for,
    strip_think_text,
)
from kestrel.llm.credit import OutOfCredit
from kestrel.llm.docselect import build_doc_select_schema, validate_doc_selection
from kestrel.llm.failure_kind import REPEATED, UNREADABLE, KindedReason, declined_kind
from kestrel.llm.schemas import P3DocSelect
from kestrel.llm.seal import Seal, SealRefused

if TYPE_CHECKING:
    from kestrel.llm.consent import EscalationApproval

log = structlog.get_logger()

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

QuarantineHook = Callable[[list[dict], str, str, str], Awaitable[None]]

# How much of a looping first reply the repair call quotes back (D-LLM-2).
REPAIR_ECHO_CHARS = 600

REPAIR_INSTRUCTION = (
    "Your previous response was not valid and could not be used.\n"
    "Error: {error}\n"
    "Return ONLY a single corrected JSON object. No prose, no markdown fences, no explanation."
)

# Added to the repair after a looping reply (D-LLM-5): name the field and value that looped, and
# give the model a hard stop. P2/P2C replies looped inside legitimacy.signals, so evaluation
# prompts get the legitimacy limit spelled out.
LOOP_REPAIR_RULE = (
    "Your previous reply looped: it repeated \"{value}\" in `{field}` {count} times."
)
LOOP_REPAIR_STOP_EVAL = (
    "List each flag at most once; at most 3 legitimacy flags; stop after the closing brace."
)
LOOP_REPAIR_STOP = "List each value at most once; stop after the closing brace."


@dataclass
class GuardResult:
    ok: bool
    value: BaseModel | None = None
    raw: str = ""
    repaired: bool = False
    quarantined: bool = False
    error: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    # Provider-reported USD cost summed across attempts, None when no attempt reported one.
    cost_usd: float | None = None
    # Did the payload reach the provider? True for every HTTP error and for a timeout while
    # waiting for a reply; False only for a failure to establish the connection at all. A caller
    # that must not re-send (Tier 3's one-egress reservation) reads THIS, never the
    # `request error:` text, which is written for both (review). Defaults True: an unknown
    # outcome is treated as "it went out", because a duplicate egress cannot be undone.
    egressed: bool = True
    # The provider said the key has no credit left (D-LLM-8). Not a quarantine (there is no model
    # output to keep) and not a request error to retry: `error` is the authored sentence.
    out_of_credit: bool = False
    # The call could not reach the local engine (typed EngineUnreachable, llm.engine_cycle): the
    # task waits for it instead of spending a try (D-WORKER-6 amended, round 11).
    engine_unreachable: bool = False
    # A hosted send that Kestrel refused to make before anything left the computer (Hosted mode
    # turned off, or confidential mode with no employer chosen). `error` is the reason; there is
    # no model reply, and the Quarantine row it leaves holds the prompt that was not sent.
    refused: bool = False
    # The seal's last look stopped this send (a privacy change after the plan): which change and
    # whether an earlier request of the call had gone (kestrel.errors.SendStop). Pages read this,
    # or its exact stored line, never words inside `error` (D-UI-993 amendment 5).
    stop: SendStop | None = None


def length_retry_budget(client: Any, tier: str, exc: Any) -> int | None:
    """The output budget for the one retry of a reply cut off at its cap (D-LLM-7): twice what
    the cut-off request carried, capped at the model's context window minus the input it was
    billed for when the provider's model list gave one (hosted_model_caps). None when the request
    did not say what it carried, when no larger budget fits, or when the backend is local (its
    num_ctx is sized per tier, SPEC 8.2, and a larger output could truncate the prompt silently):
    the caller quarantines."""
    sent = getattr(exc, "sent_max_tokens", None)
    if not sent or not getattr(exc, "external", False):
        return None
    want = int(sent) * 2
    try:
        tcfg = client.settings.llm.tiers[tier]
        caps = client.settings.llm.hosted_model_caps.get(tcfg.model)
    except (AttributeError, KeyError):
        caps = None
    window = getattr(caps, "context_length", None)
    if window:
        want = min(want, int(window) - int(getattr(exc, "prompt_tokens", 0) or 0))
    return want if want > int(sent) else None


def _add_cost(total: float | None, part: float | None) -> float | None:
    if part is None:
        return total
    return (total or 0.0) + part


def strip_think(text: str) -> str:
    return strip_think_text(text)


def extract_json(content: str, *, lenient: bool = True) -> str:
    """Strip thinking spans and markdown fences. With `lenient`, if there is stray prose around
    the object, take the outermost braces: a defensive locate, not field parsing, allowed only
    where the request had no response_format to hold the model to JSON (prompt-only mode) and on
    the repair attempt. Strict (json_schema and json_object modes), the reply must be the object
    and nothing else, so "Sure! {...}" is a failed attempt, never an answer (hard rule 3)."""
    text = strip_think(content).strip()
    text = _FENCE_RE.sub("", text).strip()
    if not lenient or (text.startswith("{") and text.endswith("}")):
        return text
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        return text[start : end + 1]
    return text


# A reply in which one JSON string value occurs more than this many times IN ONE ARRAY is a
# generation loop (D-LLM-2: a free model wrote "comp_unstated" dozens of times until max_tokens).
# No shipped schema legitimately repeats one value this often within an array: the longest enum
# lists are capped at 12. Values in different arrays (the same tag on 21 resume variants) or in
# object fields are never pooled.
DEGENERATE_REPEAT_LIMIT = 20
# Prompts whose replies are long and legitimately repetitive (P7 resume import: many variants,
# skill lists) get a higher bar, so a long honest reply is never called a loop.
_LOOP_LIMITS: tuple[tuple[str, int], ...] = (("resume_", 60),)


def loop_limit_for(schema_name: str | None) -> int:
    """The repeat threshold for one prompt's reply (its schema name, e.g. "resume_role.v1")."""
    name = schema_name or ""
    for prefix, limit in _LOOP_LIMITS:
        if name.startswith(prefix):
            return limit
    return DEGENERATE_REPEAT_LIMIT


def _scan_arrays(text: str) -> tuple[dict[tuple[int, str], int], dict[int, str]]:
    """(array id, value) -> occurrences, for every COMPLETE JSON string literal that is directly
    an element of an array, plus each array's dotted field path ("legitimacy.signals"). A
    structural scan for the loop check only, never a parse of the reply's data (that comes from
    json.loads and pydantic). Tolerates a reply cut at the cap: an unterminated trailing literal
    is skipped, unclosed containers are simply left open."""
    counts: dict[tuple[int, str], int] = {}
    paths: dict[int, str] = {}
    stack: list[tuple[int, str]] = []  # (array id or -1 for an object, dotted path)
    next_id = 0
    pending_key: str | None = None  # the last object key read, awaiting its value
    i, n = 0, len(text)

    def child_path() -> str:
        parent = stack[-1][1] if stack else ""
        if stack and stack[-1][0] == -1 and pending_key is not None:
            return f"{parent}.{pending_key}" if parent else pending_key
        return parent

    while i < n:
        c = text[i]
        if c == "[":
            path = child_path()
            paths[next_id] = path
            stack.append((next_id, path))
            next_id += 1
            pending_key = None
        elif c == "{":
            stack.append((-1, child_path()))
            pending_key = None
        elif c in "]}":
            if stack:
                stack.pop()
            pending_key = None
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                break
            literal = text[i + 1 : j]
            if stack and stack[-1][0] >= 0:
                if len(literal) <= 200:
                    key = (stack[-1][0], literal)
                    counts[key] = counts.get(key, 0) + 1
            elif stack and stack[-1][0] == -1:
                k = j + 1
                while k < n and text[k] in " \t\r\n":
                    k += 1
                if k < n and text[k] == ":":
                    pending_key = literal
            i = j
        i += 1
    return counts, paths


@dataclass
class LoopSite:
    """Where a generation loop happened: the array's dotted field path, the value, the count."""

    field: str
    value: str
    count: int


def loop_site(text: str, limit: int = DEGENERATE_REPEAT_LIMIT) -> LoopSite | None:
    """The field and value of a generation loop in `text`, or None (see degenerate_repeat)."""
    if not text or text.count('"') <= 2 * limit:
        return None
    counts, paths = _scan_arrays(strip_think(text))
    if not counts:
        return None
    (array_id, value), n = max(counts.items(), key=lambda kv: kv[1])
    if n <= limit:
        return None
    shown = value if len(value) <= 60 else value[:57] + "..."
    return LoopSite(field=paths.get(array_id) or "an array", value=shown, count=n)


def degenerate_repeat(text: str, limit: int = DEGENERATE_REPEAT_LIMIT) -> str | None:
    """Why `text` is a generation loop, or None: one string value repeated more than `limit`
    times within one array. The guard treats such a reply as a failed attempt (one repair, then
    quarantine with the raw reply kept), never as an answer and never by waiting it out (hard
    rule 3)."""
    site = loop_site(text, limit)
    if site is None:
        return None
    return (
        f'the reply repeated "{site.value}" {site.count} times (a generation loop); '
        "list each value once"
    )


def loop_repair_text(site: LoopSite | None, schema_name: str | None) -> str:
    """The loop-resistant lines of the repair message (D-LLM-5)."""
    stop = (
        LOOP_REPAIR_STOP_EVAL if (schema_name or "").startswith("evaluate") else LOOP_REPAIR_STOP
    )
    if site is None:
        return stop
    rule = LOOP_REPAIR_RULE.format(value=site.value, field=site.field, count=site.count)
    return f"{rule} {stop}"


def _kept_raw(res: Any) -> str:
    """The reply as a quarantine row keeps it: the provider's own content as JSON when it was not
    text (the text to parse is then empty), else the text (D-LLM-990 amendment 1)."""
    return getattr(res, "raw_content", "") or res.content


def parse_and_validate(
    content: str, model_cls: type[BaseModel], *, lenient: bool = True
) -> tuple[BaseModel | None, str | None]:
    try:
        data = json.loads(extract_json(content, lenient=lenient))
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        hint = "" if lenient else " (the reply must be the JSON object alone, no prose)"
        return None, f"invalid JSON{hint}: {exc}"
    try:
        return model_cls.model_validate(data), None
    except ValidationError as exc:
        return None, ValidationReason(exc)


class ValidationReason(str):
    """A schema failure, in two wordings chosen together (KF-038). The string itself is the
    record kept on this computer (the quarantine row, the log): pydantic's full text, which
    names the value that failed. `for_model` is the only wording a repair may quote back
    (issue #218, KF-071, D-PRIV-804)."""

    for_model: str
    field_path: str

    def __new__(cls, exc: ValidationError) -> ValidationReason:
        self = super().__new__(cls, f"schema validation failed: {exc}")
        self.for_model = validation_reason(exc)
        self.field_path = _field_path(exc)
        return self


def _field_path(exc: ValidationError) -> str:
    """Where the first failure sits, as dotted names and indexes (`roles.2.bullets`), for the
    diagnostics line. Location only, never the value; a key the reply chose is still in it, so
    the diagnostics table (`ui_events`) keeps only the schema's own names and shows the rest as
    `other`."""
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    return ".".join(str(p) for p in errors[0].get("loc", ())) if errors else ""


def reason_for_model(err: object) -> str:
    """What the repair tells the model about a failed attempt. A schema failure gives its safe
    wording; a schema failure that lost it on the way (a plain string) is never quoted: it
    becomes the bare fact. Every other reason is the guard's own sentence."""
    safe = getattr(err, "for_model", None)
    if safe is not None:
        return safe
    text = str(err)
    return "schema validation failed" if "input_value=" in text else text


def validation_reason(exc: ValidationError) -> str:
    """A validation failure as it may be quoted back to the model in the repair: the field and
    the kind of problem, never the reply's own value. pydantic's text quotes the input
    (`input_value='...'`), and by then the stand-in codes are restored, so quoting it sent the
    current employer by name in the repair (issue #218, KF-071, D-PRIV-804). Built from our own
    fields (D-SEC-20): the location and pydantic's error type, a fixed vocabulary.

    Nothing here is ever cut (KF-076, D-PRIV-810). A field path can hold a key the reply chose,
    with a restored name in it, and this text is coded only afterwards (`outgoing`): a cut that
    falls inside a name leaves a piece the coding no longer reads as that name. So each part
    goes whole or not at all (`_whole`)."""
    parts: list[str] = []
    for err in exc.errors(include_input=False, include_context=False, include_url=False)[:12]:
        where = ".".join(
            "[]" if isinstance(p, int) else _whole(str(p), _PATH_PART_MAX, "(a long key)")
            for p in err.get("loc", ())
        )
        kind = err.get("type", "")
        problem = _PROBLEM.get(kind, "not valid")
        if kind in _OUR_OWN:
            # A rule one of our own validators wrote (a length limit, an index that is not in
            # the list): its sentence is ours, and it tells the model what to fix. Whatever of
            # the reply it repeats is coded with the rest of the repair (`outgoing`).
            ours = str(err.get("msg") or problem).removeprefix("Value error, ")
            problem = _whole(ours, _OWN_SENTENCE_MAX, problem)
        parts.append(f"`{where or 'reply'}`: {problem}")
    more = exc.error_count() - len(parts)
    tail = f"; and {more} more" if more > 0 else ""
    return f"schema validation failed: {'; '.join(parts)}{tail}"


# The longest path part, and the longest sentence of our own, a repair quotes.
_PATH_PART_MAX = 60
_OWN_SENTENCE_MAX = 300


def _whole(text: str, limit: int, instead: str) -> str:
    """`text` when it fits in `limit`, else `instead`: never a cut of it. The one place the
    repair's wording is bounded (KF-076, D-PRIV-810): text that may hold a restored name is
    coded after this, and only a whole name is coded."""
    return text if len(text) <= limit else instead


# Errors raised by validators written in this codebase, whose message is our own sentence.
_OUR_OWN = frozenset({"value_error", "assertion_error"})
# pydantic error type -> what to tell the model. Anything else reads "not valid".
_PROBLEM = {
    "missing": "required field missing",
    "extra_forbidden": "field not allowed",
    "string_type": "must be a string",
    "int_type": "must be a whole number",
    "int_parsing": "must be a whole number",
    "int_from_float": "must be a whole number",
    "float_type": "must be a number",
    "float_parsing": "must be a number",
    "bool_type": "must be true or false",
    "bool_parsing": "must be true or false",
    "list_type": "must be a list",
    "dict_type": "must be an object",
    "model_type": "must be an object",
    "model_attributes_type": "must be an object",
    "enum": "must be one of the allowed values in the schema",
    "literal_error": "must be one of the allowed values in the schema",
    "none_required": "must be null",
    "string_too_short": "too short",
    "string_too_long": "too long",
    "too_short": "too few items",
    "too_long": "too many items",
    "greater_than": "number too small",
    "greater_than_equal": "number too small",
    "less_than": "number too large",
    "less_than_equal": "number too large",
    "string_pattern_mismatch": "not in the required format",
    "value_error": "not valid",
}


async def run_guarded(
    client: LLMClient,
    *,
    tier: str,
    messages: list[dict],
    model_cls: type[BaseModel],
    schema: dict[str, Any] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    schema_name: str = "response",
    on_quarantine: QuarantineHook | None = None,
    reasoning_hint: str | None = None,
    repair_max_tokens: int | None = None,
    reply_filter: Any = None,
    approval: EscalationApproval | None = None,
    seal: Seal | None = None,
) -> GuardResult:
    """One call, strip+parse+validate; one repair at temperature 0; then quarantine. Returns a
    typed GuardResult and never raises past this function. `approval` (an EscalationApproval,
    made only by pipeline/tier3.transmit_escalation) is threaded to the client on the first
    attempt and the repair, so a confirmed Tier 3 escalation may reach an external backend (hard
    rule 1). The keyword `approval` is passed only when given, so a client that never escalates
    keeps its signature. The other opt-in, Hosted mode, is checked inside the client against
    settings.llm.hosted_mode, and the handlers redact the confidential employer before calling
    here (pipeline._shared).

    The repair after a degenerate (looping) or reasoning-exhausted attempt always runs with
    reasoning off (D-LLM-5). After a loop it also names the looping field and value, asks for
    each flag once, runs at `repair_max_tokens` (the prompt's budget sized to its schema) so a
    second loop fails fast, and is marked as a repair so the client may add a loop penalty the
    model lists (client._apply_openrouter_options).

    `reply_filter` (kestrel.privacy.CodeBook, D-PRIV-1): the send carried this call's random
    stand-in codes. Each reply has exactly those codes restored before it is parsed; a reply that
    still carries a code, or any five-character piece of one, is a failed attempt like invalid
    JSON (one repair, then quarantine with the raw reply), so coded text is never accepted.

    `seal` (kestrel/llm/seal.py, #230 step 7): the send plan's seal for `messages`. Every call
    into the guard from kestrel/ passes it. A refused plan's seal, or one that does not cover
    `messages`, returns a refusal before the client is called; each request made here (the first
    attempt, a retry, the repair) is covered again by the seal, which the door checks against
    what is sent. As its last step before each request, the first included, the door has the plan
    read Confidential mode again, and a changed decision sends nothing (issue #295, D-ARCH-18). Its
    code book is the reply filter; `reply_filter` is the old name for a caller with no seal."""
    if seal is not None:
        reply_filter = seal.book

    def check(content: str, lenient: bool) -> tuple[BaseModel | None, str | None]:
        if reply_filter is None:
            return parse_and_validate(content, model_cls, lenient=lenient)
        restored, ferr = reply_filter.restore_raw(content)
        if ferr is not None:
            return None, ferr
        value, perr = parse_and_validate(restored, model_cls, lenient=lenient)
        if value is None:
            return None, perr
        try:
            return reply_filter.finish(value)
        except ValidationError as exc:
            return None, ValidationReason(exc)

    def outgoing(msgs: list[dict]) -> list[dict]:
        """EVERY message this function sends goes through here (issue #218, KF-071, D-PRIV-804):
        the first attempt, the retry after a cut-off reply and the repair. The caller's messages
        arrive coded already, so this changes nothing in them; what the guard adds itself (the
        quoted reply, the error, the loop rule) is coded here, so a repair can never carry a
        name the first send hid."""
        if seal is not None:
            # The same coding, by the plan's book, and a new seal for exactly what goes.
            return seal.cover(msgs)
        encode = getattr(reply_filter, "encode_messages", None)
        return encode(msgs) if encode is not None else msgs

    if model_cls is P3DocSelect and schema is None:
        # Guardrail (hard rule 2): P3's permissive model has no per-slot enums, so the default
        # json_schema_for(P3DocSelect) would NOT make a hallucinated variant key impossible and
        # would not be caught. Use run_doc_select, which builds the dynamic enum schema AND
        # validates against the catalog. Refuse the unsafe default rather than silently allow it.
        raise ValueError(
            "P3 doc-select must go through run_doc_select (dynamic schema + catalog "
            "validation), not run_guarded with the default schema."
        )
    if seal is not None:
        stop = seal.problem(messages)
        if stop is not None:
            # The plan refused this send, or these are not the messages it sealed: nothing is
            # handed to the client, in the plan's own words.
            log.warning("llm_request_refused", reason="seal")
            return GuardResult(ok=False, error=stop, egressed=False, refused=True)
    if schema is None:
        schema = json_schema_for(model_cls)
    encode_json = getattr(reply_filter, "encode_json", None)
    if encode_json is not None and (seal is None or seal.codes_schema):
        # The per-call schema is sent too: an enum value or key that carries a listed name (a
        # slot key, a title) goes coded like the message, and the reply's codes are restored
        # before validation (D-PRIV-804). Already-coded schemas (doc select) are unchanged.
        schema = encode_json(schema, keys=True)

    prompt_tokens = completion_tokens = latency = 0
    cost: float | None = None
    # JSON inside prose is accepted only where nothing held the model to JSON (prompt-only
    # mode); with a json_schema or json_object request a reply that is not the bare object is a
    # failed attempt. The repair attempt is always lenient.
    mode_of = getattr(client, "json_mode_for", None)
    first_lenient = mode_of is not None and mode_of(tier) == "prompt"
    loop_limit = loop_limit_for(schema_name)
    first_loop = False

    def spend(exc_or_res: Any) -> None:
        nonlocal prompt_tokens, completion_tokens, latency, cost
        prompt_tokens += getattr(exc_or_res, "prompt_tokens", 0) or 0
        completion_tokens += getattr(exc_or_res, "completion_tokens", 0) or 0
        latency += getattr(exc_or_res, "latency_ms", 0) or 0
        cost = _add_cost(cost, getattr(exc_or_res, "cost_usd", None))

    # --- attempt 1, plus one re-ask with reasoning off (D-IMPORT-4) --------------------------
    hint = reasoning_hint
    if hint is None:
        # Hosted Tier 1 on a reasoning model: triage is a short classification, so its first
        # attempt runs with reasoning off (D-LLM-5, hosted.tier1_reasoning_off).
        default_of = getattr(client, "default_reasoning_hint", None)
        hint = default_of(tier, prompt=schema_name) if default_of is not None else None
    exhausted = False
    # The one retry of a reply cut off at its cap, with a larger budget (D-LLM-7). Separate from
    # the schema repair below: it neither uses nor is counted against that attempt.
    length_retried = False
    eff_max_tokens = max_tokens
    first_content: str | None = None
    err: str | None = None
    while True:
        first_kw: dict[str, Any] = {}
        if approval is not None:
            first_kw["approval"] = approval
        if hint:
            first_kw["reasoning_hint"] = hint
        try:
            res = await client.complete(
                tier=tier,
                messages=outgoing(messages),
                schema=schema,
                temperature=temperature,
                max_tokens=eff_max_tokens,
                schema_name=schema_name,
                **first_kw,
            )
        except ModelDeclined as exc:
            spend(exc)  # accepted and billed: it belongs in the transmission record
            if exc.degenerate:
                # A generation loop that ran to the cap (D-LLM-2) is a failed attempt like any
                # unusable reply: it gets the one repair below, then quarantine.
                log.info("degenerate_reply", tier=tier, attempt=1)
                first_content, err = exc.content, exc.reason
                first_loop = True
                break
            # A reasoning model that spent the whole cap thinking wrote no answer at all. That
            # is the one declined reply a different request can fix: once, with reasoning off,
            # when that would change the request (a hosted provider that takes the switch and no
            # operator-set effort). Anything else quarantines at once with the reason and the
            # raw response: a repair would be declined the same way (hard rules 3 and 4).
            applies = getattr(client, "reasoning_hint_applies", None)
            if (exc.reasoning_exhausted and hint != "none" and applies is not None
                    and applies(tier)):
                log.info("reasoning_exhausted_retry", tier=tier, previous_hint=hint)
                hint = "none"
                exhausted = True
                continue
            reason = exc.reason
            if getattr(exc, "truncated", False):
                # A reply cut at its cap: ask once more with a larger budget when one fits.
                if not length_retried:
                    bigger = length_retry_budget(client, tier, exc)
                    if bigger is not None:
                        log.info("length_retry", tier=tier, sent=exc.sent_max_tokens,
                                 retry=bigger)
                        length_retried = True
                        eff_max_tokens = bigger
                        continue
                    reason += ". No larger output budget fits this model's context window"
                else:
                    reason += ". It was already retried once with a larger output budget"
            if on_quarantine is not None:
                model = client.settings.llm.tiers[tier].model
                await on_quarantine(
                    messages, exc.raw, KindedReason(reason, declined_kind(exc)), model
                )
            return GuardResult(
                ok=False, raw=exc.raw, quarantined=True, error=reason,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                latency_ms=latency, cost_usd=cost,
            )
        except OutOfCredit as exc:
            # Nothing to repair, re-ask or retry larger: the next request would be refused the
            # same way. Neither a schema failure nor a transient error (D-LLM-8).
            return GuardResult(
                ok=False, error=str(exc), out_of_credit=True,
                egressed=exhausted or exc.sent,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                latency_ms=latency, cost_usd=cost,
            )
        except PlanAuthenticationError as exc:
            return GuardResult(
                ok=False, error=str(exc), egressed=True,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                latency_ms=latency, cost_usd=cost,
            )
        except Exception as exc:  # request/transport error: not a quarantine, the caller can retry
            if isinstance(exc, SealRefused):
                # The door refused a request its seal does not cover: nothing left on this
                # attempt, and the refusal reads as the send plan's, never a failed connection.
                # A retry of a cut-off reply is refused after its first request went out
                # (Confidential mode turned on meanwhile, issue #295), as the re-ask is; a
                # first request refused this way never left.
                log.warning("llm_request_refused", reason="seal", why=exc.why)
                return GuardResult(
                    ok=False, error=exc.stored(exhausted or length_retried),
                    egressed=exhausted or length_retried, refused=True,
                    stop=exc.stop(exhausted or length_retried),
                    prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                    latency_ms=latency, cost_usd=cost,
                )
            if isinstance(exc, OnlineSendHeld) and exc.refusal is not None:
                # Online went off for now before this request (#282): a refusal in the send
                # plan's words, never a failed connection. Nothing left on this attempt; an
                # earlier request of this call did when this is the retry of a cut-off reply.
                log.warning("llm_request_refused", reason="online_off")
                # After a request of this call went (the retry of a cut-off reply), the refusal
                # is the repair's, which says the first request went; never "nothing was sent".
                went = exhausted or length_retried
                return GuardResult(
                    ok=False, error=(exc.repair_refusal or exc.refusal) if went else exc.refusal,
                    egressed=went, refused=True,
                    prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                    latency_ms=latency, cost_usd=cost,
                )
            code, status, sentence = classify_model_failure(exc)
            log.warning("llm_request_failed", error_type=type(exc).__name__, status=status,
                        reason=code)
            return GuardResult(
                ok=False, error=f"request error: {sentence}",
                engine_unreachable=engine_cycle.engine_unreachable(exc),
                # Whether the payload EVER REACHED the provider, as a separate fact rather than
                # something a caller has to infer from the message. The `request error:` prefix is
                # written for EVERY exception that is not a `ModelDeclined` -- including
                # `ProviderError` (an HTTP 401/402/404/429/500, provider got the whole
                # payload) and including a timeout while WAITING for the reply, by which point the
                # request has already gone out. A caller deciding "was this safe to re-send?" from
                # that prefix gets it wrong (review).
                #
                # Only a failure to ESTABLISH the connection proves the payload never left:
                # refused, DNS failure, connect timeout. Everything else the peer answered.
                #
                # `exhausted` means this is the reasoning-off RE-ASK: the first attempt was
                # accepted and billed, so the payload has already gone out whatever this attempt
                # did (D-RR1-5). The repair path below makes the same call.
                egressed=exhausted or not _never_left(exc),
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                latency_ms=latency, cost_usd=cost,
            )
        break
    if first_content is None:
        spend(res)
        first_content = _kept_raw(res)
        value, err = check(res.content, first_lenient)
        if value is not None:
            return GuardResult(
                True,
                value,
                res.content,
                False,
                False,
                None,
                prompt_tokens,
                completion_tokens,
                latency,
                cost_usd=cost,
            )
        loop = degenerate_repeat(res.content, loop_limit)
        if loop:
            log.info("degenerate_reply", tier=tier, attempt=1)
            err = loop
            first_loop = True

    def combined(repair_raw: str) -> str:
        """The quarantine's raw response. After a looping first reply, the loop itself is the
        evidence, so it is kept first with the repair's reply appended."""
        if not first_loop:
            return repair_raw
        return f"{first_content}\n\n--- repair attempt ---\n{repair_raw}"

    # --- attempt 2: one repair at temperature 0 -----------------------------------------------
    echo = first_content
    instruction = REPAIR_INSTRUCTION.format(error=reason_for_model(err))
    repair_kw: dict[str, Any] = {}
    if approval is not None:
        repair_kw["approval"] = approval
    if first_loop:
        # Echoing a whole loop back invites the model to continue it; the head is enough to
        # show what went wrong.
        echo = echo[:REPAIR_ECHO_CHARS]
        instruction += "\n" + loop_repair_text(loop_site(first_content, loop_limit), schema_name)
        repair_kw["repair"] = True
        if repair_max_tokens is not None:
            repair_kw["max_tokens_cap"] = repair_max_tokens
    # A repair after a loop or a reasoning-exhausted attempt runs with reasoning off: thinking
    # is what ran out the cap or fed the loop (D-LLM-5). Otherwise the attempt's own hint.
    repair_hint = "none" if (first_loop or exhausted) else hint
    if repair_hint:
        repair_kw["reasoning_hint"] = repair_hint
    repair_messages = [
        *messages,
        {"role": "assistant", "content": echo},
        {"role": "user", "content": instruction},
    ]
    try:
        res2 = await client.complete(
            tier=tier,
            messages=outgoing(repair_messages),
            schema=schema,
            temperature=0.0,
            max_tokens=eff_max_tokens,
            schema_name=schema_name,
            **repair_kw,
        )
    except ModelDeclined as exc:
        spend(exc)
        if on_quarantine is not None:
            model = client.settings.llm.tiers[tier].model
            await on_quarantine(
                messages, combined(exc.raw), KindedReason(exc.reason, declined_kind(exc)), model
            )
        return GuardResult(
            ok=False,
            raw=combined(exc.raw),
            repaired=True,
            quarantined=True,
            error=exc.reason,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency,
            cost_usd=cost,
        )
    except OutOfCredit as exc:
        return GuardResult(
            ok=False, raw=first_content, error=str(exc), out_of_credit=True, egressed=True,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            latency_ms=latency, cost_usd=cost,
        )
    except PlanAuthenticationError as exc:
        return GuardResult(
            ok=False, raw=first_content, error=str(exc), egressed=True,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            latency_ms=latency, cost_usd=cost,
        )
    except Exception as exc:
        # The first attempt already went out, so a failure on the REPAIR is never a "never left"
        # case: the payload has been sent at least once regardless of what this attempt did.
        if isinstance(exc, SealRefused):
            # The repair is not covered by its seal (a deeper read whose reservation no longer
            # holds, messages changed since they were sealed): it is not sent.
            log.warning("llm_repair_refused", reason="seal", why=exc.why)
            return GuardResult(
                ok=False, raw=first_content, error=exc.stored(True), egressed=True,
                refused=True, stop=exc.stop(True),
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                latency_ms=latency, cost_usd=cost,
            )
        if isinstance(exc, OnlineSendHeld) and exc.refusal is not None:
            # Online went off for now between the first attempt and the repair (#282): the
            # repair is not sent, and the refusal reads as the send plan's, never as a failed
            # connection.
            log.warning("llm_repair_refused", reason="online_off")
            return GuardResult(
                ok=False, raw=first_content, error=exc.repair_refusal or exc.refusal,
                egressed=True, refused=True,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                latency_ms=latency, cost_usd=cost,
            )
        code, status, sentence = classify_model_failure(exc)
        log.warning("llm_repair_request_failed", error_type=type(exc).__name__, status=status,
                    reason=code)
        return GuardResult(
            ok=False,
            raw=first_content,
            error=f"repair request error: {sentence}",
            engine_unreachable=engine_cycle.engine_unreachable(exc),
            egressed=True,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency,
            cost_usd=cost,
        )
    spend(res2)
    value2, err2 = check(res2.content, True)
    if value2 is not None:
        return GuardResult(
            True,
            value2,
            res2.content,
            True,
            False,
            None,
            prompt_tokens,
            completion_tokens,
            latency,
            cost_usd=cost,
        )

    # --- quarantine ---------------------------------------------------------------------------
    looped = degenerate_repeat(res2.content, loop_limit)
    err2 = looped or err2
    if on_quarantine is not None:
        await on_quarantine(
            messages, combined(_kept_raw(res2)),
            KindedReason(err2 or "unknown", REPEATED if looped else UNREADABLE),
            client.settings.llm.tiers[tier].model,
        )
    return GuardResult(
        ok=False,
        value=None,
        raw=combined(_kept_raw(res2)),
        repaired=True,
        quarantined=True,
        error=err2,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency,
        cost_usd=cost,
    )


async def run_prompt(
    client: LLMClient,
    spec: Any,
    messages: list[dict],
    *,
    schema: dict[str, Any] | None = None,
    on_quarantine: QuarantineHook | None = None,
    reply_filter: Any = None,
    seal: Seal | None = None,
) -> GuardResult:
    """Run a guarded call from a PromptSpec, threading the prompt-declared temperature/max_tokens
    so they WIN over the tier fallback (SPEC.md 8.1). Not for P3 — use run_doc_select. `seal`
    is the send plan's seal for `messages` (run_guarded)."""
    return await run_guarded(
        client,
        tier=spec.tier,
        messages=messages,
        model_cls=spec.model_cls,
        schema=schema,
        temperature=spec.temperature,
        max_tokens=spec.max_tokens,
        schema_name=spec.version.replace("/", "_"),
        on_quarantine=on_quarantine,
        reasoning_hint=getattr(spec, "reasoning", None),
        repair_max_tokens=getattr(spec, "repair_max_tokens", None),
        reply_filter=reply_filter,
        seal=seal,
    )


async def run_doc_select(
    client: LLMClient,
    *,
    messages: list[dict],
    layouts: list[Any],
    summary_variants: list[dict],
    slots: list[dict],
    skill_groups: list[dict],
    temperature: float | None = 0.0,
    max_tokens: int | None = 1500,
    tier: str = "docsel",
    on_quarantine: QuarantineHook | None = None,
    codebook: Any = None,
    seal: Seal | None = None,
) -> GuardResult:
    """The SAFE P3 path (hard rule 2): build the dynamic per-slot enum schema so a hallucinated
    variant key is structurally impossible, run the guard, then validate the selection against the
    live catalog as a second line of defense. A bad key becomes a validation FAILURE (ok=False),
    never a silent default; the caller renders with slot defaults and flags defaults_used.
    `seal` is the send plan's seal for `messages` (run_guarded); its code book codes the schema,
    and `codebook` is the old name for a caller with no seal."""
    if seal is not None:
        codebook = seal.book
    schema = build_doc_select_schema(
        layouts=layouts, summary_variants=summary_variants, slots=slots, skill_groups=skill_groups
    )
    if codebook is not None:
        # D-PRIV-1: slot and variant keys are identifiers sent to the model; one that carries a
        # listed name goes coded like any other text, and the reply's keys are restored before
        # the catalog validation below.
        schema = codebook.encode_json(schema, keys=True)
    result = await run_guarded(
        client,
        tier=tier,
        messages=messages,
        model_cls=P3DocSelect,
        schema=schema,
        temperature=temperature,
        max_tokens=max_tokens,
        schema_name="doc_select",
        on_quarantine=on_quarantine,
        reply_filter=codebook,
        seal=seal,
    )
    if not result.ok or result.value is None:
        return result
    errors = validate_doc_selection(
        result.value.model_dump(), slots=slots, layouts=layouts, summary_variants=summary_variants
    )
    if errors:
        result.ok = False
        result.error = "doc-select validation: " + "; ".join(errors)
    return result
