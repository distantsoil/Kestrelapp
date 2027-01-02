"""The diagnostics bundle the About page downloads (SPEC-INTERFACES 2.1 `/about`, D-UI-6).

A tester hits a problem, clicks Download diagnostics, and hands the zip to whoever is reviewing.
The bundle therefore has to answer "what build, what machine, what settings, what happened" with
nothing in it that the operator would mind forwarding. The rule is the same as the backup's, only
stricter: no key or secret value under any name, no profile.yml, no document text, no posting
text, no contacts, no database file. Every text member goes through one scrubber that masks bearer
and API tokens regardless of settings and, in confidential mode, replaces the current employer
with the operator's own placeholder (web/redact.redact_text, the same map every list view uses).

The one member that can quote a posting is quarantine.json: a quarantined model response may echo
the description it was given. It is redacted whole, then cut to RAW_RESPONSE_CHARS characters
(scrub_then_cut: never the other way round, or a key across the cut keeps its head), and the
page tells the tester they can delete that file from the zip before sending it.

Everything here is synchronous file and sqlite I/O plus two best-effort probes (hardware
detection, and `kestrel doctor --quick` when no report has been saved); the route runs
`build_bundle` in a thread. The database is read through a plain sqlite3 connection, never the
app's aiosqlite engine, so the thread never touches the event loop's connections."""

from __future__ import annotations

import ipaddress
import json
import os
import platform
import re
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from importlib.metadata import distributions
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import structlog
import yaml

import kestrel
from kestrel import paths
from kestrel.config import Settings
from kestrel.services.export_terms import NO_EXPORT_SQL
from kestrel.web.redact import redact_text

log = structlog.get_logger()

# kestrel.ingest.runner.DROPPED_SAMPLE_KEY, spelled here so bundles never import ingest (D-SRC-17)
_TITLE_SAMPLE_KEY = "dropped_title_sample"

REDACTED = "<redacted>"
# A key whose name carries one of these words holds a secret when its value is a string.
# `max_tokens` and friends are integers and stay; `api_key_env` names a variable, not a value.
SECRET_KEY_WORDS: tuple[str, ...] = ("key", "secret", "token", "password")
KEEP_KEYS: frozenset[str] = frozenset({"api_key_env"})
# The log window (D-IMPORT-6 addition, revised): the newest lines of a log, up to either limit,
# plus every warning and error from anything older (#105).
LOG_WINDOW_LINES = 20_000
LOG_WINDOW_BYTES = 5_000_000
LOG_EARLIER_BYTES = 2_000_000  # the cap on the earlier warnings and errors (newest kept)
QUARANTINE_ROWS = 20
ROLE_ROWS = 500  # roles.json: the newest roles by ID (owner round 14)
RAW_RESPONSE_CHARS = 500
RUN_ROWS = 5
TASK_ROWS = 40  # summary.json "tasks": the newest tasks listed one by one (issues #143, #144)
TASK_ERROR_CHARS = 200
SCRAPE_RUN_ROWS = 10
_TEMP_PREFIX = "kestrel-diag-"

# Masked in every text member no matter what settings say. OpenRouter keys start with sk-or-,
# Anthropic keys with sk-ant-, OpenAI keys with sk- or sk-proj-, openmodel.ai keys with om-; the
# first two catch a key however it was pasted into a header.
_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)x-api-key[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bom-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\boc_sk_[A-Za-z0-9._~+/=-]{8,}"),
)

# What the zip holds, in the order it is written. The About page and README.txt list exactly this.
CONTENTS: tuple[tuple[str, str], ...] = (
    ("README.txt", "this list, and what was left out"),
    (
        "summary.json",
        "the install ID, which matches this file to your bug report, "
        "version, frozen or source checkout, Python and platform, detected hardware, the active "
        "hardware profile, data folder path, database schema revision, run mode, online models "
        "state with backend names and models (never keys), row counts per table, Tier 0 set-asides "
        "counted by rule name (no titles or orgs), evaluations counted by model id, the last 5 "
        "runs and the last 10 scans, and live and recent tasks by type and status with each recent "
        "task's last error and flags (role IDs only, no posting text)",
    ),
    (
        "logs/ (screen and step events)",
        "short lines named diag_ in kestrel.log, made on this computer only: which window opened "
        "or closed, the kind of page error, a failed page request, the window size and zoom, a run "
        "requested, accepted or refused, how long an import stage took, and each setup step "
        "change. They hold short codes and numbers only; a name or text is replaced by the word "
        "other",
    ),
    ("doctor.json", "the saved preflight report, or a quick kestrel doctor run if none was saved"),
    (
        "settings.redacted.yml",
        "the effective settings with every key, secret, token and password value replaced by "
        "<redacted>, backend addresses hidden, and the names of the environment variables that "
        "are set (never values)",
    ),
    (
        "logs/",
        f"each log, whole up to {LOG_WINDOW_LINES:,} lines or {LOG_WINDOW_BYTES // 1_000_000} MB "
        "(the newest if it is longer), plus every warning and error line from anything older, "
        "with bearer and API tokens masked and, in confidential mode, the current employer "
        "replaced by your placeholder",
    ),
    (
        "quarantine.json",
        f"the last {QUARANTINE_ROWS} quarantine rows: tier, model, error, time, and the raw model "
        f"response cut to {RAW_RESPONSE_CHARS} characters; raw model output may quote the posting, "
        "so delete this file from the zip if you would rather not share it",
    ),
    (
        "roles.json",
        f"the newest {ROLE_ROWS} roles by role ID (the ID shows under Show details on a role's "
        "Evaluation tab): title, organization, the location as posted and as Kestrel read it, the "
        "remote type, the stage and the rule that set it aside, the posting's site, and each "
        "scoring pass (tier, model, prompt version, verdict, scores, the five dimension scores and "
        "the warning signs). Never the posting text, your profile, your resume or your notes",
    ),
    (
        "unscored.json",
        "how many roles have no score, counted by the reason Pipeline shows for each (numbers "
        "only: no titles, organizations or posting text)",
    ),
    ("packages.txt", "installed Python packages and their versions"),
)
EXCLUDED: tuple[str, ...] = (
    ".env and every API key, shared secret or token value, under any name",
    "profile.yml and anything in it",
    "document masters, slots and variants (your resume text)",
    "posting descriptions and full posting links",
    "contacts, outreach drafts and interactions",
    "the database file itself",
)

Scrubber = Callable[[str], str]


# ---------------------------------------------------------------------------------- scrubbing
def mask_tokens(text: str) -> str:
    """Mask anything shaped like a bearer token or an API key, regardless of settings."""
    out = text
    for pattern in _TOKEN_PATTERNS:
        out = pattern.sub(REDACTED, out)
    return out


def looks_like_secret(value: str) -> bool:
    return any(p.search(value) for p in _TOKEN_PATTERNS)


# A saved value shorter than this is not searched for (it would mangle ordinary words); no
# provider issues a key this short.
MIN_SECRET_CHARS = 4


def saved_secret_values() -> list[str]:
    """Every secret value Kestrel holds right now, read at bundle time: the private key store
    (the data-home .env) and the system environment's secret-named variables when the operator
    opted in to them. Longest first, so a key that
    contains another is masked whole (release round review, finding 8)."""
    from kestrel.config import (
        _dotenv_state,
        is_secret_name,
        load_dotenv_into_environ,
        use_system_keys,
    )

    values: set[str] = set()
    try:
        load_dotenv_into_environ()
        values.update(v for v in (_dotenv_state.get("secrets") or {}).values() if v)
    except (OSError, ValueError) as exc:
        log.warning("diagnostics_secret_store_unreadable", error=type(exc).__name__)
    if use_system_keys():
        values.update(v for k, v in os.environ.items() if v and is_secret_name(k))
    # Backend `api_key` fields in settings are not read here: the local Ollama backend's is the
    # placeholder "ollama", not a secret, and a real key is never kept in settings (CLAUDE.md).
    return sorted((v for v in values if len(v) >= MIN_SECRET_CHARS), key=len, reverse=True)


# A word character or underscore before or after an address does not make it any less an address
# (`ip_8.8.8.8`, 0.7.6 review), so the edges only refuse digits, dots and (for IPv6) hex digits
# and colons that would mean the match is part of a longer number or address.
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?!\d|\.\d)")
_IPV6_BRACKET = re.compile(r"\[([0-9A-Fa-f:.]+)\](?::\d{1,5})?")
_IPV6_BARE = re.compile(r"(?<![0-9A-Fa-f:.])(?:[0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f.]*")


def _is_kept_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """This computer's own address and the unspecified one say nothing about the network."""
    return ip.is_loopback or ip.is_unspecified


def _parse_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Four decimal octets, leading zeros allowed (`08.08.08.08` names 8.8.8.8 to a person
    reading it, so it is masked like 8.8.8.8). None when an octet is over 255: a version or a
    number, not an address."""
    try:
        octets = [int(part, 10) for part in host.split(".")]
    except ValueError:
        return None
    if len(octets) != 4 or any(o > 255 for o in octets):
        return None
    return ipaddress.IPv4Address(".".join(str(o) for o in octets))


def _parse_ipv6(text: str) -> ipaddress.IPv6Address | None:
    try:
        return ipaddress.IPv6Address(text)
    except ValueError:
        return None


def mask_ip_addresses(text: str) -> str:
    """Replace every observed IP address (and the port after it) with <redacted>, in every
    diagnostics output (#144). The Local AI connection check lists the remote addresses Ollama
    connected to; where a person's computer talks is theirs. Loopback stays: it says nothing.
    The sentence around the address keeps its meaning ("a public address", "another computer on
    your network")."""

    def v4(m: re.Match[str]) -> str:
        ip = _parse_ipv4(m.group(0).split(":", 1)[0])
        if ip is None:
            return m.group(0)
        return m.group(0) if _is_kept_ip(ip) else REDACTED

    def v6_bracket(m: re.Match[str]) -> str:
        ip = _parse_ipv6(m.group(1))
        if ip is None:
            return m.group(0)
        return m.group(0) if _is_kept_ip(ip) else REDACTED

    def v6_bare(m: re.Match[str]) -> str:
        raw = m.group(0)
        core = raw.rstrip(":.")
        ip = _parse_ipv6(core)
        if ip is None:
            # A full eight-group address with its port and no brackets
            # (`2a00:1450:4001:82f:1:2:3:4:443`) does not parse whole; without the last
            # decimal group it does, and that group is the port.
            head, _, port = core.rpartition(":")
            if port.isdigit() and len(port) <= 5:
                ip = _parse_ipv6(head)
            if ip is None:
                return raw  # a clock time or other colon text
        return raw if _is_kept_ip(ip) else REDACTED + raw[len(core):]

    out = _IPV6_BRACKET.sub(v6_bracket, text)
    out = _IPV6_BARE.sub(v6_bare, out)
    return _IPV4.sub(v4, out)


# How a saved value can be written once something has escaped it (D-PRIV-797). A log line can
# carry the value inside JSON inside JSON, and each layer doubles every backslash and puts one
# more in front of every quote, so no fixed list of escaped spellings is complete. The pattern
# below matches the value at EVERY depth instead: a backslash in the value is one or more
# backslashes in the text, a quote or slash may have any number in front of it, and a character
# an encoder writes as an escape (`\u00e9`, `\xe9`, `\n`) matches in that form too.
_SHORT_ESCAPES = {"\n": "n", "\r": "r", "\t": "t", "\b": "b", "\f": "f"}
# What no encoder rewrites: letters, digits, hyphen and underscore. Everything else in a saved
# key (`+`, `=`, `&`, `<`, a quote, a backslash) is written some other way by some encoder: Go and
# Jinja JSON (`\u0026`), .NET JSON (`\u002B`), URL (`%2B`), HTML (`&amp;`). So a key is known by
# its plain runs, never by a list of escapes (D-PRIV-797 round 2, D-SEC-20).
_PLAIN_RUN = re.compile(r"[A-Za-z0-9_-]+")
# A plain run this long, taken from a saved key, does not occur by chance: on its own it is
# enough to mask the text around it.
FRAGMENT_MIN_CHARS = 12
# Shorter runs count only together, in the key's order: at least this many plain characters.
SEQUENCE_MIN_CHARS = 8
# How much text one rewritten character of a key may take between two plain runs (`\u0026`
# three layers deep is 13 characters).
GAP_CHARS_PER_CHAR = 24
# What an encoded value is made of around a plain run (base64, URL and backslash escapes), and
# an HTML entity (`&lt;`, `&#34;`) standing directly before or after one.
_RUN_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-+/=.%~\\")
_ENTITY_BEFORE = re.compile(r"&#?[A-Za-z0-9]{1,8};$")
_ENTITY_AFTER = re.compile(r"&#?[A-Za-z0-9]{1,8};")


def _char_pattern(ch: str) -> str:
    """One character of a saved value, as a pattern for every way an escaper writes it."""
    literal = re.escape(ch)
    if ch == "\\":
        return r"\\+"
    if ch in "\"'/":
        return r"\\*" + literal
    cp = ord(ch)
    if 0x20 <= cp < 0x7F:
        return literal
    forms = [literal]
    if cp <= 0xFFFF:
        forms.append(rf"\\+u{cp:04x}")
    else:
        high, low = 0xD800 + ((cp - 0x10000) >> 10), 0xDC00 + ((cp - 0x10000) & 0x3FF)
        forms.append(rf"\\+u{high:04x}\\+u{low:04x}")
    forms.append(rf"\\+U{cp:08x}")
    if cp <= 0xFF:
        forms.append(rf"\\+x{cp:02x}")
    if ch in _SHORT_ESCAPES:
        forms.append(r"\\+" + _SHORT_ESCAPES[ch])
    return "(?:" + "|".join(forms) + ")"


def escaped_value_pattern(values: Iterable[str]) -> re.Pattern[str] | None:
    """One pattern for the given values at every escaping depth, longest value first so a value
    that contains another is masked whole. None when there is nothing to match."""
    ordered = sorted({v for v in values if v}, key=len, reverse=True)
    if not ordered:
        return None
    return re.compile(
        "|".join("".join(_char_pattern(ch) for ch in v) for v in ordered), re.IGNORECASE
    )


def key_fragments(value: str) -> list[str]:
    """Every plain run of a saved key long enough to mask on its own, longest first. A key that
    is one plain run has none: the exact match already is that run."""
    runs = _PLAIN_RUN.findall(value)
    if len(runs) == 1 and runs[0] == value:
        return []
    return sorted({r for r in runs if len(r) >= FRAGMENT_MIN_CHARS}, key=len, reverse=True)


def key_sequence_pattern(value: str) -> re.Pattern[str] | None:
    """A saved key as its plain runs in order with a bounded gap where each rewritten character
    was, whatever it was rewritten to. This is what finds a key with no long run at all
    (`ab12"cd34"ef56`) in an encoding nobody listed. None for a key that is one plain run, or
    whose plain characters are too few to be told from ordinary text."""
    pieces: list[str] = []
    pos = plain = 0
    for match in _PLAIN_RUN.finditer(value):
        between = match.start() - pos
        if pieces and between:
            pieces.append(rf"[^\n]{{1,{between * GAP_CHARS_PER_CHAR}}}?")
        pieces.append(re.escape(match.group(0)))
        plain += len(match.group(0))
        pos = match.end()
    runs = sum(1 for piece in pieces if not piece.startswith("[^"))
    if runs < 2 or plain < SEQUENCE_MIN_CHARS:
        return None
    return re.compile("".join(pieces))


def _mask_spans(text: str, spans: Iterable[tuple[int, int]]) -> str:
    """Mask each span widened to the unbroken run of encoded-value characters around it, so
    what an encoder made of the key's first and last characters goes with it."""
    parts: list[str] = []
    pos = 0
    for start, end in sorted(spans):
        if start < pos:
            continue
        while True:
            before, after = start, end
            while start > pos and text[start - 1] in _RUN_CHARS:
                start -= 1
            while end < len(text) and text[end] in _RUN_CHARS:
                end += 1
            entity = _ENTITY_BEFORE.search(text, max(pos, start - 10), start)
            if entity:
                start = entity.start()
            entity = _ENTITY_AFTER.match(text, end)
            if entity:
                end = entity.end()
            if (start, end) == (before, after):
                break
        parts += [text[pos:start], REDACTED]
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def _mask_runs(text: str, fragment: str) -> str:
    """Mask every unbroken run of encoded-value characters that contains `fragment`. This is
    the allowlist side of the scrubber (D-SEC-20): a saved value in an encoding nobody listed
    still shows its plain runs, so the run around each goes, whatever the encoding."""
    spans: list[tuple[int, int]] = []
    pos = 0
    while (found := text.find(fragment, pos)) != -1:
        spans.append((found, found + len(fragment)))
        pos = found + len(fragment)
    return _mask_spans(text, spans) if spans else text


def make_scrubber(
    redaction: Mapping[str, str] | None, secrets: Iterable[str] = (), *,
    addresses: Iterable[str] = (),
) -> Scrubber:
    """Token masking always, plus every saved key value whatever its shape (a key that matches
    no token pattern must still never ride out in a log line) and however often the line around
    it was escaped (D-PRIV-797); employer redaction when confidential mode supplied a map."""
    from kestrel.privacy import EmployerMap, from_pairs

    mapping = (redaction if isinstance(redaction, EmployerMap)
               else from_pairs(dict(redaction or {}).items()))
    secret_values = {v for v in secrets if v and len(v) >= MIN_SECRET_CHARS}
    raw = set(secret_values)
    addresses = set(addresses)
    short_hosts = {
        value for value in addresses if value and len(value) < MIN_SECRET_CHARS
    }
    raw.update(value for value in addresses if len(value) >= MIN_SECRET_CHARS)
    values = sorted(raw, key=len, reverse=True)
    # A value that is one plain run is found by the exact match; any other value also goes
    # through the any-depth pattern. Every saved key is then masked by its plain runs, in an
    # encoding nobody listed: the runs in order (the sequence), and each long run on its own.
    escapable = [v for v in values if not _PLAIN_RUN.fullmatch(v)]
    pattern = escaped_value_pattern(escapable)
    keys = sorted(secret_values, key=len, reverse=True)
    sequences = [p for p in (key_sequence_pattern(v) for v in keys) if p is not None]
    fragments: list[str] = sorted(
        {f for v in keys for f in key_fragments(v)}, key=len, reverse=True
    )

    def scrub(text: str) -> str:
        out = text
        for v in values:
            out = out.replace(v, REDACTED)
        if pattern is not None:
            out = pattern.sub(REDACTED, out)
        for sequence in sequences:
            out = _mask_spans(out, [m.span() for m in sequence.finditer(out)])
        for fragment in fragments:
            out = _mask_runs(out, fragment)
        for host in short_hosts:
            out = re.sub(r"(?<![\w.-])" + re.escape(host) + r"(?![\w.-])", REDACTED, out)
        return mask_ip_addresses(
            mask_tokens(redact_text(out, mapping, enabled=bool(mapping)) or ""))

    return scrub


def scrub_then_cut(scrub: Scrubber, text: str, limit: int) -> str:
    """`text` scrubbed whole, then cut to `limit` characters: the one way a bounded field of
    the bundle is shortened (D-PRIV-812). Cutting first hides the end of a saved key from the
    scrubber, which then leaves the key's first part in the file."""
    return scrub(text)[:limit]


def _is_secret_key(name: str) -> bool:
    lowered = name.lower()
    return any(word in lowered for word in SECRET_KEY_WORDS)


def redact_tree(value: Any) -> Any:
    """Walk a dumped settings tree: a string under a key named like a secret, or a string that
    looks like one, becomes <redacted>. Numbers, booleans and None are never secrets and stay, so
    `max_tokens: 2048` and an unset `api_key: null` both still read."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            if key in KEEP_KEYS:
                out[key] = item
            elif _is_secret_key(key) and isinstance(item, str):
                out[key] = REDACTED
            else:
                out[key] = redact_tree(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_tree(v) for v in value]
    if isinstance(value, str):
        return mask_tokens(value)  # a key pasted into a header or a note, masked in place
    return value


# ----------------------------------------------------------------------------------- members
def _json(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=False, default=str)


def readme_text() -> str:
    lines = [
        f"Kestrel diagnostics bundle, version {kestrel.__version__}",
        "",
        "Contents",
        *(f"  {name:<24} {what}" for name, what in CONTENTS),
        "",
        "Never included",
        *(f"  - {item}" for item in EXCLUDED),
        "",
        "Every text file was passed through the same scrubber: bearer and API tokens are",
        "masked and, in confidential mode, the current employer is replaced by the operator's",
        "placeholder. Observed network addresses are hidden too.",
    ]
    return "\n".join(lines) + "\n"


def _hardware() -> dict[str, Any]:
    try:
        from kestrel.services.setup_state import detected_hardware

        return dict(detected_hardware().model_dump())
    except Exception as exc:  # detection shells out; a failure is a line in the bundle, not a 500
        log.warning("diagnostics_hardware_failed", error=str(exc))
        return {"error": f"{type(exc).__name__}: {exc}"}


def _active_profile() -> dict[str, Any] | None:
    try:
        from kestrel.llm.profiles import load_active_profile

        active = load_active_profile()
    except Exception as exc:  # a corrupt record is reported, not fatal
        log.warning("diagnostics_profile_failed", error=str(exc))
        return {"error": f"{type(exc).__name__}: {exc}"}
    if active is None:
        return None
    return {"profile": active.profile, "reason": active.reason, "chosen_at": active.chosen_at}


def _schema_revision() -> str | None:
    from kestrel.db import migrate

    try:
        return migrate.current_revision()
    except Exception as exc:  # a locked or corrupt file is itself a finding
        log.warning("diagnostics_revision_failed", error=str(exc))
        return f"error: {type(exc).__name__}: {exc}"


def _hosted_state(settings: Settings) -> dict[str, Any]:
    from kestrel.llm.providers import secret_present

    llm = settings.llm
    return {
        "enabled": llm.hosted_mode.enabled,
        "acknowledged": bool(llm.hosted_mode.acknowledged_at),
        "active": llm.hosted_mode.active,
        "redact_confidential": llm.hosted_mode.redact_confidential,
        "hosted_tiers": {
            tier: {"backend": cfg.backend, "model": cfg.model}
            for tier, cfg in llm.hosted_tiers.items()
        },
        "effective_tiers": {
            tier: {"backend": cfg.backend, "model": cfg.model} for tier, cfg in llm.tiers.items()
        },
        "backends": {
            name: {
                "provider": b.provider,
                "protocol": b.protocol,
                "external": b.external,
                "base_url": b.base_url,
                "api_key_env": b.api_key_env,
                "key_present": bool(b.api_key) or secret_present(b.api_key_env),
            }
            for name, b in llm.backends.items()
        },
    }


def _connect() -> sqlite3.Connection | None:
    """A connection to the database for the bundle, or None when there is none yet or the
    database file is one Kestrel does not read into something shared (paths.database_refusal:
    a link, a second name, not a regular file). Only the file itself is checked, so a data
    folder moved behind a link still reports as usual."""
    db = paths.db_path()
    if not db.exists() or paths.database_refusal(db) is not None:
        return None
    conn = sqlite3.connect(str(db), timeout=5.0)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def _grouped(conn: sqlite3.Connection, table: str, column: str) -> dict[str, int] | str:
    try:
        rows = conn.execute(
            f"SELECT {column} AS k, COUNT(*) AS n FROM {table} GROUP BY {column} ORDER BY {column}"  # noqa: S608  identifiers are code constants, values are bound
        ).fetchall()
    except sqlite3.Error as exc:
        return f"unavailable: {exc}"
    return {str(r["k"]): int(r["n"]) for r in rows}


def _count(conn: sqlite3.Connection, table: str) -> int | str:
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608  identifiers are code constants, values are bound
    except sqlite3.Error as exc:
        return f"unavailable: {exc}"


def _loads(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


CUSTOM_RULE = "custom"


def shipped_rule_ids() -> frozenset[str]:
    """The hard-blocker ids in the SHIPPED default filters.yml (packaged, never the operator's
    copy). Only these are named in the zip (review finding 8): an operator-written id such as
    `exclude_<employer>` can carry a name, so every other id is counted as "custom"."""
    import yaml

    from kestrel import paths
    from kestrel.rules import helpers

    try:
        with paths.resource_path(paths.packaged_config() / "filters.yml") as p:
            filters = helpers.load_filters(str(p))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        log.warning("shipped_filters_unreadable", error=f"{type(exc).__name__}: {exc}")
        return frozenset()
    return frozenset(
        str(rule.get("id")) for _track, kind, rule in helpers.iter_rules(filters)
        if kind == "hard_blockers" and isinstance(rule, dict) and rule.get("id")
    )


def tier0_rejects_by_rule(conn: sqlite3.Connection) -> dict[str, int] | str:
    """Roles Tier 0 set aside, counted by rule name only (D-UI-67). Tier 0 stores
    `blocker:<rule id>: <detail>`; the detail can quote the posting's title, so only the rule id
    is read out, and only when it is a rule the shipped default filters name. Any other id (the
    operator's own rule, which may name an employer) is "custom" (finding 8); a reason that is
    not a blocker at all is "unknown". No titles, no orgs, no counts per role."""
    try:
        rows = conn.execute(
            "SELECT stage_reason FROM opportunity WHERE stage = 't0_reject'"
        ).fetchall()
    except sqlite3.Error as exc:
        return f"unavailable: {exc}"
    shipped = shipped_rule_ids()
    out: dict[str, int] = {}
    for (reason,) in rows:
        text = str(reason or "")
        rule = "unknown"
        if text.startswith("blocker:"):
            head = text[len("blocker:"):].split(":", 1)[0].strip()
            rule = head if head in shipped else CUSTOM_RULE
        out[rule] = out.get(rule, 0) + 1
    return dict(sorted(out.items()))


def table_counts(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "opportunities_by_stage": _grouped(conn, "opportunity", "stage"),
        "tier0_rejects_by_rule": tier0_rejects_by_rule(conn),
        "evaluations_by_tier": _grouped(conn, "evaluation", "tier"),
        # Model ids only (never a title or org), so "did Score again use the model I picked?"
        # is answerable from the bundle.
        "evaluations_by_model": _grouped(conn, "evaluation", "model"),
        "pursuits_by_status": _grouped(conn, "pursuit", "status"),
        "labels": _count(conn, "label"),
        "quarantine": _count(conn, "quarantine"),
        "runs": _count(conn, "run"),
        "scrape_runs_by_status": _grouped(conn, "scrape_run", "status"),
        "transmissions_by_status": _grouped(conn, "frontier_transmission", "status"),
    }


_TASK_FLAGS = ("rescore", "requested", "score_stub", "tier0_override", "changed", "lane",
               "deferred")


def task_rows(
    conn: sqlite3.Connection, scrub: Scrubber, *, conservative: bool = False
) -> dict[str, Any] | str:
    """Live and recent work: counts of tasks by type and status, the live ones by type, and the
    newest TASK_ROWS tasks with their status, attempts, last error (cut and scrubbed) and which
    operator flags they carry. Role ids only: no posting text, title, organization or payload
    values, so a Score again that went nowhere can be read from the file. `conservative` withholds
    the last error (an exception can quote model output), as quarantine_rows does."""
    try:
        by = conn.execute(
            "SELECT type, status, COUNT(*) AS n FROM task GROUP BY type, status "
            "ORDER BY type, status"
        ).fetchall()
        rows = conn.execute(
            "SELECT id, type, status, priority, attempts, last_error, created_at, updated_at, "  # noqa: S608  identifiers are code constants, values are bound
            "payload FROM task ORDER BY updated_at DESC, id DESC "
            f"LIMIT {TASK_ROWS}"
        ).fetchall()
    except sqlite3.Error as exc:
        return f"unavailable: {exc}"
    live: dict[str, int] = {}
    for r in by:
        if r["status"] in ("pending", "leased"):
            live[r["type"]] = live.get(r["type"], 0) + int(r["n"])
    deferred = int(conn.execute(  # held by the queue's own mark (#154): waiting, not retrying
        "SELECT COUNT(*) FROM task WHERE status = 'pending' "
        "AND json_extract(payload, '$.deferred') = 1"
    ).fetchone()[0])
    recent = []
    for r in rows:
        payload = _loads(r["payload"])
        payload = payload if isinstance(payload, dict) else {}
        err = str(r["last_error"] or "")
        recent.append({
            "id": r["id"], "type": r["type"], "status": r["status"], "priority": r["priority"],
            "attempts": r["attempts"], "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "opportunity_id": payload.get("opportunity_id")
            if isinstance(payload.get("opportunity_id"), int) else None,
            "flags": [k for k in _TASK_FLAGS if payload.get(k)],
            "model_override": bool(payload.get("model_override")),
            "online_approval": "online_approval" in payload,
            "last_error": None if not err else (
                WITHHELD if conservative else scrub_then_cut(scrub, err, TASK_ERROR_CHARS)),
        })
    return {
        "by_type_and_status": {f"{r['type']}/{r['status']}": int(r["n"]) for r in by},
        "live_by_type": live,
        "deferred": deferred,
        "recent_note": f"newest {TASK_ROWS} tasks; role ids only, no posting text",
        "recent": recent,
    }


def recent_runs(conn: sqlite3.Connection) -> list[dict[str, Any]] | str:
    try:
        rows = conn.execute(
            "SELECT id, name, status, mode, counts, started_at, finished_at FROM run "  # noqa: S608  identifiers are code constants, values are bound
            f"ORDER BY id DESC LIMIT {RUN_ROWS}"
        ).fetchall()
    except sqlite3.Error as exc:
        return f"unavailable: {exc}"
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "status": r["status"],
            "mode": r["mode"],
            "counts": _loads(r["counts"]),
            "started_at": r["started_at"],
            "finished_at": r["finished_at"],
        }
        for r in rows
    ]


def recent_scrape_runs(conn: sqlite3.Connection, scrub: Scrubber) -> list[dict[str, Any]] | str:
    try:
        rows = conn.execute(
            "SELECT s.id, src.kind, s.status, s.counts, s.started_at, s.finished_at, s.error "  # noqa: S608  identifiers are code constants, values are bound
            "FROM scrape_run s LEFT JOIN source src ON src.id = s.source_id "
            f"ORDER BY s.id DESC LIMIT {SCRAPE_RUN_ROWS}"
        ).fetchall()
    except sqlite3.Error as exc:
        return f"unavailable: {exc}"
    out = []
    for r in rows:
        loaded = _loads(r["counts"])
        counts = loaded if isinstance(loaded, dict) else {}
        # D-SRC-17: the sample names postings that were skipped, not kept; the bundle's titles
        # and organizations are those of kept roles (roles.json, D-UI-205).
        counts = {k: v for k, v in counts.items() if k != _TITLE_SAMPLE_KEY}
        out.append({
            "id": r["id"],
            "source_kind": r["kind"],
            "status": r["status"],
            "counts": counts,
            "dropped_outside_area": counts.get("dropped_outside_area", 0),
            "dropped_unrelated_title": counts.get("dropped_unrelated_title", 0),
            "started_at": r["started_at"],
            "finished_at": r["finished_at"],
            "error": scrub(r["error"]) if r["error"] else None,
        })
    return out


WITHHELD = "withheld: Kestrel could not confirm your current employer would be hidden"


def quarantine_rows(
    conn: sqlite3.Connection | None, scrub: Scrubber, *, conservative: bool = False
) -> dict[str, Any]:
    """The newest quarantine rows. `conservative` leaves out every excerpt of model output (the
    raw response and the error text, either of which can quote a posting) and keeps the
    counts, tier, model and time: used when confidential mode cannot be honored."""
    if conn is None:
        return {"note": "database not initialized", "rows": []}
    try:
        rows = conn.execute(
            "SELECT id, opportunity_id, tier, model, error, attempts, created_at, raw_response "  # noqa: S608  identifiers are code constants, values are bound
            f"FROM quarantine ORDER BY id DESC LIMIT {QUARANTINE_ROWS}"
        ).fetchall()
    except sqlite3.Error as exc:
        return {"note": f"unavailable: {exc}", "rows": []}
    out = []
    for r in rows:
        raw = r["raw_response"] or ""
        shown = WITHHELD if conservative else scrub_then_cut(scrub, raw, RAW_RESPONSE_CHARS)
        out.append(
            {
                "id": r["id"],
                "opportunity_id": r["opportunity_id"],
                "tier": r["tier"],
                "model": r["model"],
                "error": (WITHHELD if conservative else scrub(r["error"])) if r["error"] else None,
                "attempts": r["attempts"],
                "created_at": r["created_at"],
                "raw_response": shown,
                "raw_response_truncated": len(raw) > RAW_RESPONSE_CHARS,
            }
        )
    note = f"last {QUARANTINE_ROWS} rows; raw_response cut to {RAW_RESPONSE_CHARS} characters"
    if conservative:
        note = f"last {QUARANTINE_ROWS} rows; excerpts {WITHHELD}"
    return {"note": note, "rows": out}


def role_rows(
    conn: sqlite3.Connection | None, scrub: Scrubber, *, conservative: bool = False
) -> dict[str, Any]:
    """The newest roles with what the filters and each scoring pass decided, so a role ID the
    operator reads off its Evaluation tab can be looked up (owner round 14). Posting text, the
    model's prose and anything about the operator stay out. `conservative` (confidential mode
    that cannot be honored) withholds titles and organizations."""
    if conn is None:
        return {"note": "database not initialized", "rows": []}
    from urllib.parse import urlparse

    try:
        opps = conn.execute(
            "SELECT id, title, org_name, location_raw, country, state, city, remote_type, stage, "  # noqa: S608  identifiers are code constants, values are bound
            "stage_reason, url, first_seen_at, date_posted FROM opportunity "
            "WHERE source_id IS NULL OR source_id NOT IN "  # Remotive's terms (D-SRC-19)
            f"(SELECT id FROM source WHERE kind IN {NO_EXPORT_SQL}) "
            f"ORDER BY id DESC LIMIT {ROLE_ROWS}"
        ).fetchall()
        ids = [r["id"] for r in opps]
        evs: dict[int, list[dict[str, Any]]] = {}
        if ids:
            marks = ",".join("?" * len(ids))
            for e in conn.execute(
                "SELECT opportunity_id, tier, model, prompt_version, verdict, score, "  # noqa: S608  identifiers are code constants, values are bound
                "weighted_score, needs_review, dimensions, legitimacy, created_at "
                f"FROM evaluation WHERE opportunity_id IN ({marks}) ORDER BY id", ids
            ).fetchall():
                legit = _loads(e["legitimacy"]) or {}
                signals = legit.get("signals") if isinstance(legit, dict) else None
                dims = _loads(e["dimensions"])
                evs.setdefault(e["opportunity_id"], []).append({
                    "tier": e["tier"], "model": e["model"], "prompt": e["prompt_version"],
                    "verdict": e["verdict"], "score": e["score"],
                    "weighted_score": e["weighted_score"], "needs_review": bool(e["needs_review"]),
                    "dimensions": {k: v.get("score") if isinstance(v, dict) else v
                                   for k, v in dims.items()} if isinstance(dims, dict) else None,
                    "signals": [s.get("kind") if isinstance(s, dict) else s
                                for s in signals] if isinstance(signals, list) else None,
                    "created_at": e["created_at"],
                })
    except sqlite3.Error as exc:
        return {"note": f"unavailable: {exc}", "rows": []}
    out = []
    for r in opps:
        out.append({
            "id": r["id"],
            "title": WITHHELD if conservative else scrub(r["title"] or ""),
            "org": WITHHELD if conservative else scrub(r["org_name"] or ""),
            "location_raw": r["location_raw"], "country": r["country"], "state": r["state"],
            "city": r["city"], "remote_type": r["remote_type"], "stage": r["stage"],
            # A site name ("acme.wd5.myworkdayjobs.com") or a set-aside reason can name the
            # employer: scrubbed, and withheld with the title when confidential mode cannot be
            # honored (round 14 review).
            "stage_reason": (WITHHELD if conservative else scrub(r["stage_reason"]))
            if r["stage_reason"] else None,
            "site": (WITHHELD if conservative else scrub(urlparse(r["url"]).hostname or ""))
            if r["url"] else None,
            "first_seen_at": r["first_seen_at"], "date_posted": r["date_posted"],
            "evaluations": evs.get(r["id"], []),
        })
    return {"note": f"newest {ROLE_ROWS} roles by ID; no posting text", "rows": out}


def install_id_value(conn: sqlite3.Connection) -> str | None:
    """The full install ID (D-INST-4), or None when there is none or it is damaged. Read only,
    through the same typed allowlist the app uses: the bundle never writes one."""
    from kestrel.services import install_id

    rec = install_id.read_record_sync(conn)
    return rec["id"] if rec else None


def _desktop_bridge() -> dict[str, Any]:
    from kestrel.desktop import bridge_check

    return bridge_check.summary()


CODES_SEEN_DAYS = 14  # summary.json "codes_seen": how far back the counts go (D-ERR-982)
CODES_SEEN_MAX = 50  # and how many codes it lists, the most frequent first


def _clock() -> datetime:
    """The module's own clock, patched by tests (D-TEST-2)."""
    return datetime.now(UTC)


def _when(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def codes_seen(
    conn: sqlite3.Connection | None, logs: Iterable[tuple[str, bytes]], *, now: datetime,
) -> dict[str, Any]:
    """The error codes seen in the last CODES_SEEN_DAYS days, with how often and when last
    (#174 batch F, D-ERR-982). Read from structured fields only, never from text: the
    `error_code` field of a log line (each whole line is parsed as JSON first, then only that
    field is read; nothing else from the line is kept), the `[code]` line of a stored task
    failure (errors.shown_code) and the code stored with a source run (failure_code.stored_code).
    Only registered codes count (error_codes.lookup), so nothing but a code, a count and a time
    leaves this function, and the list is cut only after counting (KF-077)."""
    from kestrel.error_codes import lookup
    from kestrel.errors import shown_code
    from kestrel.ingest.failure_code import stored_code

    since = now - timedelta(days=CODES_SEEN_DAYS)
    seen: dict[str, list[Any]] = {}

    def add(code: object, when: datetime | None) -> None:
        if not isinstance(code, str) or when is None or when < since or when > now:
            return
        if lookup(code) is None:
            return
        entry = seen.setdefault(code, [0, when])
        entry[0] += 1
        entry[1] = max(entry[1], when)

    for _name, data in logs:
        for line in data.decode("utf-8", errors="replace").splitlines():
            brace = line.find("{")
            if brace < 0:
                continue
            try:
                record = json.loads(line[brace:])
            except ValueError:
                continue
            if isinstance(record, dict):
                add(record.get("error_code"), _when(record.get("timestamp")))
    if conn is not None:
        try:
            for r in conn.execute(
                "SELECT last_error, updated_at FROM task WHERE last_error LIKE ?",
                ("%[code] %",),
            ):
                add(shown_code(r["last_error"]), _when(r["updated_at"]))
            for r in conn.execute("SELECT counts, started_at FROM scrape_run"):
                add(stored_code(_loads(r["counts"])), _when(r["started_at"]))
        except sqlite3.Error as exc:
            log.warning("codes_seen_unavailable", error_type=type(exc).__name__)
    ranked = sorted(seen.items(), key=lambda kv: (-kv[1][0], kv[0]))[:CODES_SEEN_MAX]
    return {
        "window_days": CODES_SEEN_DAYS,
        "codes": [
            {"code": code, "count": n, "last_seen": when.isoformat(timespec="seconds")}
            for code, (n, when) in ranked
        ],
    }


def summary(
    settings: Settings, scrub: Scrubber, *, conservative: bool = False
) -> dict[str, Any]:
    conn = _connect()
    refused = paths.database_refusal(paths.db_path())
    # Say why the database is missing from the bundle: a refused file is not "not initialized".
    missing = f"left out: {refused}" if refused else "database not initialized"
    try:
        counts: dict[str, Any] | str = missing
        runs: list[dict[str, Any]] | str = []
        scans: list[dict[str, Any]] | str = []
        tasks: dict[str, Any] | str = missing
        iid: str | None = None
        # The same log files the bundle carries (D-SEC-55), read for their code fields only.
        seen = codes_seen(
            conn, paths.shareable_files(paths.logs_dir(), lambda rel: True), now=_clock()
        )
        if conn is not None:
            iid = install_id_value(conn)
            tasks = task_rows(conn, scrub, conservative=conservative)
            counts = table_counts(conn)
            runs = recent_runs(conn)
            scans = recent_scrape_runs(conn, scrub)
    finally:
        if conn is not None:
            conn.close()
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        # The full install ID (D-INST-4): the person saves this file and decides who sees it.
        "install_id": iid,
        "version": kestrel.__version__,
        "frozen": paths.is_frozen(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        # The desktop window's bridge under the Content-Security-Policy (D-SEC-61).
        "desktop_bridge": _desktop_bridge(),
        "os": platform.system(),
        "arch": platform.machine(),
        "data_home": str(paths.data_home()),
        "schema_revision": _schema_revision(),
        "hardware": _hardware(),
        "active_profile": _active_profile(),
        "run_mode": settings.llm.mode,
        "confidential_mode": settings.confidential_mode,
        "hosted_mode": _hosted_state(settings),
        "counts": counts,
        "runs": runs,
        "scrape_runs": scans,
        "tasks": tasks,
        "codes_seen": seen,
    }


def doctor_rows() -> dict[str, Any]:
    """The persisted report when there is one; otherwise `kestrel doctor --quick`, which probes
    Ollama with a short timeout and skips the needle test, so it finishes in seconds."""
    from kestrel.services.setup_state import load_report

    saved = load_report()
    if saved is not None:
        return {
            "source": "saved report",
            "ran_at": saved.get("ran_at"),
            "blocking": saved.get("blocking"),
            "results": [
                {
                    "name": r.get("name"),
                    "status": r.get("status"),
                    "detail": r.get("detail", ""),
                    "remediation": r.get("remediation", ""),
                }
                for r in saved["results"]
                if isinstance(r, dict)
            ],
        }
    try:
        from kestrel.doctor import run_doctor

        rep = run_doctor(quick=True)
    except Exception as exc:  # doctor must not take the bundle down with it
        log.warning("diagnostics_doctor_failed", error=str(exc))
        return {"source": "quick run", "error": f"{type(exc).__name__}: {exc}", "results": []}
    return {
        "source": "quick run",
        "ran_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "blocking": rep.has_blocking_failure,
        "results": [
            {
                "name": r.name,
                "status": r.status,
                "detail": r.detail,
                "remediation": r.remediation,
            }
            for r in rep.results
        ],
    }


def environment_names(settings: Settings) -> dict[str, Any]:
    """Which variables are set, by name only: every `api_key_env` a backend names, and every
    KESTREL_* or OLLAMA_* variable in the process environment."""
    referenced = sorted(
        {b.api_key_env for b in settings.llm.backends.values() if b.api_key_env}
    )
    prefixed = sorted(k for k in os.environ if k.startswith(("KESTREL_", "OLLAMA_")))
    from kestrel.config import get_secret

    present = {name: bool(get_secret(name)) for name in referenced}
    return {
        "api_key_env": present,
        "set": sorted(set(prefixed) | {n for n, ok in present.items() if ok}),
    }


def redacted_settings_yaml(
    settings: Settings, *, scrub: Scrubber | None = None, key_scrub: Scrubber | None = None,
) -> str:
    dumped = settings.model_dump(mode="json")
    # Details for support is this computer's own switch (D-PRIV-954): left out, not "off".
    if isinstance(dumped.get("ui"), dict):
        dumped["ui"].pop("support_details", None)
    doc = {
        "settings": redact_tree(dumped),
        "environment": environment_names(settings),
    }
    scrub = scrub or make_scrubber(None, addresses=_backend_addresses(settings))
    return yaml.safe_dump(
        _scrub_values(doc, scrub, key_scrub or make_scrubber(None)),
        sort_keys=False, allow_unicode=True, default_flow_style=False,
    )


def _scrub_values(value: Any, scrub: Scrubber, key_scrub: Scrubber) -> Any:
    if isinstance(value, dict):
        return {
            key_scrub(key) if isinstance(key, str) else key: _scrub_values(item, scrub, key_scrub)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_values(item, scrub, key_scrub) for item in value]
    return scrub(value) if isinstance(value, str) else value


def _backend_addresses(settings: Settings) -> set[str]:
    """Endpoint addresses and hosts are private regardless of where they were configured."""
    values = set()
    for backend in settings.llm.backends.values():
        address = backend.base_url
        if not address:
            continue
        values.add(address)
        try:
            host = urlsplit(address).hostname
        except ValueError:
            continue
        if host:
            values.add(host)
    return values


_ROTATED = re.compile(r"^(?P<base>.+?)\.(?P<n>\d+)$")
# "2026-11-01 09:30:00,123 WARNING MainThread ..." (logging_setup's format). A line that does not
# start this way is a continuation (a traceback) and follows the entry above it.
_LEVEL_LINE = re.compile(r"^\S+(?: \S+)? (?P<level>[A-Z]+)\b")
_KEEP_LEVELS = frozenset({"WARNING", "ERROR", "CRITICAL"})
_ENTRY_START = re.compile(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d")


def _earlier_warnings(lines: list[str]) -> tuple[list[str], bool]:
    """(the WARNING, ERROR and CRITICAL entries of `lines`, in order, each with its continuation
    lines (a traceback belongs to the error above it); whether the oldest were dropped to stay
    under LOG_EARLIER_BYTES)."""
    kept: list[str] = []
    keeping = False
    for line in lines:
        if _ENTRY_START.match(line):
            m = _LEVEL_LINE.match(line)
            keeping = bool(m and m.group("level") in _KEEP_LEVELS)
        if keeping:
            kept.append(line)
    total = sum(len(x.encode("utf-8")) + 1 for x in kept)
    if total <= LOG_EARLIER_BYTES:
        return kept, False
    drop = 0
    while total > LOG_EARLIER_BYTES:
        total -= len(kept[drop].encode("utf-8")) + 1
        drop += 1
    # Never start on the tail of a cut entry: skip to the next entry's first line.
    while drop < len(kept) and not _ENTRY_START.match(kept[drop]):
        drop += 1
    return kept[drop:], True


def window_log(lines: list[str]) -> tuple[list[str], str]:
    """(lines to keep, header) for one log, oldest line first. The newest lines are kept up to
    LOG_WINDOW_LINES lines or LOG_WINDOW_BYTES bytes; older lines are dropped except their
    warnings and errors, which come first, so the result stays in time order."""
    size = 0
    start = len(lines)
    while start > 0 and len(lines) - start < LOG_WINDOW_LINES:
        size += len(lines[start - 1].encode("utf-8")) + 1
        if size > LOG_WINDOW_BYTES:
            break
        start -= 1
    if start == 0:
        return lines, f"all {len(lines)} lines"
    earlier, capped = _earlier_warnings(lines[:start])
    cap_note = (
        f" (oldest dropped above {LOG_EARLIER_BYTES // 1_000_000} MB)" if capped else ""
    )
    header = (
        f"newest {len(lines) - start} of {len(lines)} lines plus {len(earlier)} earlier "
        f"warnings and errors{cap_note}"
    )
    return earlier + lines[start:], header


LOGS_LEFT_OUT = "logs/LEFT-OUT.txt"
LOGS_LEFT_OUT_HEAD = "Kestrel left these log files out of this bundle:"
LOGS_LINKS_NOT_FOLLOWED = (
    "Kestrel does not follow links when it collects logs: a link is left out, and so is "
    "whatever it leads to."
)


def log_tails(scrub: Scrubber) -> list[tuple[str, str]]:
    """(zip member name, scrubbed text) for each log under the log folder. A rotated file
    (kestrel.log.1, .2 ...) is older text of the same log, so it is folded in ahead of the current
    file rather than listed apart. Every included line, header too, goes through `scrub`."""
    # Every log comes through paths.shareable_files (D-SEC-55): a regular file with a single
    # name, found and read without following a link, so a link or hard link planted in the log
    # folder (logs/kestrel.log.3 -> some other file) never puts that file in the bundle.
    groups: dict[str, list[tuple[int, bytes]]] = {}
    notes: dict[str, list[str]] = {}  # never windowed away: an unreadable file is always said

    def _base(name: str) -> tuple[str, int]:
        m = _ROTATED.match(name)
        return (m.group("base"), int(m.group("n"))) if m else (name, 0)

    left_out: list[str] = []

    def _unreadable(name: str, why: str) -> None:
        shown = name or "the logs folder"
        left_out.append(f"{shown}: {why}.")
        if not name:
            return
        base = _base(name)[0]
        groups.setdefault(base, [])
        notes.setdefault(base, []).append(f"# {name} left out: {why}")

    for name, data in paths.shareable_files(paths.logs_dir(), lambda rel: True,
                                            unreadable=_unreadable):
        base, n = _base(name)
        groups.setdefault(base, []).append((n, data))
    out: list[tuple[str, str]] = []
    if left_out:
        # One entry that names every log left out, whatever group it belongs to (D-SEC-55).
        out.append((LOGS_LEFT_OUT, scrub("\n".join(
            [LOGS_LEFT_OUT_HEAD, *(f"- {item}" for item in left_out), LOGS_LINKS_NOT_FOLLOWED]
        ) + "\n")))
    for base in sorted(groups):
        lines: list[str] = []
        # Highest number is the oldest rotation; number 0 is the current file, written last.
        for _n, data in sorted(groups[base], key=lambda item: -item[0]):
            lines.extend(data.decode("utf-8", errors="replace").splitlines())
        kept, why = window_log(lines)
        head = "\n".join([f"# {base}: {why}", *notes.get(base, [])])
        out.append((f"logs/{base}", scrub(head + "\n" + "\n".join(kept) + "\n")))
    return out


def packages_text() -> str:
    names: set[str] = set()
    for dist in distributions():
        name = dist.metadata["Name"] if dist.metadata else None
        if name:
            names.add(f"{name}=={dist.version}")
    return "\n".join(sorted(names, key=str.lower)) + "\n"


# ------------------------------------------------------------------------------------- build
def build_bundle(
    settings: Settings,
    *,
    out_dir: str | Path,
    redaction: Mapping[str, str] | None = None,
    conservative: bool = False,
    unscored_counts: Mapping[str, int] | None = None,
) -> Path:
    """Write the zip under `out_dir` and return its path. `redaction` is the confidential-mode
    map (web/redact.redaction_map) when that mode is on; the caller resolves it on the event loop
    and this function runs in a thread. `conservative` drops the quarantine excerpts (see
    quarantine_rows) for a caller that cannot guarantee the employer is hidden.
    `unscored_counts` is the count of roles with no score per reason key (kestrel.web.unscored.
    reason_counts), resolved by the caller on the event loop like `redaction`; None writes the
    file saying the counts were not taken."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    archive = _unique_archive(out)
    secrets = saved_secret_values()
    key_scrub = make_scrubber(redaction, secrets)
    scrub = make_scrubber(redaction, secrets, addresses=_backend_addresses(settings))
    conn = _connect()
    try:
        quarantine = quarantine_rows(conn, scrub, conservative=conservative)
        roles = role_rows(conn, scrub, conservative=conservative)
    finally:
        if conn is not None:
            conn.close()
    # Built under a name the save and reveal routes never match, then renamed into place in one
    # step: a failure part way leaves no corrupt zip in the operator's Downloads folder.
    part = archive.with_name(f".{archive.name}.part")
    finished = False
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("README.txt", readme_text())
            z.writestr("summary.json", _json(_scrub_values(
                summary(settings, scrub, conservative=conservative), scrub, key_scrub,
            )))
            z.writestr("doctor.json", _json(_scrub_values(doctor_rows(), scrub, key_scrub)))
            z.writestr("settings.redacted.yml", redacted_settings_yaml(
                settings, scrub=scrub, key_scrub=key_scrub,
            ))
            for name, text in log_tails(scrub):
                z.writestr(name, text)
            z.writestr("quarantine.json", _json(_scrub_values(quarantine, scrub, key_scrub)))
            z.writestr("roles.json", _json(_scrub_values(roles, scrub, key_scrub)))
            z.writestr("unscored.json", _json(unscored_file(unscored_counts)))
            z.writestr("packages.txt", packages_text())
        os.replace(part, archive)
        finished = True
    finally:
        if not finished:
            part.unlink(missing_ok=True)
    return archive


UNSCORED_NOTE = (
    "Roles with no score, counted by reason. The keys are the reasons Pipeline shows; t0_reject "
    "and t1_reject are roles set aside by a rule or by the quick screen."
)


def unscored_file(counts: Mapping[str, int] | None) -> dict[str, Any]:
    """unscored.json: reason keys and whole numbers only. Anything else in `counts` is dropped,
    so no title, organization or posting text can reach the file through it."""
    if counts is None:
        return {"note": UNSCORED_NOTE, "counts": "not counted"}
    kept = {
        str(k): int(v) for k, v in counts.items()
        if isinstance(k, str) and re.fullmatch(r"[a-z0-9_]{1,32}", k)
        and isinstance(v, int) and not isinstance(v, bool)
    }
    return {"note": UNSCORED_NOTE, "counts": dict(sorted(kept.items()))}


def _unique_archive(out: Path) -> Path:
    """A name to the second, with a counter when two saves land in the same second, so a second
    save never overwrites the first."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    base = f"kestrel-diagnostics-{kestrel.__version__}-{stamp}"
    archive = out / f"{base}.zip"
    n = 2
    while archive.exists():
        archive = out / f"{base}-{n}.zip"
        n += 1
    return archive


def build_bundle_to_temp(
    settings: Settings, *, redaction: Mapping[str, str] | None = None, conservative: bool = False,
    unscored_counts: Mapping[str, int] | None = None,
) -> Path:
    """The same zip in a private temp directory for the web route to stream and then discard
    through `discard_bundle`; a failure during the build removes the directory itself."""
    staging = Path(tempfile.mkdtemp(prefix=_TEMP_PREFIX))
    try:
        return build_bundle(
            settings, out_dir=staging, redaction=redaction, conservative=conservative,
            unscored_counts=unscored_counts,
        )
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def discard_bundle(archive: str | Path) -> None:
    """Remove the archive and, only when its parent is a staging directory this module named,
    that directory; any other parent keeps everything but the file."""
    p = Path(archive)
    parent = p.parent
    if parent.name.startswith(_TEMP_PREFIX) and parent.parent == Path(tempfile.gettempdir()):
        shutil.rmtree(parent, ignore_errors=True)
        return
    p.unlink(missing_ok=True)
