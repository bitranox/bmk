"""The build cache: a clean tree's binary reused whole, or built afresh."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.nuitka.cache import CachedBuilder, cache_key, prune_cache
from bmk.adapters.stagerunner.nuitka.result import BuildResult, measure
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.domain.exe_target import ExeTarget

if TYPE_CHECKING:
    from pathlib import Path

_TARGET = ExeTarget.parse("linux-x86_64-manylinux")


class _Compiler:
    """Writes ``<out>/<name>`` holding the call count; when told to fail, writes it and fails anyway,
    as a build whose smoke test fails does."""

    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.calls = 0

    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        del target, source_dir
        self.calls += 1
        out_dir.mkdir(parents=True, exist_ok=True)
        binary = out_dir / name
        binary.write_bytes(f"build {self.calls}".encode())
        if not self.ok:
            return BuildResult(ok=False, path=binary, problem="smoke test failed")
        size, sha256 = measure(binary)
        return BuildResult(ok=True, path=binary, glibc="2.28", size=size, sha256=sha256)


def _build(builder: CachedBuilder, out_dir: Path) -> BuildResult:
    return builder(_TARGET, source_dir=out_dir.parent / "src", out_dir=out_dir, name="tool")


@pytest.mark.os_agnostic
def test_a_cached_build_is_copied_out_with_its_facts(tmp_path: Path) -> None:
    compiler = _Compiler()
    builder = CachedBuilder(compiler, entry_dir=tmp_path / "cache" / "k")
    fresh = _build(builder, tmp_path / "out1")

    reused = _build(builder, tmp_path / "out2")

    assert compiler.calls == 1
    assert reused == BuildResult(
        ok=True, path=tmp_path / "out2" / "tool", glibc="2.28", size=fresh.size, sha256=fresh.sha256
    )
    assert (tmp_path / "out2" / "tool").read_bytes() == b"build 1"


@pytest.mark.os_agnostic
def test_a_cached_binary_that_changed_is_built_again(tmp_path: Path) -> None:
    compiler = _Compiler()
    builder = CachedBuilder(compiler, entry_dir=tmp_path / "cache" / "k")
    _build(builder, tmp_path / "out1")
    (tmp_path / "cache" / "k" / _TARGET.name / "tool").write_bytes(b"tampered")

    result = _build(builder, tmp_path / "out2")

    assert compiler.calls == 2
    assert (tmp_path / "out2" / "tool").read_bytes() == b"build 2"
    assert result.sha256 == measure(tmp_path / "out2" / "tool")[1]


@pytest.mark.os_agnostic
def test_an_entry_without_its_facts_is_a_miss(tmp_path: Path) -> None:
    compiler = _Compiler()
    builder = CachedBuilder(compiler, entry_dir=tmp_path / "cache" / "k")
    _build(builder, tmp_path / "out1")
    (tmp_path / "cache" / "k" / _TARGET.name / "facts.json").unlink()

    _build(builder, tmp_path / "out2")

    assert compiler.calls == 2


@pytest.mark.os_agnostic
def test_facts_naming_a_path_are_a_miss_and_nothing_is_written_outside(tmp_path: Path) -> None:
    compiler = _Compiler()
    builder = CachedBuilder(compiler, entry_dir=tmp_path / "cache" / "k")
    _build(builder, tmp_path / "out1")
    slot = tmp_path / "cache" / "k" / _TARGET.name
    # A file the escaping name resolves to, whole, so only the name check stops the restore.
    (slot.parent / "escape").write_bytes((slot / "tool").read_bytes())
    facts = slot / "facts.json"
    facts.write_text(facts.read_text(encoding="utf-8").replace('"file":"tool"', '"file":"../escape"'), encoding="utf-8")
    assert '"../escape"' in facts.read_text(encoding="utf-8")

    _build(builder, tmp_path / "out2")

    assert compiler.calls == 2
    assert not (tmp_path / "escape").exists()


@pytest.mark.os_agnostic
def test_a_failed_build_is_not_cached(tmp_path: Path) -> None:
    compiler = _Compiler(ok=False)
    builder = CachedBuilder(compiler, entry_dir=tmp_path / "cache" / "k")

    assert _build(builder, tmp_path / "out1").ok is False
    _build(builder, tmp_path / "out2")

    assert compiler.calls == 2
    assert not (tmp_path / "cache").exists()


@pytest.mark.os_agnostic
def test_every_setting_that_shapes_a_binary_changes_the_key() -> None:
    base = NuitkaSettings()
    key = cache_key("a" * 40, settings=base, entry="tool", entry_point="m:f", nuitka_args=())
    variants = [
        cache_key("b" * 40, settings=base, entry="tool", entry_point="m:f", nuitka_args=()),
        cache_key(
            "a" * 40,
            settings=base.model_copy(update={"python": "3.16"}),
            entry="tool",
            entry_point="m:f",
            nuitka_args=(),
        ),
        cache_key(
            "a" * 40,
            settings=base.model_copy(update={"nuitka": "==4.5"}),
            entry="tool",
            entry_point="m:f",
            nuitka_args=(),
        ),
        cache_key(
            "a" * 40,
            settings=base.model_copy(update={"manylinux_image": "x/y"}),
            entry="tool",
            entry_point="m:f",
            nuitka_args=(),
        ),
        cache_key(
            "a" * 40,
            settings=base.model_copy(update={"debian_newest": "forky"}),
            entry="tool",
            entry_point="m:f",
            nuitka_args=(),
        ),
        cache_key("a" * 40, settings=base, entry="toolw", entry_point="m:f", nuitka_args=()),
        cache_key("a" * 40, settings=base, entry="tool", entry_point="m:g", nuitka_args=()),
        cache_key("a" * 40, settings=base, entry="tool", entry_point="m:f", nuitka_args=("--lto=yes",)),
    ]

    assert len({key, *variants}) == 1 + len(variants)
    assert cache_key("a" * 40, settings=base, entry="tool", entry_point="m:f", nuitka_args=()) == key


@pytest.mark.os_agnostic
def test_pruning_keeps_the_four_trees_used_last(tmp_path: Path) -> None:
    """A key's tree is the text before its first dash; these names have none, so each is a tree."""
    root = tmp_path / "cache"
    for age, name in enumerate(["e0", "e1", "e2", "e3", "e4", "e5"]):
        entry = root / name
        entry.mkdir(parents=True)
        os.utime(entry, (1_000_000 + age, 1_000_000 + age))

    prune_cache(root)

    assert sorted(p.name for p in root.iterdir()) == ["e2", "e3", "e4", "e5"]


@pytest.mark.os_agnostic
def test_a_hit_counts_as_use_for_pruning(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    builder = CachedBuilder(_Compiler(), entry_dir=root / "old")
    _build(builder, tmp_path / "out1")
    os.utime(root / "old", (1_000_000, 1_000_000))
    for age, name in enumerate(["n0", "n1", "n2", "n3"]):
        (root / name).mkdir()
        os.utime(root / name, (2_000_000 + age, 2_000_000 + age))

    _build(builder, tmp_path / "out2")
    prune_cache(root)

    assert (root / "old").is_dir()
    assert not (root / "n0").exists()


@pytest.mark.os_agnostic
def test_pruning_keeps_the_trees_used_last_with_every_executable_s_entry(tmp_path: Path) -> None:
    """A tree has one entry per executable and settings; a kept tree keeps all of them."""
    root = tmp_path / "cache"
    for age, tree in enumerate(["t0", "t1", "t2", "t3", "t4"]):
        for executable in ("e0", "e1"):
            entry = root / f"{tree * 6}-{executable}"
            entry.mkdir(parents=True)
            stamp = 1_000_000 + 10 * age + (executable == "e1")
            os.utime(entry, (stamp, stamp))

    prune_cache(root)

    kept = sorted(p.name for p in root.iterdir())
    assert kept == [f"{tree * 6}-{executable}" for tree in ("t1", "t2", "t3", "t4") for executable in ("e0", "e1")]


@pytest.mark.os_agnostic
def test_pruning_never_deletes_the_tree_the_run_used(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    current = "c" * 40
    for age, name in enumerate([f"{current[:12]}-e0", "t1-e0", "t2-e0", "t3-e0", "t4-e0"]):
        (root / name).mkdir(parents=True)
        os.utime(root / name, (1_000_000 + age, 1_000_000 + age))

    prune_cache(root, current_tree=current)

    assert sorted(p.name for p in root.iterdir()) == ["cccccccccccc-e0", "t2-e0", "t3-e0", "t4-e0"]
