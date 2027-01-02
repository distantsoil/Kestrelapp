"""The word "hosted" is gone from what a person reads (#228, #233 item 5).

Owner (#224): "hosted" reads as "locally hosted" to people who run their own model servers, so
the app says "online". This guard reads every string constant in the product code and the text
of every template, and fails on the word "hosted" anywhere a person can read it. It does not
read code names (hosted_mode, --hosted, /settings/hosted, hosted-...), log event names,
comments or docstrings.

Kept on purpose, each listed below with the reason:
- The accepted disclosure record says "in hosted mode" once (config.py, the Full review line).
  Changing it would make everyone with online models on accept again (D-REL-41); the owner
  keeps it (#228 option a).
- Refusal reasons the pipeline stores and later matches by their opening words ("hosted send
  refused", "hosted mode was turned off"). They are shown only through the plain-word maps
  (retry_words, fit), which say "online". Renaming them would break rows already stored.
- "cloud-hosted": Ollama's own cloud models, a different thing.
Invented values only; nothing touches the network."""

from __future__ import annotations

import ast
import re
from importlib import resources
from pathlib import Path

import pytest

# The word, standing alone: not part of a code name (hosted_mode, llm.hosted, --hosted,
# /settings/hosted, hosted-overrides, cloud-hosted, the "hosted:" value prefix).
WORD = re.compile(r"(?<![\w.:/#=-])[Hh]osted(?![\w:/-])")
LOG_CALLS = {"debug", "info", "warning", "error", "exception", "critical", "msg"}
# A value, not words: the run mode and choice "hosted" (a code value compared and stored).
CODE_VALUE = re.compile(r"^[a-z_]+$")

# Phrases allowed to keep the word, with the reason; each is taken out before the check.
ALLOWED_PHRASES = (
    # The accepted record (D-REL-41): renaming asks everyone to accept again. Owner, item 84
    # (2026-11-26): "Keep it (nobody ticks again)".
    "tokens in hosted mode)",
    # Stored refusal reasons, matched later by their opening words (see the module docstring).
    "hosted send refused",
    "Hosted mode was turned off before sending",
    "hosted mode was turned off",
    "employer unredacted to a hosted model",
    # The page's one line naming the kept phrase (owner, item 84, #228 N1).
    '"hosted mode"',
    # The API's refusal names the values it takes (POST /api/run/now, mode=local|hosted).
    "use local or hosted",
    # A read-only key for rows unreleased wave10 builds stored (#150); never written.
    "hosted send stopped: ",
)


def _without_allowed(text: str) -> str:
    for phrase in ALLOWED_PHRASES:
        text = text.replace(phrase, " ")
    return text


def _package_root() -> Path:
    return Path(str(resources.files("kestrel")))


def _said_strings(tree: ast.AST) -> list[ast.Constant]:
    """String constants a person can read: not docstrings, not a log call's arguments."""
    skip: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)):
            skip.add(id(body[0].value))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in LOG_CALLS):
            for sub in [*node.args, *(k.value for k in node.keywords)]:
                for inner in ast.walk(sub):
                    skip.add(id(inner))
    return [n for n in ast.walk(tree) if isinstance(n, ast.Constant)
            and isinstance(n.value, str) and id(n) not in skip]


def test_no_python_string_a_person_reads_says_hosted():
    found = []
    root = _package_root()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in _said_strings(tree):
            if (WORD.search(_without_allowed(node.value))
                    and not CODE_VALUE.match(node.value)):
                found.append(f"{path.relative_to(root).as_posix()}:{node.lineno}: "
                             f"{node.value[:90]!r}")
    assert not found, "\n".join(found)


def _template_text(line: str) -> str:
    """The words of one template line a page shows: comments, Jinja tags, attributes and markup
    taken out; quoted strings inside a Jinja expression kept (labels such as 'Hosted')."""
    quoted = " ".join(q for q in re.findall(r"'([^']*)'", " ".join(
        re.findall(r"\{[{%].*?[}%]\}", line))) if not CODE_VALUE.match(q))
    text = re.sub(r"\{#.*?#\}", " ", line)
    text = re.sub(r"\{[{%].*?[}%]\}", " ", text)
    text = re.sub(r'\b[\w-]+="[^"]*"', " ", text)
    text = re.sub(r"<[^>]*>", " ", text)
    # A code value quoted in a Jinja list that spans lines ('hosted', a run choice), not words.
    text = re.sub(r"'[a-z_]+'", " ", text)
    return text + " " + quoted


def test_no_template_shows_the_word_hosted():
    found = []
    root = _package_root() / "web" / "templates"
    for path in sorted(root.rglob("*.html")):
        in_comment = False
        for at, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if in_comment:
                in_comment = "#}" not in line
                continue
            if "{#" in line and "#}" not in line.split("{#", 1)[1]:
                in_comment = True
                line = line.split("{#", 1)[0]
            if WORD.search(_without_allowed(_template_text(line))):
                found.append(f"{path.relative_to(root).as_posix()}:{at}: {line.strip()[:90]}")
    assert not found, "\n".join(found)


# The user guides (docs/guide) are what a person reads outside the app. Any spelling counts
# (Hosted, HOSTED) and markup does not hide it (**HOSTED**, a heading, a table cell, link text):
# the check is a case-insensitive search for the letters, run after the exact technical names
# below are taken out. Each allowed name is a whole pattern, never a skip of a line or a page.
GUIDE_ALLOWED = (
    # Ollama's own cloud models, a different thing.
    re.compile(r"cloud-hosted", re.IGNORECASE),
    # The command-line flag.
    re.compile(r"(?<![\w-])--hosted\b"),
    # The page path and its anchor, in a link target or as code.
    re.compile(r"/settings/hosted(?:/[a-z-]+)?\b"),
    re.compile(r"/settings#hosted\b"),
    # Setting keys and stored names, as code (backticks), never as words.
    re.compile(r"`(?:llm\.)?hosted_(?:mode|tiers|model_caps)`"),
)
GUIDE_WORD = re.compile(r"hosted", re.IGNORECASE)
GUIDES = Path(__file__).resolve().parents[1] / "docs" / "guide"


def _guide_says_hosted(text: str) -> list[str]:
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        for allowed in GUIDE_ALLOWED:
            line = allowed.sub(" ", line)
        if GUIDE_WORD.search(line):
            found.append(f"{n}: {line.strip()[:100]}")
    return found


def test_no_user_guide_says_hosted():
    pages = sorted(GUIDES.glob("*.md")) + sorted(GUIDES.glob("*.json"))
    assert len(pages) > 10, pages
    found = [f"{page.name}:{hit}" for page in pages
             for hit in _guide_says_hosted(page.read_text(encoding="utf-8"))]
    assert not found, "\n".join(found)


@pytest.mark.parametrize("line", [
    # The round 2 review's mutation of docs/guide/help.md:29.
    "Online assignments are used in **HOSTED** mode, and an online deeper read waits.",
    "## Hosted models",
    "| **Online model** | Uses a HOSTED model. |",
    "See [hosted setup](models.md) first.",
    "the *Hosted* switch",
    "hosted-mode state",
    "the hosted_mode setting, as a word",
])
def test_the_guide_check_finds_the_word_in_any_spelling_and_markup(line):
    assert _guide_says_hosted(line), line


@pytest.mark.parametrize("line", [
    "**A cloud-hosted model is installed.**",
    "Run `kestrel run --hosted` to use online models.",
    "Open [Online models](/settings/hosted) or [the review](/settings/hosted/review).",
    "Manage keys under [Settings](/settings#hosted).",
    "The setting `llm.hosted_tiers` lists the steps.",
])
def test_the_guide_check_lets_the_exact_technical_names_through(line):
    assert _guide_says_hosted(line) == [], line


def test_the_kept_record_phrase_is_still_the_accepted_record():
    """Option (a): the one phrase kept is the record's, so a tick given before stays current."""
    from kestrel.config import HostedMode

    sends = HostedMode().disclosure_terms()["sends"]["tier2"]
    assert "tokens in hosted mode" in sends


def test_the_consent_message_names_the_approval_and_key_controls_the_page_shows():
    """KF-040: the guidance names the acceptance button and the separate API key controls."""
    import html as _html

    from bs4 import BeautifulSoup

    from kestrel.config import ONLINE_CONSENT_HOW
    from tests.test_run_switches_227 import _client

    with _client() as c:
        panel = _html.unescape(c.get("/settings/hosted").text)
    assert "tick I understand what each online step sends" in ONLINE_CONSENT_HOW
    assert "I understand what each online step sends and that the provider's retention rules " \
           "apply." in panel
    assert "press Accept and turn on online models" in ONLINE_CONSENT_HOW
    assert "Accept and turn on online models</button>" in panel
    forms = BeautifulSoup(panel, "html.parser")
    assert forms.select_one('[data-testid="hosted-turn-on"] button[name="ack"]')["value"] == "on"
    api_key = forms.select_one('form[hx-post="/settings/hosted/connect"]')
    assert api_key.select_one('input[name="ack"][type="checkbox"]') is not None
    assert "press Connect" in ONLINE_CONSENT_HOW
    assert api_key.select_one('button[type="submit"]').get_text(strip=True) == "Connect"




@pytest.mark.parametrize("choice, says_choose", [("local", True), ("both", False),
                                                 ("hosted", False), (None, True)])
def test_the_message_after_accepting_asks_for_a_run_choice_only_when_none_is_made(
        choice, says_choose):
    """Owner, item 84 (#228 N2). The "nothing is sent until then" sentence is true only while no
    online run choice is made, so it is shown only then."""
    import html as _html

    from kestrel.web.pages.settings import ACCEPTED_ON, ACCEPTED_ON_CHOOSE
    from tests.test_run_switches_227 import _assigned_rows, _client, _put

    with _client() as c:
        rows = _assigned_rows()
        if choice is not None:
            rows["setup.run_choice"] = choice
        _put(rows)
        body = _html.unescape(c.post("/settings/hosted/mode",
                                     data={"action": "on", "ack": "on"}).text)
    choose = ACCEPTED_ON_CHOOSE.split("({date}). ", 1)[1]
    plain = ACCEPTED_ON.split("({date}). ", 1)[1]
    assert (choose in body) == says_choose, body[:400]
    assert (plain in body) == (not says_choose)
