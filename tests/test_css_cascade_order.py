"""A responsive rule must not be undone by a later base rule (cascade order).

The accident this catches: a stylesheet sets a property for one window size inside an
``@container`` or ``@media`` block, and further down the same file a plain rule with the same
selector sets the same property again. Both have the same specificity, so the later one wins at
every size and the responsive rule never applies. The Tailor preview lost its scrolling that way:
the wide-window block capped the box and made it scroll, and a later plain rule set
``overflow: hidden`` on the same selector, so a long resume was cut off with no way to reach the
rest.

The check reads every stylesheet under ``kestrel/web/static/css`` (they are served one by one,
never joined), so it is one rule for all of them and not a list of selectors. It is a guard
against a contributor's mistake, not a full CSS engine: it compares rules with the same selector
text in the same file, which is the shape the accident takes.

Which rule wins is decided as the cascade decides it for one selector: ``!important`` first,
then source order. So an important base rule above the responsive rule is found too, and an
important responsive rule is not reported as undone by a later normal one. A second shape is
checked for the properties that decide whether a box can be scrolled: under one identical
condition, a later ``overflow: hidden`` or ``clip`` that wins over ``auto`` or ``scroll``, or a
``max-height`` that wins over ``none``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

CSS_DIR = Path(__file__).parents[1] / "kestrel" / "web" / "static" / "css"

# At-rules whose block holds style rules that apply only under a condition.
_CONDITIONAL = ("@media", "@container", "@supports")
# At-rules whose block holds no style rules for page elements.
_OPAQUE = ("@keyframes", "@-webkit-keyframes", "@font-face", "@page", "@property",
           "@counter-style")

# A shorthand and the longhands it sets. Two declarations collide when they share a longhand.
_SIDES = ("top", "right", "bottom", "left")
_SHORTHANDS: dict[str, tuple[str, ...]] = {
    "overflow": ("overflow-x", "overflow-y"),
    "margin": tuple(f"margin-{s}" for s in _SIDES),
    "padding": tuple(f"padding-{s}" for s in _SIDES),
    "inset": _SIDES,
    "gap": ("row-gap", "column-gap"),
    "border-radius": ("border-top-left-radius", "border-top-right-radius",
                      "border-bottom-right-radius", "border-bottom-left-radius"),
    "border-width": tuple(f"border-{s}-width" for s in _SIDES),
    "border-style": tuple(f"border-{s}-style" for s in _SIDES),
    "border-color": tuple(f"border-{s}-color" for s in _SIDES),
    "border": tuple(f"border-{s}-{p}" for s in _SIDES for p in ("width", "style", "color")),
    **{f"border-{s}": tuple(f"border-{s}-{p}" for p in ("width", "style", "color"))
       for s in _SIDES},
    "flex": ("flex-grow", "flex-shrink", "flex-basis"),
    "flex-flow": ("flex-direction", "flex-wrap"),
    "grid-template": ("grid-template-columns", "grid-template-rows", "grid-template-areas"),
    "grid-column": ("grid-column-start", "grid-column-end"),
    "grid-row": ("grid-row-start", "grid-row-end"),
    "grid-area": ("grid-row-start", "grid-row-end", "grid-column-start", "grid-column-end"),
    "place-items": ("align-items", "justify-items"),
    "place-content": ("align-content", "justify-content"),
    "place-self": ("align-self", "justify-self"),
    "background": ("background-color", "background-image", "background-position",
                   "background-size", "background-repeat", "background-attachment",
                   "background-origin", "background-clip"),
    "font": ("font-style", "font-variant", "font-weight", "font-stretch", "font-size",
             "line-height", "font-family"),
    "transition": ("transition-property", "transition-duration", "transition-timing-function",
                   "transition-delay"),
    "animation": ("animation-name", "animation-duration", "animation-timing-function",
                  "animation-delay", "animation-iteration-count", "animation-direction",
                  "animation-fill-mode", "animation-play-state"),
    "outline": ("outline-width", "outline-style", "outline-color"),
    "text-decoration": ("text-decoration-line", "text-decoration-style",
                        "text-decoration-color", "text-decoration-thickness"),
    "list-style": ("list-style-type", "list-style-position", "list-style-image"),
    "columns": ("column-width", "column-count"),
    "container": ("container-name", "container-type"),
    "overscroll-behavior": ("overscroll-behavior-x", "overscroll-behavior-y"),
}

# Findings that are known and left as they are. Key: (file under the css folder, selector,
# property of the conditional rule). Value: what it does today and why it is not changed here.
# An entry is not a rule that is meant: it is a rule that never applies, kept on record until
# someone decides. Fixing one removes its line here (the last test fails on an entry that is no
# longer a finding).
EXEMPT: dict[tuple[str, str, str], str] = {
    ("pages/prep.css", ".pp-slist", "grid-template-columns"):
        "prep.css:126 sets one column at max-width 760px and prep.css:300 sets two columns "
        "later, so the app shows two columns at every width. The locked mockup shows two "
        "columns, and one column at max-width 900px and below. Which of these the app should "
        "do is the owner's decision; nothing is changed here.",
}


@dataclass(frozen=True)
class Rule:
    file: str
    line: int
    order: int
    selectors: tuple[str, ...]
    conditions: tuple[str, ...]
    declarations: tuple[tuple[str, str, bool], ...]  # (property, value, important)


def _strip_comments(text: str) -> str:
    """Comments become spaces, with their newlines kept so line numbers stay true."""
    return re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text, flags=re.S)


def _split_top(text: str, sep: str) -> list[str]:
    """Split on `sep` outside brackets and quotes (a data URL holds semicolons and commas)."""
    parts, depth, quote, start = [], 0, "", 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote and text[i - 1] != "\\":
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _declarations(body: str) -> tuple[tuple[str, str, bool], ...]:
    out = []
    for part in _split_top(body, ";"):
        name, colon, value = part.partition(":")
        if not colon or not name.strip():
            continue
        value = " ".join(value.split())
        important = value.lower().endswith("!important")
        if important:
            value = value[: -len("!important")].strip()
        prop = name.strip()
        out.append((prop if prop.startswith("--") else prop.lower(), value, important))
    return tuple(out)


def _block_end(text: str, open_at: int) -> int:
    """The index of the brace that closes the block opened at `open_at`."""
    depth, quote = 0, ""
    for i in range(open_at, len(text)):
        ch = text[i]
        if quote:
            if ch == quote and text[i - 1] != "\\":
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
    raise ValueError("unbalanced braces")


def parse_css(text: str, file: str = "") -> list[Rule]:
    """Every style rule of a stylesheet, in source order, with the conditions it sits under."""
    text = _strip_comments(text)
    rules: list[Rule] = []

    def walk(start: int, end: int, conditions: tuple[str, ...]) -> None:
        i = start
        while i < end:
            brace = text.find("{", i, end)
            semi = text.find(";", i, end)
            if brace == -1:
                return
            if semi != -1 and semi < brace and text[i:semi].strip().startswith("@"):
                i = semi + 1  # a statement such as @import or @charset
                continue
            prelude = " ".join(text[i:brace].split())
            close = _block_end(text, brace)
            low = prelude.lower()
            if low.startswith(_CONDITIONAL) or low.startswith("@layer"):
                inner = conditions + (prelude,) if low.startswith(_CONDITIONAL) else conditions
                walk(brace + 1, close, inner)
            elif low.startswith(_OPAQUE) or low.startswith("@"):
                pass
            else:
                line = text.count("\n", 0, i + len(text[i:brace]) - len(text[i:brace].lstrip()))
                rules.append(Rule(
                    file=file, line=line + 1, order=len(rules),
                    selectors=tuple(" ".join(s.split()) for s in _split_top(prelude, ",")),
                    conditions=conditions,
                    declarations=_declarations(text[brace + 1:close]),
                ))
            i = close + 1

    walk(0, len(text), ())
    return rules


def _longhands(prop: str) -> frozenset[str]:
    return frozenset(_SHORTHANDS.get(prop, (prop,)))


_SCROLLS = ("auto", "scroll")
_CUTS = ("hidden", "clip")


def _wins(x: Rule, x_important: bool, y: Rule, y_important: bool) -> bool:
    """True when a declaration in rule `x` beats one in rule `y` for the same element and the
    same specificity: importance first, then source order."""
    if x_important != y_important:
        return x_important
    return x.order > y.order


def _scroll_values(prop: str, value: str) -> dict[str, str]:
    """The longhands the same-condition check reads, with their values: each overflow axis and
    max-height. Any other property gives nothing."""
    if prop == "overflow":
        parts = value.split() or [""]
        return {"overflow-x": parts[0], "overflow-y": parts[-1]}
    if prop in ("overflow-x", "overflow-y", "max-height"):
        return {prop: value}
    return {}


def overridden(rules: list[Rule], exempt: dict | None = None) -> list[str]:
    """Every place where a rule can never apply, or stops a box scrolling, because another rule
    with the same selector wins the cascade. One line per finding; a finding listed in `exempt`
    (EXEMPT unless given) is left out. Two shapes:

    1. A property a conditional rule sets is set again by an unconditional rule that wins: the
       later one when both are normal or both `!important`, the `!important` one otherwise.
    2. Under one identical condition (or none), the rule that wins turns off scrolling another
       rule turned on (hidden or clip against auto or scroll), or caps again a box another rule
       set free (a max-height against none)."""
    exempt = EXEMPT if exempt is None else exempt
    return _base_beats_conditional(rules, exempt) + _meaning_changed(rules, exempt)


def _base_beats_conditional(rules: list[Rule], exempt: dict) -> list[str]:
    found = []
    for a in rules:
        if not a.conditions:
            continue
        for b in rules:
            if b.conditions:
                continue
            shared = set(a.selectors) & set(b.selectors)
            if not shared:
                continue
            for prop_a, value_a, important_a in a.declarations:
                for prop_b, value_b, important_b in b.declarations:
                    if not (_longhands(prop_a) & _longhands(prop_b)):
                        continue
                    if not _wins(b, important_b, a, important_a):
                        continue  # the conditional rule wins
                    if prop_a == prop_b and value_a == value_b:
                        continue  # the same value twice changes nothing
                    if _restated(rules, a, b, important_b, prop_a):
                        continue  # the pair is repeated further down, and the repeat wins
                    how = ("on the same selector afterwards, so the later rule wins"
                           if b.order > a.order else
                           "on the same selector with !important, so the base rule wins")
                    for sel in sorted(shared):
                        if (a.file, sel, prop_a) in exempt:
                            continue
                        found.append(
                            f"{a.file}:{a.line} `{sel}` sets {prop_a}: {value_a} inside "
                            f"{' and '.join(a.conditions)}, but line {b.line} sets "
                            f"{prop_b}: {value_b}{' !important' if important_b else ''} "
                            f"{how} at every size")
    return found


def _restated(rules: list[Rule], a: Rule, b: Rule, important_b: bool, prop: str) -> bool:
    """True when a rule under the same conditions as `a` sets the property again on a selector
    they share and beats the base rule `b`: the conditional value applies after all."""
    return any(
        c.conditions == a.conditions and set(c.selectors) & set(a.selectors)
        and any(_longhands(p) >= _longhands(prop) and _wins(c, important_c, b, important_b)
                for p, _v, important_c in c.declarations)
        for c in rules)


def _meaning_changed(rules: list[Rule], exempt: dict) -> list[str]:
    # (conditions, selector, longhand) -> every declaration of it, in source order
    groups: dict[tuple, list[tuple[Rule, str, str, str, bool]]] = {}
    for rule in rules:
        for prop, value, important in rule.declarations:
            for longhand, part in _scroll_values(prop, value).items():
                for sel in rule.selectors:
                    groups.setdefault((rule.conditions, sel, longhand), []).append(
                        (rule, prop, value, part, important))
    found = []
    seen: set[tuple[int, str, str]] = set()  # one line per losing declaration, not per axis
    for (conditions, sel, longhand), entries in groups.items():
        winner = entries[0]
        for entry in entries[1:]:
            if _wins(entry[0], entry[4], winner[0], winner[4]) or entry[0] is winner[0]:
                winner = entry
        for rule, prop, value, part, _important in entries:
            if rule is winner[0]:
                continue
            if longhand == "max-height":
                lost = part == "none" and winner[3] != "none"
                effect = "the box is capped again"
            else:
                lost = part in _SCROLLS and winner[3] in _CUTS
                effect = "the box no longer scrolls"
            if not lost or (rule.file, sel, prop) in exempt or (rule.order, sel, prop) in seen:
                continue
            seen.add((rule.order, sel, prop))
            where = f"inside {' and '.join(conditions)}" if conditions else "with no condition"
            found.append(
                f"{rule.file}:{rule.line} `{sel}` sets {prop}: {value} {where}, but line "
                f"{winner[0].line} sets {winner[1]}: {winner[2]} on the same selector under "
                f"the same condition and wins, so {effect}")
            break
    return found


def effective(rules: list[Rule], selector: str, conditions: tuple[str, ...],
              longhand: str) -> tuple[str, Rule] | None:
    """The value of an overflow axis or of max-height that wins for `selector` when
    `conditions` hold, among the rules with that exact selector that have no condition or
    exactly those conditions. None when no such rule sets it."""
    winner = None
    for rule in rules:
        if selector not in rule.selectors or rule.conditions not in ((), conditions):
            continue
        for prop, value, important in rule.declarations:
            part = _scroll_values(prop, value).get(longhand)
            if part is None:
                continue
            if winner is None or rule is winner[0] or _wins(rule, important, winner[0], winner[2]):
                winner = (rule, part, important)
    return (winner[1], winner[0]) if winner else None


def _sheets() -> list[Path]:
    return sorted(CSS_DIR.rglob("*.css"))


def _rules_of(path: Path) -> list[Rule]:
    return parse_css(path.read_text(encoding="utf-8"), path.relative_to(CSS_DIR).as_posix())


def test_the_parser_reads_selectors_conditions_and_declarations():
    rules = parse_css(
        "/* note { */\n"
        ".a, .b > c { color: red; background: url('data:x;y,z') !important }\n"
        "@container kwin (min-width: 900px) {\n"
        "  @media (prefers-reduced-motion: reduce) { .a { overflow: auto; } }\n"
        "}\n"
        "@keyframes spin { from { opacity: 0 } to { opacity: 1 } }\n"
        ".a { overflow-y: hidden }\n", "x.css")
    assert [(r.selectors, r.conditions, r.line) for r in rules] == [
        ((".a", ".b > c"), (), 2),
        ((".a",), ("@container kwin (min-width: 900px)",
                   "@media (prefers-reduced-motion: reduce)"), 4),
        ((".a",), (), 7),
    ]
    assert rules[0].declarations == (
        ("color", "red", False), ("background", "url('data:x;y,z')", True))


def test_a_later_base_rule_that_undoes_a_responsive_rule_is_found():
    lost = (
        "@container kwin (min-width: 1551px) { .box { max-height: 50vh; overflow: auto; } }\n"
        ".box { padding: 0; overflow: hidden; }\n")
    found = overridden(parse_css(lost, "x.css"))
    assert len(found) == 1 and "x.css:1 `.box` sets overflow: auto" in found[0], found
    # A longhand after a shorthand, and the other way round, collide too.
    assert len(overridden(parse_css(
        "@media (max-width: 500px) { .box { overflow-y: auto; } }\n.box { overflow: hidden; }",
        "x.css"))) == 1
    assert len(overridden(parse_css(
        "@media (max-width: 500px) { .box { padding: 0; } }\n.box { padding-left: 4px; }",
        "x.css"))) == 1


def test_rules_in_the_right_order_or_on_other_selectors_are_not_reported():
    kept = (
        ".box { padding: 0; overflow: hidden; }\n"
        "@container kwin (min-width: 1551px) { .box { max-height: 50vh; overflow-y: auto; } }\n"
        ".modal .box { max-height: none; overflow: hidden; }\n"
        "@media (max-width: 500px) { .box { color: red !important; margin: 0; } }\n"
        ".box { color: blue; margin: 0; }\n"
        # A pair written twice: the second conditional rule comes after the second base rule.
        "@media (max-width: 760px) { .bar { padding: 8px; } }\n"
        ".bar { padding: 10px; }\n"
        "@media (max-width: 760px) { .bar { padding: 8px; } }\n")
    assert overridden(parse_css(kept, "x.css")) == []


def test_importance_decides_which_rule_wins():
    """`!important` beats source order: a later normal rule does not beat an earlier important
    one, and a later important rule beats an earlier normal one. The check reports the rule that
    really wins."""
    cap = "@container kwin (min-width: 1551px) { .box { max-height: 50vh; overflow-y: auto; } }\n"
    # An important base rule ABOVE the responsive rule still wins: the box never scrolls.
    found = overridden(parse_css(".box { overflow: hidden !important; }\n" + cap, "x.css"))
    assert len(found) == 1, found
    assert "x.css:2 `.box` sets overflow-y: auto" in found[0] and "!important" in found[0], found
    # An important responsive rule beats a later normal base rule: nothing is lost.
    assert overridden(parse_css(
        "@container kwin (min-width: 1551px) { .box { overflow: auto !important; } }\n"
        ".box { overflow: hidden; }\n", "x.css")) == []
    # Both important: source order decides again, and the later base rule wins.
    assert len(overridden(parse_css(
        "@container kwin (min-width: 1551px) { .box { overflow: auto !important; } }\n"
        ".box { overflow: hidden !important; }\n", "x.css"))) == 1
    # A pair repeated further down rescues the responsive value only if the repeat really wins:
    # here the base rule is important, so neither responsive rule ever applies.
    assert len(overridden(parse_css(
        "@media (max-width: 760px) { .bar { padding: 8px; } }\n"
        ".bar { padding: 10px !important; }\n"
        "@media (max-width: 760px) { .bar { padding: 8px; } }\n", "x.css"))) == 2


def test_a_box_that_stops_scrolling_under_the_same_condition_is_found():
    """Two rules for one selector under one identical condition: the later one wins. When it
    turns a scrolling box into a cut-off one, or caps again a box that was set free, that is the
    same accident inside one block."""
    same_block = (
        "@container kwin (min-width: 1551px) {\n"
        "  .box { max-height: 50vh; overflow: auto; }\n"
        "  .box { overflow: hidden; }\n"
        "}\n")
    found = overridden(parse_css(same_block, "x.css"))
    assert len(found) == 1, found
    assert "x.css:2 `.box` sets overflow: auto" in found[0] and "line 3" in found[0], found
    # The same condition written as two blocks, a longhand and a keyword that also cuts.
    assert len(overridden(parse_css(
        "@media (max-width: 700px) { .box { overflow-y: scroll; } }\n"
        "@media (max-width: 700px) { .box { overflow: clip; } }\n", "x.css"))) == 1
    # No condition at all is one condition too.
    assert len(overridden(parse_css(
        ".box { overflow: auto; }\n.box { overflow-y: hidden; }\n", "x.css"))) == 1
    # A cap after the box was set free.
    assert len(overridden(parse_css(
        ".modal .box { max-height: none; }\n.modal .box { max-height: 40vh; }\n",
        "x.css"))) == 1


def test_same_condition_rules_that_keep_the_meaning_are_not_reported():
    kept = (
        # the same value twice
        "@container kwin (min-width: 1551px) { .a { overflow: auto; } .a { overflow: auto; } }\n"
        # scrolling turned ON by the later rule, and a cap lifted by the later rule
        ".b { overflow: hidden; }\n.b { overflow-y: auto; }\n"
        ".c { max-height: 40vh; }\n.c { max-height: none; }\n"
        # the earlier rule is important, so it still wins
        ".d { overflow: auto !important; }\n.d { overflow: hidden; }\n"
        # a different condition is an ordinary responsive rule
        "@media (max-width: 700px) { .e { overflow: auto; } }\n"
        "@media (max-width: 400px) { .e { overflow: hidden; } }\n"
        # the other axis is cut; the one that scrolls still scrolls
        ".f { overflow-y: auto; }\n.f { overflow-x: hidden; }\n")
    assert overridden(parse_css(kept, "x.css")) == []


def test_no_stylesheet_has_a_responsive_rule_undone_by_a_later_base_rule():
    sheets = _sheets()
    assert len(sheets) > 20, sheets  # the folder is read, pages included
    found = [line for path in sheets for line in overridden(_rules_of(path))]
    assert found == [], "\n".join(found)


def capped_boxes_that_lost_their_scroll(rules: list[Rule]) -> tuple[int, list[str]]:
    """How many rules cap a box and make it scroll under a condition (a max-height with
    overflow auto or scroll), and those whose overflow-y, once every rule with the same selector
    has had its say under that condition, is no longer auto or scroll."""
    capped, lost = 0, []
    for a in rules:
        values: dict[str, str] = {}
        for prop, value, _important in a.declarations:
            values.update(_scroll_values(prop, value))
        if (not a.conditions or values.get("max-height", "none") == "none"
                or values.get("overflow-y") not in _SCROLLS):
            continue
        capped += 1
        for sel in a.selectors:
            value, rule = effective(rules, sel, a.conditions, "overflow-y")
            if value not in _SCROLLS:
                lost.append(f"{a.file}:{a.line} `{sel}` is capped and set to scroll, but line "
                            f"{rule.line} wins with overflow-y: {value}")
    return capped, lost


def test_a_capped_box_keeps_its_scroll_whatever_the_order_or_importance():
    cap = "@container kwin (min-width: 1551px) { .box { max-height: 50vh; overflow-y: auto; } }\n"
    base = ".box { overflow: hidden; }\n"
    assert capped_boxes_that_lost_their_scroll(parse_css(base + cap, "x.css")) == (1, [])
    for broken in (
            cap + base,                                          # the base rule comes later
            ".box { overflow: hidden !important; }\n" + cap,     # the base rule is important
            cap + cap.replace("auto", "hidden"),                 # the same condition, later
            cap.replace("; } }", "; } .box { overflow: clip; } }")):  # the same block, later
        count, lost = capped_boxes_that_lost_their_scroll(parse_css(broken, "x.css"))
        assert count >= 1 and len(lost) == 1, (broken, lost)
    # An important cap beats a later normal base rule.
    kept = cap.replace("overflow-y: auto", "overflow-y: auto !important") + base
    assert capped_boxes_that_lost_their_scroll(parse_css(kept, "x.css")) == (1, [])


def test_a_capped_box_that_scrolls_keeps_its_scrolling_through_the_whole_sheet():
    """A box given a max-height and overflow auto or scroll under a condition is a box meant to
    scroll there. Whatever rule wins for the same selector under that condition, importance and
    order counted, must leave its overflow-y at auto or scroll."""
    capped = 0
    lost = []
    for path in _sheets():
        count, gone = capped_boxes_that_lost_their_scroll(_rules_of(path))
        capped += count
        lost += gone
    assert capped >= 1, "the Tailor preview's wide-window cap was not found"
    assert lost == [], lost


def test_every_exemption_is_still_a_finding_and_gives_a_reason():
    """An entry in EXEMPT must name something the check would report without it: a rule that was
    fixed, moved or was never a finding cannot stay listed."""
    all_found = [line for path in _sheets() for line in overridden(_rules_of(path), exempt={})]
    stale = sorted(
        key for key in EXEMPT
        if not any(line.startswith(f"{key[0]}:") and f"`{key[1]}` sets {key[2]}:" in line
                   for line in all_found))
    assert stale == [], stale
    assert len(all_found) == len(EXEMPT), all_found
    assert all(len(reason.split()) >= 4 for reason in EXEMPT.values()), EXEMPT
