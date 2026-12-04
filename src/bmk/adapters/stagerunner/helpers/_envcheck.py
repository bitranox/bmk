"""The ``envcheck`` gate: refuse child processes started without the caller's environment.

Purpose
-------
On Windows a child process whose environment lacks ``SystemRoot`` dies before it does any
work: Winsock fails with ``WinError 10106`` when ``asyncio`` is imported, and Python 3.10
stops in ``_Py_HashRandomization_Init: failed to get random numbers``. That happens to every
``subprocess`` / ``asyncio`` call handed an ``env=`` built from scratch (``{"PATH": ...}``).
This gate finds those calls in the project's own ``.py`` files and fails on each one, with a
message that names the rewrite.

Contents
--------
* ``Finding`` -- One refused ``env=`` call and what to change.
* ``EnvcheckReport`` -- The findings and how many files were examined.
* ``check_project`` -- Scan a project.
* ``describe`` -- The reason and remedy for one refused site.
* ``main`` -- Entry point: scan, print, return the exit status.

System Role
-----------
A test-pipeline stage (``envcheck``, order 40), run as a subprocess like ``_shellcheck.py``.
Both a provably risky ``env=`` and one whose value the analysis (``_envscan.py``) cannot
follow fail: there is no opt-out marker and no switch, so each finding is fixed where the
environment is built. Exit 0 when clean, 1 with findings, 2 when no file could be examined
although the project has ``.py`` files (an examined count of zero is a refusal, never a pass).
"""

from __future__ import annotations

import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import orjson

from bmk.adapters.stagerunner.helpers._envscan import Cause, EnvSite, Origin, SourceIndex, Verdict, scan_file
from bmk.adapters.stagerunner.helpers._project_files import find_project_files, iter_project_files
from bmk.domain.enums import ToolOutputFormat

__all__ = ["EnvcheckReport", "Finding", "check_project", "describe", "main"]

_EXIT_CLEAN = 0
_EXIT_FINDINGS = 1
_EXIT_REFUSED = 2

_DROPS = (
    "so on Windows the child has no SystemRoot and fails to start (WinError 10106 on importing "
    "asyncio, or Python's 'failed to get random numbers')"
)
_RISKY_REASONS: dict[Cause, str] = {
    Cause.DICT_LITERAL: f"builds the child's environment without the caller's, {_DROPS}.",
    Cause.DICT_BUILT: f"builds the child's environment without the caller's, {_DROPS}.",
    Cause.ALLOWLIST_WITHOUT_SYSTEMROOT: f"keeps only the names in the allowlist {{name}}, which lacks SYSTEMROOT, {_DROPS}.",
}


@dataclass(frozen=True)
class Finding:
    """One ``env=`` call the gate refuses.

    Attributes:
        path: The file, relative to the project root, with forward slashes.
        line: The call's line.
        call: The callee, e.g. ``subprocess.run``.
        expression: The ``env=`` expression, shortened.
        kind: ``risky`` (provably drops the environment) or ``unknown`` (cannot be followed).
        reason: Why it is refused.
        remedy: The exact rewrite that clears it.
    """

    path: str
    line: int
    call: str
    expression: str
    kind: str
    reason: str
    remedy: str


@dataclass(frozen=True)
class EnvcheckReport:
    """What one run found.

    Attributes:
        findings: The refused sites, by file and line.
        files: How many ``.py`` files were parsed and examined.
        unparsable: Files skipped because they do not parse (ruff reports those).
    """

    findings: list[Finding]
    files: int
    unparsable: list[Path]


def check_project(project_dir: Path) -> EnvcheckReport:
    """Scan every ``.py`` file the project owns (gitignored files and virtualenvs skipped).

    Args:
        project_dir: The project root.

    Returns:
        The findings, the number of files examined, and the files that did not parse.
    """
    root = project_dir.resolve()
    index = SourceIndex(root)
    findings: list[Finding] = []
    unparsable: list[Path] = []
    examined = 0
    for path in find_project_files(root, ".py"):
        sites = scan_file(index, path)
        if sites is None:
            unparsable.append(path)
            continue
        examined += 1
        findings.extend(_finding(root, site) for site in sites if not site.reading.verdict.safe)
    return EnvcheckReport(findings, examined, unparsable)


def _relative(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _finding(root: Path, site: EnvSite) -> Finding:
    reason, remedy = describe(site, root)
    return Finding(
        path=_relative(root, site.path),
        line=site.line,
        call=site.call,
        expression=site.expression,
        kind=site.reading.verdict.value,
        reason=reason,
        remedy=remedy,
    )


def _where(origin: Origin, site: EnvSite, root: Path) -> str:
    if origin.path == site.path:
        return f"line {origin.line}"
    return f"{_relative(root, origin.path)}:{origin.line}"


def describe(site: EnvSite, root: Path) -> tuple[str, str]:
    """The reason a site is refused, and the rewrite that clears it.

    Args:
        site: A site whose reading is risky or unknown.
        root: The project root, for naming another file.

    Returns:
        ``(reason, remedy)``.
    """
    reading = site.reading
    if reading.cause in _RISKY_REASONS:
        return _risky_text(site, root)
    if reading.cause is Cause.PARAMETER:
        return _parameter_text(site)
    origin = reading.origin
    here = origin.path == site.path and origin.line == site.line
    source = f"`{site.expression}`" if here else f"`{origin.text}` ({_where(origin, site, root)})"
    reason = f"the check cannot see whether {source} keeps the caller's environment."
    remedy = (
        "Build it from os.environ where it is created ({**os.environ, ...}) so the check can follow it, "
        f"or merge here: env={{**os.environ, **{site.expression}}}."
    )
    return reason, remedy


def _risky_text(site: EnvSite, root: Path) -> tuple[str, str]:
    reading = site.reading
    origin = reading.origin
    reason = _RISKY_REASONS[reading.cause].format(name=f"`{reading.name}`")
    elsewhere = not (origin.path == site.path and origin.line == site.line and origin.text == site.expression)
    if elsewhere:
        reason = f"`{origin.text}` ({_where(origin, site, root)}) {reason}"
    if reading.verdict is Verdict.UNKNOWN:
        reason = f"one value it can take: {reason}"
    if reading.cause is Cause.ALLOWLIST_WITHOUT_SYSTEMROOT:
        remedy = f'Add "SYSTEMROOT" to {reading.name} ({_where(origin, site, root)}), or start from os.environ: {{**os.environ, ...}}.'
    elif reading.cause is Cause.DICT_LITERAL and not elsewhere:
        remedy = "Write it as env={**os.environ, <the same keys>} (keep `import os`)."
    elif reading.cause is Cause.DICT_LITERAL:
        remedy = (
            f"Start the dict at {_where(origin, site, root)} from the caller's environment: "
            "{**os.environ, <the same keys>} (keep `import os`)."
        )
    else:
        remedy = f"Start from os.environ: env={{**os.environ, **{site.expression}}} or dict(os.environ, ...)."
    return reason, remedy


_UNSEEN = {
    "no-callers": "no call of {fn}() in this module passes it",
    "decorated": "{fn}() is decorated, so it is called from outside this module",
    "escapes": "{fn}() is also passed around without being called, so some callers are out of view",
    "lambda": "it is a lambda, whose callers are out of view",
    "recursive": "{fn}() passes it on to itself",
}


def _parameter_text(site: EnvSite) -> tuple[str, str]:
    reading = site.reading
    function, _, why = reading.detail.partition("|")
    reason = (
        f"the check cannot see whether `{site.expression}` keeps the caller's environment: it comes from "
        f"parameter `{reading.name}` of {function}(), and {_UNSEEN.get(why, why).format(fn=function)}."
    )
    remedy = (
        "The check follows same-module callers and pytest fixtures, so either make every caller in this module "
        "pass an environment built from os.environ ({**os.environ, ...}), or merge here: "
        f"env={{**os.environ, **{site.expression}}} (if it may be None, keep that case: "
        f"env=None if {site.expression} is None else {{**os.environ, **{site.expression}}})."
    )
    return reason, remedy


def _project_has_python(project_dir: Path) -> bool:
    """Whether the project owns any ``.py`` file, asked without the suffix filter the scan used."""
    nt = os.name == "nt"
    return any((p.suffix.lower() if nt else p.suffix) == ".py" for p in iter_project_files(project_dir))


def _print_text(report: EnvcheckReport) -> None:
    for finding in report.findings:
        print(f"{finding.path}:{finding.line}: {finding.call} env={finding.expression}")
        print(f"    reason: {finding.reason}")
        print(f"    remedy: {finding.remedy}")
    if not report.findings:
        print(f"envcheck: no findings in {report.files} .py files")
        return
    risky = sum(1 for f in report.findings if f.kind == Verdict.RISKY.value)
    unknown = len(report.findings) - risky
    print(f"envcheck: {len(report.findings)} findings ({risky} risky, {unknown} unknown) in {report.files} .py files")


def _print_json(report: EnvcheckReport, error: str | None = None) -> None:
    payload: dict[str, object] = {"findings": [asdict(f) for f in report.findings], "files": report.files}
    if error is not None:
        payload["error"] = error
    print(orjson.dumps(payload).decode())


def main(*, project_dir: Path | None = None, output_format: ToolOutputFormat = ToolOutputFormat.TEXT) -> int:
    """Scan the project and report every ``env=`` that may drop the caller's environment.

    Args:
        project_dir: The project root. Defaults to cwd.
        output_format: ``JSON`` prints one object ``{"findings": [...], "files": N}``.

    Returns:
        0 with no findings, 1 with findings, 2 when no file could be examined although the
        project has ``.py`` files.
    """
    root = project_dir if project_dir is not None else Path.cwd()
    report = check_project(root)
    for path in report.unparsable:
        print(f"envcheck: skipped {path} (does not parse; ruff reports why)", file=sys.stderr)
    if report.files == 0 and _project_has_python(root):
        error = (
            f"envcheck examined 0 .py files, but {root} has some; the scan saw nothing, "
            "so this is a refusal, not a pass."
        )
        print(f"envcheck: {error}", file=sys.stderr)
        if output_format is ToolOutputFormat.JSON:
            _print_json(report, error)
        return _EXIT_REFUSED
    if output_format is ToolOutputFormat.JSON:
        _print_json(report)
    else:
        _print_text(report)
    return _EXIT_FINDINGS if report.findings else _EXIT_CLEAN


if __name__ == "__main__":  # pragma: no cover
    import argparse

    parser = argparse.ArgumentParser(
        description="Refuse subprocess/asyncio calls whose env= drops the caller's environment (SystemRoot on Windows)"
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=Path.cwd(),
        help="Project directory to check (default: current directory)",
    )
    parser.add_argument(
        "--output-format",
        choices=[fmt.value for fmt in ToolOutputFormat],
        default=ToolOutputFormat.TEXT.value,
        help="Output format: json for machine-readable, text for human-readable (default: text)",
    )
    args, _unknown = parser.parse_known_args()
    sys.exit(main(project_dir=args.project_dir, output_format=ToolOutputFormat(args.output_format)))
