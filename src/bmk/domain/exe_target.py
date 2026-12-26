"""One executable build target of ``bmk build-exe``, and the file name its asset gets.

Purpose
-------
A project lists its targets in ``[tool.bmk.nuitka] targets`` and a test build names one with
``--target``; both are strings of the grammar ``<os>-<arch>[-<base>]``. They are parsed here,
once, into an :class:`ExeTarget`, so the builders branch on members rather than slicing names.

A Linux target names its BASE, not a distribution: a binary runs on the glibc it was linked
against and every newer one, so what matters is the floor the base image sets. ``manylinux`` and
``debian`` take their image from bmk's configuration; ``manylinux_2_<N>`` and
``debian-<codename>`` pin one. The glibc a build really got is read inside the container and
goes into the asset's file name (:func:`asset_name`), never derived from a table here.

System Role
-----------
Domain layer: pure value logic, no I/O.
"""

from __future__ import annotations

import re
from typing import NamedTuple, TypeVar

from bmk.domain.enums import ExeArch, ExeForm, ExeOS, LinuxBase

# ASCII digits and letters only: `\d` and str.isdigit() also accept other scripts' digits,
# which no manylinux tag or Debian codename holds.
_MANYLINUX = re.compile(r"manylinux(?:_([0-9]+_[0-9]+))?")
_DEBIAN = re.compile(r"debian(?:-([a-z]+))?")
_GLIBC = re.compile(r"[0-9]+\.[0-9]+")

#: A file name an executable may be written and uploaded under: never a path, never hidden, and
#: short enough for every filesystem a release lands on. The release manifest validates with it too.
ASSET_FILE_PATTERN = r"^[A-Za-z0-9_+-][A-Za-z0-9._+-]{0,199}$"
_ASSET_FILE = re.compile(ASSET_FILE_PATTERN)
#: The entry and the version each start the way a file name may, so neither can be empty or ``..``.
_NAME_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
#: The most an asset name adds to the entry and the version: "-" (1), "+dirty" (6) and the longest
#: target part, "-linux-aarch64-glibc2.NN" (24, with a two-digit glibc minor; the Windows part
#: "-windows-aarch64.exe" is 20), so 1 + 6 + 24 = 31.
_ASSET_SUFFIX_MAX = 31
#: The longest executable name.
ENTRY_NAME_MAX = 64
#: The longest version an executable's files can carry: with the longest name and the longest
#: suffix, 64 + 105 + 31 = 200, the most ASSET_FILE_PATTERN allows.
VERSION_NAME_MAX = 200 - ENTRY_NAME_MAX - _ASSET_SUFFIX_MAX
#: A folder's archive on Linux ends in this; on Windows ``.zip`` is as long as ``.exe``.
_TARBALL = ".tar.gz"
#: The longest version of a project whose executables are folders.
VERSION_NAME_MAX_FOLDER = VERSION_NAME_MAX - len(_TARBALL)

_PartEnum = TypeVar("_PartEnum", ExeOS, ExeArch)


class ExeTargetError(ValueError):
    """A target name or asset request outside the grammar.

    A ``ValueError``, so a Pydantic validator at the pyproject boundary reports it as a field
    error, and the CLI turns it into a refusal of the right kind.

    Example:
        >>> issubclass(ExeTargetError, ValueError)
        True
    """


class ExeTarget(NamedTuple):
    """An operating system, a CPU architecture and, on Linux, the base image family.

    Attributes:
        os: The operating system the executable runs on.
        arch: The CPU architecture it runs on.
        base: The Linux base family; None on Windows.
        pin: The pinned manylinux tag (``2_34``) or Debian codename (``bookworm``); empty
            when the base takes its image from bmk's configuration.

    Example:
        >>> target = ExeTarget.parse("linux-x86_64-debian-bookworm")
        >>> target.base, target.pin
        (<LinuxBase.DEBIAN: 'debian'>, 'bookworm')
        >>> ExeTarget.parse("windows-x86_64").name
        'windows-x86_64'
    """

    os: ExeOS
    arch: ExeArch
    base: LinuxBase | None = None
    pin: str = ""

    @property
    def name(self) -> str:
        """The target written back in the grammar it was parsed from."""
        head = f"{self.os.value}-{self.arch.value}"
        if self.base is None:
            return head
        return f"{head}-{self._base_name()}"

    def _base_name(self) -> str:
        if self.base is LinuxBase.MANYLINUX:
            return f"manylinux_{self.pin}" if self.pin else "manylinux"
        return f"debian-{self.pin}" if self.pin else "debian"

    @classmethod
    def parse(cls, name: str) -> ExeTarget:
        """Parse ``<os>-<arch>[-<base>]``.

        Args:
            name: The target as a project or the command line spells it.

        Returns:
            The parsed target.

        Raises:
            ExeTargetError: The name is outside the grammar; the message quotes it and says why.
        """
        os_part, has_arch, rest = name.partition("-")
        if not has_arch:
            raise ExeTargetError(f"target {name!r} is not of the form <os>-<arch>[-<base>]")
        arch_part, has_base, base_text = rest.partition("-")
        exe_os = _member(ExeOS, os_part, name, "os")
        arch = _member(ExeArch, arch_part, name, "arch")
        base_part = base_text if has_base else None
        if exe_os is ExeOS.WINDOWS:
            if base_part is not None:
                raise ExeTargetError(f"target {name!r}: a windows target takes no base")
            return cls(exe_os, arch)
        if base_part is None:
            raise ExeTargetError(f"target {name!r}: a linux target needs a base (manylinux or debian)")
        base, pin = _parse_base(base_part, name)
        return cls(exe_os, arch, base, pin)


def _member(enum: type[_PartEnum], text: str, name: str, what: str) -> _PartEnum:
    try:
        return enum(text)
    except ValueError:
        allowed = ", ".join(member.value for member in enum)
        raise ExeTargetError(f"target {name!r}: unknown {what} {text!r} (one of: {allowed})") from None


def _parse_base(text: str, name: str) -> tuple[LinuxBase, str]:
    manylinux = _MANYLINUX.fullmatch(text)
    if manylinux is not None:
        return LinuxBase.MANYLINUX, manylinux[1] or ""
    debian = _DEBIAN.fullmatch(text)
    if debian is not None:
        return LinuxBase.DEBIAN, debian[1] or ""
    raise ExeTargetError(
        f"target {name!r}: unknown base {text!r} (one of: manylinux, manylinux_2_<N>, debian, debian-<codename>)"
    )


def entry_name_problem(entry: str) -> str | None:
    """Why ``entry`` cannot name an executable's files, or None when it can.

    The builders join the name onto the output directory and clear that path before Nuitka
    runs, so a name must be a plain file name before anything is built: never a path, never an
    option, nothing outside ASCII letters, digits and ``. _ + -``. :func:`asset_name` applies the
    same rule to the entry, so a name the plan accepted is never refused after its build.

    Args:
        entry: A console script name from ``[project.scripts]``.

    Returns:
        None when ``entry`` is a plain file name, else the rule it breaks, worded to follow it.

    Examples:
        >>> entry_name_problem("mytool") is None
        True
        >>> entry_name_problem("../mytool").startswith("is not a plain file name: it must start with")
        True
        >>> entry_name_problem("m" * 65).endswith("at most 64 characters")
        True
    """
    if len(entry) <= ENTRY_NAME_MAX and _NAME_PART.fullmatch(entry) is not None:
        return None
    return (
        "is not a plain file name: it must start with a letter or digit, hold only letters, "
        f"digits and . _ + -, and be at most {ENTRY_NAME_MAX} characters"
    )


def version_name_problem(version: str, *, form: ExeForm = ExeForm.ONEFILE) -> str | None:
    """Why ``version`` cannot go into an executable's file names, or None when it can.

    A canonical PEP 440 version bmk releases can still hold an epoch's ``!`` or run to any
    length. :func:`asset_name` applies this rule to the version, so the plan refuses such a
    version before anything is built rather than each build failing on its file name.

    Args:
        version: The project version, already canonical.
        form: How the executables are delivered; a folder's archive has a longer file name, so
            its version may be ``VERSION_NAME_MAX_FOLDER`` characters instead of ``VERSION_NAME_MAX``.

    Returns:
        None when the version fits every asset name, else the rule it breaks, worded to follow it.

    Examples:
        >>> version_name_problem("1.2.3rc1") is None
        True
        >>> version_name_problem("1!1.2.3").startswith("cannot name an executable's files")
        True
    """
    longest = VERSION_NAME_MAX_FOLDER if form is ExeForm.FOLDER else VERSION_NAME_MAX
    if len(version) <= longest and _NAME_PART.fullmatch(version) is not None:
        return None
    return (
        "cannot name an executable's files: it must start with a letter or digit, hold only "
        f"letters, digits and . _ + - (an epoch's ! is none of them), and be at most {longest} characters"
    )


def asset_name(entry: str, version: str, target: ExeTarget, *, glibc: str | None, dirty: bool) -> str:
    """The file name an executable is uploaded under.

    Args:
        entry: The console script the executable runs, which names it.
        version: The project version.
        target: The target it was built for.
        glibc: The glibc version the Linux build container had (``2.28``); None on Windows.
        dirty: True when the build came from a working tree with uncommitted changes, so the
            file cannot be mistaken for a release asset.

    Returns:
        ``<entry>-<version>[+dirty]-<os>-<arch>.exe`` on Windows,
        ``<entry>-<version>[+dirty]-linux-<arch>-glibc<X.Y>`` on Linux. Two Linux bases that
        resolve to the same glibc get the same name; the caller refuses that collision.

    Raises:
        ExeTargetError: A Linux target without a readable ``X.Y`` glibc, or a Windows target
            given one.

    Example:
        >>> asset_name("mytool", "1.2.3", ExeTarget.parse("linux-x86_64-debian"), glibc="2.41", dirty=False)
        'mytool-1.2.3-linux-x86_64-glibc2.41'
    """
    stem = _asset_stem(entry, version, target, glibc=glibc, dirty=dirty)
    suffix = ".exe" if target.os is ExeOS.WINDOWS else ""
    return _plain_file_name(stem + suffix, entry=entry, version=version, form=ExeForm.ONEFILE)


def folder_asset_name(entry: str, version: str, target: ExeTarget, *, glibc: str | None, dirty: bool) -> str:
    """The file name the archive of an executable's folder is uploaded under.

    Args:
        entry: The console script the executable runs, which names it.
        version: The project version.
        target: The target it was built for.
        glibc: The glibc version the Linux build container had (``2.28``); None on Windows.
        dirty: True when the build came from a working tree with uncommitted changes.

    Returns:
        The name :func:`asset_name` gives, ending in ``.zip`` on Windows, which opens one without
        extra software, and in ``.tar.gz`` on Linux, where a zip can lose the executable bit.

    Raises:
        ExeTargetError: As for :func:`asset_name`.

    Example:
        >>> folder_asset_name("mytool", "1.2.3", ExeTarget.parse("windows-x86_64"), glibc=None, dirty=False)
        'mytool-1.2.3-windows-x86_64.zip'
    """
    stem = _asset_stem(entry, version, target, glibc=glibc, dirty=dirty)
    suffix = ".zip" if target.os is ExeOS.WINDOWS else _TARBALL
    return _plain_file_name(stem + suffix, entry=entry, version=version, form=ExeForm.FOLDER)


def _asset_stem(entry: str, version: str, target: ExeTarget, *, glibc: str | None, dirty: bool) -> str:
    """An asset's name without its ending: what it is, its version and where it runs."""
    stem = f"{entry}-{version}{'+dirty' if dirty else ''}-{target.os.value}-{target.arch.value}"
    if target.os is ExeOS.WINDOWS:
        if glibc is not None:
            raise ExeTargetError(f"target {target.name!r}: a windows asset takes no glibc, got {glibc!r}")
        return stem
    if glibc is None or _GLIBC.fullmatch(glibc) is None:
        raise ExeTargetError(f"target {target.name!r}: the build reported no readable glibc version ({glibc!r})")
    return f"{stem}-glibc{glibc}"


def _plain_file_name(name: str, *, entry: str, version: str, form: ExeForm) -> str:
    """``name``, once it is a plain file name: it becomes a path under the output directory."""
    parts_ok = entry_name_problem(entry) is None and version_name_problem(version, form=form) is None
    if not parts_ok or _ASSET_FILE.fullmatch(name) is None:
        raise ExeTargetError(f"{name!r} is not a plain file name (entry {entry!r}, version {version!r})")
    return name


__all__ = [
    "ASSET_FILE_PATTERN",
    "ENTRY_NAME_MAX",
    "VERSION_NAME_MAX",
    "VERSION_NAME_MAX_FOLDER",
    "ExeTarget",
    "ExeTargetError",
    "asset_name",
    "entry_name_problem",
    "folder_asset_name",
    "version_name_problem",
]
