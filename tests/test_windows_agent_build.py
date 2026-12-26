"""The Windows agent's folder build, run for real in pwsh with small stand-ins for uv and Nuitka.

The test lifts ``Invoke-Build`` out of the shipped agent. The stand-ins are shell scripts, so it
runs where a file named ``mytool.exe`` can be one: on Linux and macOS. Packing and unpacking are
the real ``python -m zipfile``. tests/test_nuitka_windows_host.py builds with the real tools, on
request only.
"""

from __future__ import annotations

import sys
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from pwsh_driver import PWSH, agent_function, start_pwsh

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [
    pytest.mark.os_posix,
    pytest.mark.skipif(PWSH is None, reason="pwsh is not installed"),
]

_FOLDER = "mytool-1.2.3"

#: Creates the build venv, whose python is the stand-in below.
_UV = """\
#!/bin/sh
[ "$1" = venv ] || exit 0
for venv; do :; done
mkdir -p "$venv/Scripts"
cp "{stubs}/python.exe" "$venv/Scripts/python.exe"
"""

#: As Nuitka puts the program where the real one would; anything else is the real Python's work.
#: zipfile restores no executable bit, which Windows does not have.
_PYTHON = """\
#!/bin/sh
case "$*" in
    *"-m nuitka"*) ;;
    *) "{python}" "$@" || exit; [ ! -d "{unpacked}" ] || chmod -R u+x "{unpacked}"; exit 0 ;;
esac
mkdir -p "{build}/launcher.dist"
cp "{stubs}/program" "{build}/launcher.dist/mytool.exe"
"""

_DRIVER_TAIL = """
$ErrorActionPreference = 'Stop'
$env:PATH = $args[1] + ':' + $env:PATH
$request = [pscustomobject]@{
    drive = $args[0]; source_rel = 'source'; out_rel = 'out'; name = 'mytool'; folder = $args[2]; python = '3.15'
    entry_point = 'mytool.cli:main'; nuitka_requirement = 'nuitka'; nuitka_args = @()
}
try {
    $outcome = Invoke-Build -Request $request -RunDir (Join-Path $args[0] 'run')
} catch {
    $outcome = @{ stage = 'threw'; rc = 1; detail = '' }
}
[Console]::Out.WriteLine('OUTCOME ' + $outcome.stage + ' ' + $outcome.rc + ' ' + $outcome.detail)
[Console]::Out.WriteLine('LOCATION ' + (Get-Location).ProviderPath)
"""


@dataclass
class _Build:
    outcome: str
    location: str
    output: str


def _build(tmp_path: Path, program: str, *, shell: str = "/bin/sh") -> _Build:
    """Build a folder whose compiled program is the shell script ``program``."""
    stubs = tmp_path / "stubs"
    places = {"stubs": stubs, "build": tmp_path / "run" / "build", "unpacked": tmp_path / "run" / "unpacked"}
    texts = {
        "uv": _UV.format(stubs=stubs),
        "python.exe": _PYTHON.format(python=sys.executable, **places),
        "program": f"#!{shell}\n{program}\n",
    }
    for directory in (stubs, tmp_path / "source", tmp_path / "run"):
        directory.mkdir()
    (tmp_path / "source" / "pyproject.toml").write_text("", encoding="utf-8")
    for name, text in texts.items():
        (stubs / name).write_text(text, encoding="utf-8")
        (stubs / name).chmod(0o755)
    functions = [agent_function(name) for name in ("Invoke-Streamed", "Initialize-RunEnvironment", "Invoke-Build")]
    script = "\n".join(["Set-StrictMode -Version 3.0", *functions, _DRIVER_TAIL])
    run = start_pwsh(script, str(tmp_path), str(stubs), _FOLDER, log=tmp_path / "build.log")
    assert run.finish() == 0, run.output()
    return _Build(outcome=run.line("OUTCOME (.*?)"), location=run.line("LOCATION (.*?)"), output=run.output())


def test_a_file_the_program_writes_beside_itself_is_not_in_the_zip(tmp_path: Path) -> None:
    built = _build(tmp_path, 'echo seen > "$(dirname "$0")/mytool.ini"\necho mytool 1.2.3')

    assert built.outcome.startswith("copy 0"), built.output
    with zipfile.ZipFile(tmp_path / "out" / "mytool.zip") as archive:
        files = sorted(name for name in archive.namelist() if not name.endswith("/"))
    assert files == [f"{_FOLDER}/mytool.exe"]
    assert "mytool 1.2.3" in built.output


def test_the_checked_start_is_the_program_s_first(tmp_path: Path) -> None:
    """A program that only works once it has started before must not pass; this one refuses the second start."""
    started = tmp_path / "started"
    built = _build(tmp_path, f'[ ! -e "{started}" ] || exit 7\ntouch "{started}"')

    assert built.outcome.startswith("copy 0"), built.output
    assert started.exists()


@pytest.mark.parametrize(
    ("ending", "outcome"),
    [("", "copy 0 "), ("exit 5", "smoke 5 mytool.exe --version from the unpacked zip exited 5")],
    ids=["starts", "fails"],
)
def test_the_unpacked_program_starts_in_its_own_folder_and_the_agent_returns(
    tmp_path: Path, ending: str, outcome: str
) -> None:
    built = _build(tmp_path, f'echo "started in $(pwd -P)"\n{ending}')

    started_in = [line.removeprefix("started in ") for line in built.output.splitlines() if "started in " in line]
    assert started_in == [str((tmp_path / "run" / "unpacked" / _FOLDER).resolve())], built.output
    assert built.outcome == outcome
    assert built.location == str(tmp_path / "run" / "src")


def test_a_program_that_cannot_be_started_leaves_the_agent_where_it_was(tmp_path: Path) -> None:
    built = _build(tmp_path, "exit 0", shell=str(tmp_path / "no-such-shell"))

    assert built.outcome == "threw 1 ", built.output
    assert built.location == str(tmp_path / "run" / "src")
