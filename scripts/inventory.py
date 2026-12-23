"""Inventory of the app's boundaries, counted by AST (#230 step 0, D-ARCH-1 to D-ARCH-5).

Counts only; it changes no product code. Four inventories:

- ``layers``: upward imports against the ten-layer table in ``tests/contracts/layers.toml``,
  imports of ``kestrel.web`` from below it, mutually importing groups, and web files that run
  their own database queries.
- ``clients``: every place that builds an HTTP client (``httpx.AsyncClient(...)``,
  ``httpx.Client(...)``) or sends through httpx's one-shot functions (``httpx.get(...)`` and
  the rest), which build one inside.
- ``switch-reads``: direct reads of ``hosted_mode.active`` or
  ``hosted_mode.acknowledgement_current`` outside the class that defines them.

The recorded numbers live in ``tests/contracts/layers.toml`` and ``tests/contracts/owners.toml``;
``tests/test_layers.py``, ``tests/test_client_ratchet.py`` and
``tests/test_switch_read_ratchet.py`` fail when a fresh count differs from the record, in
either direction, and name each file that differs.

Usage::

    python scripts/inventory.py check              # every recorded number against a fresh count
    python scripts/inventory.py sites clients      # each site, file:line and function
    python scripts/inventory.py record layers      # the fresh TOML table to paste into the record

``check`` ends with "Inventory matches the record." when every number matches.
"""

from __future__ import annotations

import argparse
import ast
import functools
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "tests" / "contracts"
MATCH_LINE = "Inventory matches the record."

HTTPX_CLIENTS = frozenset({"AsyncClient", "Client"})
HTTPX_ONE_SHOT = frozenset({"get", "post", "put", "patch", "delete", "head", "options",
                            "request", "stream"})
# The switch and the tick as design memo 2.5 names them: the stored fields and the two
# properties HostedMode computes from them.
SWITCH_ATTRS = frozenset({"active", "enabled", "acknowledged_at", "acknowledgement_current"})
SWITCH_OWNER_CLASS = "HostedMode"
WEB_QUERY_HOME = "kestrel/web/queries.py"
DB_CALLS = frozenset({"execute", "scalar", "scalars"})


@dataclass(frozen=True)
class Site:
    path: str
    line: int
    function: str
    detail: str

    def render(self) -> str:
        return f"{self.path}:{self.line} in {self.function}: {self.detail}"


# ---- the source tree -------------------------------------------------------------------------


def source_files(root: Path = ROOT) -> list[Path]:
    """Every Python file of the app, sorted, as paths under ``root``."""
    return sorted(p for p in (root / "kestrel").rglob("*.py") if "__pycache__" not in p.parts)


def rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def module_of(path: str) -> str:
    """``kestrel/web/fit.py`` -> ``kestrel.web.fit``; a package's ``__init__`` is the package."""
    parts = path.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def group_of(module: str) -> str | None:
    """The first name under ``kestrel``: a subpackage or a top-level module."""
    parts = module.split(".")
    if parts[0] != "kestrel" or len(parts) < 2:
        return None
    return parts[1]


def _parse(path: Path) -> ast.Module:
    st = path.stat()
    return _parse_cached(str(path), st.st_mtime_ns, st.st_size)


@functools.lru_cache(maxsize=4096)
def _parse_cached(path: str, _mtime_ns: int, _size: int) -> ast.Module:
    # Keyed on the file's stat so an edit between two counts is read again. The tree is shared
    # between callers; no visitor here changes it.
    return ast.parse(Path(path).read_text(encoding="utf-8"), filename=path)


def _signature(root: Path) -> tuple[tuple[str, int, int], ...]:
    out = []
    for p in source_files(root):
        st = p.stat()
        out.append((rel(p, root), st.st_mtime_ns, st.st_size))
    return tuple(out)


def _per_tree(fn):
    """Cache a whole-tree walk on the tree's file list and stats, so one check walks each kind
    once and any edit to the tree is read again."""
    cached = functools.lru_cache(maxsize=16)(lambda root, _sig: tuple(fn(Path(root))))

    @functools.wraps(fn)
    def wrapper(root: Path = ROOT):
        return list(cached(str(root), _signature(root)))

    return wrapper


class _Scoped(ast.NodeVisitor):
    """Walks a module knowing the enclosing function and class of each node."""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.classes: list[str] = []
        self.depth = 0  # function nesting

    @property
    def where(self) -> str:
        return ".".join(self.stack) or "<module>"

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.stack.append(node.name)
        self.classes.append(node.name)
        self.generic_visit(node)
        self.classes.pop()
        self.stack.pop()


# ---- imports ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Import:
    path: str
    line: int
    function: str
    target: str  # the imported module, absolute
    in_function: bool


def _resolve_from(module: str, is_package: bool, level: int, name: str | None) -> str:
    base = module.split(".") if is_package else module.split(".")[:-1]
    if level > 1:
        base = base[: len(base) - (level - 1)]
    return ".".join([*base, name] if name else base)


class _ImportVisitor(_Scoped):
    def __init__(self, path: str, modules: frozenset[str] = frozenset()) -> None:
        super().__init__()
        self.path = path
        self.modules = modules  # every module of the tree, to tell a submodule from a name
        self.module = module_of(path)
        self.is_package = path.endswith("__init__.py")
        self.found: list[Import] = []

    def _add(self, node: ast.stmt, target: str) -> None:
        self.found.append(Import(self.path, node.lineno, self.where, target, self.depth > 0))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._add(node, alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            base = _resolve_from(self.module, self.is_package, node.level, node.module)
        else:
            base = node.module or ""
        # One import per imported module (design memo 1.4): ``from kestrel.services import
        # tracks, tier0_override`` is two, as is ``from kestrel import config, paths``. Names
        # that are attributes of one module (``from kestrel.web.fit import A, B``) are one
        # import of that module.
        targets: list[str] = []
        for alias in node.names:
            sub = f"{base}.{alias.name}"
            target = sub if alias.name != "*" and sub in self.modules else base
            if target not in targets:
                targets.append(target)
        for target in targets:
            self._add(node, target)


def modules_of(root: Path = ROOT) -> frozenset[str]:
    return frozenset(module_of(rel(p, root)) for p in source_files(root))


def imports_of(path: Path, root: Path, modules: frozenset[str] = frozenset()) -> list[Import]:
    visitor = _ImportVisitor(rel(path, root), modules)
    visitor.visit(_parse(path))
    return visitor.found


@_per_tree
def kestrel_imports(root: Path = ROOT) -> list[Import]:
    """Every import of a ``kestrel`` module from inside the app, one per imported module."""
    out: list[Import] = []
    modules = modules_of(root)
    for path in source_files(root):
        out.extend(i for i in imports_of(path, root, modules) if group_of(i.target) is not None)
    return out


# ---- layers ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class LayerMap:
    order: tuple[str, ...]
    group_layer: dict[str, str]

    def rank(self, group: str) -> int:
        return self.order.index(self.group_layer[group])


def load_toml(name: str, contracts: Path = CONTRACTS) -> dict:
    return tomllib.loads((contracts / name).read_text(encoding="utf-8"))


def layer_map(record: dict) -> LayerMap:
    order = tuple(record["layers"]["order"])
    group_layer: dict[str, str] = {}
    for layer, groups in record["groups"].items():
        for g in groups:
            group_layer[g] = layer
    return LayerMap(order, group_layer)


def groups_present(root: Path = ROOT) -> set[str]:
    out = set()
    for path in source_files(root):
        g = group_of(module_of(rel(path, root)))
        if g and g != "__init__":
            out.add(g)
    return out


def unmapped_groups(lm: LayerMap, root: Path = ROOT) -> list[str]:
    return sorted(groups_present(root) - set(lm.group_layer))


def mapped_but_missing(lm: LayerMap, root: Path = ROOT) -> list[str]:
    return sorted(set(lm.group_layer) - groups_present(root))


def upward(lm: LayerMap, root: Path = ROOT) -> list[tuple[str, Import]]:
    """Each import from a lower layer to a higher one, keyed ``"<from>><to>"``."""
    out = []
    for imp in kestrel_imports(root):
        src = group_of(module_of(imp.path))
        dst = group_of(imp.target)
        if not src or not dst or src == "__init__" or dst not in lm.group_layer:
            continue
        if src not in lm.group_layer:
            continue
        if lm.rank(dst) > lm.rank(src):
            out.append((f"{lm.group_layer[src]}>{lm.group_layer[dst]}", imp))
    return out


def web_from_below(lm: LayerMap, root: Path = ROOT) -> list[Import]:
    web_rank = lm.rank("web")
    return [i for i in kestrel_imports(root)
            if group_of(i.target) == "web"
            and (g := group_of(module_of(i.path))) in lm.group_layer
            and lm.rank(g) < web_rank]


def mutual_pairs(root: Path = ROOT) -> list[str]:
    """Group pairs that import each other, each written ``"a<>b"`` with a before b."""
    edges = set()
    for imp in kestrel_imports(root):
        src = group_of(module_of(imp.path))
        dst = group_of(imp.target)
        if src and dst and src != dst and "__init__" not in (src, dst):
            edges.add((src, dst))
    return sorted(f"{a}<>{b}" for a, b in edges if a < b and (b, a) in edges)


class _QueryVisitor(_Scoped):
    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path
        self.sites: list[Site] = []

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name.split(".")[0] == "sqlalchemy":
                self.sites.append(Site(self.path, node.lineno, self.where, f"import {alias.name}"))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if not node.level and (node.module or "").split(".")[0] == "sqlalchemy":
            self.sites.append(Site(self.path, node.lineno, self.where, f"from {node.module}"))

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr in DB_CALLS:
            self.sites.append(Site(self.path, node.lineno, self.where, f".{node.func.attr}()"))
        self.generic_visit(node)


@_per_tree
def web_query_sites(root: Path = ROOT) -> list[Site]:
    """Web files outside ``web/queries.py`` that import SQLAlchemy or call ``execute``,
    ``scalar`` or ``scalars``: an upper bound on the web files that run their own queries."""
    out: list[Site] = []
    for path in source_files(root):
        p = rel(path, root)
        if not p.startswith("kestrel/web/") or p == WEB_QUERY_HOME:
            continue
        v = _QueryVisitor(p)
        v.visit(_parse(path))
        out.extend(v.sites)
    return out


def layers_fresh(record: dict, root: Path = ROOT) -> dict:
    """The fresh counts in the shape of the record's ratcheted tables."""
    lm = layer_map(record)
    up: dict[str, Counter] = defaultdict(Counter)
    for key, imp in upward(lm, root):
        up[key][imp.path] += 1
    below = Counter(i.path for i in web_from_below(lm, root))
    queries = sorted({s.path for s in web_query_sites(root)})
    return {
        "upward": {k: dict(sorted(v.items())) for k, v in sorted(up.items())},
        "web_from_below": dict(sorted(below.items())),
        "mutual": {"pairs": mutual_pairs(root)},
        "web_own_queries": {"files": queries},
    }


# ---- HTTP clients ----------------------------------------------------------------------------


class _ClientVisitor(_Scoped):
    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path
        self.sites: list[Site] = []
        self.httpx_names = {"httpx"}  # module aliases
        self.direct: dict[str, str] = {}  # local name -> httpx attribute

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "httpx":
                self.httpx_names.add(alias.asname or "httpx")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "httpx" and not node.level:
            for alias in node.names:
                if alias.name in HTTPX_CLIENTS | HTTPX_ONE_SHOT:
                    self.direct[alias.asname or alias.name] = alias.name

    def visit_Call(self, node: ast.Call) -> None:
        name = None
        f = node.func
        if (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                and f.value.id in self.httpx_names
                and f.attr in HTTPX_CLIENTS | HTTPX_ONE_SHOT):
            name = f.attr
        elif isinstance(f, ast.Name) and f.id in self.direct:
            name = self.direct[f.id]
        if name:
            kind = "builds a client" if name in HTTPX_CLIENTS else "one-shot request"
            self.sites.append(Site(self.path, node.lineno, self.where, f"httpx.{name}() {kind}"))
        self.generic_visit(node)


@_per_tree
def client_sites(root: Path = ROOT) -> list[Site]:
    out: list[Site] = []
    for path in source_files(root):
        v = _ClientVisitor(rel(path, root))
        tree = _parse(path)
        # Imports first, so a ``from httpx import AsyncClient`` below its first use still counts.
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                v.visit_Import(node)
            elif isinstance(node, ast.ImportFrom):
                v.visit_ImportFrom(node)
        v.visit(tree)
        out.extend(v.sites)
    return out


# ---- switch reads ----------------------------------------------------------------------------


def _ends_in_hosted_mode(node: ast.expr) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "hosted_mode"


class _SwitchVisitor(_Scoped):
    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path
        self.sites: list[Site] = []
        self.aliases: list[set[str]] = [set()]  # names bound to a hosted_mode, per scope

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.aliases.append(set())
        super().visit_FunctionDef(node)
        self.aliases.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def _bind(self, target: ast.expr, value: ast.expr | None) -> None:
        if isinstance(target, ast.Name) and value is not None and _ends_in_hosted_mode(value):
            self.aliases[-1].add(target.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        for t in node.targets:
            self._bind(t, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._bind(node.target, node.value)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._bind(node.target, node.value)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in SWITCH_ATTRS and isinstance(node.ctx, ast.Load):
            v = node.value
            alias = isinstance(v, ast.Name) and any(v.id in a for a in self.aliases)
            walrus = isinstance(v, ast.NamedExpr) and _ends_in_hosted_mode(v.value)
            if _ends_in_hosted_mode(v) or alias or walrus:
                if SWITCH_OWNER_CLASS not in self.classes:
                    self.sites.append(Site(self.path, node.lineno, self.where,
                                           f"hosted_mode.{node.attr}"))
        self.generic_visit(node)


@_per_tree
def switch_read_sites(root: Path = ROOT) -> list[Site]:
    out: list[Site] = []
    for path in source_files(root):
        v = _SwitchVisitor(rel(path, root))
        v.visit(_parse(path))
        out.extend(v.sites)
    return out


def per_file(sites: Iterable[Site]) -> dict[str, int]:
    return dict(sorted(Counter(s.path for s in sites).items()))


# ---- LLMClient builds ------------------------------------------------------------------------


class _LLMClientVisitor(_Scoped):
    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path
        self.sites: list[Site] = []

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
        if name == "LLMClient":
            self.sites.append(Site(self.path, node.lineno, self.where, "LLMClient(...)"))
        self.generic_visit(node)


@_per_tree
def llm_client_sites(root: Path = ROOT) -> list[Site]:
    """Every ``LLMClient(...)`` construction (design memo 1.2 D; step 10's factory takes the
    count outside llm/ to zero)."""
    out: list[Site] = []
    for path in source_files(root):
        v = _LLMClientVisitor(rel(path, root))
        v.visit(_parse(path))
        out.extend(v.sites)
    return out


# ---- consent checks --------------------------------------------------------------------------

# The consent rules and send gates of design memo 1.3, by the name a caller uses. A call to any
# of them, however it is reached (a bare name or a module attribute), is one check.
CONSENT_CHECKS = frozenset({
    "_hosted_now", "_hosted_switched_off", "_online_not_in_use", "any_held", "apply_mode",
    "approval_covers", "approval_problem", "confirmation_matches", "consent_problem",
    "encode_send", "held_at_run_time", "held_for_approval", "held_for_consent",
    "inference_now", "connect_refusal_now",
    "hosted_mode_problem", "online_not_in_use", "online_not_in_use_now", "online_problem",
    "online_refusal", "online_route", "online_run_refusal", "online_send_held",
    "online_send_held_now", "plan_hosted_send", "run_choice", "run_prompt_hosted",
    "send_refusal", "settings_with_override", "tier_credit_hold", "tier_goes_online",
    "tier_is_hosted",
})


class _CheckVisitor(_Scoped):
    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path
        self.sites: list[Site] = []

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
        if name in CONSENT_CHECKS:
            self.sites.append(Site(self.path, node.lineno, self.where, f"{name}()"))
        self.generic_visit(node)


@_per_tree
def consent_check_sites(root: Path = ROOT) -> list[Site]:
    out: list[Site] = []
    for path in source_files(root):
        v = _CheckVisitor(rel(path, root))
        v.visit(_parse(path))
        out.extend(v.sites)
    return out


# ---- consent writes --------------------------------------------------------------------------

# The consent state of design memo 1.3 (KF-023), by family. A key is a string constant, an
# f-string that starts with the prefix, or a module constant that names one.
CONSENT_KEYS = {
    "switch": ("llm.hosted_mode.enabled", "llm.hosted_mode.acknowledged_at",
               "llm.hosted_mode.acknowledged_terms"),
    "run_card": ("setup.run_choice", "llm.mode"),
}
CONSENT_PREFIXES = {"steps": ("llm.tiers.", "llm.hosted_tiers.", "llm.backends.")}
CONSENT_KEY_NAMES = {"CHOICE_KEY": "run_card", "MODE_KEY": "run_card"}
# What writes a setting row in this codebase (the #227 sweep's list, with _put, and the owner's
# own _write_row and _drop_row since #230 step 8b, so borrowing either one is found too).
SETTING_WRITERS = frozenset({"_set", "_unset", "_put", "write", "Setting", "values",
                             "_write_row", "_drop_row"})
KEY_WRITER = "write_secret"
WRITE_FAMILIES = ("switch", "run_card", "steps", "key")


# Functions that return a consent key prefix (hosted_models._prefix: "llm.tiers" or
# "llm.hosted_tiers").
KEY_PREFIX_FUNCS = frozenset({"_prefix"})


def _family_of_text(text: str) -> str | None:
    for family, keys in CONSENT_KEYS.items():
        if text in keys:
            return family
    for family, prefixes in CONSENT_PREFIXES.items():
        if text.startswith(prefixes) or f"{text}." in prefixes:
            return family
    return None


def _families_of_key(node: ast.AST | None,
                     aliases: dict[str, tuple[str, ...]] | None = None) -> tuple[str, ...]:
    """Every consent family a key expression may name, in order: a string constant, an f-string
    whose head is a consent prefix (written out, a local name bound to one, or a ``_prefix(...)``
    call), a module constant, a local name bound to a key, or each branch of a conditional (a
    key chosen at run time is a write of every family it can name)."""
    aliases = aliases or {}
    if node is None:
        return ()
    if isinstance(node, ast.Constant):
        family = _family_of_text(node.value) if isinstance(node.value, str) else None
        return (family,) if family else ()
    if isinstance(node, ast.JoinedStr) and node.values:
        head = node.values[0]
        if isinstance(head, ast.Constant) and isinstance(head.value, str):
            family = _family_of_text(head.value)
            return (family,) if family else ()
        if isinstance(head, ast.FormattedValue):
            inner = head.value
            if isinstance(inner, ast.Call) and getattr(inner.func, "id", None) in KEY_PREFIX_FUNCS:
                return ("steps",)
            return _families_of_key(inner, aliases)
        return ()
    if isinstance(node, ast.IfExp):
        both = _families_of_key(node.body, aliases) + _families_of_key(node.orelse, aliases)
        return tuple(dict.fromkeys(both))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _families_of_key(node.left, aliases)
    if isinstance(node, ast.Name) and node.id in aliases:
        return aliases[node.id]
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)
    family = CONSENT_KEY_NAMES.get(name or "")
    return (family,) if family else ()


# A dict literal handed straight to one of these is stored; handed to any other call (a rule
# asked "would this be refused?", as in settings_computer.mode_save) it is only read.
DICT_STORERS = SETTING_WRITERS | {"update"}


class _WriteVisitor(_Scoped):
    """Each write of a consent row: a setting writer called with a consent key, a
    ``rows[key] = ...`` store, a dict that maps a consent key to a value (unless it is handed
    straight to a call that is not a writer), a ``(key, value)`` pair, a
    ``delete(Setting).where(Setting.key == key)`` or ``.where(Setting.key.in_([key, ...]))``
    (each key), and each ``write_secret`` call. A key may come through a local name bound to
    one in the same function; a conditional key counts once under each family it names."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path
        self.sites: list[Site] = []
        self.aliases: list[dict[str, tuple[str, ...]]] = [{}]
        self.read_only: set[int] = set()  # ids of dicts and lists that are not stored

    @property
    def known(self) -> dict[str, tuple[str, ...]]:
        merged: dict[str, tuple[str, ...]] = {}
        for scope in self.aliases:
            merged.update(scope)
        return merged

    def _fams(self, node: ast.AST | None) -> tuple[str, ...]:
        return _families_of_key(node, self.known)

    def _add(self, node: ast.AST, families: tuple[str, ...], how: str) -> None:
        for family in families:
            self.sites.append(Site(self.path, node.lineno, self.where, f"{family}: {how}"))

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.aliases.append({})
        super().visit_FunctionDef(node)
        self.aliases.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assign(self, node: ast.Assign) -> None:
        families = self._fams(node.value)
        for t in node.targets:
            if isinstance(t, ast.Name) and families:
                self.aliases[-1][t.id] = families
        self.generic_visit(node)

    def _delete_keys(self, node: ast.Call) -> None:
        for a in node.args:
            if isinstance(a, ast.Compare):
                for c in a.comparators:
                    self._add(node, self._fams(c), "delete()")
            elif (isinstance(a, ast.Call) and isinstance(a.func, ast.Attribute)
                  and a.func.attr == "in_"):
                for seq in a.args:
                    if isinstance(seq, (ast.List, ast.Tuple, ast.Set)):
                        self.read_only.add(id(seq))
                        for elt in seq.elts:
                            self._add(node, self._fams(elt), "delete()")

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        args = [*node.args, *(k.value for k in node.keywords)]
        if name not in DICT_STORERS:
            self.read_only.update(id(a) for a in args if isinstance(a, ast.Dict))
        if name == KEY_WRITER:
            self._add(node, ("key",), f"{KEY_WRITER}()")
        elif name in SETTING_WRITERS:
            for a in args:
                self._add(node, self._fams(a), f"{name}()")
        elif (name == "where" and isinstance(f, ast.Attribute)
              and isinstance(f.value, ast.Call)
              and getattr(f.value.func, "id", None) == "delete"):
            self._delete_keys(node)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.ctx, ast.Store):
            self._add(node, self._fams(node.slice), "rows[key] =")
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        if id(node) not in self.read_only:
            for k in node.keys:
                if k is not None:
                    self._add(k, self._fams(k), "{key: value}")
        self.generic_visit(node)

    def visit_Tuple(self, node: ast.Tuple) -> None:
        # A (key, value) pair to be stored, as in ``for k, v in (("llm.tiers...", x), ...)``;
        # a pair of two keys is a list of keys to read, not a write.
        if (id(node) not in self.read_only and len(node.elts) == 2
                and not self._fams(node.elts[1])):
            self._add(node, self._fams(node.elts[0]), "(key, value)")
        self.generic_visit(node)


@_per_tree
def _all_consent_writes(root: Path = ROOT) -> list[Site]:
    out: list[Site] = []
    for path in source_files(root):
        v = _WriteVisitor(rel(path, root))
        v.visit(_parse(path))
        out.extend(v.sites)
    return out


def consent_write_sites(root: Path = ROOT, family: str | None = None) -> list[Site]:
    out = _all_consent_writes(root)
    if family:
        out = [s for s in out if s.detail.startswith(f"{family}:")]
    return out


# ---- outbound purpose ------------------------------------------------------------------------

# What each HTTP client site talks to (design memo 1.2 and 2.5). The AST finds the sites; the
# record in owners.toml [outbound.sites] says, per file and function, which kind each is.
OUTBOUND_KINDS = ("model", "local", "source", "local-self", "other")


def outbound_key(site: Site) -> str:
    return f"{site.path}::{site.function}"


# ---- comparing with the record ---------------------------------------------------------------


def compare_counts(label: str, recorded: dict[str, int], fresh: dict[str, int],
                   sites: Iterable[Site] = ()) -> list[str]:
    """One line per file whose count differs from the record, naming the file and, for a rise,
    each site in it."""
    by_file: dict[str, list[Site]] = defaultdict(list)
    for s in sites:
        by_file[s.path].append(s)
    problems = []
    for path in sorted(set(recorded) | set(fresh)):
        was, now = recorded.get(path, 0), fresh.get(path, 0)
        if now > was:
            where = "; ".join(s.render() for s in by_file.get(path, [])) or path
            problems.append(f"{label}: {path} has {now}, the record allows {was}. "
                            f"Sites: {where}")
        elif now < was:
            problems.append(f"{label}: {path} has {now}, the record says {was}. "
                            f"Lower the record to {now}" + (" (remove the line)." if not now
                                                             else "."))
    return problems


def compare_lists(label: str, recorded: list[str], fresh: list[str]) -> list[str]:
    problems = [f"{label}: {x} is new; the record does not list it." for x in fresh
                if x not in recorded]
    problems += [f"{label}: {x} is in the record but no longer found; remove it." for x in recorded
                 if x not in fresh]
    return problems


LAYER_PARTS = ("map", "upward", "web_from_below", "mutual", "web_own_queries")


def layer_problems(record: dict, root: Path = ROOT,
                   parts: Iterable[str] = LAYER_PARTS) -> list[str]:
    """Each difference between the layer record and a fresh count, for the named parts. The
    map is always checked first: an unmapped group would hide its imports from every count."""
    parts = set(parts)
    lm = layer_map(record)
    problems = [f"layers: {g} is in no layer; add it to [groups] in layers.toml."
                for g in unmapped_groups(lm, root)]
    problems += [f"layers: {g} is mapped but no longer exists; remove it."
                 for g in mapped_but_missing(lm, root)]
    doubled = [g for g, n in Counter(g for gs in record["groups"].values() for g in gs).items()
               if n > 1]
    problems += [f"layers: {g} is in more than one layer." for g in sorted(doubled)]
    problems += [f"layers: [groups] names {x}, which is not in [layers] order."
                 for x in sorted(set(record["groups"]) - set(lm.order))]
    if problems:
        return problems
    fresh = layers_fresh(record, root)
    if "upward" in parts:
        up_sites: dict[str, list[Site]] = defaultdict(list)
        for key, imp in upward(lm, root):
            up_sites[key].append(Site(imp.path, imp.line, imp.function,
                                      f"imports {imp.target}"))
        rec_up = record.get("upward", {})
        for key in sorted(set(rec_up) | set(fresh["upward"])):
            problems += compare_counts(f"upward {key}", rec_up.get(key, {}),
                                       fresh["upward"].get(key, {}), up_sites[key])
    if "web_from_below" in parts:
        below = [Site(i.path, i.line, i.function, f"imports {i.target}")
                 for i in web_from_below(lm, root)]
        problems += compare_counts("kestrel.web from below",
                                   record.get("web_from_below", {}),
                                   fresh["web_from_below"], below)
    if "mutual" in parts:
        problems += compare_lists("mutual imports",
                                  record.get("mutual", {}).get("pairs", []),
                                  fresh["mutual"]["pairs"])
    if "web_own_queries" in parts:
        problems += compare_lists("web files with their own queries",
                                  record.get("web_own_queries", {}).get("files", []),
                                  fresh["web_own_queries"]["files"])
    return problems


def counted_sites(kind: str, root: Path = ROOT) -> list[Site]:
    """The sites of one per-file ratchet in owners.toml."""
    if kind == "clients":
        return client_sites(root)
    if kind == "switch_reads":
        return switch_read_sites(root)
    if kind == "llm_clients":
        return llm_client_sites(root)
    if kind == "consent_checks":
        return consent_check_sites(root)
    if kind.startswith("consent_writes."):
        return consent_write_sites(root, kind.split(".", 1)[1])
    raise ValueError(kind)


COUNTED = ("clients", "llm_clients", "switch_reads", "consent_checks",
           *(f"consent_writes.{f}" for f in WRITE_FAMILIES))


def _sites_table(record: dict, kind: str) -> dict:
    table = record
    for part in kind.split("."):
        table = table.get(part, {})
    return table.get("sites", {})


def owner_problems(kind: str, record: dict, root: Path = ROOT) -> list[str]:
    if kind == "outbound":
        return outbound_problems(record, root)
    sites = counted_sites(kind, root)
    problems = compare_counts(kind, _sites_table(record, kind), per_file(sites), sites)
    if kind == "switch_reads" and "listed" in record.get(kind, {}):
        problems += listed_problems(kind, record[kind]["listed"], sites)
    return problems


def listed_problems(kind: str, listed: dict[str, str], sites: Iterable[Site]) -> list[str]:
    """#230 step 3: every direct read left is named by file and function with the reason it
    stays (the owner's own predicate, a display, or a read the step that moves the owner takes),
    and every name still has a read. A new read in a function nobody listed fails by name."""
    sites = list(sites)
    present = {outbound_key(s) for s in sites}
    problems = [f"{kind}: {s.render()} is not listed; ask the owner's predicates "
                f"(kestrel.llm.consent.switched_on, tick_current) or list \"{outbound_key(s)}\" in "
                f"[{kind}.listed] with the reason it stays."
                for s in sites if outbound_key(s) not in listed]
    problems += [f"{kind}: {k} is listed but has no read; remove it." for k in sorted(listed)
                 if k not in present]
    problems += [f"{kind}: {k} is listed with no reason." for k, why in sorted(listed.items())
                 if not str(why).strip()]
    return problems


def outbound_fresh(record: dict, root: Path = ROOT) -> dict[str, int]:
    kinds = record.get("outbound", {}).get("sites", {})
    return dict(Counter(kinds.get(outbound_key(s), "unclassified")
                        for s in client_sites(root)))


def outbound_problems(record: dict, root: Path = ROOT) -> list[str]:
    """Every HTTP client site is classified by kind, every classified function still has a
    site, and the per-kind totals equal the record."""
    out = record.get("outbound", {})
    kinds: dict[str, str] = out.get("sites", {})
    sites = client_sites(root)
    present = {outbound_key(s) for s in sites}
    problems = [f"outbound: {s.render()} has no kind; add \"{outbound_key(s)}\" to "
                f"[outbound.sites] as one of {', '.join(OUTBOUND_KINDS)}."
                for s in sites if outbound_key(s) not in kinds]
    problems += [f"outbound: {k} is classified but has no client site; remove it."
                 for k in sorted(kinds) if k not in present]
    problems += [f"outbound: {k} has kind {v!r}, not one of {', '.join(OUTBOUND_KINDS)}."
                 for k, v in sorted(kinds.items()) if v not in OUTBOUND_KINDS]
    if problems:
        return problems
    fresh = outbound_fresh(record, root)
    recorded = out.get("counts", {})
    by_kind: dict[str, list[Site]] = defaultdict(list)
    for s in sites:
        by_kind[kinds[outbound_key(s)]].append(s)
    for kind in sorted(set(recorded) | set(fresh)):
        was, now = recorded.get(kind, 0), fresh.get(kind, 0)
        if now > was:
            problems.append(f"outbound {kind}: {now} sites, the record allows {was}. Sites: "
                            + "; ".join(s.render() for s in by_kind[kind]))
        elif now < was:
            problems.append(f"outbound {kind}: {now} sites, the record says {was}. "
                            f"Lower the record to {now}.")
    return problems


def all_problems(root: Path = ROOT, contracts: Path = CONTRACTS) -> list[str]:
    owners = load_toml("owners.toml", contracts)
    problems = layer_problems(load_toml("layers.toml", contracts), root)
    for kind in (*COUNTED, "outbound"):
        problems += owner_problems(kind, owners, root)
    if "listed" not in owners.get("switch_reads", {}):
        # Without the table the listed check above is skipped, so its absence fails here.
        problems.append("switch_reads: [switch_reads.listed] is missing from the record.")
    return problems


# ---- output ----------------------------------------------------------------------------------


def _toml_key(k: str) -> str:
    return f'"{k}"'


def _table(name: str, counts: dict[str, int]) -> Iterator[str]:
    yield f"[{name}]"
    yield f"# {sum(counts.values())} sites in {len(counts)} files"
    for k, v in counts.items():
        yield f"{_toml_key(k)} = {v}"
    yield ""


def record_text(kind: str, root: Path = ROOT, contracts: Path = CONTRACTS) -> str:
    """The fresh ratcheted tables, to paste over the record's."""
    lines: list[str] = []
    if kind == "layers":
        fresh = layers_fresh(load_toml("layers.toml", contracts), root)
        for key, counts in fresh["upward"].items():
            lines += _table(f'upward."{key}"', counts)
        lines += _table("web_from_below", fresh["web_from_below"])
        lines += ["[mutual]", "pairs = ["] + [f'    "{p}",' for p in fresh["mutual"]["pairs"]]
        lines += ["]", "", "[web_own_queries]", "files = ["]
        lines += [f'    "{p}",' for p in fresh["web_own_queries"]["files"]] + ["]"]
    elif kind == "outbound":
        counts = outbound_fresh(load_toml("owners.toml", contracts), root)
        lines += ["[outbound.counts]"] + [f'"{k}" = {v}' for k, v in sorted(counts.items())]
    else:
        lines += _table(f"{kind}.sites", per_file(counted_sites(kind, root)))
    return "\n".join(lines).rstrip() + "\n"


def summary(root: Path = ROOT, contracts: Path = CONTRACTS) -> list[str]:
    record = load_toml("layers.toml", contracts)
    lm = layer_map(record)
    up = upward(lm, root)
    pairs = Counter(k for k, _ in up)
    out = [f"upward imports: {len(up)} in {len({i.path for _, i in up})} files, "
           f"{sum(1 for _, i in up if i.in_function)} inside functions"]
    out += [f"  {k}: {n}" for k, n in sorted(pairs.items(), key=lambda kv: -kv[1])]
    below = web_from_below(lm, root)
    out.append(f"kestrel.web from below: {len(below)} in "
               f"{len({i.path for i in below})} files")
    out.append(f"mutually importing groups: {len(mutual_pairs(root))} pairs")
    out.append("web files with their own queries: "
               f"{len({s.path for s in web_query_sites(root)})}")
    for kind in COUNTED:
        sites = counted_sites(kind, root)
        out.append(f"{kind}: {len(sites)} sites in {len({x.path for x in sites})} files")
    counts = outbound_fresh(load_toml("owners.toml", contracts), root)
    out.append("outbound by kind: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="compare every recorded number with a fresh count")
    sites = sub.add_parser("sites", help="list each site")
    sites.add_argument("kind", choices=["layers", "web-below", "web-queries", "outbound",
                                        *COUNTED])
    rec = sub.add_parser("record", help="print the fresh tables for the record")
    rec.add_argument("kind", choices=["layers", "outbound", *COUNTED])
    sub.add_parser("summary", help="the headline counts")
    args = ap.parse_args(argv)

    if args.cmd == "check":
        problems = all_problems()
        for p in problems:
            print(p)
        print(MATCH_LINE if not problems
              else f"Inventory differs from the record: {len(problems)}.")
        return 0 if not problems else 1
    if args.cmd == "summary":
        print("\n".join(summary()))
        return 0
    if args.cmd == "record":
        sys.stdout.write(record_text(args.kind))
        return 0
    lm = layer_map(load_toml("layers.toml"))
    if args.kind == "layers":
        rows = [f"{k}  {Site(i.path, i.line, i.function, 'imports ' + i.target).render()}"
                for k, i in upward(lm)]
    elif args.kind == "web-below":
        rows = [Site(i.path, i.line, i.function, "imports " + i.target).render()
                for i in web_from_below(lm)]
    elif args.kind == "web-queries":
        rows = [s.render() for s in web_query_sites()]
    elif args.kind == "outbound":
        kinds = load_toml("owners.toml").get("outbound", {}).get("sites", {})
        rows = [f"{kinds.get(outbound_key(s), 'unclassified'):<11} {s.render()}"
                for s in client_sites()]
    else:
        rows = [s.render() for s in counted_sites(args.kind)]
    print("\n".join(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
