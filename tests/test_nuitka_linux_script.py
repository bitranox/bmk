"""The shipped ``linux_build.sh``, run for real with small stand-ins for uv, Nuitka and the program.

``build_linux`` gets a docker run that starts the script on this machine instead: what docker would
mount, and the container's own ``/tmp``, become directories below ``tmp_path``. Everything between
the compile and the verdict is the script's own work. tests/test_nuitka_linux_docker.py builds with
the real tools, on request only.
"""

from __future__ import annotations

import re
import tarfile
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.bounded import Bounded, run_bounded
from bmk.adapters.stagerunner.nuitka.linux import BUILD_SCRIPT, LinuxBuildRequest, build_linux
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.domain.exe_target import ExeTarget

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from bmk.adapters.stagerunner.nuitka.result import BuildResult

# The script relies on GNU tar, as the build images have it.
pytestmark = pytest.mark.os_linux

_FOLDER = "mytool-1.2.3"
_VERSION = "echo mytool 1.2.3"

#: Creates the build venv, whose python is the stand-in below.
_UV = """\
#!/bin/sh
[ "$1" = venv ] || exit 0
for venv; do :; done
mkdir -p "$venv/bin"
cp "{stubs}/python" "$venv/bin/python"
"""

#: Answers the glibc question, and as Nuitka puts the program where the real one would.
_PYTHON = """\
#!/bin/sh
if [ "$1" = -c ]; then echo 2.28; exit 0; fi
for arg; do
    case $arg in
        --mode=standalone) dist=/launcher.dist ;;
        --output-dir=*) out=${{arg#*=}} ;;
        --output-filename=*) file=${{arg#*=}} ;;
    esac
done
mkdir -p "$out${{dist:-}}"
cp "{stubs}/program" "$out${{dist:-}}/$file"
{nuitka_end}
"""


def _failing(tool: str, *, on: str) -> dict[str, str]:
    """A stand-in for ``tool`` that fails when ``on`` is among its arguments, and is the real one otherwise."""
    text = f"""\
#!/bin/sh
case "$*" in *"{on}"*) echo "{tool}: No space left on device" >&2; exit 2 ;; esac
exec /usr/bin/env PATH=/usr/bin:/bin {tool} "$@"
"""
    return {tool: text}


class _ScriptOnThisMachine:
    """A docker run without docker: the script's fixed paths point below ``sandbox``."""

    def __init__(self, sandbox: Path) -> None:
        self.sandbox = sandbox

    def __call__(self, argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]) -> Bounded:
        places = {"/tmp": str(self.sandbox / "tmp"), "/opt/_internal": str(self.sandbox / "internal")}
        for mount in (argv[at + 1] for at, arg in enumerate(argv) if arg == "-v"):
            host, inside = mount.removesuffix(":ro").rsplit(":", 1)
            places[inside] = host
        fixed_path = re.compile(r"(?<![\w./-])(" + "|".join(map(re.escape, places)) + r")(?![\w-])")
        script = self.sandbox / "linux_build.sh"
        text = BUILD_SCRIPT.read_text(encoding="utf-8")
        script.write_text(fixed_path.sub(lambda found: places[found.group(1)], text), encoding="utf-8")
        variables = [argv[at + 1] for at, arg in enumerate(argv) if arg == "-e"]
        inside_args = argv[argv.index("/bmk/linux_build.sh") + 1 :]
        path = f"PATH={self.sandbox / 'stubs'}:/usr/bin:/bin"
        command = ["env", path, *variables, "sh", str(script), *inside_args]
        return run_bounded(command, stdin_text="", timeout=timeout, on_line=on_line)


def _build(
    tmp_path: Path, program: str, *, folder: str = _FOLDER, nuitka_end: str = "", broken: dict[str, str] | None = None
) -> tuple[BuildResult, str]:
    """Build a project whose compiled program is the shell script ``program``; the result and the log."""
    stubs = tmp_path / "stubs"
    texts = {
        "uv": _UV.format(stubs=stubs),
        "python": _PYTHON.format(stubs=stubs, nuitka_end=nuitka_end),
        "gcc": "#!/bin/sh\n",
        "program": f"#!/bin/sh\n{program}\n",
        **(broken or {}),
    }
    for directory in (stubs, tmp_path / "tmp", tmp_path / "proj"):
        directory.mkdir()
    for name, text in texts.items():
        (stubs / name).write_text(text, encoding="utf-8")
        (stubs / name).chmod(0o755)
    request = LinuxBuildRequest(
        target=ExeTarget.parse("linux-x86_64-manylinux"),
        project_dir=tmp_path / "proj",
        out_dir=tmp_path / "out",
        name="mytool",
        entry_point="mytool.cli:main",
        container="bmk-nuitka-script",
        folder=folder,
        owner="1:1" if "chown" in (broken or {}) else "",
    )
    sink = CapturingSink()
    settings = NuitkaSettings(timeout_seconds=60)
    result = build_linux(request, settings, run=_ScriptOnThisMachine(tmp_path), uv_binary=stubs / "uv", sink=sink)
    return result, sink.getvalue()


def test_a_file_the_program_writes_beside_itself_is_not_in_the_archive(tmp_path: Path) -> None:
    result, log = _build(tmp_path, f'echo seen > "$(dirname "$0")/mytool.ini"\n{_VERSION}')

    assert result.path is not None, f"{result.problem}\n{log}"
    with tarfile.open(result.path) as archive:
        assert sorted(archive.getnames()) == [_FOLDER, f"{_FOLDER}/mytool.bin"]
    assert "mytool 1.2.3" in log


def test_the_checked_start_is_the_program_s_first(tmp_path: Path) -> None:
    """A program that only works once it has started before must not pass; this one refuses the second start."""
    started = tmp_path / "started"
    result, log = _build(tmp_path, f'[ ! -e "{started}" ] || exit 7\ntouch "{started}"\n{_VERSION}')

    assert result.ok, f"{result.problem}\n{log}"
    assert started.exists()


def test_the_unpacked_program_starts_in_its_own_folder(tmp_path: Path) -> None:
    result, log = _build(tmp_path, 'echo "started in $(pwd -P)"')

    assert result.ok, f"{result.problem}\n{log}"
    started_in = [line.removeprefix("started in ") for line in log.splitlines() if line.startswith("started in ")]
    assert started_in == [str((tmp_path / "tmp" / "unpacked" / _FOLDER).resolve())]


@pytest.mark.parametrize("folder", ["", _FOLDER], ids=["onefile", "folder"])
def test_a_version_without_a_final_newline_does_not_hide_the_result(tmp_path: Path, folder: str) -> None:
    result, log = _build(tmp_path, "printf 'mytool 1.2.3'", folder=folder)

    assert result.ok, f"{result.problem}\n{log}"
    assert result.glibc == "2.28"


@pytest.mark.parametrize("folder", ["", _FOLDER], ids=["onefile", "folder"])
def test_a_program_printing_a_result_line_does_not_replace_the_script_s_own(tmp_path: Path, folder: str) -> None:
    result, log = _build(tmp_path, "echo 'BMK_NUITKA_RESULT glibc=9.99 file=other'", folder=folder)

    assert result.ok, f"{result.problem}\n{log}"
    assert result.glibc == "2.28"


@pytest.mark.parametrize(
    ("program", "nuitka_end", "broken", "problem"),
    [
        (_VERSION, "exit 3", {}, "Nuitka failed (the build container exited 3)"),
        (
            _VERSION,
            'rm "$out$dist/$file"',
            {},
            "Nuitka wrote no mytool.bin (the build container exited 1)",
        ),
        (_VERSION, "", _failing("tar", on="-czf"), "packing mytool-1.2.3 failed (the build container exited 2)"),
        (_VERSION, "", _failing("tar", on="-xzf"), "unpacking mytool.tar.gz failed (the build container exited 2)"),
        (
            "printf 'no display'; exit 5",
            "",
            {},
            "mytool.bin --version from the unpacked mytool.tar.gz failed (the build container exited 5)",
        ),
        (_VERSION, 'rm "$0"', {}, "reading the glibc version failed (the build container exited 127)"),
        (
            _VERSION,
            "",
            _failing("cp", on="/out/mytool.tar.gz"),
            "copying mytool.tar.gz to the output directory failed (the build container exited 2)",
        ),
        (
            _VERSION,
            "",
            _failing("chown", on="/out/mytool.tar.gz"),
            "giving mytool.tar.gz its owner failed (the build container exited 2)",
        ),
    ],
    ids=["compile", "no-program", "pack", "unpack", "start", "glibc", "copy", "owner"],
)
def test_a_failed_step_of_a_folder_build_is_named(
    tmp_path: Path, program: str, nuitka_end: str, broken: dict[str, str], problem: str
) -> None:
    result, log = _build(tmp_path, program, nuitka_end=nuitka_end, broken=broken)

    assert result.problem == problem, log
    assert "BMK_NUITKA_FAILED" not in log + "\n".join(result.tail)


def test_a_failed_onefile_build_names_only_the_exit_code(tmp_path: Path) -> None:
    result, log = _build(tmp_path, "echo 'BMK_NUITKA_FAILED something'; exit 5", folder="")

    assert result.problem == "the build container exited 5", log
