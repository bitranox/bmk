"""Resolve, create and sync the target project's virtual environment.

bmk's gates only tell the truth if the interpreter they inspect matches the
project's ``pyproject.toml``. This module is the single source of truth for two
questions: *which* venv is the project's, and *is it current*.

Provisioning runs before the pipeline starts (see
:func:`bmk.adapters.cli.commands._shared.run_command`), not as a stage. That is a
hard requirement, not a preference: :func:`context.build_context` pins
``VIRTUAL_ENV`` / ``PIPAPI_PYTHON_LOCATION`` once, up front, and ``StageContext``
is frozen, so a venv created by a stage could not repair the pins for the stages
that follow it in the same run.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple, Protocol, cast

from filelock import FileLock, Timeout
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from bmk.adapters.stagerunner.helpers import _typed_tomlkit
from bmk.adapters.stagerunner.helpers._toml_config import load_pyproject_config
from bmk.domain.enums import PythonImplementation, PythonVariant
from bmk.domain.python_target import PythonTarget

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from bmk.adapters.stagerunner.output import SupportsWrite

__all__ = [
    "all_python_minors",
    "desired_python_minor",
    "discard_venv_on_wrong_python",
    "ensure_minors_installed",
    "ensure_project_venv",
    "ensure_project_venv_at",
    "ensure_venv_ignored",
    "ensure_venv_typecheck_excluded",
    "is_venv",
    "listing_needs_install",
    "lock_argv",
    "lock_project",
    "lock_project_reporting",
    "parse_interpreter_probe",
    "patch_uv_builds_on",
    "probe_interpreter",
    "python_request",
    "refresh_refused",
    "release_of",
    "resolve_project_venv",
    "run_uv",
    "sync_extras",
    "sync_lock_path",
    "uv_env",
    "uv_lock_guard_path",
    "valid_uv_python_entry",
    "venv_python",
    "venv_sync_disabled",
    "venv_version",
]

#: How long a bmk waits for another bmk to finish mutating the same venv. Generous,
#: because the thing being waited on is a full resolve-and-install on a cold start,
#: which is minutes on a heavy dependency tree. Overridable for tests and for a
#: caller that would rather fail fast.
_LOCK_TIMEOUT_ENV = "BMK_VENV_LOCK_TIMEOUT"
#: Where the lock files live; overridable so a test never touches the real one.
_LOCK_DIR_ENV = "BMK_VENV_LOCK_DIR"
_DEFAULT_LOCK_TIMEOUT = 600.0


def resolve_project_venv(cwd: Path, env: Mapping[str, str]) -> Path:
    """Path of the project's venv.

    Honours uv's ``UV_PROJECT_ENVIRONMENT`` (absolute, or relative to ``cwd``)
    rather than hardcoding ``.venv``. A tree shared between OSes cannot use one
    venv path for both: on the bitranox softdev mount ``.venv`` is the Linux venv
    and Windows points ``UV_PROJECT_ENVIRONMENT`` at ``.venv-win``, so syncing
    ``.venv`` from Windows would rebuild it and break the Linux side.
    """
    configured = env.get("UV_PROJECT_ENVIRONMENT", "").strip()
    if not configured:
        return cwd / ".venv"
    candidate = Path(configured)
    return candidate if candidate.is_absolute() else cwd / candidate


def venv_python(venv: Path) -> Path:
    """Interpreter inside ``venv`` for the current OS."""
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def all_python_minors(cwd: Path) -> list[str]:
    """Every ``X.Y`` the project's Python classifiers declare, ascending numerically.

    The trove classifiers are the only place a project states which Python versions it
    supports; ``requires-python`` is a floor and names none of them. This reads the SAME key
    the CI workflow parses for its test matrix (``Programming Language :: Python :: X.Y``,
    dotted entries only - a bare ``:: Python :: 3`` is skipped), so the local matrix
    (``test-all``) and the CI matrix cannot disagree about which versions are supported.

    Sorted numerically, not lexically: as strings ``"3.9" > "3.14"``, which is backwards.

    Returns ``[]`` when the project declares nothing or cannot be read - a degrade, never a
    raise, since provisioning is best-effort.
    """
    manifest = cwd / "pyproject.toml"
    if not manifest.is_file():
        return []
    try:
        config = load_pyproject_config(manifest)
    except Exception:  # an unreadable manifest degrades, never aborts
        return []

    return list(config.project.python_minors())


def desired_python_minor(cwd: Path) -> str | None:
    """Highest ``X.Y`` the project's Python classifiers declare, or None.

    The single newest version, used to build the default ``.venv``. It is exactly the last
    of :func:`all_python_minors`; the two never disagree. See that function for why the
    classifiers (not ``requires-python``) are the source and why the order is numeric.
    """
    minors = all_python_minors(cwd)
    return minors[-1] if minors else None


class _UvVersionParts(BaseModel):
    """The ``version_parts`` object of one ``uv python list`` JSON entry."""

    model_config = ConfigDict(extra="ignore")

    major: int
    minor: int
    patch: int


class _UvPythonEntry(BaseModel):
    """One entry of ``uv python list --output-format json``.

    Only the fields this module needs are declared; ``extra="ignore"`` drops the
    rest (``symlink``, ``url``, ``arch``, ...). An entry that lacks a required field or
    types one oddly fails validation and is skipped.

    ``implementation`` and ``variant`` matter: several implementations (CPython, PyPy, ...)
    and builds (default, free-threaded) can be installed for the same ``X.Y``, and
    ``uv python install X.Y`` installs only default CPython. A newer download of any other
    kind is not work for that command, so counting one would run it on every gate.
    """

    model_config = ConfigDict(extra="ignore")

    version: str
    version_parts: _UvVersionParts
    implementation: PythonImplementation
    path: str | None = None
    variant: PythonVariant = PythonVariant.DEFAULT
    key: str = ""

    @property
    def is_default_build(self) -> bool:
        """The build ``uv python install X.Y`` installs; older uv lists no ``variant``, only the key."""
        return self.variant is PythonVariant.DEFAULT and "+freethreaded" not in self.key

    def is_build(self, variant: PythonVariant) -> bool:
        """Whether this is the ``variant`` build: the one ``uv python install`` installs for its request.

        Older uv lists no ``variant`` field (it defaults to DEFAULT here) and names the free-threaded
        build only in the key, ``cpython-3.15.0+freethreaded-<platform>``.
        """
        if variant is PythonVariant.DEFAULT:
            return self.is_default_build
        old_uv_key = self.variant is PythonVariant.DEFAULT and "+freethreaded-" in self.key
        return variant is PythonVariant.FREETHREADED and (self.variant is variant or old_uv_key)


def patch_uv_builds_on(minor: str, cwd: Path) -> str | None:
    """``X.Y.Z`` of the interpreter ``uv venv --python <minor>`` would build on, or None.

    The newest installed patch is NOT that interpreter: uv picks by its ``python-preference``
    (env, ``uv.toml`` or ``[tool.uv]``) and then by PATH order, and on 3.14+ it may take a
    free-threaded build that comes first on PATH. Measured, uv 0.13.0, with uv's own 3.14.8 and a
    distro 3.14.4 installed: ``managed`` (the default) builds on 3.14.8, ``system`` on 3.14.4. A
    target uv never builds on deletes the venv on every run, and uv rebuilds it on the same
    interpreter each time. So uv answers for itself, in the venv's own cwd and environment.

    ``--system`` is what makes ``uv python find`` usable here: without it uv answers with the
    interpreter of the current CONTEXT (the cwd's own ``.venv``), which ``uv venv`` ignores
    (measured: a cwd ``.venv`` on 3.14.4 changed ``find``'s answer, never ``uv venv``'s).
    """
    found = _run_capture(["uv", "python", "find", "--system", "--no-python-downloads", "--show-version", minor], cwd)
    return release_of(found, minor)


# What `uv python find --show-version` prints: the interpreter's version, a pre-release keeping its
# suffix (`3.16.0b1`). The suffix is dropped because the caller compares with `sys.version_info[:3]`.
_FOUND_VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:(?:a|b|rc)[0-9]+)?")


def release_of(found: str | None, minor: str) -> str | None:
    """``X.Y.Z`` of a ``--show-version`` answer for ``minor``; None for no answer or one for another minor.

    ``minor`` is the uv request, so ``3.15t`` compares as 3.15: uv prints the free-threaded build's
    version without the ``t`` (``3.15.0``, measured on uv 0.13.0).
    """
    target = PythonTarget.from_request(minor)
    match = _FOUND_VERSION.fullmatch(found.strip()) if found else None
    if target is None or match is None or f"{match[1]}.{match[2]}" != target.minor:
        return None
    return f"{target.minor}.{match[3]}"


def _uv_python_entries(listing: str | None) -> list[_UvPythonEntry] | None:
    """The valid entries of a ``uv python list --output-format json`` listing.

    None when there is no usable listing at all (uv could not run, or printed something that is
    not a JSON list); each caller decides what "uv could not answer" means for it. A single
    entry that fails validation is skipped, never fatal.
    """
    if not listing:
        return None
    try:
        raw_entries = json.loads(listing)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(raw_entries, list):
        return None
    validated = (valid_uv_python_entry(raw_entry) for raw_entry in cast("list[Any]", raw_entries))
    return [entry for entry in validated if entry is not None]


def valid_uv_python_entry(raw_entry: object) -> _UvPythonEntry | None:
    """One listing entry as a model, or None when it lacks a field or types one oddly."""
    try:
        return _UvPythonEntry.model_validate(raw_entry)
    except ValidationError:
        return None


# One line from a venv's own interpreter: its implementation, X.Y.Z, and whether its GIL is disabled
# (1 or 0), so the version and the uv request for it come from a single subprocess.
_INTERPRETER_PROBE = (
    "import sys, sysconfig; "
    "print(sys.implementation.name, '.'.join(map(str, sys.version_info[:3])), "
    "int(bool(sysconfig.get_config_var('Py_GIL_DISABLED'))))"
)


# The probe prints exactly these fields, in this order.
_PROBE_FIELDS = 3


@dataclass(frozen=True)
class _VenvInterpreter:
    """What a venv's interpreter says about itself.

    Attributes:
        implementation: ``sys.implementation.name`` as a member; an unlisted name is ``OTHER``.
        version: ``X.Y.Z`` from ``sys.version_info``.
        gil_disabled: A free-threaded build (``Py_GIL_DISABLED``).
    """

    implementation: PythonImplementation
    version: str
    gil_disabled: bool


def parse_interpreter_probe(raw: str | None) -> _VenvInterpreter | None:
    """The probe's one line as a :class:`_VenvInterpreter`; None for no answer or one of another shape."""
    fields = raw.split() if raw else []
    if len(fields) != _PROBE_FIELDS or fields[2] not in ("0", "1"):
        return None
    return _VenvInterpreter(
        implementation=PythonImplementation(fields[0]), version=fields[1], gil_disabled=fields[2] == "1"
    )


def probe_interpreter(venv: Path) -> _VenvInterpreter | None:
    """Ask the venv's own interpreter what it is; None when it is absent or will not answer."""
    python = venv_python(venv)
    if not python.is_file():
        return None
    return parse_interpreter_probe(_run_capture([str(python), "-c", _INTERPRETER_PROBE], venv.parent))


def venv_version(venv: Path) -> str | None:
    """``X.Y.Z`` the venv's interpreter ACTUALLY reports, or None.

    Deliberately NOT ``pyvenv.cfg``'s ``version_info``: that text is written once, at
    creation, and then goes stale. uv builds a venv against the MINOR alias
    (``.../cpython-3.12-linux.../bin``), so ``uv python upgrade 3.12`` migrates the venv onto
    the new patch simply by moving what that alias resolves to - the interpreter becomes
    3.12.13 while ``version_info`` still reads 3.12.12. Measured, both halves:

        venv on the 3.12 alias   -> pyvenv.cfg 3.12.12, interpreter 3.12.12
        uv python upgrade 3.12   -> installs 3.12.13, repoints the alias
        same venv, untouched     -> pyvenv.cfg 3.12.12, interpreter 3.12.13

    Trusting the text would rebuild a venv uv had ALREADY upgraded: a full re-resolve, in
    every repo, on every patch release, for nothing. It also inverts the design - because
    ``upgrade`` migrates alias-built venvs by itself, a new patch needs no rebuild at all
    and only a MINOR change does. Asking the interpreter costs one subprocess and is true in
    both directions.
    """
    interpreter = probe_interpreter(venv)
    return interpreter.version if interpreter else None


def is_venv(venv: Path) -> bool:
    """Whether ``venv`` is a usable virtual environment.

    ``pyvenv.cfg`` is the marker: a bare directory that merely shares the name is
    not a venv, and pinning tools at one would point them at nothing.
    """
    return venv.is_dir() and (venv / "pyvenv.cfg").is_file()


def uv_env() -> dict[str, str]:
    """The ambient environment minus ``VIRTUAL_ENV`` for a provisioning uv call.

    Provisioning runs BEFORE :func:`context.build_context` pins ``VIRTUAL_ENV`` at the
    project venv, so a uv call here would otherwise inherit whatever venv the caller's
    shell activated (an IDE's, say). uv then prints
    ``warning: VIRTUAL_ENV=... does not match the project environment path ... and will
    be ignored`` on every provisioning call. bmk targets the venv explicitly
    (``uv venv <path>``, ``uv sync`` with ``UV_PROJECT_ENVIRONMENT=<path>``, and the no-lock
    fallback's ``uv pip install --python <path>``), so ``VIRTUAL_ENV`` is pure noise here -
    drop it so the output stays clean and uv cannot prefer a foreign env.
    """
    return {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}


def run_uv(argv: list[str], cwd: Path, *, quiet: bool, env: Mapping[str, str] | None = None) -> int:
    """Run ``argv`` in ``cwd``, silencing output when quiet; ``env`` defaults to :func:`uv_env`."""
    output = subprocess.DEVNULL if quiet else None
    try:
        # argv is built from literals and a resolved path, never from user
        # input, and runs without a shell.
        return subprocess.run(
            argv, cwd=cwd, stdout=output, stderr=output, env=dict(env) if env is not None else uv_env(), check=False
        ).returncode
    except OSError:
        # uv missing from PATH. Degrade to the caller's fallback rather than
        # breaking a run that may not have needed the venv at all.
        return 1


@dataclass(frozen=True)
class _UvRun:
    """One provisioning uv call, as its failure report needs it.

    Attributes:
        rc: uv's exit code; 1 when uv could not be started at all.
        stderr: What goes under a failure header: uv's captured stderr, or why uv could not be run.
        shown_live: ``stderr`` already reached the terminal as uv ran (text mode), so a report must
            not repeat it.
    """

    rc: int
    stderr: str = ""
    shown_live: bool = False


def _spawn_failure(argv: list[str], exc: OSError) -> _UvRun:
    """The result of a uv call that never started: uv missing from PATH, or not executable."""
    return _UvRun(1, f"could not run {argv[0]}: {exc}")


def _run_live(argv: list[str], cwd: Path, *, env: Mapping[str, str] | None = None) -> _UvRun:
    """Run ``argv`` in ``cwd`` with uv's output going straight to the terminal."""
    try:
        # argv is built from literals and a resolved path, never from user input, and runs without a shell.
        done = subprocess.run(argv, cwd=cwd, env=dict(env) if env is not None else uv_env(), check=False)
    except OSError as exc:
        return _spawn_failure(argv, exc)
    return _UvRun(done.returncode, shown_live=True)


def _run_capture(argv: list[str], cwd: Path) -> str | None:
    """Run ``argv`` in ``cwd`` and return stdout, or None if it could not run."""
    try:
        # argv is built from literals; no shell, no user input.
        result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env=uv_env(), check=False)
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


class _GitResult(NamedTuple):
    """What a git command answered.

    Attributes:
        returncode: git's exit status, or 1 when git could not be started.
        output: git's stdout, empty when it could not be started.
    """

    returncode: int
    output: str


def _git(argv: list[str], cwd: Path) -> _GitResult:
    """Run a git command in ``cwd``, returning its exit status and stdout."""
    try:
        result = subprocess.run(["git", *argv], cwd=cwd, capture_output=True, text=True, check=False)
    except OSError:
        return _GitResult(1, "")
    return _GitResult(result.returncode, result.stdout)


def _is_git_worktree(cwd: Path) -> bool:
    """Whether ``cwd`` sits inside a git work tree."""
    result = _git(["rev-parse", "--is-inside-work-tree"], cwd)
    return result.returncode == 0 and result.output.strip() == "true"


def _untrack(cwd: Path, name: str) -> bool:
    """Drop ``name`` from the index if git tracks it, keeping it on disk.

    A tracked venv is not a cosmetic problem: the sync rewrites its contents on
    every run, so git would see thousands of modified files each time and any
    commit would sweep them in.

    Returns:
        True if something was untracked.
    """
    tracked = _git(["ls-files", "--", name], cwd)
    if tracked.returncode != 0 or not tracked.output.strip():
        return False
    count = len(tracked.output.strip().splitlines())
    if _git(["rm", "-r", "--cached", "--quiet", "--", name], cwd).returncode != 0:
        return False
    # Announce unconditionally, never gated on quiet: this stages deletions in
    # the user's index, and `push` commits automatically.
    print(f"[bmk] untracked {count} file(s) under '{name}' (kept on disk; the deletion is staged)")
    return True


_VENV_GLOB = ".venv*"
# A synthetic name ONLY the `.venv*` glob covers - not the old literal `.venv/`. `git
# check-ignore` needs a concrete path, not a pattern, so probing this is how we ask "is the
# glob declared" without matching a stale literal.
_VENV_IGNORE_PROBE = ".venv-bmkignoreprobe"


def _ignore_entries(cwd: Path, venv: Path) -> list[str]:
    """Names to gitignore: one ``.venv*`` glob, plus a non-matching custom venv path.

    A single ``.venv*`` covers ``.venv``, ``.venv-win`` (the Windows sibling on a
    cross-OS checkout), ``.venv-bmk`` (the Makefile's own bmk env), and every
    ``.venv-<minor>`` the version matrix creates - so the matrix needs no per-version line.

    A venv placed OUTSIDE that pattern via ``UV_PROJECT_ENVIRONMENT`` (e.g. ``env``) is not
    covered by the glob, so its own name is added too.
    """
    entries = [_VENV_GLOB]
    try:
        managed = venv.resolve().relative_to(cwd.resolve()).parts[0]
    except ValueError:
        return entries  # venv lives outside the repo; the glob is all that is relevant
    if not fnmatch.fnmatch(managed, _VENV_GLOB):
        entries.append(managed)
    return entries


def _is_declared(cwd: Path, name: str) -> bool:
    """Whether the REPOSITORY's own rules ignore ``name``.

    Not simply "is this path ignored": ``uv venv`` drops a ``.gitignore``
    containing ``*`` INSIDE every venv it creates, so a uv-made venv reports as
    ignored by its own nested file. That is uv hiding its artifact, not the repo
    declaring the name, and treating it as declared would leave ``.venv``
    undeclared while its ``.venv-win`` sibling got written - the names applied
    inconsistently across repos.

    ``check-ignore -v`` reports ``<source>:<line>:<pattern>\\t<path>``, so the
    source file tells the two apart.

    Queried with a trailing slash: a ``dir/`` rule only matches a path git knows
    is a directory, which it cannot for one that does not exist yet.
    """
    verdict = _git(["check-ignore", "-v", "--", f"{name}/"], cwd)
    if verdict.returncode != 0 or not verdict.output.strip():
        return False
    source = verdict.output.split(":", 1)[0]
    return not source.startswith(f"{name}/")


def _append_to_gitignore(cwd: Path, missing: list[str]) -> None:
    """Append ``missing`` entries to .gitignore under a labelled section."""
    gitignore = cwd / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8") if gitignore.is_file() else ""
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    block = "\n# Python virtual environments (managed by bmk)\n" + "".join(f"{n}/\n" for n in missing)
    gitignore.write_text(existing + prefix + block, encoding="utf-8")
    print(f"[bmk] added to .gitignore: {', '.join(missing)}")


def _covered(cwd: Path, name: str) -> bool:
    """Whether the repo already ignores ``name``.

    For the ``.venv*`` glob, ``git check-ignore`` cannot be asked about a pattern - only a
    concrete path - so a synthetic probe name only the glob covers stands in for it. A stale
    literal ``.venv/`` does NOT match the probe, so the glob is still (correctly) added.
    """
    probe = _VENV_IGNORE_PROBE if name == _VENV_GLOB else name
    return _is_declared(cwd, probe)


def ensure_venv_ignored(cwd: Path, venv: Path) -> None:
    """Keep every venv out of git: untrack any tracked one, gitignore via a ``.venv*`` glob.

    bmk creates these directories, so bmk is responsible for them not polluting the
    repository. Never raises: a git problem must not fail a build.
    """
    if not _is_git_worktree(cwd):
        return

    entries = _ignore_entries(cwd, venv)
    for name in entries:
        _untrack(cwd, name)  # `.venv*` untracks every venv in one pass (git glob pathspec)

    # git decides what is already covered, so an existing rule - a wildcard, a nested
    # .gitignore, a global excludesFile - is respected rather than duplicated.
    missing = [n for n in entries if not _covered(cwd, n)]
    if missing:
        _append_to_gitignore(cwd, missing)


def _pyright_covers(name: str, patterns: list[str]) -> bool:
    """Whether any of pyright's ``exclude`` ``patterns`` already keeps ``name`` out.

    pyright accepts several spellings for the same directory (``.venv``,
    ``.venv/``, ``**/.venv``, ``**/.venv/**``) and one wildcard - ``**/.*``, its
    own default - that covers every dot-directory at once. All of them must count
    as covered, or the exclude list grows by a duplicate entry on every run.
    """
    for raw in patterns:
        # Only a trailing "/**" or "/" is noise ("**/.venv/**" and ".venv/" both
        # mean the directory). Stripping "*" generally would maul "**/.*" into
        # "**/." and miss pyright's own default.
        pattern = raw[:-3] if raw.endswith("/**") else raw
        pattern = pattern.rstrip("/")
        if pattern in (name, f"**/{name}"):
            return True
        # fnmatch has no concept of "**", so a leading "**/" is matched by
        # comparing the bare name against the remainder: "**/.*" -> ".*".
        bare = pattern[3:] if pattern.startswith("**/") else pattern
        if fnmatch.fnmatch(name, bare):
            return True
    return False


def _include_listing_something(v: Any) -> Any:
    """``include`` as pyright reads it: absent, ``[]`` and any other empty value all mean "walk the
    whole project", so each becomes None and only a non-empty value is left to validate."""
    return v or None


def _exclude_entries_as_text(v: Any) -> Any:
    """An ``exclude`` array's entries as text, the way they are compared against bmk's venv names.

    Anything that is not an array passes through unchanged to fail validation: an ``exclude`` that
    is not a list is not ours to interpret.
    """
    return [str(item) for item in cast("list[Any]", v)] if isinstance(v, list) else v


class _PyrightPaths(BaseModel):
    """``[tool.pyright]``: only the ``include`` / ``exclude`` keys this module decides on.

    ``project.py`` owns ``pythonPlatform`` in its own boundary model; each key has one reader.
    ``exclude`` stays None only when the key is ABSENT, which is not the same as ``[]``: with no key
    pyright's built-in defaults (``**/.*``) are in force and nothing may be written, while an empty
    list has already replaced them.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    include: Annotated[list[str] | None, BeforeValidator(_include_listing_something)] = None
    exclude: Annotated[list[str] | None, BeforeValidator(_exclude_entries_as_text)] = None


class _PyrightTool(BaseModel):
    """``[tool]``, narrowed to the one table :func:`ensure_venv_typecheck_excluded` reads."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    pyright: _PyrightPaths | None = None


class _PyrightPyproject(BaseModel):
    """A ``pyproject.toml``, narrowed to ``[tool.pyright]``."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    tool: _PyrightTool = Field(default_factory=_PyrightTool)


def _pyright_excludes_to_extend(document: Mapping[str, Any]) -> list[str] | None:
    """The current ``[tool.pyright].exclude`` entries when bmk may append to them, else None.

    None for every case :func:`ensure_venv_typecheck_excluded` leaves alone: no ``[tool.pyright]``,
    no ``exclude`` key, an ``include`` that lists something, and a section whose values are not of
    the shape pyright takes (``exclude`` not a list, ``include`` neither empty nor a list of paths).
    """
    try:
        pyright = _PyrightPyproject.model_validate(document).tool.pyright
    except ValidationError:
        return None
    if pyright is None or pyright.exclude is None or pyright.include is not None:
        return None
    return pyright.exclude


def ensure_venv_typecheck_excluded(cwd: Path, venv: Path) -> None:
    """Keep bmk's venvs out of the project's pyright run.

    pyright's ``exclude`` REPLACES its built-in defaults (``**/node_modules``,
    ``**/__pycache__``, ``**/.*``) instead of extending them. So any project that
    lists an exclude of its own silently loses ``**/.*``, the rule that kept
    dot-directories out. That cost nothing until bmk started creating ``.venv``
    and ``.venv-bmk`` inside the project; now pyright walks thousands of
    site-packages files in strict mode and effectively never returns - a run
    measured at 6h20m of spin with no output and no error explaining it.

    bmk creates the directories, so bmk excludes them, exactly as it gitignores
    them (:func:`ensure_venv_ignored`).

    Two cases are deliberately left untouched:

    * **No ``exclude`` key.** pyright's defaults are in force and ``**/.*``
      already covers every venv here. Writing an exclude list would REPLACE those
      defaults - it would cause the very bug it is meant to prevent.
    * **An ``include`` list.** pyright then only walks those paths, so a venv
      outside them is never reached.

    Never raises: a malformed or unreadable pyproject.toml must not fail a build
    that may not even use the type-checker.
    """
    pyproject = cwd / "pyproject.toml"
    if not pyproject.is_file():
        return
    try:
        document = _typed_tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError, _typed_tomlkit.TOMLKitError):
        return

    current = _pyright_excludes_to_extend(document)
    if current is None:
        return

    missing = [name for name in _ignore_entries(cwd, venv) if not _pyright_covers(name, current)]
    if not missing:
        return

    # The model decided; the edit goes through the document itself. Cast, never copy: this must
    # stay the tomlkit array that belongs to the document, so the append keeps its comments and is
    # what gets written back.
    excludes = cast("list[Any]", document["tool"]["pyright"]["exclude"])
    for name in missing:
        excludes.append(name)
    try:
        pyproject.write_text(_typed_tomlkit.dumps(document), encoding="utf-8")
    except OSError:
        return
    # Announce unconditionally: this edits the user's pyproject.toml, and `push`
    # commits automatically.
    print(f"[bmk] excluded from pyright: {', '.join(missing)} (its 'exclude' replaces the **/.* default)")


def _minor_needs_install(minor: str, cwd: Path) -> bool:
    """False only when uv reports that it has nothing newer to install for ``minor``.

    ``uv python list`` (without ``--only-installed``) lists what is installed plus, for each
    minor, the newest download when that one is NOT installed; such an entry has no ``path``.
    So a download entry for ``minor`` means "install/upgrade has work to do", and no entry at
    all means the minor is absent. Read-only and offline (~0.05s). If uv cannot answer, the
    answer is True: the old always-run behaviour, never a skipped install on a guess.

    Only the variant the request names counts: ``uv python install X.Y`` installs the ``default``
    build, while uv also lists a never-installed ``freethreaded`` download beside every 3.13+ minor;
    ``X.Yt`` installs that ``freethreaded`` build, and the default one is then not its work.
    ``--allow-python-downloads``: with ``python-downloads`` set to manual or never (env OR any uv
    config file) uv hides every download entry, and "nothing listed" would read as "current".
    """
    listing = _run_capture(["uv", "python", "list", "--allow-python-downloads", "--output-format", "json"], cwd)
    return listing_needs_install(listing, minor)


def listing_needs_install(listing: str | None, minor: str) -> bool:
    """Whether a ``uv python list --allow-python-downloads`` listing has work for ``minor``.

    True when the CPython build ``minor`` requests (``X.Y`` the default one, ``X.Yt`` the
    free-threaded one) is absent or a download of it is on offer (an entry with no ``path``), and
    when there is no usable listing or request: no answer is not "current".
    """
    entries = _uv_python_entries(listing)
    target = PythonTarget.from_request(minor)
    if entries is None or target is None:
        return True
    relevant = [
        entry
        for entry in entries
        if entry.implementation is PythonImplementation.CPYTHON
        and entry.is_build(target.variant)
        and f"{entry.version_parts.major}.{entry.version_parts.minor}" == target.minor
    ]
    return not relevant or any(entry.path is None for entry in relevant)


def ensure_minors_installed(cwd: Path, minors: list[str], *, quiet: bool = True) -> None:
    """Prepare every minor, one after another, BEFORE any venv of them is synced.

    ``test-all`` calls this ahead of its parallel cells: an install that does change uv's
    store rewrites every minor alias, and a cell syncing at that moment loses its interpreter.
    """
    for minor in minors:
        _ensure_minor_installed(minor, cwd, quiet=quiet)


def _ensure_minor_installed(minor: str, cwd: Path, *, quiet: bool) -> None:
    """Make ``minor`` available to uv at its latest patch.

    BOTH commands are needed, and neither substitutes for the other:

    * ``uv python install`` covers a minor that is not present at all - the classifiers can
      change (a project adds ``:: Python :: 3.15``) and the version must then be fetched.
    * ``uv python upgrade`` covers a minor that IS present but behind on patches. ``install``
      will NOT do this: given an installed 3.14.0 it reports "Installed Python 3.14.0" and
      keeps the stale one (measured), which is how every venv on a box can sit on 3.14.0
      while 3.14.5 is a download away.

    Both are best-effort: a failure leaves uv's own interpreter choice in place rather than
    breaking a command that may not have needed a new Python at all.

    Neither runs when uv has nothing newer (:func:`_minor_needs_install`): both rewrite EVERY
    minor alias symlink in uv's Python store even when they change nothing (measured, uv
    0.13.0), and every venv on the machine resolves its interpreter through such an alias, so
    a no-op call briefly breaks every venv - another bmk's included.
    """
    if not _minor_needs_install(minor, cwd):
        return
    run_uv(["uv", "python", "install", minor], cwd, quiet=quiet)
    run_uv(["uv", "python", "upgrade", minor], cwd, quiet=quiet)


def discard_venv_on_wrong_python(venv: Path, minor: str | None, cwd: Path, *, quiet: bool) -> None:
    """Remove an existing venv built on the wrong Python, so it gets recreated.

    A venv's interpreter cannot be upgraded in place, so matching the declared version means
    rebuilding. The path does not change, so the pins derived from it stay valid - and this
    runs before ``build_context`` freezes them.

    The target is the interpreter uv itself would build the venv on (:func:`patch_uv_builds_on`),
    never a pick of bmk's own: a target uv never builds on rebuilds the venv on every run.

    Only fires on a real mismatch against a target uv actually reports; if uv cannot answer
    (offline, absent, unexpected output) the existing venv is left exactly as it was. The
    rebuild costs a full re-resolve, so it must never be triggered by a guess.

    A free-threaded request (``3.15t``) also rebuilds a venv whose interpreter has the GIL: the
    patch matches, but the cell would test the wrong build. A plain ``X.Y`` request does not check
    the build, because uv may itself build it on a free-threaded interpreter that comes first on
    PATH (see :func:`patch_uv_builds_on`), and demanding the GIL build would rebuild every run.
    """
    if not minor or not is_venv(venv):
        return
    target = patch_uv_builds_on(minor, cwd)
    current = probe_interpreter(venv)
    if not target or current is None:
        return
    wanted = PythonTarget.from_request(minor)
    wrong_build = wanted is not None and wanted.variant is PythonVariant.FREETHREADED and not current.gil_disabled
    if current.version == target and not wrong_build:
        return
    if not quiet:
        print(f"[venv] python {current.version} -> {minor} ({target}): rebuilding {venv.name}")
    shutil.rmtree(venv, ignore_errors=True)


def venv_sync_disabled(env: Mapping[str, str]) -> bool:
    """Whether ``BMK_NO_VENV_SYNC=1`` in ``env`` opts out of every sync of the project venv.

    The one reading of that variable, for the provisioning before a pipeline and for the re-sync
    ``deps_update`` runs inside one, so the opt-out cannot cover one and miss the other.
    """
    return env.get("BMK_NO_VENV_SYNC") == "1"


def ensure_project_venv(cwd: Path, env: Mapping[str, str], *, quiet: bool = True) -> Path | None:
    """Create the project venv if absent, lock the project, then sync the venv from ``uv.lock``.

    An existing venv is updated in place, so its path - and therefore the pins
    derived from it - stay stable across the run. The one exception is the Python
    version: an interpreter cannot be upgraded in place, so a venv built on a
    version other than the one the project's classifiers declare is rebuilt at the
    same path (see ``discard_venv_on_wrong_python``). That happens here, before
    ``build_context`` freezes the pins, so nothing downstream sees a stale path.

    The lock is the source (``uv sync --locked``): the venv then holds exactly what
    ``uv.lock`` pins and CI installs. Only when no lock can be made does provisioning
    fall back to installing from ``pyproject.toml``, and that install needs
    ``--exact`` *and* ``--upgrade``; either alone leaves the venv lying about what
    the project resolves, in a different way:

    * ``--exact`` removes packages the manifest no longer asks for. Without it, a
      dropped dependency lingers and pip-audit reports CVEs against a package the
      project does not actually resolve.
    * ``--upgrade`` re-resolves packages that are already installed. Without it,
      uv keeps any installed version that still satisfies its constraint, so a
      stale *unconstrained* transitive (``setuptools`` via ``pbr``, say) never
      moves off a vulnerable release even though a fresh resolution would pick the
      fixed one.

    The trade-off is that packages installed into the venv by hand do not survive
    a sync, from the lock or from the manifest. Both also remove ``pip`` (a
    uv-created venv ships none anyway); the ``pip_audit`` stage bootstraps a current
    pip into the resolved interpreter before every audit, so that repairs itself.

    Every failing step (``uv venv``, ``uv lock``, ``uv sync``, the fallback install)
    is reported on stderr with uv's own reason, even in JSON mode.

    Because bmk creates this directory, it also keeps it out of git
    (``ensure_venv_ignored``).

    Returns:
        The venv path, or ``None`` if it could not be provisioned. Never raises:
        a provisioning failure must degrade to bmk's previous behaviour (gates
        run against bmk's own interpreter), not abort the command.
    """
    if not (cwd / "pyproject.toml").is_file():
        return None
    venv = resolve_project_venv(cwd, env)
    return ensure_project_venv_at(cwd, venv, desired_python_minor(cwd), quiet=quiet)


def _lock_dir() -> Path:
    """Directory holding the venv locks, per user, outside every repository."""
    override = os.environ.get(_LOCK_DIR_ENV)
    return Path(override) if override else Path.home() / ".cache" / "bmk" / "venv-locks"


def sync_lock_path(venv: Path) -> Path:
    """The lock file guarding every mutation of ``venv``.

    Deliberately OUTSIDE the project, keyed by a digest of the venv's absolute path.
    A lock is machine state, not project content, and the two repo-local options both
    fail: inside the venv is destroyed by the rebuild this very lock has to guard
    (``discard_venv_on_wrong_python`` ``rmtree``s it), and beside the venv leaves an
    untracked file in the user's ``git status`` - ``_append_to_gitignore`` writes every
    entry with a trailing slash, so the existing ``.venv*`` rules match DIRECTORIES
    only and cannot cover a lock file however it is named.

    Out-of-repo also means provisioning still serialises when the checkout is read-only.

    Scope note: the directory is per USER, so two people sharing one checkout do not
    exclude each other. They would already be sharing one venv, which is broken for
    other reasons; the case this exists for - a subagent and the main agent, or two
    repos gated at once - runs as one user and shares the lock correctly.
    """
    digest = hashlib.sha256(str(venv.resolve()).encode("utf-8")).hexdigest()[:16]
    return _lock_dir() / f"{digest}.lock"


def _lock_timeout() -> float:
    """Seconds to wait for another bmk, from the environment or the default."""
    raw = os.environ.get(_LOCK_TIMEOUT_ENV)
    if raw is None:
        return _DEFAULT_LOCK_TIMEOUT
    try:
        return float(raw)
    except ValueError:
        return _DEFAULT_LOCK_TIMEOUT


class _ExclusiveLock(Protocol):
    """The part of a ``filelock.FileLock`` the venv sync lock uses.

    ``FileLock.acquire`` is annotated as returning ``AcquireReturnProxy[Self]``, with ``Self``
    imported from ``typing`` only under ``TYPE_CHECKING``. ``typing.Self`` does not exist before
    Python 3.11, so type-checking for the 3.10 floor resolves the return to
    ``AcquireReturnProxy[Unknown]`` and strict mode rejects the call. The sync lock never uses
    the proxy, so this states the return as ``object`` and the lock is held through this type.
    A plain annotated assignment is not enough: pyright narrows the variable back to the
    assigned ``FileLock``, so :func:`_exclusive_file_lock` returns it under this type instead.
    """

    def acquire(self) -> object:
        """Block until the lock is held, raising ``filelock.Timeout`` past the lock's timeout."""
        ...

    def release(self) -> None:
        """Release the lock."""
        ...


def _exclusive_file_lock(path: Path) -> _ExclusiveLock:
    """A ``FileLock`` on ``path`` with the venv sync timeout, typed as :class:`_ExclusiveLock`."""
    return FileLock(str(path), timeout=_lock_timeout())


@contextmanager
def _venv_sync_lock(venv: Path, *, quiet: bool, stream: SupportsWrite | None = None) -> Generator[bool, None, None]:
    """Hold the exclusive lock for ``venv``; yield False if another bmk holds it.

    Scope is deliberately the SYNC ONLY, never the caller's whole gate. A lock held for
    a gate's lifetime would deadlock bmk against itself, because ``push`` runs the test
    pipeline and ``test-all`` spawns a cell per Python version, all inside one process
    tree. A rare flake is better than a reliable hang.

    A timeout does NOT fall through to syncing anyway. Provisioning is allowed to fail
    (the caller degrades to bmk's own interpreter), but it is never allowed to run
    concurrently with another bmk's sync, which is the corruption this exists to stop.
    """
    path = sync_lock_path(venv)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        if not quiet:
            print(f"[venv] no lock directory ({exc}); proceeding unguarded", file=sys.stderr)
        yield True
        return
    lock = _exclusive_file_lock(path)
    try:
        lock.acquire()
    except Timeout:
        # Always shown (stderr, or the stage's stream): the caller degrades silently to another
        # interpreter, so this message is the only thing that tells anyone the gate is about to be weaker.
        _emit(
            f"[venv] another bmk is still provisioning {venv.name}; "
            f"waited {_lock_timeout():g}s for {path} and gave up. "
            "Nothing was changed. Re-run once the other command finishes.\n",
            stream,
        )
        yield False
        return
    except OSError as exc:
        # An unlockable location (a filesystem without the primitive) must not make bmk
        # unusable there; degrade to the old unguarded behaviour and say so.
        if not quiet:
            print(f"[venv] could not lock {path} ({exc}); proceeding unguarded", file=sys.stderr)
        yield True
        return
    try:
        yield True
    finally:
        lock.release()


def ensure_project_venv_at(
    cwd: Path,
    venv: Path,
    minor: str | None,
    *,
    quiet: bool = True,
    install_python: bool = True,
    stream: SupportsWrite | None = None,
) -> Path | None:
    """Provision a venv at an EXPLICIT path on an EXPLICIT Python minor, then sync it.

    The building block behind both the default ``.venv`` (via :func:`ensure_project_venv`,
    ``minor`` = the highest classifier) and the per-version matrix (``test-all`` calls this
    once per declared minor with ``venv = .venv-<minor>``). Every step is a pure function of
    ``(venv, minor)``, so nothing here assumes the default path or the newest version.

    ``minor=None`` means "no declared version": uv's own interpreter choice stands and ``uv venv``
    gets no ``--python`` pin - the historical default-venv behaviour. The sync still asks for a
    minor, the one that venv's interpreter reports (see :func:`_sync_python_request`).

    The venv is synced from ``uv.lock``; only when no lock can be made is it installed from
    ``pyproject.toml`` instead, with ``--exact`` AND ``--upgrade``, each covering a distinct
    way a venv drifts (a dropped dep lingering; an unconstrained transitive never moving off
    a vulnerable release). Packages installed by hand do not survive either. See
    :func:`ensure_project_venv`.

    ``install_python=False`` leaves uv's Python store alone: ``test-all`` prepares every minor
    serially before its parallel cells, and a cell that installed again could rewrite the minor
    aliases under a sibling's sync whenever that prep did not converge (bmk OPEN-WORK [102]).

    ``stream`` receives this provisioning's failure reports instead of stderr: a stage that
    re-provisions passes its own output sink, so in JSON mode the reason is part of that stage's
    captured output rather than printed outside it. None is the process's stderr, looked up when a
    report is written. The lock-contention notice of :func:`lock_project` stays on stderr: that
    function is shared with callers that have no stream.

    Returns the venv path, or ``None`` if it could not be provisioned. Never raises: a
    failure degrades rather than aborting the command.
    """
    # Outside the lock on purpose: this installs into uv's machine-wide Python store,
    # a DIFFERENT shared resource from this venv, and it is idempotent.
    if minor and install_python:
        _ensure_minor_installed(minor, cwd, quiet=quiet)

    with _venv_sync_lock(venv, quiet=quiet, stream=stream) as acquired:
        if not acquired:
            return None
        return _provision_locked(cwd, venv, minor, quiet=quiet, stream=stream)


def _provision_locked(
    cwd: Path, venv: Path, minor: str | None, *, quiet: bool, stream: SupportsWrite | None
) -> Path | None:
    """Everything that MUTATES the venv, run under :func:`_venv_sync_lock`.

    The rebuild belongs in here as much as the sync does: an interpreter change
    ``rmtree``s the whole venv, which is the widest window of all.
    """
    discard_venv_on_wrong_python(venv, minor, cwd, quiet=quiet)

    if not is_venv(venv) and not _create_venv(cwd, venv, minor, quiet=quiet, stream=stream):
        return None

    ensure_venv_ignored(cwd, venv)
    ensure_venv_typecheck_excluded(cwd, venv)

    synced = _sync_from_lock(cwd, venv, _sync_python_request(venv, minor), quiet=quiet, stream=stream)
    if synced is None:
        synced = _install_from_manifest(cwd, venv, quiet=quiet, stream=stream)
    return venv if synced else None


def _sync_python_request(venv: Path, minor: str | None) -> str:
    """The ``--python`` request for ``uv sync``: a version request, never the interpreter inside ``venv``.

    uv sync may remove the venv and recreate it from the requested interpreter's
    ``sys._base_executable``, which on CPython <= 3.10 is the venv's own ``bin/python`` - deleted by
    then, so uv failed and left an empty directory (bmk OPEN-WORK [19]). So the request is the
    declared minor, or with none declared, what the venv's interpreter reports
    (:func:`python_request`). Only when that interpreter cannot answer is its path the request: uv
    could not build from it either.
    """
    if minor:
        return minor
    return python_request(probe_interpreter(venv)) or str(venv_python(venv))


def python_request(interpreter: _VenvInterpreter | None) -> str | None:
    """The uv request that rebuilds ``interpreter``'s kind: ``pypy@X.Y``, ``X.Yt`` or ``X.Y``; None without one.

    A bare ``X.Y`` is enough for uv to accept an existing venv of any implementation, but when uv
    has to recreate the venv it builds from its preferred interpreter for the request - default
    CPython (measured, uv 0.13.0: a PyPy venv came back as CPython). Naming the implementation, or
    the free-threaded variant, keeps the venv what the project chose.
    """
    if interpreter is None:
        return None
    minor = ".".join(interpreter.version.split(".")[:2])
    if interpreter.implementation is PythonImplementation.PYPY:
        return f"{PythonImplementation.PYPY.value}@{minor}"
    if interpreter.gil_disabled:
        return f"{minor}t"
    return minor


def _create_venv(cwd: Path, venv: Path, minor: str | None, *, quiet: bool, stream: SupportsWrite | None) -> bool:
    """``uv venv`` at ``venv``; on failure say why and return False.

    uv exiting 0 without leaving a ``pyvenv.cfg`` is a failure too: every later step pins at a venv
    that is not there, so it is reported with the exit code uv gave.
    """
    create = ["uv", "venv", *(["--python", minor] if minor else []), str(venv)]
    run = _run_for_report(create, cwd, quiet=quiet)
    if run.rc == 0 and is_venv(venv):
        return True
    _report_failed_uv("uv venv", venv, run, stream=stream)
    return False


def _install_from_manifest(cwd: Path, venv: Path, *, quiet: bool, stream: SupportsWrite | None) -> bool:
    """The no-lock fallback: install the project from ``pyproject.toml``, with ``[dev]`` when it declares one.

    The target comes from the manifest, never from trying ``.[dev]`` and then ``.``: that order
    also caught a DECLARED extra failing to install, and the bare project then counted as
    provisioned without its test tooling, so the gate died later with ``No module named pytest``
    instead of naming the install that failed.
    """
    target = ".[dev]" if _declares_dev_extra(cwd) else "."
    argv = ["uv", "pip", "install", "--python", str(venv_python(venv)), "--exact", "--upgrade", "-e", target]
    run = _run_for_report(argv, cwd, quiet=quiet)
    if run.rc == 0:
        return True
    _report_failed_uv("uv pip install (fallback from pyproject.toml)", venv, run, stream=stream)
    return False


def _sync_from_lock(cwd: Path, venv: Path, python: str, *, quiet: bool, stream: SupportsWrite | None) -> bool | None:
    """Lock the project, then make ``venv`` exactly what ``uv.lock`` pins.

    The lock is the source because ``uv pip install --upgrade`` keeps an installed release that
    still satisfies the manifest, even one newer than the project's ``[tool.uv]`` cooldown
    (measured: ruff 0.17.0 stayed installed while the lock pinned 0.16.9). The gates would then
    check a different tree from the one the lock pins and CI installs.

    ``uv sync`` installs into the PROJECT environment, so the target venv is named through
    ``UV_PROJECT_ENVIRONMENT``; that is how the per-version matrix venvs get their own sync.
    ``python`` is uv's ``--python`` request, from :func:`_sync_python_request`.

    Returns:
        True when synced from the lock; False when the lock was made but the sync failed, which
        must surface rather than be covered by a manifest install; None when no lock could be
        made, so the caller may fall back to the manifest.
    """
    lock = _lock(cwd, quiet=quiet, upgrade=False, stream=stream)
    if lock is None:
        # No uv ran (another bmk held the project's lock and said so): there is no exit code or
        # reason to add, only where provisioning goes next.
        _emit(f"[venv] uv lock failed in {cwd}; provisioning {venv.name} from pyproject.toml instead\n", stream)
        return None
    if lock.rc != 0:
        _write_failure(
            f"[venv] uv lock failed in {cwd} (exit {lock.rc}); provisioning {venv.name} from pyproject.toml instead",
            lock,
            stream=stream,
        )
        return None
    argv = ["uv", "sync", "--locked", "--python", python, "--no-default-groups", *sync_extras(cwd)]
    run = _run_for_report(argv, cwd, quiet=quiet, env={**uv_env(), "UV_PROJECT_ENVIRONMENT": str(venv)})
    if run.rc == 0:
        return True
    _report_failed_uv("uv sync from uv.lock", venv, run, stream=stream)
    return False


def _run_for_report(argv: list[str], cwd: Path, *, quiet: bool, env: Mapping[str, str] | None = None) -> _UvRun:
    """Run a provisioning uv call so a failure can be reported: stderr kept when quiet, live when not.

    Text mode inherits the terminal: a piped stderr would hold back a multi-minute first sync until
    uv exits, and uv drops its progress display when stderr is not a terminal. uv's reason is then
    already on screen, so there is nothing to hand back - unless uv never started, which neither
    mode can show any other way.
    """
    if quiet:
        return _run_keeping_stderr(argv, cwd, quiet=True, env=env)
    return _run_live(argv, cwd, env=env)


def _report_failed_uv(what: str, venv: Path, run: _UvRun, *, stream: SupportsWrite | None) -> None:
    """Say that the provisioning step ``what`` failed, why uv says so, and what it left of ``venv``."""
    _write_failure(
        f"[venv] {what} failed for {venv.name} (exit {run.rc}; venv afterwards: {_venv_state(venv)})",
        run,
        stream=stream,
    )


def _write_failure(header: str, run: _UvRun, *, stream: SupportsWrite | None) -> None:
    """Write ``header`` and the reason under it, as ONE write to ``stream``.

    Always printed, never gated on the output mode: the caller degrades silently to an ERROR, and
    the failure can be intermittent, so asking for a text-mode re-run would lose the very evidence
    it asks for. When uv's output already streamed above (text mode), only the header is printed.

    Otherwise ALL of ``run.stderr`` follows, uncapped: uv puts its verdict first and the detail
    after it (uv 0.13.0, a failing build: ``error: Failed to build`` on line 6 of 26), so any tail
    drops the cause. When uv could not be started, that stderr is the reason naming it, in both
    modes. The block goes out as ONE write, because parallel test-all cells share this stderr and
    only the header names the venv. With nothing to show, the header stands alone rather than
    ending in a colon with nothing after it.

    ``stream`` None is the process's stderr; a stage that re-provisions passes its own sink.
    """
    reason = [] if run.shown_live else _ANSI_SGR.sub("", run.stderr).splitlines()
    lines = [f"{header}:", *(f"    {line}" for line in reason)] if any(line.strip() for line in reason) else [header]
    _emit("\n".join(lines) + "\n", stream)


def _emit(text: str, stream: SupportsWrite | None) -> None:
    """Write ``text`` to ``stream`` in one call; None means the process's stderr, looked up now.

    Looked up at call time, never bound at import: a caller that swaps ``sys.stderr`` (a test, a
    redirect) must see the report.
    """
    if stream is not None:
        stream.write(text)
        return
    sys.stderr.write(text)
    sys.stderr.flush()


def _venv_state(venv: Path) -> str:
    """What is at ``venv``: ``venv``, ``directory without pyvenv.cfg``, ``empty directory`` or ``absent``."""
    if is_venv(venv):
        return "venv"
    if not venv.is_dir():
        return "absent"
    try:
        empty = next(venv.iterdir(), None) is None
    except OSError:
        empty = False
    return "empty directory" if empty else "directory without pyvenv.cfg"


def sync_extras(cwd: Path) -> list[str]:
    """``--extra dev`` when the project declares it: uv refuses an undeclared extra (exit 2)."""
    return ["--extra", "dev"] if _declares_dev_extra(cwd) else []


def reinstall_project_flag(cwd: Path) -> list[str]:
    """``--reinstall-package=<this project>``; nothing when the manifest names no project."""
    try:
        name = load_pyproject_config(cwd / "pyproject.toml").project.name
    except Exception:  # an unreadable manifest is uv's to report, as in _declares_dev_extra
        return []
    return [f"--reinstall-package={name}"] if name else []


def _declares_dev_extra(cwd: Path) -> bool:
    """Whether ``pyproject.toml`` declares a ``[dev]`` extra; False when it cannot be read.

    An unreadable manifest is uv's to report, never a reason to skip the sync or the install:
    either one then fails and says why.
    """
    try:
        extras = load_pyproject_config(cwd / "pyproject.toml").project.optional_dependencies
    except Exception:
        return False
    return "dev" in extras


def _exempt_packages(cwd: Path) -> list[str]:
    """Packages ``[tool.uv] exclude-newer-package`` sets to ``false``: no cooldown, our own."""
    try:
        table = load_pyproject_config(cwd / "pyproject.toml").tool.uv.exclude_newer_package
    except Exception:  # an unreadable manifest is uv's to report; refreshing nothing is the old behaviour
        return []
    return sorted(name for name, value in table.items() if value is False)


def lock_project(cwd: Path, *, quiet: bool = True, upgrade: bool = False) -> bool:
    """Run ``uv lock`` once at a time per project: matrix cells sync in parallel from one lock.

    ``upgrade`` re-resolves every package at its newest release the project's cooldown admits;
    without it an existing lock is only brought in line with the manifest. An upgrade also
    refreshes every package the project exempts from the cooldown (our own): PyPI serves the
    index with ``max-age=600`` and uv honours it, so without a refresh a release from minutes
    ago stays invisible and the own floor, which rises only to what the lock resolves, stays put.
    """
    lock = _lock(cwd, quiet=quiet, upgrade=upgrade)
    return lock is not None and lock.rc == 0


def lock_project_reporting(cwd: Path, *, quiet: bool, upgrade: bool, stream: SupportsWrite | None) -> bool:
    """:func:`lock_project`, and on a failed uv run write uv's whole reason to ``stream``.

    For a caller whose own failure line would otherwise be all a JSON-mode stage shows: uv's
    stderr is captured there, and :func:`lock_project` returns only the verdict. ``stream`` None
    is the process's stderr, looked up at call time. In text mode uv's stderr already streamed
    live, so only the header is written. Lock contention and a refused refresh are reported to
    ``stream`` by :func:`_lock` itself.

    Returns:
        Whether ``uv lock`` succeeded.
    """
    lock = _lock(cwd, quiet=quiet, upgrade=upgrade, stream=stream)
    if lock is None:
        return False
    if lock.rc != 0:
        command = "uv lock --upgrade" if upgrade else "uv lock"
        _write_failure(f"[venv] {command} failed in {cwd} (exit {lock.rc})", lock, stream=stream)
    return lock.rc == 0


def uv_lock_guard_path(cwd: Path) -> Path:
    """The lock file that lets only one bmk at a time run ``uv lock`` for the project at ``cwd``."""
    return _lock_dir() / f"{hashlib.sha256(str(cwd.resolve()).encode('utf-8')).hexdigest()[:16]}.uvlock"


def _lock(cwd: Path, *, quiet: bool, upgrade: bool, stream: SupportsWrite | None = None) -> _UvRun | None:
    """:func:`lock_project` with uv's exit code and the reason for a failure report.

    None when uv never ran because another bmk held the project's lock past the timeout; that case
    has already said so on ``stream`` (None: the process's stderr, looked up now).
    """
    argv = ["uv", "lock", *(["--upgrade"] if upgrade else [])]
    refresh = lock_argv(cwd, upgrade=upgrade)[len(argv) :]
    path = uv_lock_guard_path(cwd)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(path), timeout=_lock_timeout()):
            return _lock_with_refresh(argv, refresh, cwd, quiet=quiet, stream=stream)
    except Timeout:
        _emit(f"[venv] another bmk is still locking {cwd}; waited {_lock_timeout():g}s and gave up\n", stream)
        return None
    except OSError:
        # An unlockable location must not make bmk unusable there; lock unguarded instead.
        return _lock_with_refresh(argv, refresh, cwd, quiet=quiet, stream=stream)


def lock_argv(cwd: Path, *, upgrade: bool) -> list[str]:
    """``uv lock``; an upgrade adds ``--upgrade`` and a ``--refresh-package`` per exempt own package."""
    if not upgrade:
        return ["uv", "lock"]
    refresh = [arg for name in _exempt_packages(cwd) for arg in ("--refresh-package", name)]
    return ["uv", "lock", "--upgrade", *refresh]


_UV_ERROR_EXIT = 2

# What uv says when it rejects the refresh flag ITSELF (uv 0.13.0, measured): offline configured in
# the environment, a config file or the command line ("cannot be used with `--refresh`"), or a
# name clap will not parse. Exit 2 alone is not enough: it is uv's general error status, shared by
# an unreachable index and a malformed manifest.
_REFRESH_REFUSALS = ("cannot be used with `--refresh`", "for '--refresh-package")
# FORCE_COLOR / CLICOLOR_FORCE put escape codes inside those very words, and under CLICOLOR_FORCE
# `--color never` does not reach clap's own parse errors, so the text is compared with its SGR
# sequences removed.
_ANSI_SGR = re.compile(r"\x1b\[[0-9;]*m")
# With COLUMNS set, uv reflows its own error to that width (uv 0.13.6, measured): at 80 the offline
# refusal breaks inside "cannot be used with `--refresh`", so the text is compared with every run of
# whitespace, line breaks and the continuation indent included, collapsed to one space.
_WHITESPACE = re.compile(r"\s+")


def refresh_refused(rc: int, stderr: str) -> bool:
    """True only when uv refused ``--refresh-package`` itself, so the plain lock may stand in."""
    plain = _WHITESPACE.sub(" ", _ANSI_SGR.sub("", stderr))
    return rc == _UV_ERROR_EXIT and any(marker in plain for marker in _REFRESH_REFUSALS)


def _run_keeping_stderr(argv: list[str], cwd: Path, *, quiet: bool, env: Mapping[str, str] | None = None) -> _UvRun:
    """Like :func:`run_uv`, but hands back stderr (still shown when not quiet) to be classified or reported."""
    try:
        # argv is built from literals and package names from the project's own manifest; no shell.
        done = subprocess.run(
            argv,
            cwd=cwd,
            stdout=subprocess.DEVNULL if quiet else None,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(env) if env is not None else uv_env(),
            check=False,
        )
    except OSError as exc:
        return _spawn_failure(argv, exc)
    if not quiet:
        sys.stderr.write(done.stderr)
    return _UvRun(done.returncode, done.stderr, shown_live=not quiet)


def _lock_with_refresh(
    argv: list[str], refresh: list[str], cwd: Path, *, quiet: bool, stream: SupportsWrite | None = None
) -> _UvRun:
    """Lock with the own-package refresh, and once more without it only if uv refused the refresh.

    The plain lock is the old behaviour, so the refresh may only ever add, never break a gate. Any
    other failure stands: retried without the refresh, an index that is down for the revalidation
    could lock from the max-age=600 cache, and the own floor would silently stay put again.

    Returns uv's exit code and the stderr a caller may report (see :func:`_run_for_report`).
    """
    if not refresh:
        return _run_for_report(argv, cwd, quiet=quiet)
    run = _run_keeping_stderr([*argv, *refresh], cwd, quiet=quiet)
    if not refresh_refused(run.rc, run.stderr):
        return run
    _emit(
        "[venv] uv refused --refresh-package (offline is configured, or a package name it rejects); "
        "locking without refreshing our own packages\n",
        stream,
    )
    return _run_for_report(argv, cwd, quiet=quiet)
