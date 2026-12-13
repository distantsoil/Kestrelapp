"""The short "In short" block at the top of a CHANGELOG section: how it is split off, the rules it
must meet, how the update feed uses it, and the gate over the real CHANGELOG.md. Invented text only;
no network."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).parent / "fixtures" / "release"
sys.path.insert(0, str(ROOT / "scripts"))

import build_latest_json as blj  # noqa: E402
import changelog_section as cs  # noqa: E402

GOOD = (
    "- **New:** Settings has a page for sorting your saved searches.\n"
    "- **Better:** Pages open faster on a long list.\n"
    "- **Fixed:** Saving a search no longer loses its place."
)
FULL = "### Added\n\n- **A long entry.** With many details about how it works.\n"


def _log(summary: str | None = GOOD, version: str = "0.4.0") -> str:
    block = f"### In short\n\n{summary}\n\n" if summary is not None else ""
    return f"# Changelog\n\n## [Unreleased]\n\n## [{version}] - 2026-09-20\n\n{block}{FULL}"


def _feed(changelog: str, version: str = "0.4.0"):
    return blj.build_feed(
        version=version,
        changelog=changelog,
        sums=(FIX / "SHA256SUMS.txt").read_text(encoding="utf-8"),
        signing=(FIX / "SIGNING.txt").read_text(encoding="utf-8"),
        assets_base="https://github.com/example/app/releases/download/v0.4.0",
        download_page="https://kestrelapp.co/download",
        published_at="2026-09-20T12:00:00Z",
    )


# ------------------------------------------------------------------------------ split
def test_split_summary_separates_the_block_from_the_full_list():
    body = cs.extract_section(_log(), "0.4.0")
    summary, full = cs.split_summary(body)
    assert summary == GOOD
    assert full == FULL.strip()
    assert "In short" not in full


def test_split_summary_without_a_block_returns_none_and_the_whole_body():
    body = cs.extract_section(_log(None), "0.4.0")
    assert cs.split_summary(body) == (None, body)


# ------------------------------------------------------------------------------ rules
def test_a_good_block_has_no_problems():
    assert cs.check_summary(GOOD) == []


def _replace_line(n: int, new: str) -> str:
    lines = GOOD.splitlines()
    lines[n] = new
    return "\n".join(lines)


BAD = {
    "empty": "",
    "nine bullets": "\n".join(["- **Fixed:** Something small is fixed."] * 9),
    "unknown lead": _replace_line(0, "- **Added:** A new page exists."),
    "leads out of order": "- **Fixed:** A bug is gone.\n- **New:** A page exists.",
    "plain line": GOOD + "\nSome loose words.",
    "no bold lead": _replace_line(0, "- New: A page exists."),
    "too long": _replace_line(0, "- **New:** " + "word " * 30 + "end."),
    "two sentences": _replace_line(0, "- **New:** A page exists. It is nice."),
    "no final period": _replace_line(0, "- **New:** A page exists"),
    "decision id": _replace_line(0, "- **New:** A page exists (D-UI-820)."),
    "issue number": _replace_line(0, "- **New:** A page exists, see #123."),
    "code span": _replace_line(0, "- **New:** A `page` exists."),
    "em dash": _replace_line(0, "- **New:** A page exists — and works."),
    "file path": _replace_line(0, "- **New:** Edit kestrel/config.py to change it."),
    "command": _replace_line(0, "- **New:** Run kestrel bench to try it."),
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_each_rule_can_fail(name):
    assert cs.check_summary(BAD[name]), name


def test_eight_bullets_is_the_limit_and_allowed():
    eight = "\n".join(
        ["- **New:** A page exists."] * 3
        + ["- **Better:** It is faster."] * 3
        + ["- **Fixed:** A bug is gone."] * 2
    )
    assert cs.check_summary(eight) == []


# ------------------------------------------------------------------------------ feed
def test_feed_notes_are_the_short_block_when_there_is_one():
    feed = _feed(_log())
    assert feed.releases[0].notes_md == GOOD


def test_feed_notes_are_the_whole_body_when_there_is_no_block():
    feed = _feed(_log(None))
    assert feed.releases[0].notes_md == FULL.strip()


def test_feed_refuses_a_block_that_breaks_the_rules():
    with pytest.raises(blj.FeedError, match="In short"):
        _feed(_log(BAD["decision id"]))


def test_cli_check_summary(tmp_path, capsys):
    good, bad, none = tmp_path / "g.md", tmp_path / "b.md", tmp_path / "n.md"
    good.write_text(_log(), encoding="utf-8")
    bad.write_text(_log(BAD["em dash"]), encoding="utf-8")
    none.write_text(_log(None), encoding="utf-8")
    assert cs.main(["0.4.0", "--file", str(good), "--check-summary"]) == 0
    assert cs.main(["0.4.0", "--file", str(bad), "--check-summary"]) == 1
    assert "em dash" in capsys.readouterr().err
    assert cs.main(["0.4.0", "--file", str(none), "--check-summary"]) == 1
    assert "has no In short block" in capsys.readouterr().err


def test_cli_still_prints_the_whole_section(tmp_path, capsys):
    path = tmp_path / "c.md"
    path.write_text(_log(), encoding="utf-8")
    assert cs.main(["0.4.0", "--file", str(path)]) == 0
    out = capsys.readouterr().out
    assert "### In short" in out and "### Added" in out


# ------------------------------------------------------------------------------ real file
REAL = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def _with_prerelease_block(text: str) -> str:
    """A release leaves [Unreleased] empty, so a prerelease check has no block of its own: give
    it the newest release's body. Text that already has one is returned unchanged."""
    if "## [Unreleased]\n\n### In short" in text:
        return text
    latest = re.search(r"\n## \[\d[^\]]*\] - [^\n]*\n(.*?)(?=\n## \[)", text, re.S)
    assert latest, "no released section to borrow a body from"
    if "## [Unreleased]\n" in text:
        return text.replace("## [Unreleased]\n", "## [Unreleased]\n" + latest.group(1), 1)
    # the public export drops an empty [Unreleased] heading, so add one above the newest release
    first = re.search(r"\n(## \[\d)", text).start() + 1
    return text[:first] + "## [Unreleased]\n" + latest.group(1) + "\n" + text[first:]

FIRST_SHORT = (0, 7, 6)


def _ver(v: str) -> tuple[int, ...] | None:
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", v)
    return tuple(int(x) for x in m.groups()) if m else None


def _real_sections():
    return [
        (v, body) for v, _d, body in cs.list_sections(REAL) if (_ver(v) or (0, 0, 0)) >= FIRST_SHORT
    ]


def test_the_real_changelog_has_sections_to_check():
    assert {"0.7.6", "0.7.7"} <= {v for v, _ in _real_sections()}


@pytest.mark.parametrize("version", ["0.7.6", "0.7.7"])
def test_the_released_sections_split_into_a_block_and_the_full_list(version):
    summary, full = cs.split_summary(dict(_real_sections())[version])
    assert summary, f"{version} has no In short block"
    assert full.startswith("### ")


def test_every_real_section_from_0_7_6_on_passes_the_whole_check():
    """Any version, current or later: a section of the real file with no block, or an invalid
    one, fails here, so a bad 0.7.8 block cannot pass unnoticed."""
    failures = {}
    for version, body in _real_sections():
        summary, _full = cs.split_summary(body)
        failures[version] = ["no In short block"] if summary is None else cs.check_summary(summary)
    assert failures == {v: [] for v, _ in _real_sections()}


def test_an_unreleased_block_in_the_real_file_is_checked_too():
    bodies = [b for v, _d, b in cs._split(REAL) if v.lower() == "unreleased"]
    summaries = [cs.split_summary(b)[0] for b in bodies]
    problems = [cs.check_summary(x) for x in summaries if x is not None]
    assert problems == [[] for _ in problems]


def test_each_block_is_small_on_its_own():
    for version, body in _real_sections():
        summary, _full = cs.split_summary(body)
        assert len(summary) < 1600, version


def test_the_0_7_6_block_does_not_call_the_applications_table_faster():
    summary, _full = cs.split_summary(dict(_real_sections())["0.7.6"])
    assert "table are faster" not in summary


# ------------------------------------------------------------------ a synthetic 0.7.8
def _file(tmp_path, summary, version="0.7.8", name="c.md"):
    path = tmp_path / name
    path.write_text(_log(summary, version=version), encoding="utf-8")
    return path


def test_a_valid_0_7_8_block_passes_the_check_and_builds_a_feed(tmp_path):
    path = _file(tmp_path, GOOD)
    assert cs.main(["0.7.8", "--file", str(path), "--check-summary"]) == 0
    assert _feed(path.read_text(encoding="utf-8"), "0.7.8").releases[0].notes_md == GOOD


@pytest.mark.parametrize("name", ["decision id", "em dash", "nine bullets", "empty"])
def test_an_invalid_0_7_8_block_fails_the_check_and_the_feed(tmp_path, capsys, name):
    path = _file(tmp_path, BAD[name])
    assert cs.main(["0.7.8", "--file", str(path), "--check-summary"]) == 1
    capsys.readouterr()
    with pytest.raises(blj.FeedError):
        _feed(path.read_text(encoding="utf-8"), "0.7.8")


def test_a_0_7_8_section_with_no_block_is_refused_before_publication(tmp_path, capsys):
    path = _file(tmp_path, None)
    assert cs.main(["0.7.8", "--file", str(path), "--check-summary"]) == 1
    capsys.readouterr()
    with pytest.raises(blj.FeedError, match="In short"):
        _feed(path.read_text(encoding="utf-8"), "0.7.8")


# ------------------------------------------------------------------ malformed input
SENTINEL = "SENTINELWORDS"


def _stderr_lines(capsys) -> list[str]:
    return [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]


def test_a_file_that_is_not_utf8_gets_one_fixed_line(tmp_path, capsys):
    path = tmp_path / "c.md"
    path.write_bytes(
        b"## [0.7.8] - 2026-12-10\n\n### In short\n\n- **New:** \xff\xfe " + SENTINEL.encode()
    )
    assert cs.main(["0.7.8", "--file", str(path), "--check-summary"]) == 1
    err = _stderr_lines(capsys)
    assert len(err) == 1 and "UTF-8" in err[0]
    assert SENTINEL not in err[0] and "0xff" not in err[0]


def test_the_feed_command_gets_one_fixed_line_on_a_file_that_is_not_utf8(tmp_path, capsys):
    path = tmp_path / "c.md"
    path.write_bytes(b"\xff\xfe " + SENTINEL.encode())
    code = blj.main(
        [
            "--version",
            "0.7.8",
            "--changelog",
            str(path),
            "--assets-base",
            "https://x.example/d",
            "--sums",
            str(FIX / "SHA256SUMS.txt"),
            "--signing",
            str(FIX / "SIGNING.txt"),
            "--out",
            str(tmp_path / "latest.json"),
        ]
    )
    err = _stderr_lines(capsys)
    assert code == 1 and len(err) == 1 and "UTF-8" in err[0]
    assert "0xff" not in err[0] and SENTINEL not in err[0]


def test_problems_never_repeat_the_text(tmp_path, capsys):
    block = f"- **New:** {SENTINEL} \u2014 and D-UI-820 and `code` and #12 and a/b.py."
    assert all(SENTINEL not in p for p in cs.check_summary(block))
    path = _file(tmp_path, block)
    assert cs.main(["0.7.8", "--file", str(path), "--check-summary"]) == 1
    assert SENTINEL not in capsys.readouterr().err
    with pytest.raises(blj.FeedError) as exc:
        _feed(path.read_text(encoding="utf-8"), "0.7.8")
    assert SENTINEL not in str(exc.value)


def test_one_giant_word_is_refused_and_the_answer_stays_short():
    block = "- **New:** " + "x" * 1_000_000 + "."
    problems = cs.check_summary(block)
    assert problems and all(len(p) < 200 for p in problems)
    with pytest.raises(blj.FeedError) as exc:
        _feed(_log(block, version="0.7.8"), "0.7.8")
    assert len(str(exc.value)) < 400


def test_a_huge_block_gives_one_short_problem_not_a_thousand():
    problems = cs.check_summary("\n".join(["- **New:** A page exists"] * 5000))
    assert len(problems) == 1 and len(problems[0]) < 200


def test_inline_bold_is_refused():
    assert cs.check_summary(_replace_line(0, "- **New:** A **bold** page exists."))


def test_control_characters_are_refused():
    assert cs.check_summary(_replace_line(0, "- **New:** A page\x00 exists."))


# ------------------------------------------------------------------ the preflight flag
def test_check_release_requires_a_block_only_from_0_7_6_on(tmp_path, capsys):
    new = _file(tmp_path, None, version="0.7.8", name="new.md")
    old = _file(tmp_path, None, version="0.4.0", name="old.md")
    assert cs.main(["0.7.8", "--file", str(new), "--check-release"]) == 1
    assert _stderr_lines(capsys) == [f"{new} [0.7.8]: section has no In short block"]
    assert cs.main(["0.4.0", "--file", str(old), "--check-release"]) == 0


def test_check_release_always_checks_a_block_that_is_there(tmp_path, capsys):
    bad = _file(tmp_path, BAD["em dash"], version="0.4.0", name="bad.md")
    good = _file(tmp_path, GOOD, version="0.7.8", name="good.md")
    assert cs.main(["0.4.0", "--file", str(bad), "--check-release"]) == 1
    assert cs.main(["0.7.8", "--file", str(good), "--check-release"]) == 0
    capsys.readouterr()


def test_the_release_preflight_runs_the_check_before_anything_builds():
    flow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    line = next(ln for ln in flow.splitlines() if "--check-release" in ln)
    assert 'changelog_section.py "$VERSION"' in line
    assert flow.index("--check-release") < flow.index("Changelog date matches the tag date")


def test_one_long_word_under_the_block_limit_is_still_refused_by_the_line_limit():
    problems = cs.check_summary("- **New:** " + "x" * 500 + ".")
    assert problems == ["In short line 1 is over 160 characters"]


def test_padding_with_blank_lines_cannot_grow_the_published_notes():
    problems = cs.check_summary(GOOD + "\n" * 5000)
    assert problems == ["In short block is over 2000 characters"]


# ------------------------------------------------------------------ round 2
def _real_with(version: str, old: str, new: str) -> str:
    """The real CHANGELOG with one text replaced inside one section's In short block."""
    start = REAL.index(f"## [{version}]")
    block = REAL.index("### In short", start)
    end = REAL.index("\n### ", block + 5)
    chunk = REAL[block:end]
    assert chunk.count(old) == 1
    return REAL[:block] + chunk.replace(old, new) + REAL[end:]


def test_the_real_file_passes_the_release_preflight(tmp_path, capsys):
    path = tmp_path / "c.md"
    path.write_text(REAL, encoding="utf-8")
    assert cs.main(["0.7.7", "--file", str(path), "--check-release"]) == 0
    assert _stderr_lines(capsys) == []


@pytest.mark.parametrize("name", ["decision id", "em dash", "code span", "issue number"])
def test_a_mutated_historical_block_fails_the_preflight_and_the_feed(tmp_path, capsys, name):
    """The feed validates every block it carries, so the preflight must too (D-REL-1130)."""
    marks = {
        "decision id": " (D-REL-1)",
        "em dash": " — and more",
        "code span": " `x`",
        "issue number": " #12",
    }
    old = "- **Fixed:** A job source can only send its own service's key."
    new = old[:-1] + marks[name] + "."
    text = _real_with("0.7.6", old, new)
    path = tmp_path / "c.md"
    path.write_text(text, encoding="utf-8")
    assert cs.main(["0.7.7", "--file", str(path), "--check-release"]) == 1
    err = _stderr_lines(capsys)
    assert len(err) == 1 and "[0.7.6]" in err[0]
    with pytest.raises(blj.FeedError, match="0.7.6"):
        _feed(text, "0.7.7")


def test_the_preflight_and_the_feed_share_one_check_function():
    assert blj.build_feed.__globals__["release_problems"] is cs.release_problems


@pytest.mark.parametrize(
    "text",
    [
        "Try *better* sorting.",
        "Try _better_ sorting.",
        "Try a [link](https://x.example) now.",
        "Try [this] now.",
        "Open https://x.example now.",
        "Open www.x.example now.",
        "Try <b>this</b> now.",
        "Try ~~this~~ now.",
    ],
)
def test_inline_emphasis_and_links_are_refused(text):
    assert cs.check_summary(f"- **New:** {text}") != []


def test_plain_text_with_a_greater_than_sign_is_allowed():
    assert cs.check_summary("- **New:** Settings > Online models is redesigned.") == []


def test_the_0_7_7_story_line_names_the_online_exception():
    summary, _full = cs.split_summary(dict(_real_sections())["0.7.7"])
    line = next(ln for ln in summary.splitlines() if "interview stories" in ln)
    assert "online" in line


# ------------------------------------------------------------------ round 4
def _section(text: str, version: str) -> str:
    start = text.index(f"## [{version}]")
    nxt = text.find("\n## [", start + 5)
    return text[start : nxt if nxt != -1 else len(text)].rstrip() + "\n"


def _verdicts(tmp_path, capsys, text: str, version: str = "0.7.7"):
    """(preflight exit code, feed refused) for one changelog text, so the two can be compared."""
    path = tmp_path / "c.md"
    path.write_text(text, encoding="utf-8")
    code = cs.main([version, "--file", str(path), "--check-release"])
    err = capsys.readouterr().err
    try:
        _feed(text, version)
        refused = False
    except blj.FeedError:
        refused = True
    return code, refused, err


def test_a_duplicate_stable_heading_fails_the_preflight_with_one_fixed_line(tmp_path, capsys):
    text = REAL + "\n" + _section(REAL, "0.7.7")
    code, refused, err = _verdicts(tmp_path, capsys, text)
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert (code, refused) == (1, True)
    assert len(lines) == 1 and lines[0].endswith("[0.7.7]: heading appears more than once")


@pytest.mark.parametrize("version", ["0.7.7", "0.7.6"])
def test_a_duplicate_heading_without_a_block_gets_the_same_verdict_from_both(
    tmp_path, capsys, version
):
    text = REAL + f"\n## [{version}] - 2026-11-22\n\n### Added\n\n- A repeat.\n"
    code, refused, _err = _verdicts(tmp_path, capsys, text)
    assert (code, refused) == (1, True)


@pytest.mark.parametrize(
    "mutation",
    ["decision id", "em dash", "nine bullets", "plain line"],
)
def test_preflight_and_feed_agree_on_every_block_mutation(tmp_path, capsys, mutation):
    old = "- **Fixed:** A job source can only send its own service's key."
    if mutation in ("nine bullets", "plain line"):
        text = _real_with("0.7.6", old, BAD[mutation])
    else:
        text = _real_with(
            "0.7.6",
            old,
            old[:-1] + {"decision id": " (D-REL-1)", "em dash": " — x"}[mutation] + ".",
        )
    code, refused, _err = _verdicts(tmp_path, capsys, text)
    assert (code, refused) == (1, True)


def test_a_giant_heading_is_never_echoed(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    giant = "a" * 8000
    text = REAL + f"\n## [{giant}] - 2026-01-01\n\n### In short\n\n- bad line\n\n### Added\n\n- x\n"
    path = Path("c.md")
    path.write_text(text, encoding="utf-8")
    assert cs.main(["0.7.7", "--file", str(path), "--check-release"]) == 1
    err = capsys.readouterr().err
    assert len(err.encode()) < 200 and "aaaa" not in err
    with pytest.raises(blj.FeedError) as exc:
        _feed(text, "0.7.7")
    assert len(str(exc.value).encode()) < 400 and "aaaa" not in str(exc.value)


def test_a_giant_version_argument_is_never_echoed(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = Path("c.md")
    path.write_text(REAL, encoding="utf-8")
    giant = "9" * 8000
    for flags in (["--check-release"], ["--check-summary"], []):
        assert cs.main([giant, "--file", str(path), *flags]) == 1
        err = capsys.readouterr().err
        assert len(err.encode()) < 200 and "9999" not in err


def test_a_prerelease_is_not_blocked_by_a_bad_historical_block(tmp_path, capsys):
    old = "- **Fixed:** A job source can only send its own service's key."
    text = _with_prerelease_block(_real_with("0.7.6", old, old[:-1] + " with *care*."))
    path = tmp_path / "c.md"
    path.write_text(text, encoding="utf-8")
    stable = cs.main(["0.7.7", "--file", str(path), "--check-release"])
    capsys.readouterr()
    pre = cs.main(["0.7.8-rc.1", "--file", str(path), "--check-release", "--allow-unreleased"])
    assert (stable, pre) == (1, 0)
    assert capsys.readouterr().err == ""


def test_a_prerelease_with_a_bad_own_block_is_still_blocked(tmp_path, capsys):
    text = _with_prerelease_block(REAL).replace(
        "## [Unreleased]\n\n### In short\n\n", "## [Unreleased]\n\n### In short\n\n- bad\n", 1
    )
    path = tmp_path / "c.md"
    path.write_text(text, encoding="utf-8")
    assert (
        cs.main(["0.7.8-rc.1", "--file", str(path), "--check-release", "--allow-unreleased"]) == 1
    )
    capsys.readouterr()


def test_many_bad_blocks_report_at_most_eight_lines_and_a_fixed_closing_one(tmp_path, capsys):
    many = "".join(
        f"\n## [1.0.{n}] - 2026-01-01\n\n### In short\n\n- bad line\n\n### Added\n\n- x\n"
        for n in range(40)
    )
    path = tmp_path / "c.md"
    path.write_text(REAL + many, encoding="utf-8")
    assert cs.main(["0.7.7", "--file", str(path), "--check-release"]) == 1
    err = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
    assert len(err) == 9 and err[-1].endswith("[more]: further problems are not shown")


# ------------------------------------------------------------------ round 5
def test_a_prerelease_with_64_problems_reports_at_most_nine_short_lines(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    lines = "\n".join(["- **New:** bad line *x* `y` D-AB-1 #2 a/b.py — end"] * 8)
    text = f"# Changelog\n\n## [Unreleased]\n\n### In short\n\n{lines}\n\n### Added\n\n- x\n"
    assert len(cs.summary_problems(text.split("## [Unreleased]")[1], required=False)) > 8
    path = Path("c.md")
    path.write_text(text, encoding="utf-8")
    assert (
        cs.main(["0.7.8-rc.1", "--file", str(path), "--check-release", "--allow-unreleased"]) == 1
    )
    err = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
    assert len(err) == 9 and err[-1].endswith("[more]: further problems are not shown")
    assert all(len(ln.encode()) < 200 for ln in err)


@pytest.mark.parametrize("version", ["0.7.7", "0.7.6", "0.7.5"])
def test_an_empty_duplicate_stable_heading_is_refused_by_both(tmp_path, capsys, version):
    text = REAL + f"\n## [{version}] - 2026-11-22\n"
    code, refused, err = _verdicts(tmp_path, capsys, text)
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert (code, refused) == (1, True)
    assert lines == [f"{tmp_path / 'c.md'} [{version}]: heading appears more than once"]
