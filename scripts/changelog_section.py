"""Print one version's section from a Keep a Changelog file.

Usage: python scripts/changelog_section.py <version> [--file CHANGELOG.md] [--allow-unreleased]

The release workflow uses this for the GitHub Release body; build_latest_json.py reuses
`list_sections` for the update feed. Exit 1 with a message on stderr when the section is missing
or empty.
`--allow-unreleased` lets a prerelease version (one containing "-") fall back to the `[Unreleased]`
section when it has no section of its own; a stable version never does.
`--check-summary` instead checks the section's `### In short` block (D-REL-1130) and exits 1 with
one line per problem; `--check-release` does the same but requires the block only from 0.7.6 on.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

_HEADING = re.compile(r"^## \[(?P<version>[^\]]+)\](?:\s*-\s*(?P<date>\S+))?[ \t]*$")


def _split(text: str) -> list[tuple[str, str, str]]:
    """Every `## [x]` section as (version, date, body), in file order, Unreleased included."""
    found: list[tuple[str, str, list[str]]] = []
    for line in text.splitlines():
        match = _HEADING.match(line)
        if match:
            found.append((match["version"].strip(), match["date"] or "", []))
        elif found:
            found[-1][2].append(line)
    return [(v.removeprefix("v"), d, "\n".join(body).strip()) for v, d, body in found]


def list_sections(text: str) -> list[tuple[str, str, str]]:
    """Released sections as (version, date, body), file order, `[Unreleased]` skipped."""
    return [s for s in _split(text) if s[0].lower() != "unreleased"]


def drop_empty_unreleased(text: str) -> str:
    """The changelog without an empty `## [Unreleased]` section (D-UPD-12). Empty means no line
    under the heading other than blanks and `###` sub-headings. A section with entries, and a file
    with no such heading, come back unchanged."""
    lines = text.splitlines(keepends=True)
    start = None
    for i, ln in enumerate(lines):
        m = _HEADING.match(ln.rstrip("\r\n"))
        if m and m["version"].strip().lower() == "unreleased":
            start = i
            break
    if start is None:
        return text
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    if any(ln.strip() and not ln.startswith("###") for ln in lines[start + 1 : end]):
        return text
    return "".join(lines[:start] + lines[end:])


def _utc_day(stamp: str) -> date | None:
    """The UTC calendar day of an ISO timestamp or date; a timestamp with an offset is converted
    first, and one without is read as UTC. None when it does not parse."""
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", stamp):
            return date.fromisoformat(stamp)
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).astimezone(UTC).date()


def date_problem(text: str, version: str, released_at: str) -> str | None:
    """None when `## [version]` is dated the UTC day of `released_at`; otherwise one sentence
    saying why not (D-UPD-12). Works on the heading's own date, so a missing date is a problem."""
    wanted = version.removeprefix("v")
    dated = next((d for v, d, _ in list_sections(text) if v == wanted), None)
    if dated is None:
        return f"CHANGELOG has no section for {wanted}"
    if not dated:
        return f"CHANGELOG heading for {wanted} has no date"
    day = _utc_day(released_at)
    if day is None:
        return f"cannot read the release timestamp {released_at!r}"
    if dated != day.isoformat():
        return (
            f"CHANGELOG dates {wanted} {dated} but the release is dated {day.isoformat()} (UTC);"
            " make them the same day"
        )
    return None


SUMMARY_HEADING = "### In short"
SUMMARY_LEADS = ("New", "Better", "Fixed")
SUMMARY_MAX_BULLETS = 8
SUMMARY_MAX_WORDS = 22
SUMMARY_MAX_LINE_CHARS = 160
SUMMARY_MAX_CHARS = 2000
SUMMARY_FIRST_VERSION = (0, 7, 6)
_BULLET = re.compile(r"^- \*\*(?P<lead>[A-Za-z]+):\*\* (?P<text>\S.*)$")
_DECISION_ID = re.compile(r"\bD-[A-Z]+-\d+")
_ISSUE_REF = re.compile(r"(?<![\w&])#\d+")
_PATH_OR_FILE = re.compile(
    r"(?:\S/\S|\\|\.(?:py|yml|yaml|json|toml|md|html|js|css|sh|exe|log)\b)"
)
_MARKUP = re.compile(r"[*_~<\[\]]|https?:|www\.")
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")
_COMMAND = re.compile(r"\b(?:kestrel|uv|pip|git|sudo|ollama|brew|curl)\s+[a-z-]+\b")


def split_summary(body: str) -> tuple[str | None, str]:
    """(summary, full) for one section body. `summary` is the bullets under `### In short`, or None
    when the section has no such block; `full` is the body with that block taken out."""
    lines = body.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip() == SUMMARY_HEADING), None)
    if start is None:
        return None, body
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("### ")), len(lines))
    summary = "\n".join(lines[start + 1 : end]).strip()
    full = "\n".join(lines[:start] + lines[end:]).strip()
    return summary, full


def needs_summary(version: str) -> bool:
    """True for a stable version from 0.7.6 on: its section must carry an `### In short` block."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version)
    return bool(match) and tuple(int(x) for x in match.groups()) >= SUMMARY_FIRST_VERSION


def check_summary(summary: str) -> list[str]:
    """What is wrong with an `### In short` block, one fixed sentence per problem and never the
    text itself; empty when it is fine. At most 8 bullets, each `- **New:**`, `- **Better:**` or
    `- **Fixed:**` in that order, one plain sentence of at most 22 words and 160 characters, with
    no inline emphasis (`*`, `_`, `~`), link or markup, decision ID, issue number, code span, em
    dash, control character, file path or command (D-REL-1130). A block over 2000 characters or 8
    lines is refused whole, before any line is read, so the check and its answer stay small
    however large the input is."""
    if len(summary) > SUMMARY_MAX_CHARS:
        return [f"In short block is over {SUMMARY_MAX_CHARS} characters"]
    lines = [ln.rstrip() for ln in summary.splitlines() if ln.strip()]
    if not lines:
        return ["In short block is empty"]
    if len(lines) > SUMMARY_MAX_BULLETS:
        return [f"In short block has more than {SUMMARY_MAX_BULLETS} lines"]
    problems: list[str] = []
    last = -1
    for number, ln in enumerate(lines, 1):
        where = f"In short line {number}"
        if len(ln) > SUMMARY_MAX_LINE_CHARS:
            problems.append(f"{where} is over {SUMMARY_MAX_LINE_CHARS} characters")
            continue
        match = _BULLET.match(ln)
        if not match or match["lead"] not in SUMMARY_LEADS:
            problems.append(f"{where} has no New, Better or Fixed lead")
            continue
        rank = SUMMARY_LEADS.index(match["lead"])
        if rank < last:
            problems.append(f"{where} is out of order (New, Better, Fixed)")
        last = max(last, rank)
        text = match["text"]
        if len(text.split()) > SUMMARY_MAX_WORDS:
            problems.append(f"{where} is over {SUMMARY_MAX_WORDS} words")
        if not text.endswith(".") or re.search(r"[.!?](?:\s|$)", text[:-1]):
            problems.append(f"{where} is not one sentence ending in a period")
        for label, pattern in (
            ("a decision ID", _DECISION_ID),
            ("an issue number", _ISSUE_REF),
            ("a path or file name", _PATH_OR_FILE),
            ("a command", _COMMAND),
            ("a control character", _CONTROL),
        ):
            if pattern.search(text):
                problems.append(f"{where} has {label}")
        if "`" in text:
            problems.append(f"{where} has a code span")
        if _MARKUP.search(text):
            problems.append(f"{where} has inline emphasis, a link or markup")
        if "\u2014" in text:
            problems.append(f"{where} has an em dash")
    return problems


def summary_problems(body: str, *, required: bool) -> list[str]:
    """The one check of a section's `### In short` block, used by the release preflight and by the
    feed build alike (D-REL-1130): no block is a problem only when `required`; a block that is
    there is always checked."""
    summary, _full = split_summary(body)
    if summary is None:
        return ["section has no In short block"] if required else []
    return check_summary(summary)


_VERSION_TOKEN = re.compile(r"v?\d{1,6}\.\d{1,6}\.\d{1,6}(?:-[0-9A-Za-z.]{1,20})?")
_MAX_REPORTED = 8


def version_label(version: str) -> str:
    """The version as a diagnostic may show it: only a short token that matches the closed
    pattern, otherwise the word `heading`, so no input text is ever echoed (D-REL-1130)."""
    return version if _VERSION_TOKEN.fullmatch(version) else "heading"


def release_problems(text: str, version: str, body: str) -> list[tuple[str, str]]:
    """(label, problem) for everything the release preflight and the feed build must refuse, from
    one function so the two cannot disagree (D-REL-1130). `body` is the section of `version`
    (for a prerelease, possibly the `[Unreleased]` fallback). A prerelease publishes no feed, so
    only its own block is checked; a stable version checks the block of every stable section the
    feed carries, requires its own from 0.7.6 on, and refuses a heading that appears twice."""
    wanted = version.removeprefix("v")
    found: list[tuple[str, str]] = []
    if "-" in wanted:
        found = [(version_label(wanted), p) for p in summary_problems(body, required=False)]
        return _capped(found)
    seen: set[str] = set()
    for v, _date, section in list_sections(text):
        if "-" in v:
            continue
        if v in seen:  # before the empty-body filter: an empty repeat is still a repeat
            found.append((version_label(v), "heading appears more than once"))
        seen.add(v)
        if not section:
            continue
        required = v == wanted and needs_summary(v)
        found.extend((version_label(v), p) for p in summary_problems(section, required=required))
    return _capped(found)


def _capped(found: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The problems without repeats, at most 8 and then one fixed closing line, for every path."""
    unique = list(dict.fromkeys(found))
    if len(unique) > _MAX_REPORTED:
        unique = unique[:_MAX_REPORTED] + [("more", "further problems are not shown")]
    return unique


def extract_section(text: str, version: str, *, allow_unreleased: bool = False) -> str | None:
    """The body of `## [version]`, stripped and without the heading; None when absent. With
    `allow_unreleased`, a prerelease version with no section of its own gets `[Unreleased]`."""
    wanted = version.removeprefix("v")
    sections = _split(text)
    for found, _date, body in sections:
        if found == wanted:
            return body
    if allow_unreleased and "-" in wanted:
        for found, _date, body in sections:
            if found.lower() == "unreleased":
                return body
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("version")
    parser.add_argument("--file", default="CHANGELOG.md")
    parser.add_argument(
        "--allow-unreleased",
        action="store_true",
        help="prereleases only: fall back to [Unreleased] when there is no exact section",
    )
    parser.add_argument(
        "--check-date",
        metavar="TIMESTAMP",
        help="instead of printing the section, fail unless its heading date is that UTC day",
    )
    parser.add_argument(
        "--check-summary",
        action="store_true",
        help="instead of printing the section, fail unless it has a valid In short block",
    )
    parser.add_argument(
        "--check-release",
        action="store_true",
        help="preflight: a stable version from 0.7.6 on must have a valid In short block; "
        "a block that is there is always checked",
    )
    args = parser.parse_args(argv)
    try:
        text = Path(args.file).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        print(f"cannot read {args.file}: it is not valid UTF-8 text", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"cannot read {args.file}: {exc}", file=sys.stderr)
        return 1
    if args.check_date is not None:
        problem = date_problem(text, args.version, args.check_date)
        if problem:
            print(problem, file=sys.stderr)
            return 1
        return 0
    body = extract_section(text, args.version, allow_unreleased=args.allow_unreleased)
    label = version_label(args.version)
    if body is None:
        print(f"{args.file} has no section '## [{label}]'", file=sys.stderr)
        return 1
    if not body:
        print(f"{args.file}: section '## [{label}]' is empty", file=sys.stderr)
        return 1
    if args.check_summary or args.check_release:
        if args.check_release:
            found = release_problems(text, args.version, body)
        else:
            found = [(label, p) for p in summary_problems(body, required=True)]
        for name, problem in found:
            print(f"{args.file} [{name}]: {problem}", file=sys.stderr)
        return 1 if found else 0
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
