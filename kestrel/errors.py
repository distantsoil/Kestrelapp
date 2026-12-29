"""Exceptions whose text is written by Kestrel and is safe to show to the operator.

Any other exception can carry a file path, a URL or a key in its text (D-SEC-1), so a response
never renders it: the caller logs the real exception and shows `plain_error(exc)` instead
(kestrel/web/errors.py), which returns this class's message and nothing else's."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NamedTuple

from kestrel.error_codes import CODES, lookup


class UserFacingError(Exception):
    """Base for errors whose message is an authored sentence, never library or OS text.

    Subclass it alongside the stdlib type callers already catch (`class X(UserFacingError,
    ValueError)`), so existing `except ValueError` clauses keep working. Never build the message
    from `str(other_exception)`; log that and say what happened in your own words.

    `code` is the error's registered code (kestrel/error_codes.py, SPEC-INTERFACES 2.7), set by
    each subclass for its kind of error; None means it shows no code yet. A subclass that keeps
    None is listed, with its reason, in tests/test_user_facing_codes.py (#174 task D)."""

    code: str | None = None



def error_code(exc: BaseException) -> str | None:
    """The code a person sees for `exc`: the code its kind of error carries (UserFacingError.code)
    when that code is registered, live or retired, else None. A surface shows it under the
    sentence it chose from the same exception, in the same statement (KF-038), so the two never
    drift; any other exception shows no code."""
    code = exc.code if isinstance(exc, UserFacingError) else None
    return code if code is not None and lookup(code) is not None else None

ROBOTS_SENTENCE = (
    "That site's robots.txt disallows reading this page, so Kestrel did not open it."
)


class RobotsDisallowed(UserFacingError, PermissionError):
    """A site's robots.txt forbids reading a page. The message is authored: it names robots.txt
    and nothing of the URL, so it is safe to show as written."""

    code = "SRC-005"

    def __init__(self) -> None:
        super().__init__(ROBOTS_SENTENCE)


def plain_os_reason(exc: OSError) -> str:
    """The OS reason for a failure without the file name it carries ("permission was denied")."""
    if isinstance(exc, RobotsDisallowed):
        return str(exc)
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return "the network did not answer"
    if isinstance(exc, PermissionError):
        return "permission was denied"
    if isinstance(exc, FileNotFoundError):
        return "the file was not found"
    return (exc.strerror or "a file could not be read or written").lower()


def yaml_where(exc: Exception) -> str:
    """" (line N)" for a YAML parse error that knows its line, else "". Never the parser's own
    text, which quotes the offending line of the file."""
    mark = getattr(exc, "problem_mark", None)
    line = getattr(mark, "line", None)
    return f" (line {line + 1})" if isinstance(line, int) else ""


# ----------------------------------------------------------------------- model request failures
_LOCAL_MARKERS = ("127.0.0.1", "localhost", "[::1]", ":11434")

MODEL_UNREACHABLE = "Kestrel could not reach the AI."
MODEL_TIMEOUT = "The AI took too long to answer. Try again."
MODEL_LOCAL_STOPPED = (
    "The local AI stopped while loading the model. Restart Ollama, then try again."
)
MODEL_ONLINE_ERROR = "The online model returned an error. Try again in a minute."
MODEL_KEY_REJECTED = (
    "The online service did not accept the API key. Check it under Settings > Online models."
)
MODEL_NO_CREDIT = (
    "The online account is out of credit or over its limit. Top up at the provider, then try again."
)
MODEL_NOT_FOUND = (
    "The service has no model that fits this request. Check the model name on the Models page."
)
MODEL_NO_PRIVATE_ENDPOINT = (
    "No provider serves this model under Kestrel's privacy setting, which blocks providers that "
    "may train on your data. Pick a paid model, or allow those providers under Settings > "
    "Online models."
)
MODEL_TOO_BIG = "Your OpenRouter credit is too low for this request size."
MODEL_BUSY = "The online service is busy (rate limit). Wait a minute and try again."
MODEL_REFUSED = "The AI service refused the request."
# A provider safety refusal, as the client stores it: this prefix is Kestrel's, and the text
# after it is the provider's own. A page must not read that text as Kestrel's refusal marker.
PROVIDER_DECLINED_PREFIX = "the provider declined this request: "
MODEL_FAILED = "The AI request failed. Try again; the details are in the log."

# A refused online send, in the person's words (#230 step 3 review round 2). The send plan and
# the guard store a refusal as "hosted send refused: ..." (pipeline._shared, setup_state), which
# logs and quarantine rows keep; a person reads one of these instead, through
# `refused_send_words`. REFUSED_OFF and REFUSED_HELD are the route refusals of
# services/online_consent (HOSTED_OFF, HELD), defined once here so they cannot drift.
REFUSED_OFF = "Nothing was sent. Online models are off."  # owner, item 84 (#228 N3)
REFUSED_HELD = (
    "Nothing was sent. Confidential mode is on and no current employer is chosen, so Kestrel "
    "will not send this. Choose your employer in Settings."
)
REFUSED_UNREADABLE = "Kestrel could not read your privacy setting, so nothing was sent."
REFUSED_OTHER = "Nothing was sent. Kestrel refused this online send."
# A repair withheld after the call's first request had already gone to the online model
# (#230 step 3 round 3). Owner, 2026-12-01: "Approved as written"; pinned by a test.
REFUSED_OFF_AFTER_SEND = (
    "The first request went to the online model, but online models were turned off before "
    "Kestrel asked again, so the second request was not sent."
)
# A send stopped in flight because Confidential mode was turned on after the send plan was made
# (the seal's last look, #295), whether or not a request of the call had gone. Owner, 2026-12-05,
# item 31 (W-20): approved as written; pinned by a test.
REFUSED_CONFIDENTIAL_CHANGED = (
    "Confidential mode was turned on while this was sending, so Kestrel stopped it. "
    "Nothing more was sent."
)
# A privacy change stopped a later request after an earlier request of the same call had gone to
# the online model, and the change is not "turned on" (the marked employer changed, or the
# setting cannot be read). Owner, 2026-12-05, item 31 ("Use my proposed sentence"): approved as
# written; pinned by tests on every surface that shows it (D-UI-993 amendment 3).
STOPPED_AFTER_SEND = (
    "Kestrel stopped this because your privacy setting changed after the first request was "
    "sent. The first request already went to the online model."
)
# Words that already say what did and did not leave, so a page shows them as they are, never
# inside its own "Not sent" or "Nothing was sent" frame.
STOP_IN_FLIGHT_WORDS = (REFUSED_OFF_AFTER_SEND, REFUSED_CONFIDENTIAL_CHANGED, STOPPED_AFTER_SEND)
_REFUSED_MARK = "hosted send refused"

# Kestrel's own refusal lines, defined here so the readers below look them up without importing
# upward; pipeline._shared and llm.consent re-export them under their long-standing names.
# A service of the person's own that cannot be sent to now (issue 321): removed or moved, or not
# accepted at its address. kestrel.llm.consent decides which; pages show the same sentences.
SERVICE_GONE = (
    "This service was removed or its address changed. Choose a model for this step on Models."
)
SERVICE_NOT_ACCEPTED = (
    "You have not approved sending to this service at its address. Connect it on Models."
)
HOSTED_REFUSAL = (
    "hosted send refused: confidential mode is on but no redaction map is configured (choose "
    "your current employer under Settings > Privacy and access); refusing to send the "
    "employer unredacted to a hosted model"
)
UNREADABLE_REFUSAL = "hosted send refused: invalid confidential mode"
SWITCHED_OFF_REFUSAL = "hosted send refused: Hosted mode was turned off before sending"
REPAIR_OFF_REFUSAL = ("hosted send refused: online sending was turned off after the first "
                      "request was sent, so the repair was not sent")
# The last line a quarantine row's kind is stored on (llm.failure_kind re-exports it), and the
# values that line may hold (llm.failure_kind.KINDS; a test holds the two equal).
KIND_MARK = "\n[kind] "
KIND_VALUES: frozenset[str] = frozenset({"unreadable", "looping", "out_of_room"})

# ------------------------------------------------- a send the seal's last look stopped (typed)
# Which privacy change stopped a send in flight (D-UI-993 amendment 5). The seal raises
# `SealRefused` with one of these kinds; the guard keeps it on `GuardResult.stop` with whether a
# request of the call had already gone. Never read from text a model or a provider wrote.
STOP_TURNED_ON = "turned_on"
STOP_EMPLOYER_CHANGED = "employer_changed"
STOP_UNREADABLE = "unreadable"
STOP_KINDS = (STOP_TURNED_ON, STOP_EMPLOYER_CHANGED, STOP_UNREADABLE)
# The door refused a later request for a reason that is not a privacy change (the seal no longer
# covers it: a deeper read's reservation gone, messages changed) after a request of the call had
# gone. Only ever stored with sent=True; before any request such a refusal keeps the plan's
# own words, which are true then.
STOP_PLAN_REFUSED = "plan_refused"

# What a stopped send stores, as the whole stored line: one fixed Kestrel line per stop, the
# serialized form of `SendStop`. A reader looks the whole line up in this table (`stop_of`);
# a line that merely contains one of these is an ordinary failure. Every model- or
# provider-influenced error the guard stores begins with a Kestrel prefix ("schema validation
# failed: ", "invalid JSON", "the provider declined this request: ", "request error: "), so no
# model reply can be equal to one of these.
_STOP_LINES: dict[tuple[str, bool], str] = {
    (STOP_TURNED_ON, False): "online send stopped: confidential mode was turned on before any "
                             "request of this call was sent",
    (STOP_TURNED_ON, True): "online send stopped: confidential mode was turned on after a "
                            "request of this call was sent",
    (STOP_EMPLOYER_CHANGED, False): "online send stopped: the marked employer changed before "
                                    "any request of this call was sent",
    (STOP_EMPLOYER_CHANGED, True): "online send stopped: the marked employer changed after a "
                                   "request of this call was sent",
    (STOP_UNREADABLE, False): "online send stopped: the privacy setting could not be read before "
                              "any request of this call was sent",
    (STOP_UNREADABLE, True): "online send stopped: the privacy setting could not be read after a "
                             "request of this call was sent",
    (STOP_PLAN_REFUSED, True): "online send stopped: the send plan refused a later request after "
                               "a request of this call was sent",
}


@dataclass(frozen=True)
class SendStop:
    """A send the seal's last look stopped: which change (`kind`, one of STOP_KINDS) and whether
    an earlier request of the same call had already gone to the online model (`sent`)."""

    kind: str
    sent: bool

    @property
    def line(self) -> str:
        """The stored line for this stop."""
        return _STOP_LINES[(self.kind, self.sent)]

    @property
    def words(self) -> str:
        """The approved sentence for this stop. Each is true for it: Confidential mode turned on
        reads W-20 at zero requests and after one ("Nothing more was sent"); any other change
        after a request went reads STOPPED_AFTER_SEND; before any request went, the existing
        refusal sentences, which say nothing was sent."""
        if self.kind == STOP_TURNED_ON:
            return REFUSED_CONFIDENTIAL_CHANGED
        if self.kind == STOP_PLAN_REFUSED:
            return MODEL_FAILED  # OWNER-ONLY DRAFT stand-in: claims nothing about what was sent
        if self.sent:
            return STOPPED_AFTER_SEND
        return REFUSED_UNREADABLE if self.kind == STOP_UNREADABLE else REFUSED_OTHER


# The lines earlier heads of this work stored for the same stops (D-UI-993 amendments 2 to 4,
# kestrel/llm/seal.py stored_refusal from 46d3a0a3 to 488bb464): the plan's refusal, the seal's
# reason in brackets, and "; a request of this call had already been sent" when one had gone. A
# row one of them wrote reads as its stop, never as a refusal that sent nothing. Enumerated, so
# still an exact lookup of the whole line.
_PRIOR_WHYS = {
    STOP_TURNED_ON: "Confidential mode was turned on after the send plan was made",
    STOP_EMPLOYER_CHANGED: "the marked employer changed after the send plan was made",
    STOP_UNREADABLE: "the privacy setting could not be read after the send plan was made",
}
_PRIOR_SENT = "; a request of this call had already been sent"
_PRIOR_STOP_LINES: dict[str, SendStop] = {
    f"{refusal} ({why})" + (_PRIOR_SENT if sent else ""): SendStop(kind, sent)
    for refusal in (HOSTED_REFUSAL, UNREADABLE_REFUSAL)
    for kind, why in _PRIOR_WHYS.items()
    for sent in (False, True)
}
# Unreleased wave10 builds stored the same seven stops with "hosted" as the first word (#150). Rows
# in that spelling are read as their twins, by the whole line; the spelling is never written.
_STOP_PREFIX = "online send stopped: "
_OLD_STOP_PREFIX = "hosted send stopped: "
assert all(  # noqa: S101  checks this module's own table, never input
    line.startswith(_STOP_PREFIX) for line in _STOP_LINES.values())
_OLD_STOP_LINES: dict[str, SendStop] = {
    _OLD_STOP_PREFIX + line.removeprefix(_STOP_PREFIX): SendStop(k, s)
    for (k, s), line in _STOP_LINES.items()
}
_STOP_BY_LINE: dict[str, SendStop] = {
    **_PRIOR_STOP_LINES,
    **_OLD_STOP_LINES,
    **{line: SendStop(k, s) for (k, s), line in _STOP_LINES.items()},
}
# The mark the worker writes in front of a dead scoring task's last error (pipeline.deadletter):
# "[score again #<id>] " when the role keeps its stage, then this mark, then the task's error.
# Recognized only there, at the start, never anywhere later in a line (web.fit re-exports it).
DEAD_TASK_MARK = "[scoring task stopped after its tries] "
_RESEARCH_FAILED = "Research failed: "
# The fixed prefixes Kestrel itself writes before a guard's error in a stored line: Tier 2's
# stage reason ("t2 quarantine: <error>", pipeline/tier2.py) and a research summary. A closed
# list, matched at the start only.
_KESTREL_PREFIXES = ("t2 quarantine: ", _RESEARCH_FAILED)


def _score_again_rest(text: str) -> str | None:
    """`text` after the score-again mark the pipeline writes at its start
    (pipeline._shared.rescore_failure_prefix), or None when it does not start with one."""
    if not text.startswith("[score again"):
        return None
    head, sep, rest = text.partition("] ")
    tag = head[len("[score again"):].strip()
    if not sep or not (tag == "" or (tag.startswith("#") and tag[1:].isdigit())):
        return None
    return rest


def dead_task_error(stored: str | None) -> str | None:
    """The task's own error inside a dead scoring task's row, or None when the row is not one.
    The mark counts only where the worker writes it: at the start, after an optional score-again
    mark. A mark later in a line (a provider's or a model's text) is part of an ordinary error."""
    text = stored or ""
    rest = _score_again_rest(text)
    text = text if rest is None else rest
    return text[len(DEAD_TASK_MARK):] if text.startswith(DEAD_TASK_MARK) else None


def stored_sentence(stored: str | None) -> str:
    """The Kestrel-written line of a stored failure, for an exact lookup. Each envelope Kestrel
    writes is taken off only in the place and form it is written: the kind line at the very end
    (the guard's quarantine hook), then either one of Kestrel's fixed prefixes at the start, or
    a score-again mark at the start followed by the dead-task mark, and last the code and detail
    lines a task record carries after its sentence."""
    text = stored or ""
    head, sep, last = text.rpartition(KIND_MARK)
    if sep and last in KIND_VALUES:  # the kind line: the very end, an allowlisted value only
        text = head
    prefix = next((p for p in _KESTREL_PREFIXES if text.startswith(p)), None)
    if prefix is not None:
        text = text[len(prefix):]
    else:
        rest = _score_again_rest(text)
        text = text if rest is None else rest
        if text.startswith(DEAD_TASK_MARK):
            text = text[len(DEAD_TASK_MARK):]
    return text.split(DETAIL_MARK, 1)[0].split(CODE_MARK, 1)[0].strip()


def stop_of(source: object) -> SendStop | None:
    """The stop a result or a stored line carries, or None. A result (a guard result or any
    value with a `stop`) is read from its typed field; a stored line only by an exact lookup of
    its whole sentence in the closed table of stop lines, never by words inside it."""
    stop = getattr(source, "stop", None)
    if isinstance(stop, SendStop):
        return stop
    error = getattr(source, "error", source)
    return _STOP_BY_LINE.get(stored_sentence(error if isinstance(error, str) else None))


def _plan_refusals() -> dict[str, str]:
    """Kestrel's own refusal lines (the send plan's and the guard's), each with its words."""
    return {HOSTED_REFUSAL: REFUSED_HELD, UNREADABLE_REFUSAL: REFUSED_UNREADABLE,
            SWITCHED_OFF_REFUSAL: REFUSED_OFF, REPAIR_OFF_REFUSAL: REFUSED_OFF_AFTER_SEND}


def refusal_of(stored: str | None) -> str | None:
    """The Kestrel refusal or stop line a stored failure is, or None for any other failure.
    Decided from the whole Kestrel-written line: exactly one of the plan's refusals or the stop
    lines, or a line that begins with Kestrel's refusal mark (a refusal an older version wrote).
    A mark anywhere else in the line (a schema failure quoting a model's reply, an error message
    ending in a refusal) is an ordinary failure."""
    sentence = stored_sentence(stored)
    if sentence in _STOP_BY_LINE or sentence in _plan_refusals():
        return sentence
    return sentence if sentence.lower().startswith(_REFUSED_MARK) else None


def refusal_shown(text: str, *, failed: bool) -> str:
    """A saved research summary as a person may read it. Only a record the application itself
    marked as failed (`failed`: OrgResearch.insufficient_sources, which research.company sets
    for a failed or refused run and never for a model's answer) and that holds Kestrel's own
    "Research failed: <refusal line>" (an older version's form of research.company.failed_summary)
    shows the refusal in the person's words. A successful record's summary is the model's text
    and is returned as it is, whatever it says (KF-032)."""
    if not failed or not text.startswith(_RESEARCH_FAILED):
        return text
    words = refused_send_words(text[len(_RESEARCH_FAILED):])
    return text if words is None else _RESEARCH_FAILED + words


def refused_send_words(error: str | None) -> str | None:
    """The person's words for a stored refusal of an online send, or None when `error` is not
    one (`refusal_of`). A stop in flight reads in its approved words (`SendStop.words`)."""
    sentence = refusal_of(error)
    if sentence is None:
        return None
    stop = _STOP_BY_LINE.get(sentence)
    if stop is not None:
        return stop.words
    return _plan_refusals().get(sentence, REFUSED_OTHER)


def unsent_words(result: Any) -> str:
    """What a page says when a confirmed deeper read did not send now: the person's words for
    a refusal, else the reason. An earlier try of the same payload on record may have gone, so
    that case is never called "nothing was sent" (D-UI-39208)."""
    refused = refused_send_words(result.error)
    if refused is not None:
        return refused
    if getattr(result, "transmission_id", None) is not None:
        return f"Not sent again: {result.error}"
    return f"Nothing was sent: {result.error}"


class ModelFailure(NamedTuple):
    """One decision about a failed model call: the reason code that logs carry, the HTTP status
    or None, the fixed sentence a person reads, and the registry code shown beside it."""

    reason: str
    status: int | None
    sentence: str
    code: str


# The general model code: the cause was read from text, or is not one Kestrel can prove from the
# kind of failure (D-ERR-510). A specific code needs a typed fact: the exception's class, or the
# HTTP status the client stored on it.
MODEL_GENERAL_CODE = "MDL-001"


def model_failure(source: object) -> ModelFailure:
    """Classify a failed call to a model or its key check. `source` is the exception, or the
    `request error: ...` text a guard result carries.

    The sentence is chosen by kind and is one of the constants above; nothing of the exception's
    text, URL, status line or message is ever copied into it (D-SEC-2, D-SEC-4), so a page, a
    toast or a JSON body that shows it cannot carry a URL, a path or a key. Each branch returns
    its sentence and its code together (D-ERR-510). A branch decided only by a typed fact (the
    exception's class, or the HTTP status the client stored on it) gets a specific code; a branch
    whose choice needed the message text, or text standing in for an exception, keeps its
    sentence and gets the general code, never a specific one."""
    import re
    import socket

    import httpx

    text = str(source or "")
    status = getattr(source, "status", None)
    typed_status = isinstance(status, int)
    if not typed_status:
        m = re.search(r"HTTP (\d{3})", text)
        status = int(m.group(1)) if m else None
    is_exc = isinstance(source, BaseException)
    kind = type(source).__name__ if is_exc else ""
    low = text.lower()
    named = re.search(r"request error: (\w+):", text)
    if named:
        kind = named.group(1)
    typed_kind = is_exc and not named
    local = any(m in low for m in _LOCAL_MARKERS)
    general = MODEL_GENERAL_CODE
    if kind == "ModelLoadCrashed" or "process has terminated" in low:
        crashed = typed_kind and _is_load_crash(source)
        return ModelFailure("local_stopped", status, MODEL_LOCAL_STOPPED,
                            "MDL-002" if crashed else general)
    if status is not None:
        # A 401 is a refused key, but a local server started with a key answers 401 too, and the
        # error does not carry which backend it came from: general until it does (D-ERR-515).
        if status == 401 or (status == 403 and "quota" not in low):
            return ModelFailure("key_rejected", status, MODEL_KEY_REJECTED, general)
        # Both 402 sentences are a credit problem, which the stored status alone proves; only
        # which of the two sentences reads the message text.
        credit_code = "ONL-002" if typed_status else general
        if status == 402 and "max_tokens" in low:
            return ModelFailure("too_big", status, MODEL_TOO_BIG, credit_code)
        if status == 402:
            return ModelFailure("no_credit", status, MODEL_NO_CREDIT, credit_code)
        if status == 403:
            return ModelFailure("no_credit", status, MODEL_NO_CREDIT, general)
        if status == 404:
            # A 404 can also be a wrong address, so neither sentence is proven: general.
            if "data policy" in low:
                return ModelFailure("no_private_endpoint", status, MODEL_NO_PRIVATE_ENDPOINT,
                                    general)
            return ModelFailure("not_found", status, MODEL_NOT_FOUND, general)
        if status == 429:
            return ModelFailure("rate_limited", status, MODEL_BUSY,
                                "MDL-005" if typed_status else general)
        if status >= 500:
            if local:
                return ModelFailure("local_stopped", status, MODEL_LOCAL_STOPPED, general)
            return ModelFailure("online_error", status, MODEL_ONLINE_ERROR, general)
        return ModelFailure("refused", status, MODEL_REFUSED, general)
    timed_out = is_exc and isinstance(source, TimeoutError | httpx.TimeoutException)
    if "Timeout" in kind or "timed out" in low or timed_out:
        return ModelFailure("timeout", None, MODEL_TIMEOUT, "MDL-003" if timed_out else general)
    if any(k in kind for k in ("Connect", "Network", "Protocol", "Transport", "Read", "Remote",
                               "Refused", "Reset", "Gaierror")) or "connect" in low:
        # Only a failure to open the connection proves the service was not reached; a reset or
        # a dropped reply means it was reached, so those keep the sentence and the general code.
        no_connect = is_exc and isinstance(
            source, httpx.ConnectError | ConnectionRefusedError | socket.gaierror)
        return ModelFailure("unreachable", None, MODEL_UNREACHABLE,
                            "MDL-004" if no_connect else general)
    return ModelFailure("failed", None, MODEL_FAILED, general)


def _is_load_crash(source: object) -> bool:
    from kestrel.llm.client import ModelLoadCrashed

    return isinstance(source, ModelLoadCrashed)


def classify_model_failure(source: object) -> tuple[str, int | None, str]:
    """(reason code, HTTP status or None, a fixed sentence): `model_failure` without the
    registry code, for the callers that log the reason and show the sentence only."""
    failure = model_failure(source)
    return failure.reason, failure.status, failure.sentence


def is_model_failure(exc: BaseException) -> bool:
    """Whether `exc` is a failed HTTP call to a model or key check (an httpx error or a
    ProviderError), whose text carries a URL and the provider's own message."""
    names = {c.__name__ for c in type(exc).__mro__}
    return "ProviderError" in names or "HTTPError" in names


def task_failure(exc: BaseException) -> tuple[str, str | None]:
    """(sentence, registry code or None) for a failed background task, chosen together: a model
    call by its kind with its code, an authored error as written, an OS reason without its file
    name, else a fixed sentence. Only model calls carry a code here (D-ERR-510)."""
    if is_model_failure(exc):
        failure = model_failure(exc)
        return failure.sentence, failure.code
    if isinstance(exc, UserFacingError):
        return str(exc), None
    if isinstance(exc, OSError):
        return plain_os_reason(exc), None  # a ConnectionError or TimeoutError reads as the network
    return "an unexpected problem; the details are in the log", None


def task_failure_text(exc: BaseException) -> str:
    """The text a failed background task keeps for the Runs page: a fixed sentence by kind, never
    the exception's own text (a URL, a path, a provider message): an authored error as written, an
    OS reason without its file name, a model call by its kind, else the type name only."""
    return task_failure(exc)[0]


# ------------------------------------------------------------------ stored failures vs. pages
# Task.last_error is stored diagnosis, not a page: it keeps the plain sentence first and the
# exception's type and message after this marker, so a developer reading the database (or a log
# export) still sees the cause. Anything that shows a task's error on a page goes through
# `shown_failure`, which cuts the stored detail off (D-SEC-2, D-SEC-4).
DETAIL_MARK = "\n[detail] "
# A deeper-read failure during the send. The old audit row started "send failed:". The field
# is written after the detail, so a page that shows the sentence never reads it.
DURING_SEND_FIELD = "\n[during send]"
# An error code, when the failure has one, sits on its own line between the sentence and the
# detail: "sentence\n[code] MDL-003\n[detail] ..." (SPEC-INTERFACES.md §2.7, D-ERR-5). Task C of
# #174 writes it (`coded_record`); old rows and new rows both read cleanly.
CODE_MARK = "\n[code] "


def one_line(sentence: str) -> str:
    """`sentence` with every line break turned into a space, so text inside it (an authored
    message that quotes a name) can never form a `[code]` or `[detail]` line (D-ERR-8). Every
    writer of a stored failure uses it, through `coded_record` or directly."""
    return " ".join(part.strip() for part in sentence.splitlines() if part.strip())


def coded_record(sentence: str, code: str | None, exc: BaseException) -> str:
    """What a failed task stores: the sentence on one line, the code line when the failure has a
    registered code, then the exception type and message. The one writer of the stored form: any
    module that stores a sentence with a code calls this, never builds the lines itself.
    `sentence` and `code` come from one decision at the caller; an unregistered code is left out
    rather than stored (a test holds every code a caller passes to the registry)."""
    code_line = f"{CODE_MARK}{code}" if code and code in CODES else ""
    return f"{one_line(sentence)}{code_line}{DETAIL_MARK}{type(exc).__name__}: {exc}"


def failure_record(exc: BaseException) -> str:
    """What a failed task stores: the plain sentence, its code, then the exception type and
    message."""
    sentence, code = task_failure(exc)
    return coded_record(sentence, code, exc)


def _before_detail(stored: str | None) -> str:
    return (stored or "").split(DETAIL_MARK, 1)[0]


def shown_failure(stored: str | None) -> str:
    """The part of a stored task error that may reach a page: the sentence, without the detail
    and without the code line (a page shows the code on its own, through `shown_code`). A refused
    online send shows in the person's words, never the internal refusal (refused_send_words)."""
    sentence = _before_detail(stored).split(CODE_MARK, 1)[0]
    return refused_send_words(sentence) or sentence


def shown_code(stored: str | None) -> str | None:
    """The error code stored with a failure, or None. Read only from the part before the detail,
    so a "[code]" line inside an exception message can never pose as one, and kept only when it
    is a registered code, live or retired (`error_codes.lookup`); anything else shows no code."""
    head = _before_detail(stored)
    if CODE_MARK not in head:
        return None
    candidate = head.split(CODE_MARK, 1)[1].strip()
    return candidate if lookup(candidate) is not None else None
