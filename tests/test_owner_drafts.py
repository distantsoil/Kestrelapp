"""Wording a person reads that has not been signed off is marked, listed and held (D-VRAM-3
rounds 10 and 11).

INVARIANT, default deny: in the files the graphics-memory and local-engine work changed, EVERY
string literal (and f-string), however it reaches the screen (a call, a constant, a return, a
help text, a docstring that is shown, a value passed along), is one of three things: wording
that was there before this work, pinned in tests/contracts/known_literals.toml; an OWNER-ONLY
DRAFT, a module-level constant in a block headed by the "OWNER-ONLY DRAFT WORDING" comment and
listed in DRAFTS, for the owner to sign off at the merge card; or a literal no person reads,
listed in NOT_SHOWN with the reason (or, for option names and defaults shown in --help, in
VISIBLE_SYNTAX). Nothing is matched on how a string is printed. Literals are str and bytes,
including every literal inside an f-string's {...} holes and format specs (round 16). Text made
only of constants (`+`, `%`, `.format()`, `.join()`, `str()` of literals and of constants:
module names assigned once, plainly or annotated, including one aliasing a class constant, and
class attributes read as Class.NAME, self.NAME, cls.NAME or inside the class body) is folded and
checked as a whole with Python's own types: bytes are text too, but a bytes `+`, `%` or `.join`
stays bytes and is decoded once at the end (a character split across two bytes literals is one
character); `+` or `.join` with mismatched item types does not fold, while mixed formatting whose
arguments the scanner resolves to constants (literal positional or keyword arguments, and a
literal tuple after `%`) folds to Python's result (`"{}".format(b'Ollama')`, `"%s" % b'Ollama'`,
`b'%a' % 'Ollama'`); starred, unpacked and dict-keyed forms do not fold (limits below); and
`str()` of bytes folds to its repr (`b'Ollama'`).
Docstrings that count: a command's or callback's (by a `.command` or `.callback` decorator, by
`app.command(...)(fn)` or `callback=fn`); one the file itself reads (X.__doc__ for every def or
class named X; Class.method.__doc__ for that method of every class named Class; inspect.getdoc
with X by position or keyword); one another checked file reads, matched by name, not by node
(X.__doc__, a.X.__doc__, inspect.getdoc(...)): every def, class or method in this file with the
name X counts; and a module docstring read as __doc__ in its own module or, by another checked
file, under the module's own name (its file stem). Any other docstring is left out.

WHAT THIS CATCHES, said plainly (rounds 11 and 12, owner's decision): wording added in these
five files. Wording from outside them is covered instead by two pins, and by the owner's
merge-card review. The pins hold exactly this (tests/contracts/owner_draft_inputs.toml):
- imports: each kestrel name imported, as "module" for `import module` and "module:name" for
  `from module import name` (absolute or relative, anywhere in the file), other than the checked
  modules; one more name, even from a module already imported from, fails;
- reads: one entry per call whose callee name is in READ_CALLS, as "scope: callee", the scope
  being the call's innermost lexical scope only, keyed by node: '<module>', a class body
  ('Class.<body>') or a function or method by its qualified name ('step_build', 'Class.m',
  'outer.<locals>.inner'); by the scanner's own labelling convention (not a statement about
  when or where Python evaluates them), everything of a def or class outside its body, such as
  bases, keywords, decorators, defaults, annotations and type parameters, is labelled with the
  scope around it; a second such call in a scope fails.
Not covered, and left to that review: an import made at run time (importlib, __import__), an
import of a local module that is not a kestrel one (for example scripts.*), text reached through
another object (a dict, a list, an instance, a default argument, a base class's constant read
through self in a subclass), a docstring read through a variable that holds the function, text
read by a call whose callee name is not in READ_CALLS (including a reading function held under
another name), a command or callback registered without its decorator in another file, through
an attribute or as a keyword (`models_app.command("x")(f=fn)`, `Typer(callback=setup._cb)`), an
import alias of a checked module or function used to read a docstring (`from kestrel.llm import
egress as door; door.__doc__`), a chain of class-constant aliases, mixed formatting whose
arguments the scanner cannot resolve (starred or unpacked arguments, a dict-keyed percent form:
`"{}".format(*(b'x',))`, `"%(k)s" % {"k": b'x'}`), and an allowed or earlier text reused at a new
visible place (the lists are by text, not by use).
"""

from __future__ import annotations

import ast
import pathlib
import tomllib
from collections import Counter

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
FILES = ("kestrel/setup.py", "kestrel/cli.py", "kestrel/llm/egress.py",
         "kestrel/services/model_tasks.py", "scripts/vram_live_check.py")
MARKER = "OWNER-ONLY DRAFT WORDING"

# Every OWNER-ONLY DRAFT, by file and constant: the owner signs these off at the merge card.
DRAFTS: dict[str, dict[str, str]] = {
    "kestrel/cli.py": {
        "PLAN_USAGE_LINE": "  usage       : {usage}",
        "_BACKEND_HELP": ("External backend name: frontier (OpenRouter), openmodel, anthropic, "
                          "openai or opencode-go."),
        "MODELS_BUILD_HELP": "Create the derived num_ctx models from each Modelfile, sent to "
                             "Ollama directly.",
        "KESTREL_IS_RUNNING": "Kestrel is running. Quit it from the tray first, then run "
                              "{command} again.",
        "NO_FILE_LOCKS": "Kestrel cannot tell whether it is already open, because the disk that "
                         "holds {folder} does not support file locks. Nothing was started or "
                         "changed. Keep Kestrel's data folder on a disk inside this computer.",
    },
    "kestrel/llm/egress.py": {
        "CHATGPT_DIRECT_ONLY": "ChatGPT authentication requires a direct connection",
        "CLAUDE_NATIVE_ONLY": "Claude Code inference uses the installed client",
        "CLAUDE_INFERENCE_ONLY": "Claude Code submits prompts only for inference",
        "CLAUDE_DESTINATION": "Claude plan",
        "CHATGPT_AUTH_REFUSED": "the request is not an allowed ChatGPT authentication operation",
        "NOT_SENT_INTERNET": "not sent: a request for the local engine to an address on the "
                             "internet",
        "NOT_SENT_NO_ADDRESS": "not sent: a request to this computer or the local network has "
                               "no usable address",
        "NOT_SENT_PROXY": "not sent: a request to this computer or the local network would go "
                          "through a proxy",
        "NOT_FOLLOWED": "not followed: a request to this computer or the local network was "
                        "answered with a redirect ({status})",
    },
    "kestrel/setup.py": {
        "GO_MODEL_LIST": "GET {url} (list the eligible Go models, print the table)",
        "GO_JSON_MODE": "JSON mode",
        "HOSTED_HELP": ("With --hosted: openrouter (default), openmodel, anthropic, openai or "
                        "opencode-go."),
        "PULLING_FROM": "       pulling {tag} from {address}",
        "STEP_LINE": "         {step}",
        "OLLAMA_CLIENT_NOT_RUN": "{command}: not run; Kestrel asks Ollama directly",
    },
    "kestrel/services/model_tasks.py": {
        "TERMINAL_NOT_ANSWERING": "Ollama is not answering at {address}. Start Ollama, then run "
                                  "the same command again.",
        "TERMINAL_STALLED": "The download stalled (no data for ten minutes). Run the same "
                            "command again to continue it.",
    },
    "scripts/vram_live_check.py": {
        "DESCRIPTION": "Measure what Ollama really holds in graphics memory, beside what "
                       "Kestrel predicts.",
        "UNKNOWN_NAME": "?",
        "URL_HELP": "Ollama address (default this computer)",
        "NO_ANSWER": "Ollama did not answer /api/ps at {url}: {error}",
        "NOTHING_LOADED": "Ollama has no model loaded. Load one first (see the steps at the "
                          "top).",
        "LOADED_LINE": "{name}: size {size:.2f} GiB, size_vram {vram:.2f} GiB, context_length "
                       "{ctx}, expires_at {expires}",
        "NOT_DERIVED": "  not a Kestrel derived model: no prediction",
        "PARALLEL_SEEN": "  parallel seen {parallel} (context_length / baked num_ctx {ctx}, "
                         "INFERRED)",
        "WEIGHTS": "  predicted weights {weights} GiB (READ models.yml model_sizes_gb)",
        "KV": "  predicted KV {kv} GiB at parallel {parallel} (INFERRED kv_bytes_per_token)",
        "TOTAL": "  predicted total {total:.2f} GiB vs measured size {size:.2f} GiB",
        "NO_NVIDIA": "nvidia-smi: not available",
        "NVIDIA": "nvidia-smi: {used:.2f} GiB used of {total:.2f} GiB",
    },
}


# Literals this work added that no person reads, by file, each with the reason. Anything else new
# is wording: a marked draft above, or pinned once the owner signs it off.
_KEY = "a dict key, header or JSON field name"
_ID = "an identifier, path, flag, scheme or encoding, never shown as wording"
NOT_SHOWN: dict[str, dict[str, str]] = {
    "kestrel/setup.py": {" ": "the separator joining a command's words", "/api/create": _ID,
                         "notice": _KEY, "/api/pull": _ID,
                         "build": "the kind of a model task", "model": _KEY,
                         "stream": _KEY, "utf-8": _ID},
    "kestrel/cli.py": {"/api/create": _ID, "pid": _KEY,
                       "run": "the command's own name, put into KESTREL_IS_RUNNING",
                       "serve": "the command's own name, put into KESTREL_IS_RUNNING",
                       "worker": "the command's own name, put into KESTREL_IS_RUNNING"},
    "kestrel/llm/egress.py": {
        "api_key_env": _KEY, "engine": _KEY, "provider": _KEY, "data": _KEY,
        "chatgpt": _ID, "claude-code": _ID, "model": _KEY,
        "https://auth.openai.com/.well-known/jwks.json": _ID,
        "https://auth.openai.com/api/accounts/oauth/revoke": _ID,
        "https://auth.openai.com/api/accounts/oauth/token": _ID,
        "{}/models": _ID, "{}/responses": _ID,
        "_pool": _ID, "_uds": _ID, "base_url": _ID,
        "follow_redirects": _KEY, "host": _KEY, "http": _ID, "https": _ID,
        "request": _KEY, "response": _KEY, "trust_env": _KEY,
    },
    "kestrel/services/model_tasks.py": {"{}{}": "the address joined to an API path"},
    "scripts/vram_live_check.py": {
        "": "an empty value for a missing reading", ",": "the CSV separator nvidia-smi writes",
        "--format=csv,noheader,nounits": _ID, "--query-gpu=memory.used,memory.total": _ID,
        "GET": _ID, "__main__": _ID, "context_length": _KEY, "expires_at": _KEY,
        "local": "the door's purpose", "model": _KEY, "models": _KEY, "name": _KEY,
        "nvidia-smi": "the program run", "replace": "a decoding mode", "size": _KEY,
        "size_vram": _KEY, "utf-8": _ID, "{}/api/ps": "the address joined to an API path",
        "/": "the character stripped from the end of the address"},
}

# Shown to a person, but syntax or data rather than authored wording: listed so the owner sees
# them at the merge card, and allowed without a draft (round 11, Codex).
VISIBLE_SYNTAX: dict[str, dict[str, str]] = {
    "kestrel/setup.py": {"opencode-go": "provider name accepted by --hosted"},
    "scripts/vram_live_check.py": {
        "--url": "a command-line option name, shown in --help: syntax",
        "--timeout": "a command-line option name, shown in --help: syntax",
        "http://127.0.0.1:11434": "the default address, shown in --help and in the line when "
                                  "Ollama does not answer: data",
    },
}


def _text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        return node.value.decode("utf-8", "replace")  # round 16: bytes are text too
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return None


_HELP_HOOKS = {"command", "callback"}


def _is_command(fn: ast.AST) -> bool:
    """A function a decorator registers as a command-line command or callback (its docstring
    is its help)."""
    for d in getattr(fn, "decorator_list", []):
        f = d.func if isinstance(d, ast.Call) else d
        if isinstance(f, ast.Attribute) and f.attr in _HELP_HOOKS:
            return True
    return False


def _registered(tree: ast.Module) -> set[str]:
    """Names of functions registered as a command or callback without a decorator:
    `app.command(...)(fn)`, `app.callback(...)(fn)`, and `callback=fn` in any call (round 16)."""
    names: set[str] = set()
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Call) and isinstance(f.func, ast.Attribute) and (
                f.func.attr in _HELP_HOOKS):
            names |= {a.id for a in n.args if isinstance(a, ast.Name)}
        names |= {k.value.id for k in n.keywords
                  if k.arg == "callback" and isinstance(k.value, ast.Name)}
    return names


def _assigned(stmt: ast.AST) -> tuple[str, ast.AST] | None:
    """(name, value) for `name = value` or `name: T = value` with one plain name, else None."""
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(
            stmt.targets[0], ast.Name):
        return stmt.targets[0].id, stmt.value
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None and isinstance(
            stmt.target, ast.Name):
        return stmt.target.id, stmt.value
    return None


_Text = str | bytes


def _scope_constants(body: list[ast.stmt], outer: dict[str, _Text]) -> dict[str, _Text]:
    """Names in BODY (a module or a class body) assigned exactly once, plainly or with an
    annotation, to constant text (str or bytes); folding may use OUTER's names."""
    counts: dict[str, int] = {}
    for n in body:
        if isinstance(n, ast.Assign | ast.AnnAssign | ast.AugAssign):
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                if isinstance(t, ast.Name):
                    counts[t.id] = counts.get(t.id, 0) + 1
    out: dict[str, _Text] = {}
    for _ in range(3):  # a constant built from constants defined before it
        for n in body:
            pair = _assigned(n)
            if pair is not None and counts.get(pair[0]) == 1:
                text = _fold(pair[1], {**outer, **out})
                if text is not None:
                    out[pair[0]] = text
    return out


_FUNC = ast.FunctionDef | ast.AsyncFunctionDef


class _Scope:
    """Where one node is, by node (round 14): its innermost scope's qualified name, the class
    whose body it is in (if any) and the class whose method holds it (self and cls)."""

    __slots__ = ("label", "body_of", "self_of")

    def __init__(self, label: str, body_of: ast.ClassDef | None,
                 self_of: ast.ClassDef | None) -> None:
        self.label, self.body_of, self.self_of = label, body_of, self_of


def scopes(tree: ast.Module) -> dict[int, _Scope]:
    """A scope label for each node, keyed by the node: the scanner's labelling convention for
    the read pin, not Python's runtime rule (in 3.12, for example, a type parameter's bound is
    evaluated lazily in its own annotation scope). Everything of a def or class outside its body
    (decorators, arguments, annotations, defaults, the return annotation, type parameters,
    bases, keywords) is labelled with the enclosing scope; a lambda or comprehension is
    labelled with the scope it is written in; a function's body is its own scope
    ('outer.<locals>.inner', 'Class.m'), a class's body is 'Class.<body>', and the module's own
    statements are '<module>'."""
    out: dict[int, _Scope] = {}

    def walk(node: ast.AST, here: _Scope, qual: str, is_class: bool) -> None:
        """Record NODE (and everything in it) in HERE, opening a new scope for a function or
        class body. QUAL is the qualified name of HERE; IS_CLASS says HERE is a class body."""
        out[id(node)] = here
        if isinstance(node, _FUNC | ast.ClassDef):
            name = (f"{qual}.{node.name}" if is_class else
                    f"{qual}.<locals>.{node.name}" if qual else node.name)
            if isinstance(node, _FUNC):
                inner = _Scope(name, None, here.body_of if is_class else here.self_of)
                inner_is_class = False
            else:
                inner = _Scope(f"{name}.<body>", node, here.self_of)
                inner_is_class = True
            body = {id(stmt) for stmt in node.body}
            # Everything outside the body (decorators, arguments with their annotations and
            # defaults, the return annotation, type parameters, bases, keywords) is labelled
            # with the scope around it, by convention (round 15: annotations were missed and
            # raised KeyError).
            for child in ast.iter_child_nodes(node):
                if id(child) not in body:
                    walk(child, here, qual, is_class)
            for stmt in node.body:
                walk(stmt, inner, name, inner_is_class)
            return
        for child in ast.iter_child_nodes(node):
            walk(child, here, qual, is_class)

    top = _Scope("<module>", None, None)
    for stmt in tree.body:
        walk(stmt, top, "", False)
    out[id(tree)] = top
    return out


def scope_of(where: dict[int, _Scope], tree: ast.Module, node: ast.AST) -> _Scope:
    """NODE's scope, never raising: a node `scopes` did not record takes its nearest recorded
    parent's scope, and the module's if none (round 15)."""
    if id(node) in where:
        return where[id(node)]
    parents = {id(c): p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    current: ast.AST | None = node
    while current is not None and id(current) not in where:
        current = parents.get(id(current))
    return where[id(current)] if current is not None else where[id(tree)]


def _constants(tree: ast.Module) -> tuple[dict[str, _Text], dict[int, dict[str, _Text]]]:
    """(module constants by name, plus "Class.NAME" for a class name only one class has; each
    class's own constants, keyed by the class node)."""
    module = _scope_constants(tree.body, {})
    classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    own = {id(c): _scope_constants(c.body, module) for c in classes}
    names: dict[str, list[ast.ClassDef]] = {}
    for c in classes:
        names.setdefault(c.name, []).append(c)
    shared = dict(module)
    for name, nodes in names.items():
        if len(nodes) == 1:  # a name two classes share is not guessed
            shared.update({f"{name}.{k}": v for k, v in own[id(nodes[0])].items()})
    # Round 16: a module constant that aliases a class constant (ALIAS = C.A) folds too.
    shared.update(_scope_constants(tree.body, shared))
    return shared, own


def _fold(node: ast.AST, consts: dict[str, _Text]) -> _Text | None:
    """The text NODE always makes when every part of it is constant: a literal (str or
    bytes), an f-string with no holes, a module constant, `+`, `%`, `.format()`, `.join()` and
    `str()` of those. A folded value keeps Python's type: bytes stay bytes, so their `+`, `%`
    and `.join` are the bytes operations; `+` or `.join` with mismatched item types does not
    fold, while mixed formatting whose arguments the scanner resolves to constants (literal
    positional or keyword arguments, and a literal tuple after `%`) folds to Python's result;
    starred, unpacked and dict-keyed forms do not fold; `str()` of bytes is their repr
    (`b'Ollama'`); `_as_text` decodes a final bytes value once (rounds 24 and 25)."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str | bytes) else None
    if isinstance(node, ast.JoinedStr):
        parts = [_fold(v, consts) for v in node.values]
        if not all(isinstance(p, str) for p in parts):
            return None
        return "".join(parts)  # type: ignore[arg-type]
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        owner = "*" if node.value.id in ("self", "cls") else node.value.id
        return consts.get(f"{owner}.{node.attr}")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold(node.left, consts), _fold(node.right, consts)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        if isinstance(left, bytes) and isinstance(right, bytes):
            return left + right  # round 24: joined as bytes, decoded once by _as_text
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        left = _fold(node.left, consts)
        right = _value(node.right, consts)
        if left is None or right is _NO:
            return None
        try:
            return left % right
        except (TypeError, ValueError, KeyError, IndexError, AttributeError, OverflowError):
            return None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and (
            node.func.id == "str" and (
                (len(node.args) == 1 and not node.keywords)
                or (not node.args and len(node.keywords) == 1
                    and node.keywords[0].arg == "object"))):
        value = _fold(node.args[0] if node.args else node.keywords[0].value, consts)
        if value is None:
            return None
        return str(value)  # round 23: str(X) and str(object=X); round 24: bytes to their repr
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        receiver = _fold(node.func.value, consts)
        if node.func.attr == "format":
            if not isinstance(receiver, str):
                return None
            args = [_value(a, consts) for a in node.args]
            kwargs = {k.arg: _value(k.value, consts) for k in node.keywords if k.arg}
            if _NO in args or _NO in kwargs.values() or len(kwargs) != len(node.keywords):
                return None
            try:
                return receiver.format(*args, **kwargs)
            except (TypeError, ValueError, KeyError, IndexError, AttributeError, OverflowError):
                return None
        if node.func.attr == "join" and len(node.args) == 1 and isinstance(
                node.args[0], ast.List | ast.Tuple):
            parts = [_fold(e, consts) for e in node.args[0].elts]
            if receiver is None or not all(isinstance(p, str | bytes) for p in parts):
                return None
            try:
                return receiver.join(parts)  # type: ignore[arg-type]
            except TypeError:
                return None
    return None


def _as_text(value: _Text) -> str:
    """The text of a folded value: str unchanged, bytes decoded once with replacement, so a
    character split across two bytes literals is one character (round 24)."""
    return value if isinstance(value, str) else value.decode("utf-8", "replace")


_NO = object()


def _value(node: ast.AST, consts: dict[str, str]) -> object:
    """A constant argument (text, a number, or a tuple of them), else _NO."""
    if isinstance(node, ast.Tuple):
        items = [_value(e, consts) for e in node.elts]
        return _NO if _NO in items else tuple(items)
    if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
        return node.value
    text = _fold(node, consts)
    return _NO if text is None else text


def _doc_read(tree: ast.Module) -> set[int]:
    """The function and class nodes whose docstring the module reads as text: X.__doc__ and
    inspect.getdoc(X) for a function or class named X, Class.method for that method of a class
    named Class. Every node that matches the name counts (a name two share is not guessed)."""
    defs = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef | ast.FunctionDef
                                                    | ast.AsyncFunctionDef)]

    def named(node: ast.AST) -> set[int]:
        if isinstance(node, ast.Name):
            return {id(d) for d in defs if d.name == node.id}
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return {id(m) for c in defs if isinstance(c, ast.ClassDef) and c.name == node.value.id
                    for m in c.body if isinstance(m, _FUNC | ast.ClassDef)
                    and m.name == node.attr}
        return set()

    found: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and n.attr == "__doc__":
            found |= named(n.value)
        if isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Name) and n.func.id == "getdoc")
                or (isinstance(n.func, ast.Attribute) and n.func.attr == "getdoc")):
            for a in [*n.args, *(k.value for k in n.keywords)]:
                found |= named(a)
    return found


def cross_doc_names(trees: dict[str, ast.Module]) -> dict[str, frozenset[str]]:
    """Every name a checked file reads as a docstring (X.__doc__, a.X.__doc__,
    inspect.getdoc(X) with X given by position or keyword), mapped to the checked files that
    read it (round 23). A file's own read is not a cross-file read: only another file's counts
    (see `doc_names_for`)."""
    read: dict[str, set[str]] = {}

    def add(rel: str, node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            read.setdefault(node.id, set()).add(rel)
        elif isinstance(node, ast.Attribute):
            read.setdefault(node.attr, set()).add(rel)

    for rel, tree in trees.items():
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and n.attr == "__doc__":
                add(rel, n.value)
            if isinstance(n, ast.Call) and (
                    (isinstance(n.func, ast.Name) and n.func.id == "getdoc")
                    or (isinstance(n.func, ast.Attribute) and n.func.attr == "getdoc")):
                for a in [*n.args, *(k.value for k in n.keywords)]:
                    add(rel, a)
    return {name: frozenset(rels) for name, rels in read.items()}


def doc_names_for(cross: dict[str, frozenset[str]], rel: str) -> frozenset[str]:
    """The names REL can count from another checked file: a name only REL itself reads is not
    a cross-file read (round 23)."""
    return frozenset(name for name, readers in cross.items() if readers - {rel})


def literals(tree: ast.Module, cross: frozenset[str] = frozenset(), stem: str = "") -> set[str]:
    """Every string literal and f-string (its {} holes kept as {}) in the module, whatever it
    is used for, and every string made only of constant text with Python's own types (`+`,
    `%`, `.format()`, `.join()`, `str()`): bytes literals fold as bytes and are decoded once
    as a whole, and `str()` of bytes is its repr. Left out: the docstring of a def or class
    that is not a command or callback and that neither this module reads (X.__doc__,
    Class.method.__doc__, inspect.getdoc(X)) nor ANOTHER checked file reads by name (cross),
    and the module docstring unless this module reads __doc__ or another checked file reads
    this module's name (stem)."""
    skip: set[int] = set()
    reads_doc = any(isinstance(n, ast.Name) and n.id == "__doc__" for n in ast.walk(tree))
    read = _doc_read(tree)
    registered = _registered(tree)
    holders = [tree] if not (reads_doc or (stem and stem in cross)) else []
    holders += [n for n in ast.walk(tree)
                if isinstance(n, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                and not _is_command(n) and id(n) not in read and n.name not in registered
                and n.name not in cross]
    for h in holders:
        body = getattr(h, "body", [])
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and (
                isinstance(body[0].value.value, str)):
            skip.add(id(body[0].value))
    # Only an f-string's own text pieces are part of its text; everything in its {...} holes
    # and format specs is scanned like any other code (round 16).
    inner = {id(v) for j in ast.walk(tree) if isinstance(j, ast.JoinedStr)
             for v in j.values if isinstance(v, ast.Constant)}
    shared, own = _constants(tree)
    where = scopes(tree)

    def consts_for(node: ast.AST) -> dict[str, _Text]:
        """Folding names for NODE: the module's, its own class body's bare names, and
        self.NAME / cls.NAME from the class whose method holds it (by node, round 14)."""
        here = scope_of(where, tree, node)
        out = dict(shared)
        if here.body_of is not None:
            out.update(own[id(here.body_of)])
        if here.self_of is not None:
            out.update({f"*.{k}": v for k, v in own[id(here.self_of)].items()})
        return out

    out: set[str] = set()
    for n in ast.walk(tree):
        if id(n) in inner or id(n) in skip:
            continue
        text = _text(n)
        if text is not None:
            out.add(text)
        elif isinstance(n, ast.BinOp | ast.Call):
            folded = _fold(n, consts_for(n))
            if folded is not None:
                out.add(_as_text(folded))
    return out


def unlisted(rel: str, tree: ast.Module, known: set[str],
             cross: dict[str, frozenset[str]] | None = None) -> list[str]:
    allowed = (known | set(DRAFTS.get(rel, {}).values()) | set(NOT_SHOWN.get(rel, {}))
               | set(VISIBLE_SYNTAX.get(rel, {})))
    return sorted(literals(tree, doc_names_for(cross or {}, rel), pathlib.Path(rel).stem)
                  - allowed)


# ---------------------------------------- text from outside the five files (round 11, Olaf)
# The literal check covers wording written in these five files. Wording read from a file, or
# built in a module outside them, is not provable from their syntax; instead each file's kestrel
# imports (outside the checked set) and its file-read sites are pinned in
# tests/contracts/owner_draft_inputs.toml, so a new one fails here, named, for the owner's
# merge-card review.
CHECKED_MODULES = {"kestrel.setup", "kestrel.cli", "kestrel.llm.egress",
                   "kestrel.services.model_tasks"}
READ_CALLS = {"open", "read_text", "read_bytes", "load", "loads", "safe_load", "full_load",
              "readlines", "get_data", "read_resource", "open_text", "open_binary"}


def _absolute(n: ast.ImportFrom, rel: str) -> str | None:
    """The absolute module an ImportFrom names, resolving a relative one (`from .x import y`)
    against the file's own package."""
    if n.level == 0:
        return n.module
    package = rel.removesuffix(".py").split("/")[:-1]
    if n.level > 1:
        package = package[: len(package) - (n.level - 1)]
    if not package:
        return None
    return ".".join(package + ([n.module] if n.module else []))


def kestrel_imports(tree: ast.Module, rel: str) -> set[str]:
    """Each kestrel name the file imports, anywhere in it (absolute or relative): "module" for
    `import module`, "module:name" for `from module import name`. Names from the checked
    modules (and those modules themselves) are left out."""
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names
                    if a.name.split(".")[0] == "kestrel" and a.name not in CHECKED_MODULES}
        elif isinstance(n, ast.ImportFrom):
            module = _absolute(n, rel)
            if module and module.split(".")[0] == "kestrel" and module not in CHECKED_MODULES:
                out |= {f"{module}:{a.name}" for a in n.names
                        if f"{module}.{a.name}" not in CHECKED_MODULES}
    return out


def read_sites(tree: ast.Module) -> list[str]:
    """'scope: callee' once for EACH call that reads a file or parses loaded text, the scope
    being the call's innermost lexical scope only (round 14): '<module>', 'Class.<body>', a
    function's or method's qualified name ('step_build', 'Class.m', 'outer.<locals>.inner').
    By the scanner's labelling convention (see `scopes`), everything of a def or class outside
    its body (decorators, arguments, annotations, defaults, type parameters, bases, keywords) is
    labelled with the enclosing scope. A second such call in a scope is a second entry."""
    where = scopes(tree)
    out: list[str] = []
    for c in ast.walk(tree):
        if isinstance(c, ast.Call):
            f = c.func
            called = f.id if isinstance(f, ast.Name) else (
                f.attr if isinstance(f, ast.Attribute) else None)
            if called in READ_CALLS:
                out.append(f"{scope_of(where, tree, c).label}: {ast.unparse(f)}")
    return sorted(out)


def _inputs() -> dict[str, dict[str, list[str]]]:
    with (ROOT / "tests/contracts/owner_draft_inputs.toml").open("rb") as fh:
        return tomllib.load(fh)


@pytest.mark.parametrize("rel", FILES)
def test_no_new_import_can_bring_wording_in_from_another_module(rel):
    """A new kestrel import in a checked file (outside the checked set) fails, named: the module
    it brings in may return wording this check cannot see. Pin it here once the owner has
    reviewed what it shows."""
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    assert sorted(kestrel_imports(tree, rel)) == sorted(_inputs()["imports"].get(rel, []))


@pytest.mark.parametrize("rel", FILES)
def test_no_new_file_read_can_bring_wording_in(rel):
    """A new place that reads a file or parses loaded text fails, named. The ones pinned read
    data (a Modelfile, runtime.json, an import file, Ollama's stream lines), not wording."""
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    assert sorted(read_sites(tree)) == sorted(_inputs()["reads"].get(rel, []))


@pytest.mark.parametrize("addition,named", [
    ("from kestrel.web import errors as copy\n", "kestrel.web:errors"),
    ("def f():\n    from kestrel.services import onboarding\n", "kestrel.services:onboarding"),
    ("from .services.onboarding import review_line\n", "kestrel.services.onboarding:review_line"),
    ("from .services import onboarding\n", "kestrel.services:onboarding"),
    ("def f():\n    from . import paths_copy\n", "kestrel:paths_copy"),
    # Round 13 (Codex): one more name from a module the file already imports from.
    ("from kestrel.config import load_settings\n", "kestrel.config:load_settings"),
    ("from kestrel import errors\n", "kestrel:errors"),
])
def test_a_new_import_is_named(addition, named):
    base = (ROOT / "kestrel/setup.py").read_text(encoding="utf-8")
    found = kestrel_imports(ast.parse(base + "\n\n" + addition), "kestrel/setup.py")
    assert sorted(found - set(_inputs()["imports"]["kestrel/setup.py"])) == [named]


_ONE_READ = 'body = model_tasks.create_body(name, mf.read_text(encoding="utf-8"))'
_TWO_READS = (_ONE_READ + '\n            _extra = mf.read_text(encoding="utf-8")')


@pytest.mark.parametrize("addition,named", [
    ("def g():\n    return pathlib.Path('w.txt').read_text()\n",
     "g: pathlib.Path('w.txt').read_text"),
    ("def g():\n    return json.load(open('w.json'))\n", ["g: json.load", "g: open"]),
    ("def g():\n    return tomllib.loads(TEXT)['line']\n", "g: tomllib.loads"),
    ("class R:\n    copy = Path(__file__).read_text()\n", "R.<body>: Path(__file__).read_text"),
    ("copy = json.loads(Path('w.json').read_text())\n",
     ["<module>: Path('w.json').read_text", "<module>: json.loads"]),
    # Round 13 (Codex): a read in a class header is a read; round 14: labelled, by the scanner's
    # convention, with the scope around the class, so here the module's.
    ("class R(make_base(Path(__file__).read_text())):\n    pass\n",
     "<module>: Path(__file__).read_text"),
    ("@decorate(Path(__file__).read_text())\nclass R:\n    pass\n",
     "<module>: Path(__file__).read_text"),
])
def test_a_new_file_read_is_named(addition, named):
    base = (ROOT / "kestrel/setup.py").read_text(encoding="utf-8")
    found = Counter(read_sites(ast.parse(base + "\n\n" + addition)))
    expected = named if isinstance(named, list) else [named]
    assert sorted((found - Counter(_inputs()["reads"]["kestrel/setup.py"])).elements()) == expected


def test_a_second_read_in_a_pinned_scope_is_named():
    """Round 13 (Codex): reads are pinned per call, so one more mf.read_text() in step_build,
    where one is pinned already, fails."""
    base = (ROOT / "kestrel/setup.py").read_text(encoding="utf-8")
    assert base.count(_ONE_READ) == 1
    found = Counter(read_sites(ast.parse(base.replace(_ONE_READ, _TWO_READS))))
    extra = found - Counter(_inputs()["reads"]["kestrel/setup.py"])
    assert sorted(extra.elements()) == ["step_build: mf.read_text"]


def marked_drafts(source: str) -> dict[str, str]:
    """Module-level string constants in a block headed by the marker comment: the comment, then
    only comments, blank lines and constant assignments down to the constant."""
    tree = ast.parse(source)
    lines = source.splitlines()
    out: dict[str, str] = {}
    for node in tree.body:
        pair = _assigned(node)
        if pair is None:
            continue
        text = _text(pair[1])
        if text is None:
            continue
        i = node.lineno - 2
        while i >= 0:
            line = lines[i].strip()
            if MARKER in line:
                out[pair[0]] = text
                break
            if not line or line.startswith("#") or "=" in line or line.startswith('"') or (
                    line.endswith(('"', '")'))):
                i -= 1
                continue
            break
    return out


def _known() -> dict[str, list[str]]:
    with (ROOT / "tests/contracts/known_literals.toml").open("rb") as fh:
        return tomllib.load(fh)["known"]


@pytest.mark.parametrize("rel", FILES)
def test_every_literal_is_earlier_wording_a_marked_draft_or_not_shown(rel):
    """Default deny: a literal that is none of the three fails, however it would reach the
    screen. Move new wording into a marked OWNER-ONLY DRAFT constant and list it in DRAFTS; list
    a literal nobody reads in NOT_SHOWN with the reason."""
    trees = _real_trees()
    assert unlisted(rel, trees[rel], set(_known().get(rel, [])), cross_doc_names(trees)) == []


def test_every_not_shown_and_known_literal_is_still_there():
    """No stale entry: each NOT_SHOWN literal and each pinned literal is still in its file, so a
    list cannot quietly allow wording that came back."""
    stale = []
    trees = _real_trees()
    cross = cross_doc_names(trees)
    for rel in FILES:
        found = literals(trees[rel], doc_names_for(cross, rel), pathlib.Path(rel).stem)
        stale += [f"{rel} {x!r}" for x in NOT_SHOWN.get(rel, {}) if x not in found]
        stale += [f"{rel} {x!r} (syntax)" for x in VISIBLE_SYNTAX.get(rel, {}) if x not in found]
        stale += [f"{rel} {x!r} (known)" for x in _known().get(rel, []) if x not in found]
    assert stale == []


@pytest.mark.parametrize("rel", FILES)
def test_every_owner_draft_is_marked_and_listed(rel):
    assert marked_drafts((ROOT / rel).read_text(encoding="utf-8")) == DRAFTS.get(rel, {})


def test_the_drafts_are_used_where_a_person_reads_them():
    """Each draft constant is referenced outside its own definition (a draft nobody shows is
    not wording to sign off)."""
    unused = []
    for rel, drafts in DRAFTS.items():
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
                and isinstance(n.ctx, ast.Load)}
        unused += [f"{rel} {name}" for name in drafts if name not in used]
    assert unused == []


# New wording reaching the screen every way a contributor might write it: each is named.
MUTATIONS = {
    "an unlisted constant shown with echo": (
        "NEW = 'A new sentence for a person.'\ndef f():\n    typer.echo(NEW)\n",
        ["A new sentence for a person."]),
    "a return": ("def f():\n    return 'It timed out; try once more.'\n",
                 ["It timed out; try once more."]),
    "help text": ("def f(ap):\n    ap.add_argument('--x', help='what x is')\n",
                  ["--x", "what x is"]),
    "an f-string": ("def f(tag):\n    typer.echo(f'pulling {tag} now')\n", ["pulling {} now"]),
    "format()": ("def f(tag):\n    print('pulling {tag} now'.format(tag=tag))\n",
                 ["pulling {tag} now"]),
    "concatenation": ("def f(tag):\n    print('pulling ' + tag + ' now')\n",
                      [" now", "pulling "]),
    "a value passed through two functions": (
        "def a():\n    return b('Something new.')\ndef b(x):\n    return c(x)\n"
        "def c(x):\n    print(x)\n", ["Something new."]),
    "a command's docstring": (
        "@app.command('x')\ndef x():\n    \"\"\"Shown as help.\"\"\"\n", ["Shown as help.", "x"]),
    "a script's __doc__": ('"""Shown as the description."""\nDESC = __doc__\n',
                           ["Shown as the description."]),
    # Round 11 (Codex): constant text put together, and a helper's docstring shown as help.
    "two listed constants joined with +": (
        "A = 'Ollama'\nB = ' is ready.'\ndef f():\n    print(A + B)\n",
        [" is ready.", "Ollama", "Ollama is ready."]),
    "two literals joined with +": ("def f():\n    print('Ollama' + ' is ready.')\n",
                                   [" is ready.", "Ollama", "Ollama is ready."]),
    "implicit concatenation": ("def f():\n    print('Ollama' ' is ready.')\n",
                               ["Ollama is ready."]),
    "join of literals": ("def f():\n    print(' '.join(['Ollama', 'is', 'ready.']))\n",
                         [" ", "Ollama", "Ollama is ready.", "is", "ready."]),
    "% with literals": ("def f():\n    print('%s is ready.' % 'Ollama')\n",
                        ["%s is ready.", "Ollama", "Ollama is ready."]),
    "format() with literals": ("def f():\n    print('{} is ready.'.format('Ollama'))\n",
                               ["Ollama", "Ollama is ready.", "{} is ready."]),
    "a helper's docstring as help": (
        "def helper():\n    \"\"\"Shown as help.\"\"\"\n"
        "def f(ap):\n    ap.add_argument('-q', help=helper.__doc__)\n", ["-q", "Shown as help."]),
    # Round 12 (Codex): annotated constants, class constants, method docstrings.
    "annotated constants joined with +": (
        "A: str = 'Ollama'\nB: str = ' is ready.'\ndef f():\n    print(A + B)\n",
        [" is ready.", "Ollama", "Ollama is ready."]),
    "class constants joined with +": (
        "class C:\n    A = 'Ollama'\n    B: str = ' is ready.'\n"
        "def f():\n    print(C.A + C.B)\n", [" is ready.", "Ollama", "Ollama is ready."]),
    "class constants read through self": (
        "class C:\n    A = 'Ollama'\n    B = ' is ready.'\n"
        "    def f(self):\n        print(self.A + self.B)\n",
        [" is ready.", "Ollama", "Ollama is ready."]),
    "a class body constant built from the class's own": (
        "class C:\n    A = 'Ollama'\n    B = A + ' is ready.'\n",
        [" is ready.", "Ollama", "Ollama is ready."]),
    "a method docstring as help": (
        "class Review:\n    def help(self):\n        \"\"\"Shown as help.\"\"\"\n"
        "def f(ap):\n    ap.add_argument('-q', help=Review.help.__doc__)\n",
        ["-q", "Shown as help."]),
    "a method docstring through getdoc": (
        "import inspect\nclass Review:\n    def help(self):\n        \"\"\"Shown as help.\"\"\"\n"
        "def f():\n    print(inspect.getdoc(Review.help))\n", ["Shown as help."]),
    # Round 13 (Codex): self.NAME is only the enclosing class's own NAME, and a %c past the
    # largest character does not stop the scan.
    "self.NAME in a class that does not define it": (
        "class A:\n    VALUE = 'Ollama'\nclass B:\n    def f(self):\n"
        "        print(self.VALUE + ' is ready.')\n", [" is ready.", "Ollama"]),
    "a %c past the largest character": ("def f():\n    print('%c' % 99999999999)\n", ["%c"]),
    "a format() that cannot be folded": (
        "def f():\n    print('{0.missing}'.format('Pull'))\n", ["Pull", "{0.missing}"]),
    "a helper's docstring through getdoc": (
        "import inspect\ndef helper():\n    \"\"\"Shown as help.\"\"\"\n"
        "@app.command('q', help=inspect.getdoc(helper))\ndef q():\n    pass\n",
        ["Shown as help.", "q"]),
}


@pytest.mark.parametrize("kind", sorted(MUTATIONS))
def test_new_wording_is_named_however_it_reaches_the_screen(kind):
    text, new = MUTATIONS[kind]
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == sorted(new)


@pytest.mark.parametrize("kind", sorted(MUTATIONS))
@pytest.mark.parametrize("rel", FILES)
def test_new_wording_written_into_a_real_file_is_named(rel, kind):
    """The same additions written into each real file: the check of that file fails."""
    base = (ROOT / rel).read_text(encoding="utf-8")
    text, new = MUTATIONS[kind]
    if kind == "a script's __doc__":
        # Appended code cannot hold a module docstring; a function docstring read the same
        # way stands in for it.
        text = 'def _x():\n    """Shown as the description."""\nDESC_X = _x.__doc__\n'
    known = set(_known().get(rel, []))
    trees = _real_trees()
    trees[rel] = ast.parse(base + "\n\n" + text)
    found = unlisted(rel, trees[rel], known, cross_doc_names(trees))
    allowed = (known | set(DRAFTS.get(rel, {}).values()) | set(NOT_SHOWN.get(rel, {}))
               | set(VISIBLE_SYNTAX.get(rel, {})))
    expected = sorted(n for n in new if n not in allowed)
    assert expected != []
    assert found == expected


def test_an_internal_docstring_is_not_wording():
    text = 'def f():\n    """For the code reader."""\n    return 1\n'
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == []


@pytest.mark.parametrize("text,marked", [
    ("# OWNER-ONLY DRAFT WORDING: sign off.\nA = 'one'\nB = ('two '\n     'parts')\n",
     {"A": "one", "B": "two parts"}),
    ("A = 'one'\n", {}),
    ("# OWNER-ONLY DRAFT WORDING: sign off.\nA = 'one'\n\n\ndef f():\n    pass\n\n\nB = 'x'\n",
     {"A": "one"}),
])
def test_the_scan_reads_only_marked_drafts(text, marked):
    assert marked_drafts(text) == marked


# ----------------------------------- one AST node, one scope, one owner (round 14, Codex)
# The scanner keyed by bare name or by every enclosing function; two nodes sharing a name were
# one. Each is keyed by its node now: a read belongs to its innermost scope only, self.NAME to
# the class whose method holds it, and a docstring read through Class.method to that method.
def test_a_read_in_a_nested_function_is_one_entry_in_its_own_scope():
    text = ("def outer():\n    def inner():\n        return Path('w.txt').read_text()\n"
            "    return inner\n")
    assert read_sites(ast.parse(text)) == ["outer.<locals>.inner: Path('w.txt').read_text"]


def test_a_method_read_is_one_entry_named_by_its_class():
    text = "class C:\n    def m(self):\n        return Path('w.txt').read_text()\n"
    assert read_sites(ast.parse(text)) == ["C.m: Path('w.txt').read_text"]


def test_self_name_folds_from_the_class_whose_method_it_is():
    """A nested class with the same name does not stand in for the outer one: the method
    returns 'PullBuild', so that is the wording, never 'BuildBuild'."""
    text = ("class Steps:\n    A = 'Pull'\n    B = 'Build'\n    def f(self):\n"
            "        class Steps:\n            A = 'Build'\n        return self.A + self.B\n")
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == [
        "Build", "Pull", "PullBuild"]


def test_a_class_name_two_classes_share_is_not_guessed():
    """Steps.A where two classes are named Steps: the scanner does not pick one."""
    text = ("class Steps:\n    A = 'Pull'\ndef g():\n    class Steps:\n        A = 'Build'\n"
            "    return Steps.A + ' now'\n")
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == [" now", "Build", "Pull"]


def test_a_docstring_read_through_one_class_counts_for_that_method_only():
    text = ("class A:\n    def help(self):\n        \"\"\"For the code reader.\"\"\"\n"
            "class B:\n    def help(self):\n        \"\"\"Shown as help.\"\"\"\n"
            "def f():\n    print(B.help.__doc__)\n")
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == ["Shown as help."]


# ----------------------- every position outside a body is labelled with the scope around it
# Codex (round 15): a read in a parameter or return annotation raised KeyError (no scope
# recorded). By the scanner's labelling convention (not Python's evaluation rule), every child of
# a def or class outside its body is labelled with the enclosing scope; lambdas and
# comprehensions are labelled with the scope they are written in.
R = "Path('w.txt').read_text"
POSITIONS = {
    "a parameter annotation": ("def f(x: Path('w.txt').read_text()):\n    pass\n", "<module>"),
    "a return annotation": ("def f() -> Path('w.txt').read_text():\n    pass\n", "<module>"),
    "a keyword-only annotation": ("def f(*, x: Path('w.txt').read_text()):\n    pass\n",
                                  "<module>"),
    "a *args annotation": ("def f(*a: Path('w.txt').read_text()):\n    pass\n", "<module>"),
    "a **kwargs annotation": ("def f(**k: Path('w.txt').read_text()):\n    pass\n", "<module>"),
    "a default": ("def f(x=Path('w.txt').read_text()):\n    pass\n", "<module>"),
    "a keyword-only default": ("def f(*, x=Path('w.txt').read_text()):\n    pass\n", "<module>"),
    "a decorator": ("@deco(Path('w.txt').read_text())\ndef f():\n    pass\n", "<module>"),
    "a type parameter bound": ("def f[T: Path('w.txt').read_text()]():\n    pass\n", "<module>"),
    "a class base": ("class C(Path('w.txt').read_text()):\n    pass\n", "<module>"),
    "a class keyword": ("class C(metaclass=Path('w.txt').read_text()):\n    pass\n", "<module>"),
    "a method annotation in a class": (
        "class C:\n    def m(self, x: Path('w.txt').read_text()):\n        pass\n", "C.<body>"),
    "an annotation of a nested function": (
        "def outer():\n    def inner(x: Path('w.txt').read_text()):\n        pass\n", "outer"),
    "a lambda in a function": (
        "def f():\n    return lambda: Path('w.txt').read_text()\n", "f"),
    "a lambda default in a function": (
        "def f():\n    return lambda x=Path('w.txt').read_text(): x\n", "f"),
    "a comprehension iterable in a function": (
        "def f():\n    return [y for y in Path('w.txt').read_text()]\n", "f"),
    "a module-level annotation": ("x: Path('w.txt').read_text() = 1\n", "<module>"),
    "a type alias": ("type T = Path('w.txt').read_text()\n", "<module>"),
}


@pytest.mark.parametrize("kind", sorted(POSITIONS))
def test_a_read_in_any_position_belongs_to_exactly_one_scope(kind):
    text, scope = POSITIONS[kind]
    assert read_sites(ast.parse(text)) == [f"{scope}: {R}"]


@pytest.mark.parametrize("kind", sorted(POSITIONS))
def test_wording_in_any_position_is_scanned_without_error(kind):
    text, _ = POSITIONS[kind]
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == ["w.txt"]


def test_every_node_has_a_scope():
    """No node type that can hold a call misses a scope label: every node in every checked file
    and every position above is recorded."""
    missing = []
    for label, text in [*((r, (ROOT / r).read_text(encoding="utf-8")) for r in FILES),
                        *((k, v[0]) for k, v in POSITIONS.items())]:
        tree = ast.parse(text)
        where = scopes(tree)
        missing += [f"{label}: {type(n).__name__}" for n in ast.walk(tree) if id(n) not in where]
    assert missing == []


def test_a_scope_lookup_never_raises():
    """A node the walk did not record takes its nearest recorded parent's scope; one outside the
    tree takes the module's."""
    tree = ast.parse("def f():\n    return g(Path('w.txt').read_text())\n")
    where = scopes(tree)
    call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call)
                and ast.unparse(n.func) == "Path('w.txt').read_text")
    del where[id(call)]
    assert scope_of(where, tree, call).label == "f"
    assert scope_of(where, tree, ast.Name(id="stray")).label == "<module>"


# ------------------------------ f-string holes, other files' reads, more help forms (round 16)
# Antigravity: literals inside an f-string's {...} were skipped with the f-string's own text;
# a docstring read from another checked file was not counted; getdoc(object=X), a command
# registered without a decorator and a Typer callback were not counted; bytes and a module
# constant aliasing a class constant were not read.
ROUND16 = {
    "a literal inside an f-string hole": (
        "def f(ok):\n    print(f\"  {'Brand new line.' if ok else 'Another new line.'}\")\n",
        ["  {}", "Another new line.", "Brand new line."]),
    "a literal in an f-string hole beside allowed text": (
        "def f():\n    return f\"{'Brand new wording.'}{''}\"\n",
        ["", "Brand new wording.", "{}{}"]),
    "a literal in a format spec": (
        "def f(x):\n    print(f'{x:{\"New spec words\"}}')\n", ["New spec words", "{}", "{}"]),
    "getdoc with object=": (
        "import inspect\ndef helper():\n    \"\"\"Shown as help.\"\"\"\n"
        "def f():\n    print(inspect.getdoc(object=helper))\n", ["Shown as help."]),
    "a command registered without a decorator": (
        "def build():\n    \"\"\"Shown as help.\"\"\"\nmodels_app.command('b')(build)\n",
        ["Shown as help.", "b"]),
    "a Typer callback": (
        "@sub.callback(invoke_without_command=True)\ndef main():\n    \"\"\"Shown as help.\"\"\"\n",
        ["Shown as help."]),
    "a callback given to Typer()": (
        "def main():\n    \"\"\"Shown as help.\"\"\"\napp = typer.Typer(callback=main)\n",
        ["Shown as help."]),
    "a bytes literal": ("def f():\n    print(b'Brand new bytes wording.'.decode())\n",
                        ["Brand new bytes wording."]),
    "a module constant aliasing a class constant": (
        "class C:\n    A = 'build'\n    B = 'model'\nALIAS = C.A\n"
        "def f():\n    print(ALIAS + ' ' + C.B)\n",
        [" ", "build", "build ", "build model", "model"]),
    "str() of a literal": ("def f():\n    print(str('Brand new.') + ' Again.')\n",
                           [" Again.", "Brand new.", "Brand new. Again."]),
}


@pytest.mark.parametrize("kind", sorted(ROUND16))
def test_round16_forms_are_named(kind):
    text, new = ROUND16[kind]
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == sorted(set(new))


def _real_trees() -> dict[str, ast.Module]:
    return {rel: ast.parse((ROOT / rel).read_text(encoding="utf-8")) for rel in FILES}


@pytest.mark.parametrize("reader,owner,owner_text,read_line,new", [
    ("kestrel/cli.py", "kestrel/setup.py",
     'def _invented_note():\n    """Brand new helper wording."""\n',
     "def _x():\n    typer.echo(setup._invented_note.__doc__)\n", "Brand new helper wording."),
    ("kestrel/cli.py", "kestrel/services/model_tasks.py",
     'def _invented_note():\n    """Brand new helper wording."""\n',
     "def _x():\n    typer.echo(inspect.getdoc(model_tasks._invented_note))\n",
     "Brand new helper wording."),
])
def test_a_docstring_read_from_another_checked_file_counts(reader, owner, owner_text,
                                                            read_line, new):
    trees = _real_trees()
    trees[owner] = ast.parse((ROOT / owner).read_text(encoding="utf-8") + "\n\n" + owner_text)
    trees[reader] = ast.parse((ROOT / reader).read_text(encoding="utf-8") + "\n\n" + read_line)
    cross = cross_doc_names(trees)
    found = unlisted(owner, trees[owner], set(_known().get(owner, [])), cross)
    assert found == [new]


def test_a_module_docstring_read_from_another_checked_file_counts():
    trees = _real_trees()
    src = (ROOT / "kestrel/llm/egress.py").read_text(encoding="utf-8")
    doc = ast.get_docstring(ast.parse(src), clean=False)
    assert doc
    trees["kestrel/cli.py"] = ast.parse((ROOT / "kestrel/cli.py").read_text(encoding="utf-8")
                                        + "\n\ndef _x():\n    typer.echo(egress.__doc__)\n")
    cross = cross_doc_names(trees)
    found = unlisted("kestrel/llm/egress.py", trees["kestrel/llm/egress.py"],
                     set(_known().get("kestrel/llm/egress.py", [])), cross)
    assert found == [doc]


# ----------------------------- a docstring read by another file only (round 23, Amendment 23)
# A name read inside the file itself was a cross-file name too, which overrode the per-node
# match: appending a class _A and a class _B that both define _help, and reading
# _B._help.__doc__, also counted _A._help's docstring. Cross-file names come from OTHER files.
def test_a_same_file_read_counts_only_the_node_it_names():
    """ReviewA.brief is not shown because ReviewB.brief is read: the read names ReviewB."""
    text = ("class ReviewA:\n    def brief(self):\n        \"\"\"For the code reader.\"\"\"\n"
            "class ReviewB:\n    def brief(self):\n        \"\"\"Shown as help.\"\"\"\n"
            "def f():\n    print(ReviewB.brief.__doc__)\n")
    tree = ast.parse(text)
    assert unlisted("kestrel/invented.py", tree, set(),
                    cross_doc_names({"kestrel/invented.py": tree})) == ["Shown as help."]


def test_a_same_file_read_in_a_real_file_counts_only_the_node_it_names():
    """Appending _A and _B, both defining _help, and reading _B._help.__doc__ flags only B."""
    rel = "kestrel/setup.py"
    text = ('class _A:\n    def _help(self):\n        """For the code reader."""\n'
            'class _B:\n    def _help(self):\n        """Shown as help."""\n'
            'def _x():\n    print(_B._help.__doc__)\n')
    trees = _real_trees()
    trees[rel] = ast.parse((ROOT / rel).read_text(encoding="utf-8") + "\n\n" + text)
    assert unlisted(rel, trees[rel], set(_known().get(rel, [])),
                    cross_doc_names(trees)) == ["Shown as help."]


ROUND23 = {
    "bytes joined with +": (
        "def f():\n    print(b'Ollama' + b' is ready.')\n",
        [" is ready.", "Ollama", "Ollama is ready."]),
    "bytes joined with join": (
        "def f():\n    print(b' '.join([b'Ollama', b'is', b'ready.']))\n",
        [" ", "Ollama", "Ollama is ready.", "is", "ready."]),
    "str() with object=": (
        "def f():\n    print(str(object='Brand new.') + ' Again.')\n",
        [" Again.", "Brand new.", "Brand new. Again."]),
}


@pytest.mark.parametrize("kind", sorted(ROUND23))
def test_round23_forms_are_named(kind):
    text, new = ROUND23[kind]
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == sorted(set(new))


# ------------------------------- Python's own types while folding (round 24, Amendment 24)
# The fold treated a bytes literal as already-decoded text: str(b"Ollama") folded to "Ollama",
# though Python shows b'Ollama', and b"\xc3" + b"\xa9" folded to two replacement characters
# though Python joins the bytes first and the result is the single character e-acute.
ROUND24 = {
    "str() of bytes": (
        "def f():\n    print(str(b'Ollama') + ' is ready.')\n",
        [" is ready.", "Ollama", "b'Ollama'", "b'Ollama' is ready."]),
    "str() of bytes with object=": (
        "def f():\n    print(str(object=b'Ollama') + ' is ready.')\n",
        [" is ready.", "Ollama", "b'Ollama'", "b'Ollama' is ready."]),
    "a character split across bytes literals": (
        "def f():\n    print(b'\\xc3' + b'\\xa9')\n",
        ["\ufffd", "\u00e9"]),
}


@pytest.mark.parametrize("kind", sorted(ROUND24))
def test_round24_forms_are_named(kind):
    text, new = ROUND24[kind]
    assert unlisted("kestrel/invented.py", ast.parse(text), set()) == sorted(set(new))
