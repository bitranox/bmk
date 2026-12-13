"""``bmk build-exe``'s core: plan, build in the repository's state dir, print the manifest."""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pydantic_core
import pytest

from bmk.adapters.stagerunner.bounded import Bounded
from bmk.adapters.stagerunner.nuitka.command import BuildExeOptions, Machine, build_exe, describe_targets
from bmk.adapters.stagerunner.nuitka.result import BuildResult, measure
from bmk.domain.enums import ExeOS
from bmk.domain.errors import RefusalError

if TYPE_CHECKING:
    from collections.abc import Callable

    from bmk.domain.exe_target import ExeTarget

_PYPROJECT = """\
[project]
name = "mytool"
version = "1.2.3"
classifiers = ["Programming Language :: Python :: 3.15"]

[project.scripts]
mytool = "mytool.cli:main"
"""


def _git(repo: Path, *args: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


_TWO_EXECUTABLES = """\
[project]
name = "mytool"
version = "1.2.3"
classifiers = ["Programming Language :: Python :: 3.15"]

[project.scripts]
mytool = "mytool.cli:main"
mytoolw = "mytool.gui:main"

[tool.bmk.nuitka]
targets = ["linux-x86_64-manylinux"]
nuitka-args = ["--enable-plugin=tk-inter"]
executables = [
    { entry = "mytool" },
    { entry = "mytoolw", nuitka-args = ["--windows-console-mode=disable"] },
]
"""
_DATA = "--include-package-data=mytool"
_SHARED = "--enable-plugin=tk-inter"
_WINDOW = "--windows-console-mode=disable"


def _repo(root: Path, *, pyproject: str = _PYPROJECT) -> Path:
    (root / "src" / "mytool").mkdir(parents=True)
    (root / "src" / "mytool" / "cli.py").write_text("def main(): pass\n", encoding="utf-8")
    (root / "src" / "mytool" / "gui.py").write_text("def main(): pass\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")
    return root


class _FakeBuilder:
    def __init__(self, *, failing: tuple[str, ...] = ()) -> None:
        self.failing = failing
        self.source_dirs: list[Path] = []

    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        self.source_dirs.append(source_dir)
        if target.name in self.failing:
            return BuildResult(ok=False, problem="compiler exploded", tail=("cc: error",))
        out_dir.mkdir(parents=True, exist_ok=True)
        windows = target.os is ExeOS.WINDOWS
        binary = out_dir / (f"{name}.exe" if windows else name)
        binary.write_bytes(target.name.encode())
        size, sha256 = measure(binary)
        return BuildResult(ok=True, path=binary, glibc="" if windows else "2.28", size=size, sha256=sha256)


class _FakeDocker:
    """Stands in for ``docker run``: writes the binary the build script would and records what it was asked."""

    def __init__(self) -> None:
        self.builds: list[tuple[str, str, tuple[str, ...]]] = []
        self.containers: list[str] = []

    def __call__(self, argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]) -> Bounded:
        script = argv.index("sh")
        name, entry_point, args = argv[script + 3], argv[script + 4], tuple(argv[script + 6 :])
        self.builds.append((name, entry_point, args))
        self.containers.append(container)
        mounts = [argv[at + 1] for at, arg in enumerate(argv) if arg == "-v"]
        out_dir = Path(next(m for m in mounts if m.endswith(":/out")).removesuffix(":/out"))
        (out_dir / name).write_bytes(" ".join((name, *args)).encode())
        on_line(f"BMK_NUITKA_RESULT glibc=2.28 file={name}")
        return Bounded(rc=0, timed_out=False)


def _machine(project: Path, builder: _FakeBuilder) -> Machine:
    return Machine(docker=True, uv_binary=project / "uv", builder=builder)


_NO_WINDOWS: tuple[object, object] = ({}, {})


def _run(project: Path, options: BuildExeOptions, builder: _FakeBuilder) -> tuple[int, str]:
    out = io.StringIO()
    code = build_exe(project, options, sections=_NO_WINDOWS, out=out, machine=_machine(project, builder))
    return code, out.getvalue()


@pytest.mark.os_agnostic
def test_a_clean_tree_builds_into_dist_exe_and_prints_a_json_manifest(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj")
    builder = _FakeBuilder()

    code, printed = _run(project, BuildExeOptions(requested=("linux-x86_64-manylinux",)), builder)

    manifest = pydantic_core.from_json(printed)
    asset = project / "dist" / "exe" / "mytool-1.2.3-linux-x86_64-glibc2.28"
    assert code == 0
    assert (manifest["ok"], manifest["dirty"], manifest["version"], manifest["entry"]) == (
        True,
        False,
        "1.2.3",
        "mytool",
    )
    assert manifest["entries"] == ["mytool"]
    assert manifest["assets"] == [
        {
            "entry": "mytool",
            "target": "linux-x86_64-manylinux",
            "file": str(asset),
            "glibc": "2.28",
            "size": measure(asset)[0],
            "sha256": measure(asset)[1],
        }
    ]
    git_dir = project / ".git" / "bmk" / "nuitka"
    assert builder.source_dirs[0].parent.parent == git_dir
    assert [p.name for p in git_dir.iterdir()] == ["cache"]


@pytest.mark.os_agnostic
def test_an_uncommitted_change_marks_the_assets_dirty(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj")
    (project / "src" / "mytool" / "cli.py").write_text("def main(): return 1\n", encoding="utf-8")

    _, printed = _run(project, BuildExeOptions(requested=("linux-x86_64-manylinux",)), _FakeBuilder())

    manifest = pydantic_core.from_json(printed)
    assert manifest["dirty"] is True
    assert manifest["assets"][0]["file"].endswith("mytool-1.2.3+dirty-linux-x86_64-glibc2.28")


@pytest.mark.os_agnostic
def test_a_failed_target_exits_1_and_is_listed_with_its_log_tail(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj")

    code, printed = _run(
        project,
        BuildExeOptions(requested=("linux-x86_64-manylinux",)),
        _FakeBuilder(failing=("linux-x86_64-manylinux",)),
    )

    manifest = pydantic_core.from_json(printed)
    assert code == 1
    assert (manifest["ok"], manifest["assets"]) == (False, [])
    assert manifest["failed"] == [
        {"entry": "mytool", "target": "linux-x86_64-manylinux", "problem": "compiler exploded", "tail": ["cc: error"]}
    ]


@pytest.mark.os_agnostic
def test_human_output_is_one_line_per_asset_and_failure(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj")
    out_dir = tmp_path / "elsewhere"

    code, printed = _run(
        project,
        BuildExeOptions(requested=("linux-x86_64-manylinux", "linux-x86_64-debian"), out_dir=out_dir, human=True),
        _FakeBuilder(failing=("linux-x86_64-debian",)),
    )

    lines = printed.splitlines()
    assert code == 1
    assert len(lines) == 3
    assert lines[0].startswith("built   linux-x86_64-manylinux")
    assert str(out_dir / "mytool-1.2.3-linux-x86_64-glibc2.28") in lines[0]
    assert lines[1].startswith("FAILED  linux-x86_64-debian")
    assert lines[2] == "        | cc: error"


@pytest.mark.os_agnostic
def test_a_project_outside_git_is_refused(tmp_path: Path) -> None:
    project = tmp_path / "plain"
    project.mkdir()
    (project / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")

    with pytest.raises(RefusalError, match="not in one"):
        _run(project, BuildExeOptions(requested=("linux-x86_64-manylinux",)), _FakeBuilder())


@pytest.mark.os_agnostic
def test_a_windows_target_outside_the_share_is_refused_before_any_build(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj")
    builder = _FakeBuilder()
    (tmp_path / "pw").write_text("secret\n", encoding="utf-8")
    windows = {
        "host": "winbox",
        "user": "builder",
        "ssh_key": str(tmp_path / "key"),
        "share_unc": "\\\\files\\projects",
        "local_share_root": str(tmp_path / "share"),
        "password_file": str(tmp_path / "pw"),
    }

    with pytest.raises(RefusalError, match=r"Windows build cannot run: .* is not below windows.local_share_root"):
        build_exe(
            project,
            BuildExeOptions(requested=("linux-x86_64-manylinux", "windows-x86_64")),
            sections=({}, windows),
            out=io.StringIO(),
            machine=_machine(project, builder),
        )

    assert builder.source_dirs == []


@pytest.mark.os_agnostic
def test_the_target_list_says_what_builds_here(tmp_path: Path) -> None:
    text = describe_targets(({}, {}), Machine(docker=True, uv_binary=tmp_path / "uv"))

    rows = {line.split()[0]: line for line in text.splitlines()[1:]}
    assert "quay.io/pypa/manylinux_2_28_x86_64" in rows["linux-x86_64-manylinux"]
    assert rows["linux-x86_64-manylinux"].endswith(" yes")
    assert "python:3.15-slim-trixie" in rows["linux-x86_64-debian"]
    assert rows["windows-x86_64"].endswith("no: needs bmk's [windows] section")
    assert rows["<os>-aarch64[-<base>]"].endswith("not available yet")


@pytest.mark.os_agnostic
def test_a_machine_without_uv_refuses_linux_targets_before_building(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj")
    builder = _FakeBuilder()

    with pytest.raises(RefusalError, match="no build path on this machine for: linux-x86_64-manylinux"):
        build_exe(
            project,
            BuildExeOptions(requested=("linux-x86_64-manylinux",)),
            sections=_NO_WINDOWS,
            out=io.StringIO(),
            machine=Machine(docker=True, uv_binary=None, builder=builder),
        )

    assert builder.source_dirs == []


@pytest.mark.os_agnostic
def test_the_target_list_says_linux_needs_uv(tmp_path: Path) -> None:
    text = describe_targets(_NO_WINDOWS, Machine(docker=True, uv_binary=None))

    rows = {line.split()[0]: line for line in text.splitlines()[1:]}
    assert rows["linux-x86_64-debian"].endswith("no: needs docker and uv on PATH")


@pytest.mark.os_agnostic
def test_building_the_same_commit_again_compiles_nothing(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj")
    builder = _FakeBuilder()
    options = BuildExeOptions(requested=("linux-x86_64-manylinux",))

    first = pydantic_core.from_json(_run(project, options, builder)[1])
    (project / "dist").rename(tmp_path / "first-dist")
    code, printed = _run(project, options, builder)

    assert code == 0
    assert len(builder.source_dirs) == 1
    assert pydantic_core.from_json(printed)["assets"] == first["assets"]
    assert (project / "dist" / "exe" / "mytool-1.2.3-linux-x86_64-glibc2.28").read_bytes() == b"linux-x86_64-manylinux"


@pytest.mark.os_agnostic
def test_a_dirty_tree_is_compiled_every_time_and_never_cached(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj")
    (project / "src" / "mytool" / "cli.py").write_text("def main(): return 1\n", encoding="utf-8")
    builder = _FakeBuilder()
    options = BuildExeOptions(requested=("linux-x86_64-manylinux",))

    _run(project, options, builder)
    _run(project, options, builder)

    assert len(builder.source_dirs) == 2
    assert not (project / ".git" / "bmk" / "nuitka" / "cache").exists()


@pytest.mark.os_agnostic
def test_a_clean_build_prunes_the_cache_to_the_trees_used_last(tmp_path: Path) -> None:
    """The planted names have no dash, so each is a tree of its own beside the run's tree."""
    project = _repo(tmp_path / "proj")
    cache = project / ".git" / "bmk" / "nuitka" / "cache"
    for age, name in enumerate(["e0", "e1", "e2", "e3", "e4"]):
        (cache / name).mkdir(parents=True)
        os.utime(cache / name, (1_000_000 + age, 1_000_000 + age))

    _run(project, BuildExeOptions(requested=("linux-x86_64-manylinux",)), _FakeBuilder())

    kept = {p.name for p in cache.iterdir()}
    assert len(kept) == 4
    assert {"e2", "e3", "e4"} <= kept
    assert kept.isdisjoint({"e0", "e1"})


@pytest.mark.os_agnostic
def test_each_executable_is_built_with_its_own_arguments_and_cached_apart(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj", pyproject=_TWO_EXECUTABLES)
    docker = _FakeDocker()
    machine = Machine(docker=True, uv_binary=project / "uv", docker_runner=docker)
    dist = project / "dist" / "exe"

    for run in range(2):
        out = io.StringIO()
        code = build_exe(project, BuildExeOptions(), sections=_NO_WINDOWS, out=out, machine=machine)
        manifest = pydantic_core.from_json(out.getvalue())
        console = (dist / "mytool-1.2.3-linux-x86_64-glibc2.28").read_bytes()
        window = (dist / "mytoolw-1.2.3-linux-x86_64-glibc2.28").read_bytes()
        (project / "dist").rename(tmp_path / f"dist{run}")

        assert code == 0
        assert (manifest["entry"], manifest["entries"]) == ("mytool", ["mytool", "mytoolw"])
        assert [(a["entry"], Path(a["file"]).name) for a in manifest["assets"]] == [
            ("mytool", "mytool-1.2.3-linux-x86_64-glibc2.28"),
            ("mytoolw", "mytoolw-1.2.3-linux-x86_64-glibc2.28"),
        ]
        assert console == f"mytool {_DATA} {_SHARED}".encode()
        assert window == f"mytoolw {_DATA} {_SHARED} {_WINDOW}".encode()

    assert docker.builds == [
        ("mytool", "mytool.cli:main", (_DATA, _SHARED)),
        ("mytoolw", "mytool.gui:main", (_DATA, _SHARED, _WINDOW)),
    ]
    assert len(list((project / ".git" / "bmk" / "nuitka" / "cache").iterdir())) == 2


@pytest.mark.os_agnostic
def test_each_executable_of_a_target_builds_in_a_container_of_its_own(tmp_path: Path) -> None:
    """The container name is the builder's id; one shared by two executables makes docker refuse the second."""
    project = _repo(tmp_path / "proj", pyproject=_TWO_EXECUTABLES)
    docker = _FakeDocker()
    machine = Machine(docker=True, uv_binary=project / "uv", docker_runner=docker)

    code = build_exe(project, BuildExeOptions(), sections=_NO_WINDOWS, out=io.StringIO(), machine=machine)

    assert code == 0
    assert [name for name, _, _ in docker.builds] == ["mytool", "mytoolw"]
    assert len(set(docker.containers)) == 2
    assert all(container.startswith("bmk-nuitka-") for container in docker.containers)


@pytest.mark.os_agnostic
def test_the_entry_option_builds_one_listed_executable_with_its_own_arguments(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj", pyproject=_TWO_EXECUTABLES)
    docker = _FakeDocker()
    machine = Machine(docker=True, uv_binary=project / "uv", docker_runner=docker)
    out = io.StringIO()

    code = build_exe(project, BuildExeOptions(entry="mytoolw"), sections=_NO_WINDOWS, out=out, machine=machine)

    manifest = pydantic_core.from_json(out.getvalue())
    assert code == 0
    assert (manifest["entry"], manifest["entries"]) == ("mytoolw", ["mytoolw"])
    assert [(a["entry"], Path(a["file"]).name) for a in manifest["assets"]] == [
        ("mytoolw", "mytoolw-1.2.3-linux-x86_64-glibc2.28")
    ]
    assert docker.builds == [("mytoolw", "mytool.gui:main", (_DATA, _SHARED, _WINDOW))]
    assert len(list((project / ".git" / "bmk" / "nuitka" / "cache").iterdir())) == 1


@pytest.mark.os_agnostic
def test_a_failure_names_its_executable_when_the_run_builds_several(tmp_path: Path) -> None:
    project = _repo(tmp_path / "proj", pyproject=_TWO_EXECUTABLES)
    requested = ("linux-x86_64-manylinux", "linux-x86_64-debian")
    failing = _FakeBuilder(failing=("linux-x86_64-debian",))

    code, printed = _run(project, BuildExeOptions(requested=requested, human=True), failing)
    _, manifest = _run(project, BuildExeOptions(requested=requested), failing)

    lines = printed.splitlines()
    assert code == 1
    assert [line.split()[1] for line in lines[:2]] == ["linux-x86_64-manylinux", "linux-x86_64-manylinux"]
    assert [Path(line.split()[2]).name for line in lines[:2]] == [
        "mytool-1.2.3-linux-x86_64-glibc2.28",
        "mytoolw-1.2.3-linux-x86_64-glibc2.28",
    ]
    assert lines[2:] == [
        f"FAILED  {'mytool linux-x86_64-debian':<32} compiler exploded",
        "        | cc: error",
        f"FAILED  {'mytoolw linux-x86_64-debian':<32} compiler exploded",
        "        | cc: error",
    ]
    assert [(f["entry"], f["target"]) for f in pydantic_core.from_json(manifest)["failed"]] == [
        ("mytool", "linux-x86_64-debian"),
        ("mytoolw", "linux-x86_64-debian"),
    ]


@pytest.mark.os_agnostic
def test_a_script_name_that_is_a_path_outside_the_project_is_refused_before_any_file_is_touched(
    tmp_path: Path,
) -> None:
    """The production builder joins the name onto the output directory and clears that path first.

    The second executable has its own Nuitka argument so its build cannot come from the first's
    cache entry and skip the production builder this test is about.
    """
    victim = tmp_path / "outside" / "victim.txt"
    victim.parent.mkdir()
    victim.write_bytes(b"keep me")
    pyproject = _PYPROJECT + (
        f"'{victim}' = \"mytool.cli:main\"\n\n"
        "[tool.bmk.nuitka]\n"
        'targets = ["linux-x86_64-manylinux"]\n'
        f'executables = [{{ entry = "mytool" }}, {{ entry = \'{victim}\', nuitka-args = ["--lto=no"] }}]\n'
    )
    project = _repo(tmp_path / "proj", pyproject=pyproject)
    docker = _FakeDocker()
    machine = Machine(docker=True, uv_binary=project / "uv", docker_runner=docker)

    with pytest.raises(RefusalError, match="is not a plain file name"):
        build_exe(project, BuildExeOptions(), sections=_NO_WINDOWS, out=io.StringIO(), machine=machine)

    assert victim.read_bytes() == b"keep me"
    assert docker.builds == []


_ONE_ENTRY_POINT_TWICE = """\
[project]
name = "mytool"
version = "1.2.3"
classifiers = ["Programming Language :: Python :: 3.15"]

[project.scripts]
mytool = "mytool.cli:main"
mytoolw = "mytool.cli:main"

[tool.bmk.nuitka]
targets = ["linux-x86_64-manylinux"]
executables = [{ entry = "mytool" }, { entry = "mytoolw" }]
"""


@pytest.mark.os_agnostic
def test_two_executables_of_one_entry_point_are_built_and_cached_apart(tmp_path: Path) -> None:
    """Nuitka writes the output file name into the binary, so one cache entry cannot serve both."""
    project = _repo(tmp_path / "proj", pyproject=_ONE_ENTRY_POINT_TWICE)
    docker = _FakeDocker()
    machine = Machine(docker=True, uv_binary=project / "uv", docker_runner=docker)

    code = build_exe(project, BuildExeOptions(), sections=_NO_WINDOWS, out=io.StringIO(), machine=machine)

    dist = project / "dist" / "exe"
    assert code == 0
    assert [name for name, _, _ in docker.builds] == ["mytool", "mytoolw"]
    assert (dist / "mytoolw-1.2.3-linux-x86_64-glibc2.28").read_bytes() == f"mytoolw {_DATA}".encode()
    assert len(list((project / ".git" / "bmk" / "nuitka" / "cache").iterdir())) == 2


_FIVE_EXECUTABLES = (
    '[project]\nname = "mytool"\nversion = "1.2.3"\n'
    'classifiers = ["Programming Language :: Python :: 3.15"]\n\n[project.scripts]\n'
    + "".join(f'tool{n} = "mytool.cli:main"\n' for n in range(5))
    + '\n[tool.bmk.nuitka]\ntargets = ["linux-x86_64-manylinux"]\nexecutables = ['
    + ", ".join(f'{{ entry = "tool{n}" }}' for n in range(5))
    + "]\n"
)


@pytest.mark.os_agnostic
def test_building_the_same_commit_of_five_executables_again_compiles_nothing(tmp_path: Path) -> None:
    """Pruning after the first run must not drop an entry that run just filled."""
    project = _repo(tmp_path / "proj", pyproject=_FIVE_EXECUTABLES)
    docker = _FakeDocker()
    machine = Machine(docker=True, uv_binary=project / "uv", docker_runner=docker)

    first = build_exe(project, BuildExeOptions(), sections=_NO_WINDOWS, out=io.StringIO(), machine=machine)
    built_first = len(docker.builds)
    second = build_exe(project, BuildExeOptions(), sections=_NO_WINDOWS, out=io.StringIO(), machine=machine)

    assert (first, second) == (0, 0)
    assert built_first == 5
    assert docker.builds[built_first:] == []
