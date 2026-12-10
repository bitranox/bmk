"""A clean tree's executables, kept so a build of the same content is not compiled twice.

A release builds every target before it pushes; when the release stops after the builds (a
refused push, a failed upload) and runs again on the same commit, the builds come from here.
Only a clean tree is cached: its tree hash names the content exactly, while a dirty tree's
content has no name. The key also covers every setting that shapes a binary (the build Python,
the Nuitka specifier, the base images, the executable's name, its entry point, the extra Nuitka
arguments), so changing one of them builds afresh. The name is in the key because Nuitka writes
the output file name into the binary (a Windows executable's version resources), so two
executables of one entry point are two different binaries.

Layout: ``<cache root>/<tree hash prefix>-<settings digest>/<target>/`` holds the binary and its
``facts.json``, written last, so an entry a crash cut short has no facts and reads as a miss. A
hit is measured again and used only when its size and SHA-256 still match the facts.

Contents:
    * :class:`CachedBuilder` - a :class:`~.run.TargetBuilder` that reuses a cached binary.
    * :func:`cache_key` - the entry name for a tree and the settings.
    * :func:`prune_cache` - keep the newest entries, delete the rest.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated

import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .result import BuildResult, measure

if TYPE_CHECKING:
    from pathlib import Path

    from bmk.domain.exe_target import ExeTarget

    from .run import TargetBuilder
    from .settings import NuitkaSettings

__all__ = ["CachedBuilder", "cache_key", "prune_cache"]

_FACTS = "facts.json"
_KEEP = 4


class _Facts(BaseModel):
    """What ``facts.json`` records about one cached binary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: A plain file name in the slot: never a path, so the restore cannot write outside ``out_dir``.
    file: Annotated[str, Field(pattern=r"^[A-Za-z0-9_+-][A-Za-z0-9._+-]{0,199}$")]
    glibc: str
    size: int
    sha256: str


def cache_key(
    tree: str, *, settings: NuitkaSettings, entry: str, entry_point: str, nuitka_args: tuple[str, ...]
) -> str:
    """The cache entry name for one executable of a clean tree built with these settings.

    Args:
        tree: The tree hash of the clean working tree.
        settings: bmk's ``[nuitka]`` section.
        entry: The executable's name, the console script it runs.
        entry_point: The ``module:function`` the executable runs.
        nuitka_args: The executable's extra Nuitka arguments.

    Returns:
        ``<first 12 characters of the tree hash>-<16 hex digits over the settings>``.

    Example:
        >>> from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
        >>> key = cache_key("a" * 40, settings=NuitkaSettings(), entry="tool", entry_point="m:f", nuitka_args=())
        >>> key.startswith("aaaaaaaaaaaa-"), len(key)
        (True, 29)
        >>> key == cache_key("a" * 40, settings=NuitkaSettings(), entry="toolw", entry_point="m:f", nuitka_args=())
        False
    """
    shaping = {
        "tree": tree,
        "python": settings.python,
        "nuitka": settings.nuitka,
        "manylinux_image": settings.manylinux_image,
        "debian_newest": settings.debian_newest,
        "entry": entry,
        "entry_point": entry_point,
        "nuitka_args": list(nuitka_args),
    }
    digest = hashlib.sha256(orjson.dumps(shaping, option=orjson.OPT_SORT_KEYS)).hexdigest()
    return f"{tree[:12]}-{digest[:16]}"


@dataclass(frozen=True)
class CachedBuilder:
    """Reuses a cached binary for a target, else builds it and caches a successful build.

    Attributes:
        inner: The builder that compiles a target the cache does not hold.
        entry_dir: This tree's and these settings' cache entry.
    """

    inner: TargetBuilder
    entry_dir: Path

    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        """A cached build of ``target`` copied into ``out_dir``, or a fresh one."""
        slot = self.entry_dir / target.name
        hit = _load(slot)
        if hit is not None:
            os.utime(self.entry_dir)
            return _restore(slot, hit, out_dir=out_dir)
        result = self.inner(target, source_dir=source_dir, out_dir=out_dir, name=name)
        if result.ok and result.path is not None:
            _store(slot, result, result.path)
        return result


def _load(slot: Path) -> _Facts | None:
    """The facts of a cached binary that is whole, or None to build afresh."""
    try:
        facts = _Facts.model_validate_json((slot / _FACTS).read_bytes())
        binary = slot / facts.file
        if measure(binary) != (facts.size, facts.sha256):
            return None
    except (OSError, ValidationError):
        return None
    return facts


def _restore(slot: Path, facts: _Facts, *, out_dir: Path) -> BuildResult:
    """Copy the cached binary into ``out_dir``, where the run expects a fresh build."""
    out_dir.mkdir(parents=True, exist_ok=True)
    binary = out_dir / facts.file
    shutil.copy2(slot / facts.file, binary)
    return BuildResult(ok=True, path=binary, glibc=facts.glibc, size=facts.size, sha256=facts.sha256)


def _store(slot: Path, result: BuildResult, binary: Path) -> None:
    """Cache a successful build; the facts go last, so a cut-short entry is a miss."""
    if slot.exists():
        shutil.rmtree(slot)
    slot.mkdir(parents=True)
    shutil.copy2(binary, slot / binary.name)
    facts = _Facts(file=binary.name, glibc=result.glibc, size=result.size, sha256=result.sha256)
    pending = slot / f"{_FACTS}.tmp"
    pending.write_bytes(facts.model_dump_json().encode("utf-8"))
    pending.replace(slot / _FACTS)


def prune_cache(cache_root: Path, *, keep: int = _KEEP) -> None:
    """Keep the ``keep`` entries used last (by mtime) and delete the others.

    Args:
        cache_root: The directory holding the entries; absent is fine.
        keep: How many entries stay.
    """
    if not cache_root.is_dir():
        return
    entries = sorted((p for p in cache_root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in entries[keep:]:
        shutil.rmtree(stale, ignore_errors=True)
