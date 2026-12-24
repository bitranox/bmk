"""A release's executables between the two stages that handle them: the manifest, written and read.

The release's build stage writes the assets, ``SHA256SUMS`` and ``release.json`` into
``<git common dir>/bmk/nuitka/release``; the release stage, a subprocess that knows only the
project, reads them back and uploads them once the release entry exists. The manifest names the
tree and version it was built for, so a release never uploads another commit's executables.

Contents:
    * :class:`StagedAsset`, :class:`StagedRelease` - what ``release.json`` records.
    * :class:`ReleaseAssetsError` - the staged executables cannot be released.
    * :func:`release_staging_dir` - where the build stage puts them.
    * :func:`has_nuitka_table` - whether the project asks for executables at all.
    * :func:`write_staged` - the build stage's half.
    * :func:`read_staged` - the release stage's half, every check included.
    * :func:`release_notes` - the release entry's notes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from bmk.domain.errors import RefusalError
from bmk.domain.exe_target import ASSET_FILE_PATTERN

from ..helpers._testall_record import bmk_state_dir, clean_tree
from ..helpers._toml_config import load_pyproject_config
from .result import measure

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "ReleaseAssetsError",
    "StagedAsset",
    "StagedRelease",
    "has_nuitka_table",
    "read_staged",
    "release_notes",
    "release_staging_dir",
    "write_staged",
]

MANIFEST = "release.json"
CHECKSUMS = "SHA256SUMS"

#: A plain file name: never a path, so nothing outside the staging directory is uploaded.
_FileName = Annotated[str, Field(pattern=ASSET_FILE_PATTERN)]


class ReleaseAssetsError(RefusalError):
    """The staged executables cannot be released: missing, for another commit, or changed."""


class StagedAsset(BaseModel):
    """One executable the release attaches.

    Attributes:
        file: Its file name, which is also its asset name on the release.
        target: The target it was built for (``linux-x86_64-manylinux``).
        size: Its size in bytes.
        sha256: Its SHA-256 in hex.
        note: Its line in the release notes: what it runs on.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: _FileName
    target: str
    size: int
    sha256: str
    note: str


class StagedRelease(BaseModel):
    """What ``release.json`` records: the executables and the content they were built from.

    Attributes:
        tree: The clean tree's hash.
        version: The project version.
        assets: The executables.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tree: str
    version: str
    assets: tuple[StagedAsset, ...]


def release_staging_dir(project_dir: Path) -> Path | None:
    """``<git common dir>/bmk/nuitka/release``, or None outside git."""
    state = bmk_state_dir(project_dir)
    return None if state is None else state / "nuitka" / "release"


def has_nuitka_table(project_dir: Path) -> bool:
    """The project's pyproject.toml has a ``[tool.bmk.nuitka]`` table."""
    return "nuitka" in load_pyproject_config(project_dir / "pyproject.toml").tool.bmk


def write_staged(staging: Path, staged: StagedRelease) -> None:
    """Write ``SHA256SUMS`` and, last, ``release.json`` beside the assets already in ``staging``."""
    sums = "".join(f"{asset.sha256}  {asset.file}\n" for asset in staged.assets)
    (staging / CHECKSUMS).write_bytes(sums.encode("ascii"))
    (staging / MANIFEST).write_bytes(staged.model_dump_json(indent=2).encode("utf-8"))


def read_staged(project_dir: Path, *, version: str) -> tuple[StagedRelease, list[Path]] | None:
    """The staged executables for HEAD's content and ``version``, with the files to upload.

    Args:
        project_dir: The project being released.
        version: The version the release tags.

    Returns:
        None when the project has no ``[tool.bmk.nuitka]`` table; else the manifest and the files
        to upload (every asset, then ``SHA256SUMS``).

    Raises:
        ReleaseAssetsError: Nothing is staged, it was built for other content or another version,
            or a file changed since it was built.
    """
    if not has_nuitka_table(project_dir):
        return None
    staging = release_staging_dir(project_dir)
    if staging is None:
        raise ReleaseAssetsError(f"{project_dir} is not in a git repository, so no executables are staged")
    try:
        staged = StagedRelease.model_validate_json((staging / MANIFEST).read_bytes())
    except (OSError, ValidationError):
        raise ReleaseAssetsError(
            f"no executables are staged in {staging}: make release builds them in its build_exe stage"
        ) from None
    tree = clean_tree(project_dir)
    if (staged.tree, staged.version) != (tree, version):
        raise ReleaseAssetsError(
            f"the staged executables were built for {staged.version} from tree {staged.tree[:12]}, "
            f"not for {version} from this commit's tree: run make release again to rebuild them"
        )
    files: list[Path] = []
    for asset in staged.assets:
        path = staging / asset.file
        if not path.is_file() or measure(path) != (asset.size, asset.sha256):
            raise ReleaseAssetsError(f"{path} changed or vanished since it was built: run make release again")
        files.append(path)
    files.append(staging / CHECKSUMS)
    return staged, files


def release_notes(tag: str, staged: StagedRelease | None) -> str:
    """The release entry's notes: the tag, then one line per executable.

    Example:
        >>> release_notes("v1.0.0", None)
        'Release v1.0.0'
    """
    if staged is None or not staged.assets:
        return f"Release {tag}"
    lines = "".join(f"- {asset.note}\n" for asset in staged.assets)
    return f"Release {tag}\n\nExecutables (check them against {CHECKSUMS}):\n\n{lines}"
