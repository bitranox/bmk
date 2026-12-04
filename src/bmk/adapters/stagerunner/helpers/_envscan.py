"""Static analysis of the ``env=`` a Python file hands to a child process.

Purpose
-------
Find every ``subprocess.run`` / ``Popen`` / ``call`` / ``check_call`` / ``check_output`` and
``asyncio.create_subprocess_exec`` / ``_shell`` call that passes ``env=``, and decide whether
that environment keeps the caller's. A child started on Windows with an environment that lacks
``SystemRoot`` dies before it does anything (Winsock ``WinError 10106`` on ``import asyncio``,
or Python's ``failed to get random numbers``), so a dict built from scratch is a defect there.

Contents
--------
* ``Verdict`` -- What the check concluded about one ``env=`` value.
* ``Cause`` -- Which shape decided the verdict, so a message can name the fix.
* ``Origin`` -- Where the deciding expression sits.
* ``Reading`` -- A verdict, its cause and origin.
* ``EnvSite`` -- One ``env=`` call site and its reading.
* ``SourceIndex`` -- Parses each file once; finds the ``conftest.py`` files a test sees.
* ``scan_file`` -- Every ``env=`` site of one file.

System Role
-----------
The analysis behind the ``envcheck`` stage (``_envcheck.py``). Pure ``ast`` work on the
project's own files, never importing or running them. A value is SAFE when it is
``os.environ``, a copy or merge of it (``{**os.environ, ...}``, ``dict(os.environ, ...)``,
``os.environ | {...}``), a comprehension over it, an allowlist comprehension that keeps
``SYSTEMROOT``, or ``None``. It is followed through local assignments, closures, module
constants, helper returns (arguments bound per call; the helper may be defined in this file or
imported from another module of the project, relative or absolute, through a re-export in an
``__init__.py`` too), same-module callers of a parameter, and pytest fixtures (the same file,
then each ``conftest.py`` up to the project root). What cannot be followed is UNKNOWN, which the
stage refuses like a risky value.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from pathlib import Path

__all__ = ["Cause", "EnvSite", "Origin", "Reading", "SourceIndex", "Verdict", "scan_file"]

_SUBPROCESS_FUNCS = frozenset({"run", "Popen", "call", "check_call", "check_output"})
_ASYNCIO_FUNCS = frozenset({"create_subprocess_exec", "create_subprocess_shell"})
_TRACKED_MODULES = frozenset({"subprocess", "asyncio", "os"})
# Decorators that leave a function's callers in the same module: anything else (click, pytest,
# a web framework) calls it from outside, where the check cannot see what is passed.
_TRANSPARENT_DECORATORS = frozenset({"staticmethod", "classmethod", "cache", "lru_cache", "wraps"})
# Deep enough for helper -> parameter -> caller chains, shallow enough to stop on recursion.
_MAX_DEPTH = 16
# A name re-exported through package __init__ files: a few hops cover real layouts, and the
# bound also stops an import cycle.
_MAX_IMPORT_HOPS = 4
_SYSTEMROOT = "SYSTEMROOT"

FunctionNode: TypeAlias = "ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda"
# A function that can be called by name, so its callers can be looked for; a lambda cannot.
NamedFunction: TypeAlias = "ast.FunctionDef | ast.AsyncFunctionDef"
_SCOPE_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
# A helper a call resolves to, with the file that defines it (which may not be the caller's).
_Helper: TypeAlias = "tuple[_Module, FunctionNode]"


class Verdict(Enum):
    """What the check concluded about one ``env=`` value."""

    MERGED = "merged"
    FILTERED = "filtered"
    NONE = "none"
    RISKY = "risky"
    UNKNOWN = "unknown"

    @property
    def safe(self) -> bool:
        """Whether a child started with this value keeps the caller's environment."""
        return self in (Verdict.MERGED, Verdict.FILTERED, Verdict.NONE)


class Cause(Enum):
    """The shape that decided a verdict; the message names the fix from it."""

    ENVIRON = "environ"
    FILTERED_COPY = "filtered_copy"
    ALLOWLIST = "allowlist"
    INHERIT = "inherit"
    DICT_LITERAL = "dict_literal"
    DICT_BUILT = "dict_built"
    ALLOWLIST_WITHOUT_SYSTEMROOT = "allowlist_without_systemroot"
    PARAMETER = "parameter"
    UNTRACED = "untraced"


@dataclass(frozen=True)
class Origin:
    """Where the expression that decided a verdict sits.

    Attributes:
        path: The file holding it.
        line: Its line.
        text: Its source, shortened.
    """

    path: Path
    line: int
    text: str


@dataclass(frozen=True)
class Reading:
    """A verdict, the shape that decided it, and where that shape is.

    Attributes:
        verdict: The conclusion.
        cause: The shape that decided it.
        origin: The deciding expression.
        detail: The parameter's function, the allowlist's name, or why callers are out of view.
        name: The parameter or allowlist name the detail refers to, when there is one.
    """

    verdict: Verdict
    cause: Cause
    origin: Origin
    detail: str = ""
    name: str = ""


@dataclass(frozen=True)
class EnvSite:
    """One call that hands ``env=`` to a child process.

    Attributes:
        path: The file.
        line: The line of the ``env=`` value (where an edit goes).
        call: The resolved callee, e.g. ``subprocess.run``.
        expression: The ``env=`` expression, shortened.
        reading: What the check concluded about it.
    """

    path: Path
    line: int
    call: str
    expression: str
    reading: Reading


def short(node: ast.AST, limit: int = 80) -> str:
    """``node`` as source on one line, cut to ``limit`` characters.

    Examples:
        >>> short(ast.parse("{'A': '1'}", mode="eval").body)
        "{'A': '1'}"
    """
    text = " ".join(ast.unparse(node).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


@dataclass(frozen=True)
class _Import:
    """What one local name is imported as: ``from <level dots><module> import <name>``.

    Attributes:
        level: The number of leading dots; 0 for an absolute import.
        module: The dotted module after the dots; "" for ``from . import x``.
        name: The imported name; None when the local name is the module itself (``import a.b as c``).
    """

    level: int
    module: str
    name: str | None

    def module_path(self) -> str:
        """The dotted module the local name stands for when it is used as a module."""
        if self.name is None:
            return self.module
        return f"{self.module}.{self.name}" if self.module else self.name


class _Module:
    """One parsed file: import aliases, parent links, functions and bindings."""

    def __init__(self, path: Path, tree: ast.Module) -> None:
        self.path = path
        self.tree = tree
        self.mod_alias: dict[str, str] = {}
        self.func_alias: dict[str, str] = {}
        self.environ_names: set[str] = set()
        self.getenv_names: set[str] = set()
        self.imports: dict[str, _Import] = {}
        self.parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
            self._note_import(node)

    def _note_import(self, node: ast.AST) -> None:
        self._note_project_import(node)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _TRACKED_MODULES:
                    self.mod_alias[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module in _TRACKED_MODULES:
            for alias in node.names:
                local = alias.asname or alias.name
                if node.module == "os" and alias.name == "environ":
                    self.environ_names.add(local)
                elif node.module == "os" and alias.name == "getenv":
                    self.getenv_names.add(local)
                else:
                    self.func_alias[local] = f"{node.module}.{alias.name}"

    def _note_project_import(self, node: ast.AST) -> None:
        """Every import, so a helper imported from another project module can be found."""
        if isinstance(node, ast.Import):
            for alias in node.names:
                # ``import a.b`` binds ``a``; only ``import a.b as c`` binds the module itself.
                module = alias.name if alias.asname else alias.name.split(".")[0]
                self.imports[alias.asname or module] = _Import(0, module, None)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    self.imports[alias.asname or alias.name] = _Import(node.level, node.module or "", alias.name)

    def call_target(self, func: ast.expr) -> str | None:
        """The subprocess-launching function ``func`` names, or None."""
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            module = self.mod_alias.get(func.value.id)
            if (module == "subprocess" and func.attr in _SUBPROCESS_FUNCS) or (
                module == "asyncio" and func.attr in _ASYNCIO_FUNCS
            ):
                return f"{module}.{func.attr}"
        if isinstance(func, ast.Name):
            full = self.func_alias.get(func.id)
            if full and full.split(".")[1] in _SUBPROCESS_FUNCS | _ASYNCIO_FUNCS:
                return full
        return None

    def is_environ(self, expr: ast.expr) -> bool:
        """Whether ``expr`` is ``os.environ`` itself."""
        if isinstance(expr, ast.Attribute) and expr.attr == "environ" and isinstance(expr.value, ast.Name):
            return self.mod_alias.get(expr.value.id) == "os"
        return isinstance(expr, ast.Name) and expr.id in self.environ_names

    def is_getenv(self, func: ast.expr) -> bool:
        """Whether ``func`` is ``os.getenv``."""
        if isinstance(func, ast.Attribute) and func.attr == "getenv" and isinstance(func.value, ast.Name):
            return self.mod_alias.get(func.value.id) == "os"
        return isinstance(func, ast.Name) and func.id in self.getenv_names

    def scope_of(self, node: ast.AST) -> FunctionNode | None:
        """The innermost function (or lambda) enclosing ``node``; None at module level."""
        current = self.parents.get(node)
        while current is not None and not isinstance(current, _SCOPE_TYPES):
            current = self.parents.get(current)
        return current

    def class_of(self, fn: FunctionNode) -> ast.ClassDef | None:
        """The class ``fn`` is a method of, or None."""
        parent = self.parents.get(fn)
        return parent if isinstance(parent, ast.ClassDef) else None

    def origin(self, node: ast.expr) -> Origin:
        """Where ``node`` sits in this file."""
        return Origin(self.path, node.lineno, short(node))


class SourceIndex:
    """Parses each file once and finds the fixtures a test can see.

    Args:
        project_dir: The project root; ``conftest.py`` lookups stop there.
    """

    def __init__(self, project_dir: Path) -> None:
        self.project_dir = project_dir
        self._modules: dict[Path, _Module | None] = {}

    def module(self, path: Path) -> _Module | None:
        """The parsed file, or None when it cannot be read or parsed."""
        if path not in self._modules:
            self._modules[path] = _parse(path)
        return self._modules[path]

    def module_file(self, importer: Path, level: int, dotted: str) -> Path | None:
        """The project file a module name resolves to from ``importer``, or None outside the project.

        Relative names count from the importing file's directory; absolute ones are looked for
        under ``src/`` and then the project root, the two layouts a project installs from.
        """
        parts = [part for part in dotted.split(".") if part]
        if level:
            base = importer.parent
            for _ in range(level - 1):
                base = base.parent
            roots = [base]
        else:
            roots = [self.project_dir / "src", self.project_dir]
        for root in roots:
            for candidate in _module_candidates(root, parts):
                if candidate.is_file() and self._inside(candidate):
                    return candidate
        return None

    def _inside(self, path: Path) -> bool:
        return path.resolve().is_relative_to(self.project_dir.resolve())

    def conftests(self, path: Path) -> Iterator[_Module]:
        """Each ``conftest.py`` from the directory of ``path`` up to the project root."""
        directory = path.parent
        while True:
            candidate = directory / "conftest.py"
            if candidate != path and candidate.is_file():
                parsed = self.module(candidate)
                if parsed is not None:
                    yield parsed
            if directory in (self.project_dir, directory.parent):
                return
            directory = directory.parent


def _module_candidates(root: Path, parts: list[str]) -> list[Path]:
    """The files a dotted name may be under ``root``: a package's ``__init__.py`` first, as Python looks."""
    package = root.joinpath(*parts) / "__init__.py"
    if not parts:
        return [package]
    return [package, root.joinpath(*parts[:-1], f"{parts[-1]}.py")]


def _parse(path: Path) -> _Module | None:
    try:
        source = path.read_bytes()
        return _Module(path, ast.parse(source, filename=str(path)))
    except (OSError, SyntaxError, ValueError):
        return None


def scan_file(index: SourceIndex, path: Path) -> list[EnvSite] | None:
    """Every ``env=`` site of one file, or None when it cannot be read or parsed.

    Args:
        index: Parses files and finds fixtures.
        path: The file to scan.

    Returns:
        The sites in source order, or None for an unreadable or unparsable file.

    Examples:
        >>> import tempfile
        >>> from pathlib import Path
        >>> with tempfile.TemporaryDirectory() as tmp:
        ...     file = Path(tmp) / "x.py"
        ...     _ = file.write_text("import subprocess\\nsubprocess.run(['x'], env={'A': '1'})\\n")
        ...     [site.reading.verdict.value for site in scan_file(SourceIndex(Path(tmp)), file)]
        ['risky']
    """
    module = index.module(path)
    if module is None:
        return None
    tracer = _Tracer(index)
    sites: list[EnvSite] = []
    for node in ast.walk(module.tree):
        if not isinstance(node, ast.Call):
            continue
        target = module.call_target(node.func)
        env = next((kw.value for kw in node.keywords if kw.arg == "env"), None)
        if target is None or env is None:
            continue
        frame = _Frame(module, module.scope_of(node), node.lineno)
        reading = tracer.classify(env, frame, 0)
        sites.append(EnvSite(path, env.lineno, target, short(env), reading))
    return sorted(sites, key=lambda site: site.line)


@dataclass(frozen=True)
class _Bound:
    """An argument a known call passes for a parameter, and where it is evaluated."""

    expr: ast.expr
    frame: _Frame


@dataclass(frozen=True)
class _Frame:
    """Where an expression is evaluated.

    Attributes:
        module: The file.
        scope: The enclosing function; None at module level.
        line: Only bindings at or before this line count; None counts every binding.
        bindings: Parameters bound by the one call being followed (a helper's arguments).
    """

    module: _Module
    scope: FunctionNode | None
    line: int | None
    bindings: Mapping[str, _Bound | None] = field(default_factory=lambda: {})


def _reading(verdict: Verdict, cause: Cause, origin: Origin, detail: str = "", name: str = "") -> Reading:
    return Reading(verdict, cause, origin, detail, name)


def combine(readings: Sequence[Reading]) -> Reading:
    """Join the readings of alternative values (branches, assignments, returns, callers).

    All safe: safe. Risky or ``None`` only: risky. Anything else: unknown, carrying the first
    value that is not safe so the message can point at it.
    """
    verdicts = {r.verdict for r in readings}
    if len(verdicts) == 1:
        return readings[-1]
    if all(v.safe for v in verdicts):
        best = Verdict.MERGED if Verdict.MERGED in verdicts else Verdict.FILTERED
        return next(r for r in readings if r.verdict is best)
    first_bad = next(r for r in readings if not r.verdict.safe)
    if verdicts <= {Verdict.RISKY, Verdict.NONE}:
        return first_bad
    return Reading(Verdict.UNKNOWN, first_bad.cause, first_bad.origin, first_bad.detail, first_bad.name)


def _keeps_all(readings: Sequence[Reading]) -> Verdict | None:
    """The verdict of a merge (``{**a, **b}``, ``a | b``) holding every key of a safe part."""
    kept = {r.verdict for r in readings if r.verdict in (Verdict.MERGED, Verdict.FILTERED)}
    if not kept:
        return None
    return Verdict.MERGED if Verdict.MERGED in kept else Verdict.FILTERED


def _merge_reading(node: ast.expr, frame: _Frame, parts: Sequence[Reading]) -> Reading:
    """The reading of a merge of ``parts``: safe if one part keeps the caller's environment."""
    origin = frame.module.origin(node)
    kept = _keeps_all(parts)
    if kept is not None:
        return _reading(kept, Cause.ENVIRON, origin)
    if parts and all(p.verdict is Verdict.RISKY for p in parts):
        cause = Cause.DICT_LITERAL if isinstance(node, ast.Dict) else Cause.DICT_BUILT
        return _reading(Verdict.RISKY, cause, origin)
    first_bad = next(p for p in parts if not p.verdict.safe or p.verdict is Verdict.NONE)
    return Reading(Verdict.UNKNOWN, first_bad.cause, first_bad.origin, first_bad.detail, first_bad.name)


def _own_nodes(root: ast.AST) -> Iterator[ast.AST]:
    """Nodes of ``root``'s own scope: never inside a nested function, lambda or class."""
    for child in ast.iter_child_nodes(root):
        yield child
        if not isinstance(child, (*_SCOPE_TYPES, ast.ClassDef)):
            yield from _own_nodes(child)


def _target_names(target: ast.expr) -> set[str]:
    """Names an assignment target REBINDS: ``env["A"] = 1`` or ``obj.env = x`` rebinds nothing."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return {name for element in target.elts for name in _target_names(element)}
    return set()


@dataclass(frozen=True)
class _Unpack:
    """``a, b = value``: the name is element ``index`` of ``value``."""

    value: ast.expr
    index: int


_Binding: TypeAlias = "ast.expr | _Unpack | None"


def _bindings(scope: ast.AST, name: str, line: int | None) -> list[_Binding]:
    """Values bound to ``name`` in ``scope``'s own body; None for a binding the check cannot read."""
    values: list[_Binding] = []
    for node in _own_nodes(scope):
        if line is not None and getattr(node, "lineno", 0) > line:
            continue
        values.extend(_binding_values(node, name))
    return values


def _assigned(target: ast.expr, value: ast.expr, name: str) -> _Binding:
    """What an assignment to ``target`` binds ``name`` to: the value, one element of it, or None."""
    if isinstance(target, ast.Name):
        return value
    if isinstance(target, (ast.Tuple, ast.List)) and all(isinstance(e, ast.Name) for e in target.elts):
        index = next(i for i, e in enumerate(target.elts) if isinstance(e, ast.Name) and e.id == name)
        return _Unpack(value, index)
    return None


def _element(value: ast.expr, index: int) -> ast.expr | None:
    """Element ``index`` of a tuple or list literal without ``*``, or None."""
    if not isinstance(value, (ast.Tuple, ast.List)) or any(isinstance(e, ast.Starred) for e in value.elts):
        return None
    return value.elts[index] if index < len(value.elts) else None


def _binding_values(node: ast.AST, name: str) -> list[_Binding]:
    """What ``node`` binds ``name`` to: assigned values, or None for a binding the check cannot read."""
    if isinstance(node, ast.Assign):
        return [_assigned(t, node.value, name) for t in node.targets if name in _target_names(t)]
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and isinstance(node.target, ast.Name):
        return [node.value] if node.target.id == name and node.value is not None else []
    return [None] if name in _opaque_names(node) else []


def _opaque_names(node: ast.AST) -> set[str]:
    """Names bound by a loop, ``with``, ``except`` or ``import``, whose values the check does not follow."""
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return _target_names(node.target)
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return {n for item in node.items if item.optional_vars is not None for n in _target_names(item.optional_vars)}
    if isinstance(node, ast.ExceptHandler):
        return {node.name} if node.name else set()
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {(a.asname or a.name).split(".")[0] for a in node.names}
    return set()


def _parameter_names(fn: FunctionNode) -> list[str]:
    args = fn.args
    return [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)] + [
        a.arg for a in (args.vararg, args.kwarg) if a is not None
    ]


def _decorator_name(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Attribute):
        return target.attr
    return target.id if isinstance(target, ast.Name) else ""


def _decorators(fn: FunctionNode) -> list[str]:
    return [] if isinstance(fn, ast.Lambda) else [_decorator_name(d) for d in fn.decorator_list]


def _fixture_name(fn: ast.AST) -> str | None:
    """The name a ``@pytest.fixture`` function provides, or None when ``fn`` is no fixture."""
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    for decorator in fn.decorator_list:
        if _decorator_name(decorator) != "fixture":
            continue
        keywords = decorator.keywords if isinstance(decorator, ast.Call) else []
        named = next((k.value for k in keywords if k.arg == "name"), None)
        if isinstance(named, ast.Constant) and isinstance(named.value, str):
            return named.value
        return fn.name
    return None


def _is_test_or_fixture(fn: FunctionNode) -> bool:
    return not isinstance(fn, ast.Lambda) and (fn.name.startswith("test") or _fixture_name(fn) is not None)


def _returned_values(fn: FunctionNode) -> list[ast.expr]:
    """What ``fn`` returns or yields (a fixture's ``yield`` value too)."""
    if isinstance(fn, ast.Lambda):
        return [fn.body]
    return [
        node.value for node in _own_nodes(fn) if isinstance(node, (ast.Return, ast.Yield)) and node.value is not None
    ]


def _string_items(node: ast.expr) -> list[str] | None:
    items = node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else None
    if items is None:
        return None
    strings = [e.value for e in items if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return strings if len(strings) == len(items) else None


class _Tracer:
    """Follows an ``env=`` value to the expressions that build it."""

    def __init__(self, index: SourceIndex) -> None:
        self.index = index
        self._active: set[tuple[int, str]] = set()

    def classify(self, node: ast.expr, frame: _Frame, depth: int) -> Reading:
        """The reading of ``node`` evaluated in ``frame``."""
        if depth > _MAX_DEPTH:
            return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(node))
        if isinstance(node, ast.Constant) and node.value is None:
            return _reading(Verdict.NONE, Cause.INHERIT, frame.module.origin(node))
        if self._environ_like(node, frame):
            return _reading(Verdict.MERGED, Cause.ENVIRON, frame.module.origin(node))
        return self._dispatch(node, frame, depth + 1)

    def _dispatch(self, node: ast.expr, frame: _Frame, depth: int) -> Reading:
        """Hand ``node`` to the handler for its type, narrowed, so no handler re-checks it."""
        match node:
            case ast.Dict():
                reading = self._dict(node, frame, depth)
            case ast.BinOp():
                reading = self._binop(node, frame, depth)
            case ast.IfExp():
                reading = self._ifexp(node, frame, depth)
            case ast.BoolOp():
                reading = self._boolop(node, frame, depth)
            case ast.Call():
                reading = self._call(node, frame, depth)
            case ast.DictComp():
                reading = self._dictcomp(node, frame, depth)
            case ast.Name():
                reading = self._name(node, frame, depth)
            case _:
                reading = _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(node))
        return reading

    def _environ_like(self, node: ast.expr, frame: _Frame) -> bool:
        """``os.environ``, ``os.environ.copy()``, ``dict(os.environ, ...)``, ``copy.copy(os.environ)``."""
        module = frame.module
        if module.is_environ(node):
            return True
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "copy" and not node.args:
            return module.is_environ(func.value)
        named = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        return named in {"dict", "copy", "deepcopy"} and bool(node.args) and module.is_environ(node.args[0])

    # --- one handler per expression type --------------------------------------------------

    def _dict(self, node: ast.Dict, frame: _Frame, depth: int) -> Reading:
        spreads = [value for key, value in zip(node.keys, node.values, strict=True) if key is None]
        if not spreads:
            return _reading(Verdict.RISKY, Cause.DICT_LITERAL, frame.module.origin(node))
        return _merge_reading(node, frame, [self.classify(s, frame, depth) for s in spreads])

    def _binop(self, node: ast.BinOp, frame: _Frame, depth: int) -> Reading:
        if not isinstance(node.op, ast.BitOr):
            return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(node))
        parts = [self.classify(node.left, frame, depth), self.classify(node.right, frame, depth)]
        return _merge_reading(node, frame, parts)

    def _ifexp(self, node: ast.IfExp, frame: _Frame, depth: int) -> Reading:
        return combine([self.classify(node.body, frame, depth), self.classify(node.orelse, frame, depth)])

    def _boolop(self, node: ast.BoolOp, frame: _Frame, depth: int) -> Reading:
        """``a or b``: an operand that is ``None`` falls through, so only the others can be the result."""
        if not isinstance(node.op, ast.Or):
            return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(node))
        readings = [self.classify(v, frame, depth) for v in node.values]
        results = [r for r in readings[:-1] if r.verdict is not Verdict.NONE] + readings[-1:]
        return combine(results)

    def _call(self, node: ast.Call, frame: _Frame, depth: int) -> Reading:
        func = node.func
        if isinstance(func, ast.Name) and func.id == "dict":
            return self._dict_call(node, frame, depth)
        if isinstance(func, ast.Attribute) and func.attr == "copy" and not node.args:
            return self.classify(func.value, frame, depth)
        helper = self._resolve_helper(func, frame)
        if helper is None:
            return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(node))
        return self._helper_returns(helper, node, frame, depth)

    def _dict_call(self, node: ast.Call, frame: _Frame, depth: int) -> Reading:
        if not node.args:
            return _reading(Verdict.RISKY, Cause.DICT_BUILT, frame.module.origin(node))
        return self.classify(node.args[0], frame, depth)

    def _dictcomp(self, node: ast.DictComp, frame: _Frame, depth: int) -> Reading:
        generator = node.generators[0]
        source = generator.iter
        if isinstance(source, ast.Call) and isinstance(source.func, ast.Attribute) and not source.args:
            source = source.func.value if source.func.attr in {"items", "keys"} else source
        names = self._constant_strings(source, frame, depth)
        if names is not None:
            return self._allowlist(node, frame, depth, names)
        base = self.classify(source, frame, depth)
        if base.verdict is Verdict.RISKY or base.verdict is Verdict.NONE:
            return _reading(Verdict.RISKY, Cause.DICT_BUILT, frame.module.origin(node))
        if base.verdict is Verdict.UNKNOWN:
            return base
        return self._filtered_copy(node, generator, frame, depth)

    def _filtered_copy(self, node: ast.DictComp, generator: ast.comprehension, frame: _Frame, depth: int) -> Reading:
        """A comprehension over the environment: a deny filter keeps it whole, an allowlist must keep SYSTEMROOT."""
        keys = _target_names(generator.target)
        for condition in generator.ifs:
            allowed = _membership_test(condition, keys)
            if allowed is None:
                continue
            names = self._constant_strings(allowed, frame, depth)
            if names is None:
                return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(allowed))
            return self._allowlist_verdict(node, frame, names, allowed)
        return _reading(Verdict.FILTERED, Cause.FILTERED_COPY, frame.module.origin(node))

    def _allowlist(self, node: ast.DictComp, frame: _Frame, depth: int, names: list[str]) -> Reading:
        """``{k: os.environ[k] for k in ALLOWLIST}``: safe only when the values come from the environment."""
        if not self._reads_environment(node.value, frame, depth):
            return _reading(Verdict.RISKY, Cause.DICT_BUILT, frame.module.origin(node))
        return self._allowlist_verdict(node, frame, names, node.generators[0].iter)

    def _allowlist_verdict(self, node: ast.expr, frame: _Frame, names: list[str], listing: ast.expr) -> Reading:
        origin = frame.module.origin(node)
        label = short(listing, 40)
        if any(name.upper() == _SYSTEMROOT for name in names):
            return _reading(Verdict.FILTERED, Cause.ALLOWLIST, origin, name=label)
        return _reading(Verdict.RISKY, Cause.ALLOWLIST_WITHOUT_SYSTEMROOT, origin, name=label)

    def _reads_environment(self, value: ast.expr | None, frame: _Frame, depth: int) -> bool:
        """Whether ``value`` reads an environment variable: ``environ[k]``, ``environ.get(k)``, ``os.getenv(k)``.

        ``value`` admits None because typeshed types ``ast.DictComp.value`` Optional from Python 3.15
        (PEP 798 unpacking comprehensions, ``{**x for x in ...}``) and plain ``ast.expr`` before it; a
        parameter keeps the check valid under both stub versions, which an inline comparison would not.
        """
        if value is None:
            return False
        if isinstance(value, ast.Call) and frame.module.is_getenv(value.func):
            return True
        source: ast.expr | None = None
        if isinstance(value, ast.Subscript):
            source = value.value
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "get":
            source = value.func.value
        if source is None:
            return False
        return self.classify(source, frame, depth).verdict in (Verdict.MERGED, Verdict.FILTERED)

    def _constant_strings(self, node: ast.expr, frame: _Frame, depth: int) -> list[str] | None:
        """The strings of a constant collection (literal, ``frozenset((...))``, module constant), or None."""
        if depth > _MAX_DEPTH:
            return None
        literal = _string_items(node)
        if literal is not None:
            return literal
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1:
            wraps = node.func.id in {"frozenset", "set", "tuple", "list"}
            return self._constant_strings(node.args[0], frame, depth + 1) if wraps else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.BitOr)):
            left = self._constant_strings(node.left, frame, depth + 1)
            right = self._constant_strings(node.right, frame, depth + 1)
            return None if left is None or right is None else left + right
        if isinstance(node, ast.Name):
            return self._constant_name(node.id, frame, depth)
        return None

    def _constant_name(self, name: str, frame: _Frame, depth: int) -> list[str] | None:
        for scope in (frame.scope, frame.module.tree):
            if scope is None:
                continue
            values = _bindings(scope, name, None)
            if len(values) == 1 and isinstance(values[0], ast.expr):
                return self._constant_strings(values[0], frame, depth + 1)
            if values:
                return None
        return None

    # --- names, parameters, helpers ---------------------------------------------------------

    def _name(self, node: ast.Name, frame: _Frame, depth: int) -> Reading:
        current: _Frame | None = frame
        while current is not None:
            reading = self._name_in(node, current, depth)
            if reading is not None:
                return reading
            current = self._enclosing(current)
        return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(node))

    def _name_in(self, node: ast.Name, frame: _Frame, depth: int) -> Reading | None:
        """``node`` resolved in ``frame``'s own scope, or None when that scope does not bind it."""
        scope: ast.AST = frame.scope if frame.scope is not None else frame.module.tree
        values = _bindings(scope, node.id, frame.line)
        if values:
            return combine([self._binding(v, node, frame, depth) for v in values])
        if frame.scope is not None and node.id in _parameter_names(frame.scope):
            return self._parameter(frame.scope, node, frame, depth)
        return None

    def _binding(self, value: _Binding, node: ast.Name, frame: _Frame, depth: int) -> Reading:
        if isinstance(value, ast.expr):
            return self.classify(value, frame, depth)
        if isinstance(value, _Unpack):
            return self._unpacked(value, frame, depth)
        return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(node))

    def _unpacked(self, unpack: _Unpack, frame: _Frame, depth: int) -> Reading:
        """``a, b = (x, y)`` or ``a, b = helper()``: the element, followed through the helper's returns."""
        element = _element(unpack.value, unpack.index)
        if element is not None:
            return self.classify(element, frame, depth)
        value = unpack.value
        helper = self._resolve_helper(value.func, frame) if isinstance(value, ast.Call) else None
        if helper is None or not isinstance(value, ast.Call):
            return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(value))
        return self._helper_returns(helper, value, frame, depth, index=unpack.index)

    def _enclosing(self, frame: _Frame) -> _Frame | None:
        """The lexically enclosing scope (a closure reads its variables when it runs, so every binding counts)."""
        if frame.scope is None:
            return None
        return _Frame(frame.module, frame.module.scope_of(frame.scope), None)

    def _parameter(self, fn: FunctionNode, node: ast.Name, frame: _Frame, depth: int) -> Reading:
        name = node.id
        if name in frame.bindings:
            bound = frame.bindings[name]
            if bound is None:
                return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(node))
            return self.classify(bound.expr, bound.frame, depth)
        if _is_test_or_fixture(fn):
            fixture = self._fixture(frame.module, name, depth)
            if fixture is not None:
                return fixture
        return self._callers(fn, node, frame, depth)

    def _fixture(self, module: _Module, name: str, depth: int) -> Reading | None:
        """The values the pytest fixture ``name`` provides: this file first, then each conftest upward."""
        for candidate in (module, *self.index.conftests(module.path)):
            fn = next((n for n in candidate.tree.body if _fixture_name(n) == name), None)
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return self._returns(candidate, fn, {}, depth, None)
        return None

    def _returns(
        self, module: _Module, fn: FunctionNode, bindings: Mapping[str, _Bound | None], depth: int, index: int | None
    ) -> Reading:
        """What ``fn`` returns (element ``index`` of each returned tuple, when given)."""
        values = _returned_values(fn)
        if not values:
            origin = Origin(module.path, fn.lineno, "" if isinstance(fn, ast.Lambda) else f"{fn.name}()")
            return _reading(Verdict.UNKNOWN, Cause.UNTRACED, origin)
        readings: list[Reading] = []
        for value in values:
            picked = value if index is None else _element(value, index)
            if picked is None:
                readings.append(_reading(Verdict.UNKNOWN, Cause.UNTRACED, module.origin(value)))
            else:
                readings.append(self.classify(picked, _Frame(module, fn, value.lineno, bindings), depth))
        return combine(readings)

    def _callers(self, fn: FunctionNode, node: ast.Name, frame: _Frame, depth: int) -> Reading:
        """Every value a call of ``fn`` in this module passes for the parameter ``node``."""
        module = frame.module
        if isinstance(fn, ast.Lambda):
            return _reading(Verdict.UNKNOWN, Cause.PARAMETER, module.origin(node), "<lambda>|lambda", node.id)
        label = fn.name
        unseen = self._unseen_callers(fn, module)
        if unseen:
            return _reading(Verdict.UNKNOWN, Cause.PARAMETER, module.origin(node), f"{label}|{unseen}", node.id)
        key = (id(fn), node.id)
        if key in self._active:
            return _reading(Verdict.UNKNOWN, Cause.PARAMETER, module.origin(node), f"{label}|recursive", node.id)
        self._active.add(key)
        try:
            calls = list(_calls_of(module, fn))
            readings = [self._argument(module, fn, call, node, depth) for call in calls]
        finally:
            self._active.discard(key)
        if not readings:
            return _reading(Verdict.UNKNOWN, Cause.PARAMETER, module.origin(node), f"{label}|no-callers", node.id)
        return combine(readings)

    def _unseen_callers(self, fn: NamedFunction, module: _Module) -> str:
        """Why some callers of ``fn`` are out of view ("" when all are in this module)."""
        if any(name not in _TRANSPARENT_DECORATORS for name in _decorators(fn)):
            return "decorated"
        if module.class_of(fn) is None and _escapes(module, fn):
            return "escapes"
        return ""

    def _argument(self, module: _Module, fn: FunctionNode, call: ast.Call, node: ast.Name, depth: int) -> Reading:
        caller = _Frame(module, module.scope_of(call), call.lineno)
        bound = _bind(fn, call, caller, module).get(node.id)
        if bound is None:
            return _reading(Verdict.UNKNOWN, Cause.UNTRACED, module.origin(call))
        return self.classify(bound.expr, bound.frame, depth)

    def _resolve_helper(self, func: ast.expr, frame: _Frame) -> _Helper | None:
        """The function a call names, and the file defining it.

        A name: an enclosing or module function of this file, else one imported from another project
        module. ``self.method`` / ``cls.method``: the enclosing class's method. ``alias.f``: ``f`` in the
        project module ``alias`` was imported as.
        """
        module = frame.module
        if isinstance(func, ast.Name):
            local = _function_named(module, frame.scope, func.id)
            return (module, local) if local is not None else self._imported_function(module, func.id, 0)
        if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)):
            return None
        owner = _method_owner(module, frame.scope) if frame.scope is not None else None
        if owner is not None and func.value.id in {"self", "cls", owner.name}:
            method = _first_function(owner.body, func.attr)
            return (module, method) if method is not None else None
        target = self._imported_module(module, func.value.id)
        return self._defined_in(target, func.attr, 1) if target is not None else None

    def _imported_function(self, module: _Module, local: str, hops: int) -> _Helper | None:
        """The function ``local`` is imported as in ``module``, from a project file; None otherwise."""
        imported = module.imports.get(local)
        if imported is None or imported.name is None or hops > _MAX_IMPORT_HOPS:
            return None
        path = self.index.module_file(module.path, imported.level, imported.module)
        target = self.index.module(path) if path is not None else None
        return self._defined_in(target, imported.name, hops + 1) if target is not None else None

    def _defined_in(self, module: _Module, name: str, hops: int) -> _Helper | None:
        """``def name`` at the top of ``module``, or the function it re-exports under that name."""
        found = _first_function(module.tree.body, name)
        return (module, found) if found is not None else self._imported_function(module, name, hops)

    def _imported_module(self, module: _Module, local: str) -> _Module | None:
        """The project module ``local`` names (``import pkg.mod as local``, ``from pkg import local``)."""
        imported = module.imports.get(local)
        if imported is None:
            return None
        path = self.index.module_file(module.path, imported.level, imported.module_path())
        return self.index.module(path) if path is not None else None

    def _helper_returns(
        self, helper: _Helper, call: ast.Call, frame: _Frame, depth: int, index: int | None = None
    ) -> Reading:
        """What the helper returns, with its parameters bound to this call's arguments.

        The arguments are evaluated where the call is (``frame``); the return values and the
        defaults in the helper's own module, which differs from the caller's for an imported helper.
        """
        module, fn = helper
        key = (id(fn), "<returns>")
        if key in self._active:
            return _reading(Verdict.UNKNOWN, Cause.UNTRACED, frame.module.origin(call))
        self._active.add(key)
        try:
            return self._returns(module, fn, _bind(fn, call, frame, module), depth, index)
        finally:
            self._active.discard(key)


def _membership_test(condition: ast.expr, keys: set[str]) -> ast.expr | None:
    """The collection of a ``key in COLLECTION`` filter (an allowlist), or None for any other condition."""
    if not (isinstance(condition, ast.Compare) and len(condition.ops) == 1 and isinstance(condition.ops[0], ast.In)):
        return None
    left = condition.left
    base = left.func.value if isinstance(left, ast.Call) and isinstance(left.func, ast.Attribute) else left
    return condition.comparators[0] if isinstance(base, ast.Name) and base.id in keys else None


def _first_function(nodes: Iterable[ast.AST], name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The first ``def name`` among ``nodes``, or None."""
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _function_named(module: _Module, scope: FunctionNode | None, name: str) -> FunctionNode | None:
    """The function ``name`` refers to from ``scope``: an enclosing function's nested def, else a module one."""
    current: FunctionNode | None = scope
    while current is not None:
        if not isinstance(current, ast.Lambda):
            found = _first_function(_own_nodes(current), name)
            if found is not None:
                return found
        current = module.scope_of(current)
    return _first_function(module.tree.body, name)


def _method_owner(module: _Module, scope: FunctionNode) -> ast.ClassDef | None:
    current: FunctionNode | None = scope
    while current is not None:
        owner = module.class_of(current)
        if owner is not None:
            return owner
        current = module.scope_of(current)
    return None


def _call_region(module: _Module, fn: FunctionNode) -> ast.AST:
    """Where calls of ``fn`` can be: its class for a method, its enclosing function, or the module."""
    owner = module.class_of(fn)
    if owner is not None:
        return owner
    return module.scope_of(fn) or module.tree


def _calls_of(module: _Module, fn: NamedFunction) -> Iterator[ast.Call]:
    owner = module.class_of(fn)
    receivers = {"self", "cls", owner.name} if owner is not None else set[str]()
    for node in ast.walk(_call_region(module, fn)):
        if isinstance(node, ast.Call) and _calls(node.func, fn.name, receivers):
            yield node


def _calls(func: ast.expr, name: str, receivers: set[str]) -> bool:
    """Whether ``func`` names the function ``name``: bare for a function, ``self.name`` for a method."""
    if not receivers:
        return isinstance(func, ast.Name) and func.id == name
    return (
        isinstance(func, ast.Attribute)
        and func.attr == name
        and isinstance(func.value, ast.Name)
        and func.value.id in receivers
    )


def _escapes(module: _Module, fn: NamedFunction) -> bool:
    """Whether ``fn`` is used other than by being called (passed on, so other callers exist)."""
    for node in ast.walk(_call_region(module, fn)):
        if isinstance(node, ast.Name) and node.id == fn.name and isinstance(node.ctx, ast.Load):
            parent = module.parents.get(node)
            if not (isinstance(parent, ast.Call) and parent.func is node):
                return True
    return False


def _skips_first(fn: FunctionNode, module: _Module) -> bool:
    """Whether a call through ``self.`` / ``cls.`` fills the first parameter itself."""
    return module.class_of(fn) is not None and "staticmethod" not in _decorators(fn)


def _bind(fn: FunctionNode, call: ast.Call, frame: _Frame, module: _Module) -> dict[str, _Bound | None]:
    """Each parameter of ``fn`` mapped to what ``call`` passes (or the default); None when unreadable."""
    args = fn.args
    positional = [a.arg for a in (*args.posonlyargs, *args.args)]
    if _skips_first(fn, module):
        positional = positional[1:]
    bound: dict[str, _Bound | None] = {}
    defaults_frame = _Frame(module, module.scope_of(fn), None)
    _bind_defaults(fn, bound, defaults_frame)
    has_star = any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords)
    for name, value in zip(positional, call.args, strict=False):
        bound[name] = _Bound(value, frame)
    for keyword in call.keywords:
        if keyword.arg is not None:
            bound[keyword.arg] = _Bound(keyword.value, frame)
    if args.kwarg is not None:
        bound[args.kwarg.arg] = None if has_star else _Bound(_extra_keywords(call, set(_parameter_names(fn))), frame)
    if has_star:
        given = set(positional[: len(call.args)]) | {k.arg for k in call.keywords if k.arg}
        bound.update({name: None for name in _parameter_names(fn) if name not in given})
    return bound


def _extra_keywords(call: ast.Call, named: set[str]) -> ast.Dict:
    """The dict a ``**kwargs`` parameter receives from ``call``: its keywords no named parameter takes."""
    extra = [k for k in call.keywords if k.arg is not None and k.arg not in named]
    built = ast.Dict(keys=[ast.Constant(k.arg) for k in extra], values=[k.value for k in extra])
    return ast.copy_location(built, call)


def _bind_defaults(fn: FunctionNode, bound: dict[str, _Bound | None], frame: _Frame) -> None:
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    for param, default in zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True):
        bound[param.arg] = _Bound(default, frame)
    for param, kw_default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if kw_default is not None:
            bound[param.arg] = _Bound(kw_default, frame)
