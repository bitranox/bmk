"""The source a build sees: the project's own files, as git counts them, copied one at a time."""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.helpers._project_files import iter_project_files
from bmk.adapters.stagerunner.nuitka.source import stage_source

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

# A name git would quote without -z; built from its code point so this file stays ASCII.
_NON_ASCII = chr(0xFC) + "berall.txt"


def _git(repo: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


def _repo(root: Path) -> Path:
    root.mkdir()
    _git(root, "init", "-q")
    (root / ".gitignore").write_text(".venv/\ndist/\n*.log\n", encoding="utf-8")
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "cli.py").write_text("print('hi')\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'pkg'\n", encoding="utf-8")
    (root / "gone.txt").write_text("tracked, then deleted\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")
    (root / "gone.txt").unlink()
    (root / "new_untracked.py").write_text("x = 1\n", encoding="utf-8")
    (root / _NON_ASCII).write_text("non-ascii name\n", encoding="utf-8")
    (root / ".venv" / "lib").mkdir(parents=True)
    (root / ".venv" / "lib" / "big.so").write_bytes(b"\0" * 10)
    (root / "dist").mkdir()
    (root / "dist" / "old.whl").write_bytes(b"PK")
    (root / "build.log").write_text("log\n", encoding="utf-8")
    nested = root / "vendor" / "other"
    nested.mkdir(parents=True)
    _git(nested, "init", "-q")
    (nested / "foreign.py").write_text("y = 2\n", encoding="utf-8")
    return root


_EXPECTED = {".gitignore", "src/pkg/cli.py", "pyproject.toml", "new_untracked.py", _NON_ASCII}


def _relative(root: Path, paths: Iterable[Path]) -> set[str]:
    return {path.relative_to(root).as_posix() for path in paths}


@pytest.mark.os_agnostic
def test_a_git_project_lists_tracked_and_untracked_unignored_files(tmp_path: Path) -> None:
    root = _repo(tmp_path / "proj")

    assert _relative(root, iter_project_files(root)) == _EXPECTED


@pytest.mark.os_agnostic
def test_an_inherited_git_dir_does_not_redirect_the_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path / "proj")
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    # Read through the other repository, git would answer differently: its index does not track
    # this project's files and its exclude file hides one of them.
    (other / ".git" / "info").mkdir(exist_ok=True)
    (other / ".git" / "info" / "exclude").write_text("pyproject.toml\n", encoding="utf-8")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))

    assert _relative(root, iter_project_files(root)) == _EXPECTED


@pytest.mark.os_agnostic
def test_a_directory_outside_git_is_walked_without_venvs(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("", encoding="utf-8")
    (root / ".venv-win" / "Lib").mkdir(parents=True)
    (root / ".venv-win" / "Lib" / "x.py").write_text("", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "m.js").write_text("", encoding="utf-8")

    assert _relative(root, iter_project_files(root)) == {"src/a.py"}


@pytest.mark.os_agnostic
def test_a_directory_inside_a_git_dir_is_walked_without_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Inside a .git directory git answers "false" with exit 0: there is no work tree to list,
    # and git did not fail, so nothing is worth a warning.
    repo = _repo(tmp_path / "proj")
    root = repo / ".git" / "bmk" / "work"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("", encoding="utf-8")

    listed = _relative(root, iter_project_files(root))

    assert (listed, capsys.readouterr().err) == ({"src/a.py"}, "")


@pytest.mark.os_agnostic
def test_the_listing_is_lazy(tmp_path: Path) -> None:
    root = _repo(tmp_path / "proj")

    listing = iter_project_files(root)

    assert iter(listing) is listing
    assert next(listing).is_file()


@pytest.mark.os_agnostic
def test_staging_copies_exactly_the_project_files_with_their_content(tmp_path: Path) -> None:
    root = _repo(tmp_path / "proj")
    dest = tmp_path / "stage"

    count = stage_source(root, dest)

    copied = {path.relative_to(dest).as_posix() for path in dest.rglob("*") if path.is_file()}
    assert copied == _EXPECTED
    assert count == len(_EXPECTED)
    assert (dest / "src" / "pkg" / "cli.py").read_text(encoding="utf-8") == "print('hi')\n"


@pytest.mark.os_agnostic
def test_staging_refuses_a_destination_that_already_holds_files(tmp_path: Path) -> None:
    root = _repo(tmp_path / "proj")
    dest = tmp_path / "stage"
    dest.mkdir()
    (dest / "leftover.py").write_text("", encoding="utf-8")

    with pytest.raises(FileExistsError, match="not empty"):
        stage_source(root, dest)
