"""#174 sweep: an error shown to a person carries a registered code, or is on a listed allowlist
with a reason (issue #174 invariant "a sweep test finds any user-facing failure without a code",
build prompt task G item 3).

The scan reads the source of the whole of kestrel/ (never imports it) for the error surfaces the
earlier tasks A to G code:

1. `UserFacingError` subclasses (tests/test_user_facing_codes.py holds each class's own check;
   here the ten that still show no code are pinned as a known list, and a raise of the bare base
   class, which can never carry a code, is refused).
2. A refusal sent as JSON: `JSONResponse({"error": ...})` or `HTTPException(detail=...)` with no
   code beside the sentence (`coded`, `json_error` or a `code` key).
3. A startup card: every `StartupError("...")` code is one `STARTUP_ERROR_CODES` maps to a
   registered STA code.
4. The troubleshooting guide: each code beside an entry is pinned to its registry title and to the
   place the app shows it; every link into the table resolves.
5. Plain status replies, as above.

A NEW uncoded error turns a scan red: it needs a registered code, or an entry below with its
reason (a listed entry whose code lands, or whose site is gone, must leave the list, so the list
only shrinks). The ten uncoded classes and the eight JSON functions (16 calls) get their
codes in plan slice 20, which needs owner-approved wording (D-ERR-980 pattern);
nothing here adds a code.

Plain status replies (round 1, D-ERR-990): an `HTMLResponse`, `PlainTextResponse`, `Response`
or `JSONResponse` with a 4xx or 5xx status and no code is either HIDDEN by a documented pattern (a
missing row answered 404 with no body or the bare token "not found" or "source not found"; the
browser layer never swaps a 4xx body, kestrel-ui.js:1093-1111) or listed in KNOWN_UNCODED_SHOWN
with its file, function and lines. A new reply outside the pattern, or one more inside it, turns
the sweep red. Slice 20 codes the listed ones with owner-approved wording (W6); no code or wording
is added here.

The rule (owner, 2026-12-17, D-ERR-17401): "A 4xx or 5xx reply needs no code if its body is empty
or exactly 'not found' or 'source not found', and its status is 404 when it has a body. The app
never shows that body, and it names nothing a person can fix. Any other error reply that a
person, the extension, the local API or the MCP server can read carries a registered code." A bare
404 sent to an API or MCP caller does not count as seen. "Exactly" is read with letter case and
outer spaces aside ("Not found" matches), as the scan has done since D-ERR-990. HIDDEN_REPLY_COUNT
pins how many replies the rule exempts (86 on 2026-12-17), so a new one is added on purpose. The
press that gets such a reply shows the generic failure toast, whose fallback code is APP-002
(D-ERR-17402). The two whole pages a plain link opened with that bare body, the Role page and
Practice for a role Kestrel does not have, now answer a page visit with a page that carries
APP-003 and keep the bare reply only for htmx (D-ERR-17403).
"""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

import pytest

from kestrel import error_codes
from tests.test_user_facing_codes import UNCODED as UNCODED_CLASSES
from tests.test_user_facing_codes import user_facing_classes

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "kestrel"
GUIDE = ROOT / "docs" / "guide"

# Names whose call puts a registered code beside the sentence.
CODED_CALLS = frozenset({"coded", "json_error"})

# The three user-facing error classes that still show no code: slice 20 coded the other seven
# (item 115); these wait for #230 step 9. Reasons live in tests/test_user_facing_codes.py
# UNCODED; this pins the set so a new uncoded class cannot hide behind an old entry.
KNOWN_UNCODED_CLASSES = frozenset({
    "HostedModeError", "OutOfCredit", "SecretWriteError",
})

_LEARNING = (
    "the calibrate and label JSON errors were left to batch G by D-ERR-984 and not coded there; "
    "no registered code's approved meaning covers them yet (plan slice 20, owner wording)"
)
_WINDOW = "window-control JSON not-found, left to batch G by D-ERR-984 and not coded there"
_QUICK = (
    "quick-answer JSON errors (bad input, not found); no registered code covers them yet "
    "(plan slice 20, owner wording)"
)
_DIAG = "fixed-body refusals for a loopback diagnostics POST; no person sees them"
# (file, function) -> (how many calls, why it has no code yet): 9 functions, 17 calls.
KNOWN_UNCODED_JSON: dict[tuple[str, str], tuple[int, str]] = {
    ("kestrel/web/routes_learning.py", "calibrate_reveal"): (2, _LEARNING),
    ("kestrel/web/routes_learning.py", "calibrate_rate"): (3, _LEARNING),
    ("kestrel/web/routes_learning.py", "calibrate_skip"): (1, _LEARNING),
    ("kestrel/web/routes_learning.py", "calibrate_tune"): (2, _LEARNING),
    ("kestrel/web/routes_learning.py", "api_label"): (3, _LEARNING),
    ("kestrel/web/routes_window.py", "_not_found"): (1, _WINDOW),
    ("kestrel/web/routes_quick.py", "answer"): (3, _QUICK),
    ("kestrel/web/routes_quick.py", "offer_settings"): (1, _QUICK),
    ("kestrel/ui_events.py", "ui_event"): (1, _DIAG),
}


_SHOWN_WHY = (
    "a sentence a person can see or a script reads, with no code; coded in slice 20 with "
    "owner-approved wording (W6)"
)
HIDDEN_REPLY_COUNT = 86  # replies the rule exempts (D-ERR-17401, 2026-12-17); count a new one here
SHOWN_REPLY_COUNT = 113  # the sum of KNOWN_UNCODED_SHOWN
KNOWN_UNCODED_SHOWN: dict[tuple[str, str], int] = {  # (file, function) -> reply count; # line(s)
    ("kestrel/web/app.py", "_db_busy"): 1,  # 1682
    ("kestrel/web/error_page.py", "handle"): 1,  # 96
    ("kestrel/web/error_page.py", "render"): 1,  # 86
    ("kestrel/web/pages/about.py", "download_diagnostics"): 1,  # 367
    ("kestrel/web/pages/about_install.py", "new_id"): 1,  # 126
    ("kestrel/web/pages/analytics.py", "_held_export"): 1,  # 299
    ("kestrel/web/pages/analytics.py", "export_pdf"): 1,  # 410
    ("kestrel/web/pages/backup.py", "download_backup"): 1,  # 69
    ("kestrel/web/pages/backup.py", "export_profile"): 2,  # 90, 93
    ("kestrel/web/pages/bench.py", "check_queue"): 1,  # 711
    ("kestrel/web/pages/documents.py", "add_entry"): 1,  # 1268
    ("kestrel/web/pages/documents.py", "edit_entry"): 1,  # 1312
    ("kestrel/web/pages/documents.py", "remove_entry"): 1,  # 1342
    ("kestrel/web/pages/extension_api.py", "document_text"): 4,  # 387, 390, 397, 409
    ("kestrel/web/pages/models_ui.py", "change_form"): 1,  # 656
    ("kestrel/web/pages/models_ui.py", "change_reset"): 1,  # 941
    ("kestrel/web/pages/models_ui.py", "change_save"): 1,  # 678
    ("kestrel/web/pages/models_ui.py", "change_undo"): 1,  # 1005
    ("kestrel/web/pages/offers.py", "edit_sheet"): 2,  # 677, 681
    ("kestrel/web/pages/onboarding.py", "onboarding_action"): 1,  # 1045
    ("kestrel/web/pages/onboarding.py", "onboarding_edit"): 1,  # 731
    ("kestrel/web/pages/onboarding.py", "onboarding_mode"): 1,  # 991
    ("kestrel/web/pages/onboarding.py", "onboarding_restart"): 1,  # 1132
    ("kestrel/web/pages/orgs.py", "hide"): 1,  # 211
    ("kestrel/web/pages/orgs.py", "page"): 1,  # 260
    ("kestrel/web/pages/orgs.py", "refresh_summary_route"): 1,  # 151
    ("kestrel/web/pages/orgs.py", "state"): 1,  # 250
    ("kestrel/web/pages/orgs.py", "summary_card"): 1,  # 133
    ("kestrel/web/pages/orgs.py", "unhide"): 1,  # 235
    ("kestrel/web/pages/prep.py", "download"): 1,  # 376
    ("kestrel/web/pages/prep.py", "render_pdf"): 1,  # 333
    ("kestrel/web/pages/profile.py", "correction_change"): 4,  # 717, 742, 745, 750
    ("kestrel/web/pages/profile.py", "correction_remove"): 1,  # 782
    ("kestrel/web/pages/profile.py", "correction_restore"): 2,  # 825, 828
    ("kestrel/web/pages/profile.py", "photo_file"): 1,  # 354
    ("kestrel/web/pages/profile.py", "profile_save"): 2,  # 848, 850
    ("kestrel/web/pages/profile.py", "profile_start_fresh"): 1,  # 901
    ("kestrel/web/pages/profile.py", "profile_undo"): 4,  # 914, 918, 930, 933
    ("kestrel/web/pages/profile.py", "title_variant_change"): 1,  # 964
    ("kestrel/web/pages/pursuits.py", "capture_outcome"): 1,  # 1324
    ("kestrel/web/pages/pursuits.py", "move_status"): 1,  # 1046
    ("kestrel/web/pages/pursuits.py", "panel"): 1,  # 916
    ("kestrel/web/pages/renders.py", "_do_swap"): 4,  # 777, 783, 789, 791
    ("kestrel/web/pages/renders.py", "attach_to_pursuit"): 1,  # 1304
    ("kestrel/web/pages/renders.py", "change_look"): 1,  # 1021
    ("kestrel/web/pages/renders.py", "download"): 6,  # 1395, 1401, 1419, 1422, 1427, 1430
    ("kestrel/web/pages/renders.py", "edit_wording"): 2,  # 939, 979
    ("kestrel/web/pages/role.py", "cover_letter_download"): 3,  # 2733, 2740, 2745
    ("kestrel/web/pages/role.py", "render_tab"): 1,  # 799
    ("kestrel/web/pages/role.py", "undo_view"): 1,  # 1370
    ("kestrel/web/pages/runs_page.py", "drawer"): 1,  # 715
    ("kestrel/web/pages/settings.py", "decide_calibration"): 1,  # 403
    ("kestrel/web/pages/settings.py", "learning_export"): 1,  # 1615
    ("kestrel/web/pages/settings.py", "save_appearance"): 1,  # 380
    ("kestrel/web/pages/settings.py", "settings_section"): 1,  # 260
    ("kestrel/web/pages/settings_computer.py", "checklist_action"): 1,  # 470
    ("kestrel/web/pages/settings_computer.py", "mode_save"): 1,  # 198
    ("kestrel/web/pages/settings_data.py", "applied_copy"): 1,  # 460
    ("kestrel/web/pages/settings_data.py", "backup_download"): 1,  # 153
    ("kestrel/web/pages/settings_learn.py", "export_ratings"): 1,  # 350
    ("kestrel/web/pages/settings_learn.py", "learn_switch"): 1,  # 302
    ("kestrel/web/pages/settings_learn.py", "suggestion"): 1,  # 154
    ("kestrel/web/pages/settings_roles.py", "cutoffs_save"): 1,  # 415
    ("kestrel/web/pages/settings_roles.py", "rule_number"): 1,  # 189
    ("kestrel/web/pages/settings_roles.py", "rule_switch"): 1,  # 162
    ("kestrel/web/pages/settings_roles.py", "see_them"): 1,  # 297
    ("kestrel/web/pages/settings_roles.py", "show_anyway"): 1,  # 309
    ("kestrel/web/pages/settings_roles.py", "unhide"): 2,  # 492, 495
    ("kestrel/web/pages/setup.py", "setup_action"): 1,  # 261
    ("kestrel/web/pages/setup.py", "setup_mode"): 1,  # 149
    ("kestrel/web/pages/sources_ui.py", "remove_source"): 1,  # 859
    ("kestrel/web/pages/sources_ui.py", "set_cadence"): 1,  # 816
    ("kestrel/web/pages/stories.py", "delete_confirm"): 1,  # 146
    ("kestrel/web/pages/today.py", "today_summary"): 1,  # 432
    ("kestrel/web/pages/work_search_log.py", "export_work_search_log"): 1,  # 94
    ("kestrel/web/routes_control.py", "run_now"): 5,  # 111, 116, 131, 143, 145
    ("kestrel/web/routes_learning.py", "calibrate_tune_undo"): 1,  # 469
    ("kestrel/web/routes_pages.py", "opportunity_expand"): 1,  # 711
    ("kestrel/web/routes_pages.py", "runs_now"): 3,  # 1110, 1121, 1141
    ("kestrel/web/routes_quick.py", "restore"): 1,  # 270
    ("kestrel/web/routes_quick.py", "undo"): 2,  # 156, 161
}


# --------------------------------------------------------------------------------- the scanners
def _call_name(node: ast.Call) -> str:
    return getattr(node.func, "id", getattr(node.func, "attr", ""))


def _assignments(
    scope: ast.AST,
) -> tuple[dict[str, list[ast.AST]], set[str], set[str]]:
    """The values each plain name is assigned in `scope`, the names given a "code" item
    (`body["code"] = ...`) and the names given an "error" or "detail" item (`body["error"] = ...`),
    so a body built in steps and passed on by name is still read."""
    values: dict[str, list[ast.AST]] = {}
    coded_names: set[str] = set()
    sentence_names: set[str] = set()
    for n in ast.walk(scope):
        targets: list[ast.AST] = []
        value = None
        if isinstance(n, ast.Assign):
            targets, value = list(n.targets), n.value
        elif isinstance(n, ast.AnnAssign) and n.value is not None:
            targets, value = [n.target], n.value
        elif isinstance(n, ast.NamedExpr):
            targets, value = [n.target], n.value
        for t in targets:
            if isinstance(t, ast.Name) and value is not None:
                values.setdefault(t.id, []).append(value)
            if (
                isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
                and isinstance(t.slice, ast.Constant)
            ):
                if t.slice.value == "code":
                    coded_names.add(t.value.id)
                elif t.slice.value in ("error", "detail"):
                    sentence_names.add(t.value.id)
    return values, coded_names, sentence_names


def _expand(node: ast.AST, scope: tuple, depth: int = 0):
    """`node` and, for a name, what it was assigned in the function (followed a few steps)."""
    yield node
    if isinstance(node, ast.Name) and depth < 4:
        for value in scope[0].get(node.id, []):
            yield from _expand(value, scope, depth + 1)


def _has_code(node: ast.AST, scope) -> bool:
    """True when the expression puts a code beside its sentence: a `coded(...)` or
    `json_error(...)` call, or a dict with a "code" key, in it or in a name it uses."""
    for n in ast.walk(node):
        for m in _expand(n, scope) if isinstance(n, ast.Name) else (n,):
            if isinstance(n, ast.Name) and n.id in scope[1]:
                return True
            for k in ast.walk(m):
                if isinstance(k, ast.Call) and _call_name(k) in CODED_CALLS:
                    return True
                if isinstance(k, ast.Dict) and any(
                    isinstance(key, ast.Constant) and key.value == "code" for key in k.keys
                ):
                    return True
    return False


def _is_sentence_dict(node: ast.AST, scope, depth: int = 0) -> bool:
    """A dict with an "error" or "detail" key: written inline, unpacked into a dict literal
    (`{**{"error": ...}}`), merged (`a | b`), built by `dict(error=...)`, or held in a name."""
    if depth > 4:
        return False
    for n in _expand(node, scope):
        if isinstance(n, ast.Name) and n.id in scope[2]:
            return True
        if isinstance(n, ast.Dict):
            for key, value in zip(n.keys, n.values, strict=True):
                if isinstance(key, ast.Constant) and key.value in ("error", "detail"):
                    return True
                if key is None and _is_sentence_dict(value, scope, depth + 1):
                    return True
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr):
            if _is_sentence_dict(n.left, scope, depth + 1) or _is_sentence_dict(
                n.right, scope, depth + 1
            ):
                return True
        elif isinstance(n, ast.Call) and _call_name(n) == "dict":
            if any(k.arg in ("error", "detail") for k in n.keywords):
                return True
            if any(_is_sentence_dict(a, scope, depth + 1) for a in n.args):
                return True
    return False


def _json_body(node: ast.Call) -> ast.AST | None:
    return node.args[0] if node.args else next(
        (k.value for k in node.keywords if k.arg == "content"), None)


def _is_json_sentence_call(node: ast.Call, scope) -> bool:
    """A call that sends an uncoded error sentence as JSON (`JSONResponse` or
    `HTTPException(detail=...)`)."""
    if _has_code(node, scope):
        return False
    name = _call_name(node)
    if name == "JSONResponse":
        body = _json_body(node)
        return body is not None and _is_sentence_dict(body, scope)
    if name == "HTTPException":
        return any(k.arg == "detail" for k in node.keywords) or len(node.args) >= 2
    return False


def _walk_functions(tree: ast.AST):
    """Every call with the name of its function and that function's assignments."""
    def walk(node: ast.AST, func: str, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func, scope = node.name, _assignments(node)
        if isinstance(node, ast.Call):
            yield func, scope, node
        for child in ast.iter_child_nodes(node):
            yield from walk(child, func, scope)

    yield from walk(tree, "", _assignments(tree))


def uncoded_json_sites(source: str, rel: str) -> dict[tuple[str, str], int]:
    """(file, function) -> count of uncoded JSON error sentences. A bare `HTTPException(404)`
    carries no sentence, so it is not an error text."""
    found: dict[tuple[str, str], int] = {}
    for func, scope, node in _walk_functions(ast.parse(source)):
        if _is_json_sentence_call(node, scope):
            found[(rel, func)] = found.get((rel, func), 0) + 1
    return found


RESPONSES = frozenset({"JSONResponse", "HTMLResponse", "PlainTextResponse", "Response"})
CODE_MARKERS = frozenset({"coded", "json_error", "code_headers", "error_code", "code_html",
                          "code_tag", "shown_code"})
# Hidden by pattern (D-ERR-990, the owner's rule D-ERR-17401): a missing row answered 404 with no
# body, or with the bare token below. The browser layer never swaps a 4xx body (kestrel-ui.js
# `failed`; the press shows its own "That did not go through, so nothing changed." with code
# APP-002), and these name no problem a person can fix.
HIDDEN_404_BODIES = frozenset({"", "not found", "source not found"})


def status_replies(source: str, rel: str) -> list[tuple[str, int, int, str]]:
    """(function, line, status, kind) of every `HTMLResponse`/`PlainTextResponse`/`Response`/
    `JSONResponse` with a literal 4xx or 5xx status and no code beside it, other than a JSON
    sentence (the JSON scan above owns those). `kind` is "hidden" for the pattern, else "shown"."""
    out: list[tuple[str, int, int, str]] = []
    for func, scope, node in _walk_functions(ast.parse(source)):
        if _call_name(node) not in RESPONSES or _is_json_sentence_call(node, scope):
            continue
        status = next((k.value for k in node.keywords if k.arg == "status_code"), None)
        if not (isinstance(status, ast.Constant) and isinstance(status.value, int)
                and status.value >= 400):
            continue
        if any(isinstance(n, ast.Call) and _call_name(n) in CODE_MARKERS
               for n in ast.walk(node)):
            continue
        body = node.args[0] if node.args else next(
            (k.value for k in node.keywords if k.arg in ("content",)), None)
        text = body.value if isinstance(body, ast.Constant) and isinstance(body.value, str) \
            else None
        empty = body is None or text == ""
        hidden = empty or (status.value == 404 and text is not None
                           and text.strip().lower() in HIDDEN_404_BODIES)
        out.append((func, node.lineno, status.value, "hidden" if hidden else "shown"))
    return out


def base_class_raises(source: str) -> int:
    """How many times the source builds the bare `UserFacingError` (it has no code to carry)."""
    return sum(
        1 for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Call) and _call_name(n) == "UserFacingError"
    )


def _module_strings(tree: ast.AST) -> dict[str, str]:
    """Module-level `NAME = "text"` assignments, to resolve a code kept in a constant."""
    return {
        t.id: node.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for t in node.targets if isinstance(t, ast.Name)
    }


def startup_error_codes(source: str, constants: dict[str, str]) -> list[str | None]:
    """The first argument of every `StartupError(...)`: its string, or None when it cannot be
    resolved from a literal or a module constant."""
    out: list[str | None] = []
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.Call) and _call_name(n) == "StartupError" and n.args:
            arg = n.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                out.append(arg.value)
            elif isinstance(arg, (ast.Name, ast.Attribute)):
                out.append(constants.get(getattr(arg, "id", getattr(arg, "attr", ""))))
            else:
                out.append(None)
    return out


def _sources() -> list[tuple[str, str]]:
    return [
        (p.relative_to(ROOT).as_posix(), p.read_text(encoding="utf-8"))
        for p in sorted(PACKAGE.rglob("*.py"))
    ]


def _all_uncoded_json() -> dict[tuple[str, str], int]:
    found: dict[tuple[str, str], int] = {}
    for rel, text in _sources():
        found.update(uncoded_json_sites(text, rel))
    return found


# ------------------------------------------------------------ the scanners find what they should
def test_the_json_scan_finds_an_error_with_no_code_and_skips_a_coded_one():
    src = '''
async def bad():
    return JSONResponse({"error": "no such thing"}, status_code=404)

async def worse():
    raise HTTPException(status_code=400, detail="That did not work.")

async def fine():
    return JSONResponse(coded({"error": "x"}, "NET-006", "r"), status_code=400)

async def also_fine():
    return json_error("x", "NET-006", 400, route="r")

async def carries_its_own():
    return JSONResponse({"error": "x", "code": error_code(exc)}, status_code=409)

async def no_sentence():
    raise HTTPException(status_code=404)

async def data_only():
    return JSONResponse({"accepted": True})
'''
    assert uncoded_json_sites(src, "kestrel/x.py") == {
        ("kestrel/x.py", "bad"): 1,
        ("kestrel/x.py", "worse"): 1,
    }


def test_the_json_scan_reads_a_content_keyword_too():
    src = 'def f():\n    return JSONResponse(status_code=400, content={"detail": "x"})\n'
    assert uncoded_json_sites(src, "kestrel/x.py") == {("kestrel/x.py", "f"): 1}


def test_the_base_class_scan_counts_a_bare_raise_and_not_a_subclass():
    assert base_class_raises("raise UserFacingError('x')\nraise errors.UserFacingError('y')") == 2
    assert base_class_raises("raise InvalidBackupError('x')") == 0


def test_the_startup_scan_resolves_literals_and_constants_and_flags_the_rest():
    src = (
        "raise StartupError('no_port', 'r', 'd')\n"
        "raise StartupError(health.OFFER_CODE, 'r', 'd')\n"
        "raise StartupError(make(), 'r', 'd')\n"
    )
    assert startup_error_codes(src, {"OFFER_CODE": "safe_mode_offer"}) == [
        "no_port", "safe_mode_offer", None]


# ------------------------------------------------------------------- the real tree: the sweep
def test_every_uncoded_user_facing_class_is_in_the_known_list_of_ten():
    # Read the code off each class itself, not off the list, so a new uncoded class is seen.
    uncoded = {
        q for q in user_facing_classes()
        if getattr(importlib.import_module(q.split(":")[0]), q.split(":")[1]).code is None
    }
    assert {q.rsplit(":", 1)[1] for q in uncoded} == KNOWN_UNCODED_CLASSES
    assert uncoded == set(UNCODED_CLASSES)
    assert len(KNOWN_UNCODED_CLASSES) == 3
    for qualified, reason in UNCODED_CLASSES.items():
        assert reason.strip(), qualified  # each of the three says why it has no code yet


def test_no_code_raises_the_bare_base_class():
    # The base shows no code, so raising it would show an error that can never carry one.
    raised = {rel: base_class_raises(text) for rel, text in _sources()}
    assert {rel: n for rel, n in raised.items() if n} == {}


def test_no_json_refusal_in_kestrel_leaves_out_its_code_except_the_listed_ones():
    found = _all_uncoded_json()
    known = {key: count for key, (count, _why) in KNOWN_UNCODED_JSON.items()}
    new = {k: v for k, v in found.items() if known.get(k, 0) < v}
    gone = {k: v for k, v in known.items() if found.get(k, 0) < v}
    assert not new, (
        f"an error shown as JSON has no code (give it a registered code, or list it in "
        f"KNOWN_UNCODED_JSON with its reason): {sorted(new.items())}"
    )
    assert not gone, (
        f"a listed site now has a code or is gone, so shrink KNOWN_UNCODED_JSON: "
        f"{sorted(gone.items())}"
    )


def test_the_report_names_every_allowlisted_site_and_its_reason():
    """The sweep's own report: each of the ten classes and each JSON site, one line with the why."""
    lines = [f"{q}: {why}" for q, why in sorted(UNCODED_CLASSES.items())]
    lines += [
        f"{rel}::{func} x{count}: {why}"
        for (rel, func), (count, why) in sorted(KNOWN_UNCODED_JSON.items())
    ]
    assert len(lines) == len(UNCODED_CLASSES) + len(KNOWN_UNCODED_JSON)
    assert all(": " in line and line.split(": ", 1)[1].strip() for line in lines)


def test_every_startup_error_carries_a_code_the_start_card_maps_to_a_registered_one():
    from kestrel.desktop import shell

    constants: dict[str, str] = {}
    for rel, text in _sources():
        if rel in ("kestrel/desktop/shell.py", "kestrel/startup_health.py"):
            constants.update(_module_strings(ast.parse(text)))
    seen: list[str | None] = []
    for _rel, text in _sources():
        seen += startup_error_codes(text, constants)
    assert seen, "no StartupError found: the scan is not reading the tree"
    unknown = [c for c in seen if c not in shell.STARTUP_ERROR_CODES]
    assert not unknown, f"a startup error with no registered STA code: {unknown}"
    for registered in shell.STARTUP_ERROR_CODES.values():
        assert error_codes.get(registered).code == registered


# ---------------------------------------------------------------- the troubleshooting guide
LINK = re.compile(r"\[([A-Z]{3}-\d{3})\]\(error-codes\.md#([a-z]{3}-\d{3})\)")


def test_troubleshooting_links_the_table_and_every_code_beside_the_prose_resolves():
    text = (GUIDE / "troubleshooting.md").read_text(encoding="utf-8")
    table = (GUIDE / "error-codes.md").read_text(encoding="utf-8")
    assert "(error-codes.md)" in text  # the plain link to the whole table
    links = LINK.findall(text)
    assert len(links) >= 15
    for shown, anchor in links:
        assert anchor == shown.lower(), (shown, anchor)
        assert error_codes.lookup(shown) is not None, f"{shown} is not a live registered code"
        assert f'<a id="{anchor}"></a>' in table, f"{anchor} has no entry in error-codes.md"
    # No code is written without its link: every code-shaped word is one of the links.
    named = set(re.findall(r"\b[A-Z]{3}-\d{3}\b", text))
    assert named == {shown for shown, _ in links}


@pytest.mark.parametrize("name", sorted(p.name for p in GUIDE.glob("*.md")))
def test_a_guide_never_links_a_code_anchor_the_table_lacks(name):
    table = (GUIDE / "error-codes.md").read_text(encoding="utf-8")
    text = (GUIDE / name).read_text(encoding="utf-8")
    for anchor in re.findall(r"error-codes\.md#([a-z0-9-]+)", text):
        assert f'<a id="{anchor}"></a>' in table, f"{name}: {anchor}"


# The exact reasons, pinned: a known-list reason cannot be swapped for another sentence of any
# length (round 1, finding 2). Changing one is a decision, made here and in the table above.
PINNED_REASONS = {
    "_LEARNING": (
        "the calibrate and label JSON errors were left to batch G by D-ERR-984 and not coded "
        "there; no registered code's approved meaning covers them yet (plan slice 20, owner "
        "wording)"
    ),
    "_WINDOW": "window-control JSON not-found, left to batch G by D-ERR-984 and not coded there",
    "_QUICK": (
        "quick-answer JSON errors (bad input, not found); no registered code covers them yet "
        "(plan slice 20, owner wording)"
    ),
    "_DIAG": "fixed-body refusals for a loopback diagnostics POST; no person sees them",
    "_SHOWN_WHY": (
        "a sentence a person can see or a script reads, with no code; coded in slice 20 with "
        "owner-approved wording (W6)"
    ),
}


def test_every_known_list_reason_is_the_exact_pinned_text():
    assert {_LEARNING, _WINDOW, _QUICK, _DIAG} == {
        PINNED_REASONS["_LEARNING"], PINNED_REASONS["_WINDOW"], PINNED_REASONS["_QUICK"],
        PINNED_REASONS["_DIAG"]}
    assert {why for _n, why in KNOWN_UNCODED_JSON.values()} <= {
        PINNED_REASONS["_LEARNING"], PINNED_REASONS["_WINDOW"], PINNED_REASONS["_QUICK"],
        PINNED_REASONS["_DIAG"]}
    assert _SHOWN_WHY == PINNED_REASONS["_SHOWN_WHY"]
    for key, (count, _why) in KNOWN_UNCODED_JSON.items():
        assert count >= 1, key


# ----------------------------------------------------------- JSON shapes that used to pass
@pytest.mark.parametrize(
    "src",
    [
        # the body is built first and passed by name
        'def f():\n    body = {"error": "bad"}\n    return JSONResponse(body, status_code=400)\n',
        'def f():\n    body = {"detail": "bad"}\n    out = body\n    return JSONResponse(out)\n',
        # unpacked into a dict literal
        'def f():\n    return JSONResponse({**{"error": "bad"}}, status_code=400)\n',
        'def f():\n    extra = {"error": "bad"}\n    return JSONResponse({**extra, "ok": 1})\n',
        # merged, or built by dict()
        'def f():\n    return JSONResponse({"ok": 1} | {"error": "bad"})\n',
        'def f():\n    return JSONResponse(dict(error="bad"), status_code=400)\n',
    ],
)
def test_a_json_error_whose_dict_is_not_inline_is_still_found(src):
    assert uncoded_json_sites(src, "kestrel/x.py") == {("kestrel/x.py", "f"): 1}


@pytest.mark.parametrize(
    "src",
    [
        'def f():\n    body = coded({"error": "bad"}, "NET-006", "r")\n'
        "    return JSONResponse(body)\n",
        'def f():\n    body = {"error": "bad"}\n    body["code"] = "NET-006"\n'
        "    return JSONResponse(body)\n",
        'def f():\n    return JSONResponse({**{"error": "bad"}, "code": "NET-006"})\n',
    ],
)
def test_a_json_error_given_its_code_in_steps_is_not_flagged(src):
    assert uncoded_json_sites(src, "kestrel/x.py") == {}


@pytest.mark.parametrize(
    "src",
    [
        'def f():\n    body = {}\n    body["error"] = "bad"\n    return JSONResponse(body)\n',
        'def f():\n    body = {"ok": 1}\n    body["detail"] = "bad"\n'
        "    return JSONResponse(body, status_code=400)\n",
    ],
)
def test_a_json_error_added_by_subscript_assignment_is_found(src):
    assert uncoded_json_sites(src, "kestrel/x.py") == {("kestrel/x.py", "f"): 1}


def test_an_error_added_by_subscript_is_not_flagged_once_its_code_is_added():
    src = (
        'def f():\n    body = {}\n    body["error"] = "bad"\n    body["code"] = "NET-006"\n'
        "    return JSONResponse(body)\n"
    )
    assert uncoded_json_sites(src, "kestrel/x.py") == {}


# -------------------------------------------------------------------- the plain status replies
def test_the_status_scan_hides_only_the_missing_row_pattern():
    src = (
        "def a():\n    return HTMLResponse('not found', status_code=404)\n"
        "def b():\n    return HTMLResponse('', status_code=404)\n"
        "def c():\n    return HTMLResponse(status_code=404)\n"
        "def d():\n    return PlainTextResponse('Source not found', status_code=404)\n"
        "def e():\n    return HTMLResponse('That rule is not one Kestrel has.', status_code=404)\n"
        "def f():\n    return HTMLResponse('not found', status_code=400)\n"
        "def g():\n    return PlainTextResponse(f'Could not: {why}', status_code=500)\n"
        "def h():\n    return HTMLResponse('x', status_code=409, headers=code_headers('DAT-003'))\n"
        "def i():\n    return JSONResponse({'error': 'x'}, status_code=400)\n"
        "def j():\n    return HTMLResponse('fine', status_code=200)\n"
    )
    got = {f: kind for f, _line, _status, kind in status_replies(src, "kestrel/x.py")}
    assert got == {"a": "hidden", "b": "hidden", "c": "hidden", "d": "hidden",
                   "e": "shown", "f": "shown", "g": "shown"}


def test_the_scan_exempts_exactly_what_the_owner_rule_names():
    """D-ERR-17401, case by case: an empty body is exempt at any 4xx or 5xx status; a body is
    exempt only at 404 and only when it is the whole token, not a sentence that holds it."""
    src = (
        "def empty_400():\n    return HTMLResponse('', status_code=400)\n"
        "def none_503():\n    return Response(status_code=503)\n"
        "def upper():\n    return HTMLResponse('Not found', status_code=404)\n"
        "def source():\n    return HTMLResponse('source not found', status_code=404)\n"
        "def dotted():\n    return HTMLResponse('not found.', status_code=404)\n"
        "def longer():\n    return HTMLResponse('Role not found', status_code=404)\n"
        "def inside():\n    return HTMLResponse('That page was not found', status_code=404)\n"
        "def gone_410():\n    return HTMLResponse('not found', status_code=410)\n"
        "def source_500():\n    return HTMLResponse('source not found', status_code=500)\n"
    )
    got = {f: kind for f, _line, _status, kind in status_replies(src, "kestrel/x.py")}
    assert got == {"empty_400": "hidden", "none_503": "hidden", "upper": "hidden",
                   "source": "hidden", "dotted": "shown", "longer": "shown", "inside": "shown",
                   "gone_410": "shown", "source_500": "shown"}


def test_the_plain_status_replies_are_hidden_by_the_pattern_or_listed():
    shown: dict[tuple[str, str], int] = {}
    hidden = 0
    for rel, text in _sources():
        for func, _line, _status, kind in status_replies(text, rel):
            if kind == "hidden":
                hidden += 1
            else:
                shown[(rel, func)] = shown.get((rel, func), 0) + 1
    new = {k: v for k, v in shown.items() if KNOWN_UNCODED_SHOWN.get(k, 0) < v}
    gone = {k: v for k, v in KNOWN_UNCODED_SHOWN.items() if shown.get(k, 0) < v}
    assert not new, (
        "a reply with a status of 400 or more has a sentence and no code: give it a registered "
        f"code, or list it in KNOWN_UNCODED_SHOWN with its reason: {sorted(new.items())}"
    )
    assert not gone, f"a listed reply now has a code or is gone, so shrink the list: {gone}"
    assert sum(KNOWN_UNCODED_SHOWN.values()) == SHOWN_REPLY_COUNT
    assert hidden == HIDDEN_REPLY_COUNT, (
        f"{hidden} replies match the hidden pattern, {HIDDEN_REPLY_COUNT} are pinned: a new "
        "missing-row reply is counted here on purpose"
    )


def test_the_numbers_of_the_sweep_add_up():
    """216 plain 4xx and 5xx replies in 162 functions (round 1 measurement plus the diagnostics
    post, less the Role page and Practice, which share one reply since D-ERR-17403): 86 hidden by
    the pattern, 113 listed as shown (81 functions), and the 17 JSON sentence
    calls (9 functions)."""
    json_calls = sum(count for count, _why in KNOWN_UNCODED_JSON.values())
    assert (HIDDEN_REPLY_COUNT, SHOWN_REPLY_COUNT, json_calls) == (86, 113, 17)
    assert HIDDEN_REPLY_COUNT + SHOWN_REPLY_COUNT + json_calls == 216
    assert len(KNOWN_UNCODED_SHOWN) == 81 and len(KNOWN_UNCODED_JSON) == 9


# ------------------------------------------------------- the troubleshooting guide, pair by pair
# Each entry's lead -> {code: (registry title, file, scope, token)}. A code appears beside an entry
# only where the app shows it there; a situation with no code shown gets none (round 1). The pin
# says WHERE: `scope` is the function or class (or the module-level name) in `file` whose source
# must hold `token`, the code itself or a module constant that is assigned the code (round 2).
CHK = "kestrel/doctor.py"
SRCV = "kestrel/web/source_view.py"
MTASK = "kestrel/services/model_tasks.py"
CONSENT = "kestrel/services/online_consent.py"
RUNS = "kestrel/web/pages/runs_page.py"
CONV = "kestrel/docs/convert.py"
AUTH = "kestrel/web/auth.py"
SHOWN_BESIDE = {
    "Models says “AI engine not running” or the health check cannot reach Ollama.": {
        "CHK-005": ("The AI engine is not running", CHK, "_check_ollama", "CHK-005"),
    },
    "Models says downloads are missing, or a download stopped.": {
        "CHK-006": ("A model is not downloaded", CHK, "_check_models_present", "CHK-006"),
        "MDL-006": ("A model download or build stalled", MTASK, "_reason", "MDL-006"),
    },
    "A health check shows a reading-room, thinking, or answer-format problem.": {
        "CHK-007": ("A model has too little room to read", CHK, "_check_num_ctx", "CHK-007"),
        "CHK-008": ("A model failed the room-to-read test", CHK, "_check_needle", "CHK-008"),
        "CHK-009": ("A model does not turn thinking off", CHK, "_check_thinking", "CHK-009"),
        "CHK-010": ("A model does not answer in the right format", CHK, "_check_schema",
                    "CHK-010"),
    },
    "“Browser (PDF)” is warned or PDF rendering fails.": {
        "CHK-011": ("No browser was found for PDFs", CHK, "_check_browser", "CHK-011"),
    },
    "The page says no online provider is connected, approval for online models is missing, "
    "or an online action was not started.": {
        "ONL-003": ("Nothing was sent: the send was not confirmed", CONSENT, "REFUSAL_CODES",
                    "ONL-003"),
        "ONL-006": ("Nothing was sent: online models are off", CONSENT, "REFUSAL_CODES",
                    "ONL-006"),
    },
    "A source says “Slowed down.”": {
        "SRC-002": ("The site asked Kestrel to slow down", SRCV, "REASON_BY_CODE", "SRC-002"),
    },
    "A source says “Needs you.”": {
        "SRC-008": ("The page was not found", SRCV, "REASON_BY_CODE", "SRC-008"),
    },
    "The run says “Did not run.”": {
        "RUN-001": ("The run did not run", RUNS, "status_of", "RUN_NOT_RUN_CODE"),
        "RUN-002": ("Kestrel closed before the run ended", RUNS, "status_of",
                    "RUN_INTERRUPTED_CODE"),
    },
    "A resume file cannot be read or the extracted text is wrong.": {
        "IMP-001": ("File type not supported", CONV, "UnsupportedFormat", "IMP-001"),
        "IMP-002": ("File too large", CONV, "FileTooLarge", "IMP-002"),
        "IMP-003": ("No text in the file", CONV, "NoExtractableText", "IMP-003"),
        "IMP-004": ("File could not be read", CONV, "ConvertError", "IMP-004"),
    },
    "The preview or PDF does not appear.": {
        "CHK-011": ("No browser was found for PDFs", CHK, "_check_browser", "CHK-011"),
    },
    "A restore says the file is invalid, unreadable, or from a newer Kestrel version.": {
        "DAT-001": ("Backup file not usable", "kestrel/services/backup.py",
                    "InvalidBackupError", "DAT-001"),
    },
    "A source check, model download, or key test cannot connect.": {
        "SRC-004": ("The site took too long to answer", SRCV, "REASON_BY_CODE", "SRC-004"),
        "MDL-004": ("Kestrel could not reach the AI", MTASK, "_reason", "MDL-004"),
    },
    "Another device cannot open Kestrel.": {
        "NET-002": ("No access key is set up yet", AUTH, "auth_response", "NET-002"),
        "NET-003": ("The access key is missing or wrong", AUTH, "auth_response", "NET-003"),
    },
}


def shows_code_in(file: str, scope: str, token: str, code: str) -> bool:
    """True when `scope` (a function or class, or a module-level name) in `file` holds `token`,
    and a token that is a constant name is assigned `code` in that module."""
    source = (ROOT / file).read_text(encoding="utf-8")
    tree = ast.parse(source)
    node = None
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == scope:
            node = n
        elif isinstance(n, (ast.Assign, ast.AnnAssign)) and any(
            isinstance(t, ast.Name) and t.id == scope
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
        ):
            node = n
        if node is not None:
            break
    if node is None:
        return False
    if token not in (ast.get_source_segment(source, node) or ""):
        return False
    if token == code:
        return True
    return _module_strings(tree).get(token) == code


def _entries(text: str) -> dict[str, str]:
    """Each bold-led paragraph of the guide: its lead (the bold words) -> the paragraph."""
    out = {}
    for para in text.split("\n\n"):
        m = re.match(r"\*\*(.+?)\*\*", para)
        if m:
            out[m.group(1)] = para
    return out


def test_every_code_beside_an_entry_is_pinned_to_its_registry_title_and_where_it_shows():
    text = (GUIDE / "troubleshooting.md").read_text(encoding="utf-8")
    entries = _entries(text)
    beside = {lead: {c for c, _a in LINK.findall(para)} for lead, para in entries.items()}
    beside = {lead: codes for lead, codes in beside.items() if codes}
    assert beside == {lead: set(pairs) for lead, pairs in SHOWN_BESIDE.items()}, (
        "a code sits beside an entry the app does not show it for (or the reverse)"
    )
    for lead, pairs in SHOWN_BESIDE.items():
        for code, (title, file, scope, token) in pairs.items():
            assert error_codes.get(code).title == title, f"{code} beside {lead!r}"
            assert shows_code_in(file, scope, token, code), (
                f"{file}: {scope} does not hold {code} ({token}), so the app does not show it "
                f"beside {lead!r}"
            )


def test_a_pin_that_points_at_a_place_without_the_code_fails():
    # MDL-004 is shown by a model task failing, not by the engine health check; a constant that
    # is assigned another code is no pin either; a scope that does not exist is no pin.
    assert shows_code_in("kestrel/services/model_tasks.py", "_reason", "MDL-004", "MDL-004")
    assert not shows_code_in("kestrel/doctor.py", "_check_ollama", "MDL-004", "MDL-004")
    assert not shows_code_in("kestrel/web/pages/runs_page.py", "status_of",
                             "RUN_INTERRUPTED_CODE", "RUN-001")
    assert not shows_code_in("kestrel/doctor.py", "_no_such_check", "CHK-005", "CHK-005")
