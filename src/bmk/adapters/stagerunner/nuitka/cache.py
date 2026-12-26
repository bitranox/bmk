"""A clean tree's executables, kept so a build of the same content is not compiled twice.

A release builds every target before it pushes; when the release stops after the builds (a
refused push, a failed upload) and runs again on the same commit, the builds come from here.
Only a clean tree is cached: its tree hash names the content exactly, while a dirty tree's
content has no name. The key also covers every setting that shapes a binary (the build Python,
the Nuitka specifier, the base images, the executable's name, its entry point, the extra Nuitka
arguments, a folder instead of one file), so changing one of them builds afresh. The name is in
the key because each build is given it as the output file name, which Nuitka writes into a Windows
executable's version resources when a version-info flag is given, so two executables of one entry
point are two different binaries.

Layout: ``<cache root>/<tree hash prefix>-<settings digest>/<target>/`` holds the binary, or the
archive of a folder build, and its ``facts.json``, written last, so an entry a crash cut short has
no facts and reads as a miss. A hit is measured again and used only when its size and SHA-256
still match the facts. A tree has one entry per executable and per value of bmk's ``[nuitka]``
settings, so changing a setting adds entries beside the old ones; pruning keeps every entry of the trees used last, so a re-run
of the same commit finds every executable it built. Commits with the same tree share its entries,
and a hit counts as use.

Contents:
    * :class:`CachedBuilder` - a :class:`~.run.TargetBuilder` that reuses a cached binary.
    * :func:`cache_key` - the entry name for a tree and the settings.
    * :func:`prune_cache` - keep the trees used last, every entry of each, and delete the rest.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated

import pydantic_core
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .result import BuildResult, measure

if TYPE_CHECKING:
    from pathlib import Path

    from bmk.domain.exe_target import ExeTarget

    from .run import TargetBuilder
    from .settings import NuitkaSettings

__all__ = ["CachedBuilder", "cache_key", "prune_cache"]

_FACTS = "facts.json"
#: How many trees the cache keeps, each with every entry it holds (one per executable and settings).
_KEEP = 4
#: How much of the tree hash starts a key, and so names the tree an entry belongs to.
_TREE_PREFIX = 12


class _Facts(BaseModel):
    """What ``facts.json`` records about one cached binary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: A plain file name in the slot: never a path, so the restore cannot write outside ``out_dir``.
    file: Annotated[str, Field(pattern=r"^[A-Za-z0-9_+-][A-Za-z0-9._+-]{0,199}$")]
    glibc: str
    size: int
    sha256: str


def cache_key(
    tree: str, *, settings: NuitkaSettings, entry: str, entry_point: str, nuitka_args: tuple[str, ...], folder: str = ""
) -> str:
    """The cache entry name for one executable of a clean tree built with these settings.

    Args:
        tree: The tree hash of the clean working tree.
        settings: bmk's ``[nuitka]`` section.
        entry: The executable's name, the console script it runs.
        entry_point: The ``module:function`` the executable runs.
        nuitka_args: The executable's extra Nuitka arguments.
        folder: The folder inside the executable's archive; empty for a onefile build.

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
    shaping: dict[str, str | list[str]] = {
        "tree": tree,
        "python": settings.python,
        "nuitka": settings.nuitka,
        "manylinux_image": settings.manylinux_image,
        "debian_newest": settings.debian_newest,
        "entry": entry,
        "entry_point": entry_point,
        "nuitka_args": list(nuitka_args),
    }
    if folder:  # absent, not empty: a onefile build keeps the key it had before folders existed
        shaping["folder"] = folder
    # Keys sorted, compact separators: the key must stay byte-stable across releases, or every
    # cached binary is rebuilt once.
    digest = hashlib.sha256(pydantic_core.to_json(dict(sorted(shaping.items())))).hexdigest()
    return f"{tree[:_TREE_PREFIX]}-{digest[:16]}"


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


def prune_cache(cache_root: Path, *, current_tree: str = "", keep: int = _KEEP) -> None:
    """Keep the ``keep`` trees used last, each with every entry it has, and delete the others.

    An entry belongs to the tree its key starts with (the text before the first ``-``). A tree
    counts as used when its most recently used entry was; ``current_tree``'s entries are the
    ones the run just used and always stay, whatever their timestamps say.

    Args:
        cache_root: The directory holding the entries; absent is fine.
        current_tree: The tree hash of the clean tree the run built, whose entries always stay;
            empty protects none.
        keep: How many trees stay, the current one included.

    Example:
        >>> import os, tempfile
        >>> from pathlib import Path
        >>> root = Path(tempfile.mkdtemp())
        >>> for age, key in enumerate(["a-1", "a-2", "b-1", "c-1"]):
        ...     (root / key).mkdir()
        ...     os.utime(root / key, (1_000 + age, 1_000 + age))
        >>> prune_cache(root, keep=2)
        >>> sorted(p.name for p in root.iterdir())
        ['b-1', 'c-1']
        >>> prune_cache(root, current_tree="b", keep=1)
        >>> sorted(p.name for p in root.iterdir())
        ['b-1']
        >>> shutil.rmtree(root)
    """
    if not cache_root.is_dir():
        return
    trees: dict[str, list[Path]] = {}
    for entry in (p for p in cache_root.iterdir() if p.is_dir()):
        trees.setdefault(entry.name.partition("-")[0], []).append(entry)
    current = current_tree[:_TREE_PREFIX]
    newest_first = sorted(
        trees,
        key=lambda tree: (bool(current) and tree == current, max(entry.stat().st_mtime for entry in trees[tree])),
        reverse=True,
    )
    for stale in newest_first[keep:]:
        for entry in trees[stale]:
            shutil.rmtree(entry, ignore_errors=True)
