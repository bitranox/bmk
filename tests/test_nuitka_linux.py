"""The Linux build of an executable: which image, which interpreter, the docker run, the verdict."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.bounded import Bounded
from bmk.adapters.stagerunner.nuitka.linux import (
    BUILD_SCRIPT,
    LinuxBuildRequest,
    build_linux,
    docker_argv,
    image_for,
    interpreter_for,
    parse_result,
)
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.adapters.stagerunner.windows.ssh_runner import AGENT_SCRIPT
from bmk.domain.exe_target import ExeTarget

if TYPE_CHECKING:
    from collections.abc import Callable

_SETTINGS = NuitkaSettings()


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("target", "image"),
    [
        ("linux-x86_64-manylinux", "quay.io/pypa/manylinux_2_28_x86_64"),
        ("linux-x86_64-manylinux_2_34", "quay.io/pypa/manylinux_2_34_x86_64"),
        ("linux-x86_64-debian", "python:3.15-slim-trixie"),
        ("linux-x86_64-debian-bookworm", "python:3.15-slim-bookworm"),
    ],
)
def test_each_base_resolves_to_its_image(target: str, image: str) -> None:
    assert image_for(ExeTarget.parse(target), _SETTINGS) == image


@pytest.mark.os_agnostic
def test_the_configured_images_are_used() -> None:
    settings = NuitkaSettings(python="3.16", debian_newest="forky", manylinux_image="example.org/mine:1")

    assert image_for(ExeTarget.parse("linux-x86_64-debian"), settings) == "python:3.16-slim-forky"
    assert image_for(ExeTarget.parse("linux-x86_64-manylinux"), settings) == "example.org/mine:1"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("target", "python", "interpreter"),
    [
        ("linux-x86_64-manylinux", "3.15", "/opt/python/cp315-cp315/bin/python3.15"),
        ("linux-x86_64-manylinux_2_34", "3.16", "/opt/python/cp316-cp316/bin/python3.16"),
        ("linux-x86_64-debian", "3.15", "/usr/local/bin/python3.15"),
    ],
)
def test_each_base_has_its_interpreter_path(target: str, python: str, interpreter: str) -> None:
    assert interpreter_for(ExeTarget.parse(target), NuitkaSettings(python=python)) == interpreter


@pytest.mark.os_agnostic
@pytest.mark.parametrize("target", ["windows-x86_64", "linux-aarch64-debian", "linux-aarch64-manylinux"])
def test_a_target_without_a_linux_x86_64_build_path_is_refused(target: str) -> None:
    with pytest.raises(ValueError, match=f"no Linux build path for {target!r}"):
        image_for(ExeTarget.parse(target), _SETTINGS)
    with pytest.raises(ValueError, match="no Linux build path"):
        interpreter_for(ExeTarget.parse(target), _SETTINGS)


def _request(tmp_path: Path, *, target: str = "linux-x86_64-manylinux", owner: str = "") -> LinuxBuildRequest:
    return LinuxBuildRequest(
        target=ExeTarget.parse(target),
        project_dir=tmp_path / "proj",
        out_dir=tmp_path / "out",
        name="mytool",
        entry_point="mytool.cli:main",
        container="bmk-nuitka-test1",
        owner=owner,
    )


@pytest.mark.os_agnostic
def test_the_project_is_mounted_read_only_and_the_request_goes_as_arguments(tmp_path: Path) -> None:
    request = _request(tmp_path, target="linux-x86_64-debian")._replace(nuitka_args=("--lto=no",))

    argv = docker_argv(request, _SETTINGS, uv_binary=tmp_path / "uv")

    assert argv[:5] == ["docker", "run", "--rm", "--name", "bmk-nuitka-test1"]
    mounts = [argv[at + 1] for at, arg in enumerate(argv) if arg == "-v"]
    assert mounts == [
        f"{tmp_path / 'proj'}:/src:ro",
        f"{tmp_path / 'out'}:/out",
        f"{tmp_path / 'uv'}:/usr/local/bin/bmk-uv:ro",
        f"{BUILD_SCRIPT}:/bmk/linux_build.sh:ro",
    ]
    assert argv[argv.index("--platform") + 1] == "linux/amd64"
    image_at = argv.index("python:3.15-slim-trixie")
    assert argv[image_at + 1 :] == [
        "sh",
        "/bmk/linux_build.sh",
        "/usr/local/bin/python3.15",
        "mytool",
        "mytool.cli:main",
        "nuitka>=4.4.1",
        "--lto=no",
    ]


@pytest.mark.os_agnostic
def test_the_owner_is_passed_only_when_set(tmp_path: Path) -> None:
    without = docker_argv(_request(tmp_path), _SETTINGS, uv_binary=tmp_path / "uv")
    with_owner = docker_argv(_request(tmp_path, owner="1000:1000"), _SETTINGS, uv_binary=tmp_path / "uv")

    assert "-e" not in without
    assert with_owner[with_owner.index("-e") + 1] == "BMK_OWNER=1000:1000"


@pytest.mark.os_agnostic
def test_the_build_script_ships_with_the_package() -> None:
    assert BUILD_SCRIPT.is_file()
    assert "BMK_NUITKA_RESULT glibc=" in BUILD_SCRIPT.read_text(encoding="utf-8")


@pytest.mark.os_agnostic
def test_both_build_scripts_install_nuitka_outside_the_project_cooldown() -> None:
    """bmk picks the Nuitka floor, so a project's uv exclude-newer window must not veto it.

    The real builds prove it (test_nuitka_linux_docker, test_nuitka_windows_host: their project
    carries a cutoff older than the floor), but they run only under make testintegration; this
    keeps make test from losing the flag in either script.
    """
    linux = BUILD_SCRIPT.read_text(encoding="utf-8")
    windows = AGENT_SCRIPT.read_text(encoding="utf-8")

    assert "--exclude-newer-package nuitka=false" in linux
    assert "'--exclude-newer-package', 'nuitka=false'" in windows


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("BMK_NUITKA_RESULT glibc=2.41 file=mytool", ("2.41", "mytool")),
        ("BMK_NUITKA_RESULT glibc=2.28 file=t", ("2.28", "t")),
    ],
)
def test_a_result_line_parses_to_glibc_and_file(line: str, expected: tuple[str, str]) -> None:
    assert parse_result(line) == expected


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "line",
    [
        "",
        "log only",
        "BMK_NUITKA_RESULT glibc=2.41",
        "BMK_NUITKA_RESULT glibc=2.41 file=x extra=y",
        "BMK_NUITKA_RESULT glibc=2 file=x",
        "BMK_NUITKA_RESULT glibc=2.41 file=../x",
        "echo BMK_NUITKA_RESULT glibc=2.41 file=x",
    ],
)
def test_any_other_line_is_no_result(line: str) -> None:
    assert parse_result(line) is None


class _FakeDocker:
    """Stands in for the docker run: emits lines, optionally writes the binary, ends as told."""

    def __init__(self, *, lines: list[str], write: bytes | None, rc: int = 0, timed_out: bool = False) -> None:
        self.lines = lines
        self.write = write
        self.rc = rc
        self.timed_out = timed_out
        self.calls: list[tuple[list[str], str, float]] = []

    def __call__(self, argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]) -> Bounded:
        self.calls.append((argv, container, timeout))
        mounts = [argv[at + 1] for at, arg in enumerate(argv) if arg == "-v"]
        out_dir = next(mount for mount in mounts if mount.endswith(":/out")).removesuffix(":/out")
        if self.write is not None:
            (Path(out_dir) / "mytool").write_bytes(self.write)
        for line in self.lines:
            on_line(line)
        return Bounded(rc=self.rc, timed_out=self.timed_out)


_OK = "BMK_NUITKA_RESULT glibc=2.28 file=mytool"


@pytest.mark.os_agnostic
def test_a_successful_build_reports_its_file_glibc_and_checksum(tmp_path: Path) -> None:
    docker = _FakeDocker(lines=["Nuitka: compiling", _OK], write=b"ELF")
    sink = CapturingSink()

    result = build_linux(_request(tmp_path), _SETTINGS, run=docker, uv_binary=tmp_path / "uv", sink=sink)

    assert result.ok, result.problem
    assert (result.glibc, result.path, result.size) == ("2.28", tmp_path / "out" / "mytool", 3)
    assert result.sha256 == hashlib.sha256(b"ELF").hexdigest()
    assert docker.calls[0][1:] == ("bmk-nuitka-test1", _SETTINGS.timeout_seconds)
    assert "Nuitka: compiling" in sink.getvalue()
    assert _OK not in sink.getvalue()


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("lines", "write", "rc", "reason"),
    [
        (["FATAL: something"], None, 1, "exited 1"),
        (["no verdict here"], b"ELF", 0, "without a result line"),
        ([_OK, "a later line"], b"ELF", 0, "without a result line"),
        ([_OK], None, 0, "was not written"),
        (["BMK_NUITKA_RESULT glibc=2.28 file=other"], b"ELF", 0, "'other'"),
    ],
    ids=["nonzero", "no-verdict", "verdict-not-last", "no-file", "wrong-file"],
)
def test_a_failed_build_says_why_and_keeps_the_last_lines(
    tmp_path: Path, lines: list[str], write: bytes | None, rc: int, reason: str
) -> None:
    docker = _FakeDocker(lines=lines, write=write, rc=rc)

    result = build_linux(_request(tmp_path), _SETTINGS, run=docker, uv_binary=tmp_path / "uv", sink=CapturingSink())

    assert not result.ok
    assert reason in result.problem
    assert result.tail[-1] == lines[-1]


@pytest.mark.os_agnostic
def test_a_timed_out_build_is_a_failure_naming_the_limit(tmp_path: Path) -> None:
    docker = _FakeDocker(lines=["partial"], write=None, rc=-9, timed_out=True)

    result = build_linux(_request(tmp_path), _SETTINGS, run=docker, uv_binary=tmp_path / "uv", sink=CapturingSink())

    assert not result.ok
    assert "nuitka.timeout_seconds (3600 s)" in result.problem


@pytest.mark.os_agnostic
def test_the_kept_tail_is_bounded(tmp_path: Path) -> None:
    lines = [f"line {number}" for number in range(5000)]
    docker = _FakeDocker(lines=lines, write=None, rc=2)

    result = build_linux(_request(tmp_path), _SETTINGS, run=docker, uv_binary=tmp_path / "uv", sink=CapturingSink())

    assert result.tail == tuple(lines[-40:])


@pytest.mark.os_agnostic
def test_a_stale_binary_from_an_earlier_build_is_never_reported(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "mytool").write_bytes(b"OLD")
    docker = _FakeDocker(lines=[_OK], write=None)

    result = build_linux(_request(tmp_path), _SETTINGS, run=docker, uv_binary=tmp_path / "uv", sink=CapturingSink())

    assert not result.ok
    assert "was not written" in result.problem
