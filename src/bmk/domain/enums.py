"""Type-safe domain enums for output formats and deployment targets."""

from __future__ import annotations

from enum import Enum


class OutputFormat(str, Enum):
    """Output format options for configuration display.

    Defines valid output format choices for the config command.
    Inherits from str to allow direct string comparison and Click integration.

    Attributes:
        HUMAN: Human-readable TOML-like output format.
        JSON: Machine-readable JSON output format.

    Example:
        >>> OutputFormat.HUMAN.value
        'human'
        >>> OutputFormat.JSON == "json"
        True
    """

    HUMAN = "human"
    JSON = "json"


def _normalised(value: str | None) -> str:
    """``value`` case-folded; ``""`` when unset."""
    return (value or "").casefold()


class ToolOutputFormat(str, Enum):
    """Tool output mode for the stage runner.

    ``JSON`` captures tool output and shows it only on failure (machine-readable,
    the default); ``TEXT`` streams full verbose output. Distinct from
    :class:`OutputFormat` (which is ``human`` vs ``json`` for config display).

    Example:
        >>> ToolOutputFormat.JSON == "json"
        True
    """

    TEXT = "text"
    JSON = "json"

    @classmethod
    def from_env(cls, value: str | None) -> ToolOutputFormat:
        """Decode a raw ``BMK_OUTPUT_FORMAT`` value to a member.

        ``TEXT`` when the value is ``text`` in any case; unset or anything else is the ``JSON``
        default. The single place that env var's string is
        interpreted, so the ``BMK_OUTPUT_FORMAT`` rule cannot drift between call sites.

        Example:
            >>> ToolOutputFormat.from_env("TEXT")
            <ToolOutputFormat.TEXT: 'text'>
            >>> ToolOutputFormat.from_env(None)
            <ToolOutputFormat.JSON: 'json'>
        """
        return cls.TEXT if _normalised(value) == cls.TEXT.value else cls.JSON

    @classmethod
    def is_recognised(cls, value: str | None) -> bool:
        """Whether ``value`` is unset, empty, or a member's value in any case.

        Anything else still decodes to ``JSON`` in :meth:`from_env`; this tells the caller that
        it did so for a value nobody meant as JSON, so the fallback can be reported.

        Example:
            >>> ToolOutputFormat.is_recognised("Json"), ToolOutputFormat.is_recognised("txt")
            (True, False)
        """
        normalised = _normalised(value)
        return normalised == "" or normalised in {member.value for member in cls}


class BumpPart(str, Enum):
    """Semantic-version component to increment on a version bump.

    Inherits from str so the value crosses the CLI/subprocess boundary unchanged
    (argparse ``choices`` and the ``_bump_version`` helper argv both use the wire
    strings) while business logic dispatches on typed members.

    Which component a bump ADVANCES. It does not always increment: from a non-final
    version the same part finalizes instead, so ``1.2.3rc1`` patch-bumps to ``1.2.3``.
    :func:`bmk.domain.version.next_version` owns that rule.

    Attributes:
        MAJOR: Advance the major component (X+1.0.0).
        MINOR: Advance the minor component (X.Y+1.0).
        PATCH: Advance the patch component (X.Y.Z+1).

    Example:
        >>> BumpPart.MINOR.value
        'minor'
        >>> BumpPart.PATCH == "patch"
        True
    """

    MAJOR = "major"
    MINOR = "minor"
    PATCH = "patch"


class PipelineResult(str, Enum):
    """Overall outcome of a pipeline run, carried in its machine-readable summary line.

    Consumers grep the summary for ``"result":"pass"``, so the value is the wire string and
    must stay stable. Only a passing run emits a summary; a failing one reports its failed
    stages instead, so there is no failure member to emit.

    Attributes:
        PASSED: Every stage of every batch exited 0.

    Example:
        >>> PipelineResult.PASSED.value
        'pass'
    """

    # Named PASSED, not PASS: ruff S105 reads a member called PASS as a hardcoded password.
    PASSED = "pass"


class DeployTarget(str, Enum):
    """Configuration deployment target layers.

    Defines valid target layers for configuration file deployment.
    Inherits from str to allow direct string comparison and Click integration.

    Attributes:
        APP: System-wide application configuration (requires privileges).
        HOST: System-wide host-specific configuration (requires privileges).
        USER: User-specific configuration (~/.config on Linux).

    Example:
        >>> DeployTarget.USER.value
        'user'
        >>> DeployTarget.APP == "app"
        True
    """

    APP = "app"
    HOST = "host"
    USER = "user"


class VenvProvisioning(Enum):
    """What provisioning the project venv did before a pipeline ran.

    Stages read it from the ``StageContext``: ``deps_update`` does not repeat a sync this run already
    saw fail when its re-lock changed nothing, since that sync could only fail the same way again.

    Attributes:
        PROVISIONED: The venv was created or updated and synced.
        FAILED: Provisioning ran and did not end with a synced venv (a failed ``uv venv``, lock,
            sync or fallback install, a lock wait that gave up, or no ``pyproject.toml``).
        SKIPPED: ``BMK_NO_VENV_SYNC=1`` opted out of it.
        NOT_ATTEMPTED: The pipeline does not use the project venv, or no provisioning ran at all.

    Example:
        >>> VenvProvisioning.FAILED.value
        'failed'
    """

    PROVISIONED = "provisioned"
    FAILED = "failed"
    SKIPPED = "skipped"
    NOT_ATTEMPTED = "not_attempted"


class PyrightPlatform(str, Enum):
    """A value pyright's ``--pythonplatform`` accepts.

    pyright evaluates ``sys.platform`` checks and picks typeshed stubs for ONE platform per run,
    so an error only one platform's stubs show (``os.geteuid`` on Windows) is invisible to a run
    for another.

    Example:
        >>> PyrightPlatform.WINDOWS.value
        'Windows'
    """

    LINUX = "Linux"
    WINDOWS = "Windows"
    DARWIN = "Darwin"


class PythonImplementation(str, Enum):
    """A Python implementation, as ``sys.implementation.name`` and uv's ``implementation`` spell it.

    Several implementations can be installed for the same ``X.Y``, and uv provisions default
    CPython for a bare ``X.Y`` request, so which one a venv or an installed interpreter is decides
    both the patch comparison and the request that rebuilds a venv.

    Only the implementations bmk tells apart are members. Any other name (``graalpy``, a spelling
    in another case) decodes to ``OTHER`` rather than failing: an unknown implementation is still a
    valid interpreter, merely neither CPython nor PyPy.

    Attributes:
        CPYTHON: The reference implementation, the one ``uv python install X.Y`` installs.
        PYPY: PyPy; uv rebuilds one only when asked for ``pypy@X.Y``.
        OTHER: Any implementation not listed above.

    Example:
        >>> PythonImplementation("pypy")
        <PythonImplementation.PYPY: 'pypy'>
        >>> PythonImplementation("graalpy")
        <PythonImplementation.OTHER: 'other'>
    """

    CPYTHON = "cpython"
    PYPY = "pypy"
    OTHER = "other"

    @classmethod
    def _missing_(cls, value: object) -> PythonImplementation:
        """Every name that is no member's value is ``OTHER``, so decoding never fails."""
        return cls.OTHER


class PythonVariant(str, Enum):
    """A build variant of one Python version, as uv's ``variant`` field spells it.

    ``uv python install X.Y`` installs the ``default`` build, while uv also lists a free-threaded
    one beside every 3.13+ minor, so only ``default`` says "the build bmk asks uv for".

    Only the variants bmk tells apart are members. Any other spelling (``debug``,
    ``freethreaded+debug``, one a later uv adds) decodes to ``OTHER`` rather than failing: an
    unknown variant is still a real installation, merely not the default build.

    Attributes:
        DEFAULT: The GIL-enabled release build, the one ``uv python install X.Y`` installs.
        FREETHREADED: The free-threaded build (``X.Yt``).
        OTHER: Any variant not listed above.

    Example:
        >>> PythonVariant("freethreaded")
        <PythonVariant.FREETHREADED: 'freethreaded'>
        >>> PythonVariant("freethreaded+debug")
        <PythonVariant.OTHER: 'other'>
    """

    DEFAULT = "default"
    FREETHREADED = "freethreaded"
    OTHER = "other"

    @classmethod
    def _missing_(cls, value: object) -> PythonVariant:
        """Every spelling that is no member's value is ``OTHER``, so decoding never fails."""
        return cls.OTHER


class RefusalKind(str, Enum):
    """Why bmk refused to act, which decides the exit code a refusal ends with.

    The CLI maps each kind to one fixed exit code. Without that, a refusal reached the
    generic crash handler, whose code is the OS's errno for the exception type and so
    differs between POSIX and Windows for the same refusal.

    Example:
        >>> RefusalKind.CONFIG.value
        'config'
    """

    CONFIG = "config"
    INVALID_ARGUMENT = "invalid_argument"
    NOT_FOUND = "not_found"
    PERMISSION = "permission"
    PRECONDITION = "precondition"


class ExeOS(str, Enum):
    """The operating system an executable built by ``bmk build-exe`` runs on.

    Example:
        >>> ExeOS("windows")
        <ExeOS.WINDOWS: 'windows'>
    """

    WINDOWS = "windows"
    LINUX = "linux"


class ExeArch(str, Enum):
    """The CPU architecture an executable built by ``bmk build-exe`` runs on.

    Example:
        >>> ExeArch("aarch64")
        <ExeArch.AARCH64: 'aarch64'>
    """

    X86_64 = "x86_64"
    AARCH64 = "aarch64"


class ExeForm(str, Enum):
    """How an executable built by ``bmk build-exe`` is delivered.

    ``ONEFILE`` is one executable that unpacks itself into a temporary folder at every start.
    ``FOLDER`` is one archive holding the program's folder, which runs from where it is unpacked.

    Example:
        >>> ExeForm("folder")
        <ExeForm.FOLDER: 'folder'>
    """

    ONEFILE = "onefile"
    FOLDER = "folder"


class LinuxBase(str, Enum):
    """The image family a Linux executable is built in, which decides the glibc it needs.

    A Linux binary runs on the glibc it was linked against and every newer one, so the base
    is chosen by its glibc: ``manylinux`` for the oldest floor, ``debian`` for the newest
    Debian stable's.

    Example:
        >>> LinuxBase("debian")
        <LinuxBase.DEBIAN: 'debian'>
    """

    MANYLINUX = "manylinux"
    DEBIAN = "debian"


__all__ = [
    "BumpPart",
    "DeployTarget",
    "ExeArch",
    "ExeForm",
    "ExeOS",
    "LinuxBase",
    "OutputFormat",
    "PipelineResult",
    "PyrightPlatform",
    "PythonImplementation",
    "PythonVariant",
    "RefusalKind",
    "ToolOutputFormat",
    "VenvProvisioning",
]
