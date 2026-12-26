"""What one run of ``bmk build-exe`` (or a release) builds, decided before anything builds.

Every refusal happens here, so a run that starts building has a target list it can finish: a
malformed or repeated target, an entry that is not a console script, a project that does not
declare the Python minor executables are compiled on, and a target this machine has no build
path for. The last kind names every such target in one message rather than the first one only.

Contents:
    * :class:`BuildPaths` - which build paths this machine has.
    * :class:`ExecutablePlan` - one executable: its entry and its full extra Nuitka arguments.
    * :class:`BuildPlan` - the resolved targets, executables and version.
    * :func:`plan_build` - resolve and refuse.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from bmk.domain.enums import ExeArch, ExeForm, ExeOS
from bmk.domain.errors import ConfigurationError, InvalidProjectVersionError, RefusalError
from bmk.domain.exe_target import ExeTarget, ExeTargetError, version_name_problem
from bmk.domain.version import parse_project_version

from .settings import NuitkaExecutable, load_nuitka_project, require_build_python, resolve_entry

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..helpers._toml_config import PyprojectConfig
    from .settings import NuitkaProject, NuitkaSettings

__all__ = ["BuildPaths", "BuildPlan", "ExecutablePlan", "plan_build"]

_PYTHON_CLASSIFIER = "Programming Language :: Python :: "
_PACKAGE_DATA = "--include-package-data="


class BuildPaths(NamedTuple):
    """Which build paths this machine has.

    Attributes:
        docker: docker and a uv binary are on PATH, so Linux x86_64 targets can be built.
        windows: bmk's ``[windows]`` section is configured, so the Windows target can be built.
        windows_refused: Why the ``[windows]`` section was refused, one line per value; empty when
            it is valid or absent.
    """

    docker: bool
    windows: bool
    windows_refused: tuple[str, ...] = ()


class ExecutablePlan(NamedTuple):
    """One executable of a run, built for every target of the run.

    Attributes:
        entry: The console script it runs; it names its asset files.
        entry_point: That script's ``module:function``.
        nuitka_args: The Nuitka arguments beyond bmk's fixed ones: the entry package's data flag
            (unless the table turns it off or names it itself), then the table's arguments for
            every executable, then this executable's own.
    """

    entry: str
    entry_point: str
    nuitka_args: tuple[str, ...] = ()


class BuildPlan(NamedTuple):
    """One run's executables.

    Attributes:
        targets: The targets, in the order they were listed.
        executables: The executables, in the order they were listed; each is built for every target.
        version: The project's version.
        dirty: The working tree has uncommitted changes, so the assets carry ``+dirty``.
        form: Whether every executable is one file or a folder in an archive.
    """

    targets: tuple[ExeTarget, ...]
    executables: tuple[ExecutablePlan, ...]
    version: str
    dirty: bool
    form: ExeForm = ExeForm.ONEFILE

    def folder(self, entry: str) -> str:
        """The one folder inside ``entry``'s archive; empty when executables are single files.

        The version in the name keeps a new version unpacked beside an old one apart from it.
        """
        if self.form is ExeForm.ONEFILE:
            return ""
        return f"{entry}-{self.version}{'+dirty' if self.dirty else ''}"


def plan_build(
    config: PyprojectConfig,
    *,
    requested: tuple[str, ...],
    entry: str,
    dirty: bool,
    settings: NuitkaSettings,
    paths: BuildPaths,
) -> BuildPlan:
    """Resolve what to build, or refuse before anything builds.

    Args:
        config: The project's ``pyproject.toml``.
        requested: Target names from ``--target``; empty builds the table's list.
        entry: A console script from ``--entry``, built alone (with its own Nuitka arguments when
            the table lists it); empty builds the table's executables, else the first script.
        dirty: Whether the working tree has uncommitted changes.
        settings: bmk's ``[nuitka]`` section.
        paths: The build paths this machine has.

    Returns:
        The plan.

    Raises:
        ConfigurationError: No targets, a malformed or repeated target, a malformed table, or
            an entry that is not a console script.
        InvalidProjectVersionError: ``[project].version`` is not one bmk would release, or one
            an executable's file names cannot carry (an epoch, or over 105 characters, 98 for a folder).
        RefusalError: The project does not declare the build minor, or a target has no build
            path on this machine.
    """
    scripts = config.project.scripts
    table = load_nuitka_project(config.tool.bmk, scripts=scripts)
    targets = _requested_targets(requested) if requested else (table.targets if table else ())
    if not targets:
        raise ConfigurationError("no targets: list them in [tool.bmk.nuitka] targets or pass --target")
    # The version names every executable, so it must be one bmk also tags and releases, and one
    # every asset name can carry; the second is asked here so no build fails on its file name.
    version = str(parse_project_version(config.project.version))
    form = table.form if table else ExeForm.ONEFILE
    version_problem = version_name_problem(version, form=form)
    if version_problem is not None:
        raise InvalidProjectVersionError(f'"{version}" {version_problem}')
    chosen = _chosen_executables(table, entry=entry, scripts=scripts)
    require_build_python(_declared_minors(config.project.classifiers), python=settings.python)
    _require_build_paths(targets, paths)
    shared = table.nuitka_args if table else ()
    with_data = table.include_package_data if table else True
    return BuildPlan(
        targets=targets,
        executables=tuple(_executable_plan(executable, shared, with_data=with_data) for executable in chosen),
        version=version,
        dirty=dirty,
        form=form,
    )


def _chosen_executables(
    table: NuitkaProject | None, *, entry: str, scripts: Mapping[str, str]
) -> tuple[NuitkaExecutable, ...]:
    """The executables to build: the one ``--entry`` names, else the table's, else the first script.

    An entry the table lists keeps its own Nuitka arguments; any other gets only the table's.
    """
    if table is not None and not entry:
        return table.executables
    # Without --entry the first script is taken, so a refusal must not name an option nobody passed.
    name, entry_point = resolve_entry(entry, scripts=scripts, where="--entry" if entry else "")
    listed = table.executable(name) if table is not None else None
    return (listed or NuitkaExecutable(entry=name, entry_point=entry_point),)


def _executable_plan(executable: NuitkaExecutable, shared: tuple[str, ...], *, with_data: bool) -> ExecutablePlan:
    """One executable's plan: its own arguments after the table's, the package-data flag first."""
    own_args = shared + executable.nuitka_args
    data = _package_data_args(executable.entry_point, own_args) if with_data else ()
    return ExecutablePlan(entry=executable.entry, entry_point=executable.entry_point, nuitka_args=data + own_args)


def _package_data_args(entry_point: str, own_args: tuple[str, ...]) -> tuple[str, ...]:
    """The flag that ships the entry package's data files, unless the project names that package itself.

    Nuitka compiles only Python modules into an executable; a package that reads its own data
    files at run time (every bitranox CLI reads ``defaultconfig.toml``) dies on start without this
    flag, while the compile itself succeeds. A project flag for the same package, with or without
    a ``:pattern``, is the project's own choice and replaces bmk's.

    Examples:
        >>> _package_data_args("mytool.cli:main", ())
        ('--include-package-data=mytool',)
        >>> _package_data_args("mytool.cli:main", ("--include-package-data=mytool:*.toml",))
        ()
        >>> _package_data_args("mytool.cli:main", ("--include-package-data=mytoolkit",))
        ('--include-package-data=mytool',)
    """
    package = entry_point.split(":", 1)[0].split(".", 1)[0]
    flag = f"{_PACKAGE_DATA}{package}"
    for arg in own_args:
        if arg == flag or arg.startswith(f"{flag}:"):
            return ()
    return (flag,)


def _requested_targets(names: tuple[str, ...]) -> tuple[ExeTarget, ...]:
    """The ``--target`` names parsed, each at most once."""
    targets: list[ExeTarget] = []
    for name in names:
        try:
            target = ExeTarget.parse(name)
        except ExeTargetError as exc:
            raise ConfigurationError(f"--target: {exc}") from None
        if target in targets:
            raise ConfigurationError(f"--target: {target.name!r} is given twice")
        targets.append(target)
    return tuple(targets)


def _declared_minors(classifiers: tuple[str, ...]) -> tuple[str, ...]:
    """The ``X.Y`` of every ``Programming Language :: Python :: X.Y`` classifier."""
    minors = (
        text.removeprefix(_PYTHON_CLASSIFIER).strip() for text in classifiers if text.startswith(_PYTHON_CLASSIFIER)
    )
    return tuple(minor for minor in minors if minor.count(".") == 1)


def _require_build_paths(targets: tuple[ExeTarget, ...], paths: BuildPaths) -> None:
    """Refuse every target this machine cannot build, all named in one message."""
    missing = [f"{target.name} ({reason})" for target in targets if (reason := _no_build_path(target, paths))]
    if missing:
        raise RefusalError("no build path on this machine for: " + "; ".join(missing))


def _no_build_path(target: ExeTarget, paths: BuildPaths) -> str:
    """Why ``target`` cannot be built here, or empty when it can."""
    if target.arch is not ExeArch.X86_64:
        return f"{target.arch.value} builds are not available yet; only x86_64 is built"
    if target.os is ExeOS.WINDOWS:
        if paths.windows:
            return ""
        if paths.windows_refused:
            return "bmk's [windows] section is refused: " + "; ".join(paths.windows_refused)
        return "needs bmk's [windows] section, the host the Windows build runs on"
    return "" if paths.docker else "needs docker and a uv binary on PATH"
