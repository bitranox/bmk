"""The Windows agent's run environment lets Python children reuse compiled bytecode and hypothesis caches.

A test suite that starts Python children (a CLI under test run as ``python -m pkg``) pays the
interpreter's start for every child. With no bytecode to read, each child compiled every module it
imports from source: measured on the Windows host, 3.2 s per start for one project's dependencies
against 1.6 s with ``.pyc``, and under load the children of one project ran past their own
timeouts. These tests lift ``Initialize-RunEnvironment`` out of the shipped agent, run it in real
pwsh, and start a real Python child under the environment it leaves.

hypothesis builds its unicode tables in its storage directory on the first draw of a process that
finds none (about 1 s cold, 0.05 s warm); a directory kept between runs pays that once, where a fresh
one per run tripped the too_slow health check in a different property test each run.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest
from pwsh_driver import PWSH, agent_function, start_pwsh

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [
    pytest.mark.os_agnostic,
    pytest.mark.skipif(PWSH is None, reason="pwsh is not installed"),
]

#: Imports the module twice in two children, the way a suite starts one CLI child after another.
_DRIVER_TAIL = """
Initialize-RunEnvironment -RunDir $args[0] -PycDir $args[1] -HypothesisDir $args[4]
$env:PYTHONPATH = $args[2]
& $args[3] -c 'import probe_module'
& $args[3] -c 'import probe_module'
[Console]::Out.WriteLine('DONTWRITE=' + [string]$env:PYTHONDONTWRITEBYTECODE)
[Console]::Out.WriteLine('PREFIX=' + [string]$env:PYTHONPYCACHEPREFIX)
[Console]::Out.WriteLine('HYPOTHESIS=' + [string]$env:HYPOTHESIS_STORAGE_DIRECTORY)
& $args[3] -m probe_hypothesis
"""


#: One real regex draw, the kind whose first run in a process builds hypothesis's unicode tables.
_HYPOTHESIS_PROBE = """\
from hypothesis import HealthCheck, given, settings, strategies as st


@settings(max_examples=3, database=None, suppress_health_check=list(HealthCheck))
@given(st.from_regex(r"[a-z]{1,3}", fullmatch=True))
def draw(text: str) -> None:
    assert text


draw()
"""


def _run_environment(tmp_path: Path) -> tuple[Path, Path, str]:
    """Run the agent's own ``Initialize-RunEnvironment``, then two Python children; return the dirs and output."""
    source = tmp_path / "share"
    source.mkdir()
    (source / "probe_module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "probe_hypothesis.py").write_text(_HYPOTHESIS_PROBE, encoding="utf-8")
    pyc = tmp_path / "venv.pyc"
    script = agent_function("Initialize-RunEnvironment") + "\n" + _DRIVER_TAIL
    arguments = (str(tmp_path / "run"), str(pyc), str(source), sys.executable, str(tmp_path / "venv.hypothesis"))
    run = start_pwsh(script, *arguments, log=tmp_path / "environment.log")
    assert run.finish() == 0, run.output()
    return source, pyc, run.output()


def test_a_child_writes_its_bytecode_to_the_given_cache_for_the_next_child(tmp_path: Path) -> None:
    _, pyc, output = _run_environment(tmp_path)

    lines = output.splitlines()
    assert "DONTWRITE=" in lines, output
    assert f"PREFIX={pyc}" in lines, output
    assert list(pyc.rglob("probe_module*.pyc")), f"no bytecode under {pyc}"


def test_no_bytecode_lands_beside_the_source_on_the_share(tmp_path: Path) -> None:
    source, _, _ = _run_environment(tmp_path)

    assert not list(source.rglob("__pycache__")), sorted(source.rglob("*"))


def test_hypothesis_builds_its_caches_in_the_given_directory_not_the_run_directory(tmp_path: Path) -> None:
    _, _, output = _run_environment(tmp_path)

    kept = tmp_path / "venv.hypothesis"
    assert f"HYPOTHESIS={kept}" in output.splitlines(), output
    assert (kept / "unicode_data").is_dir(), sorted(str(p) for p in tmp_path.rglob("*") if "unicode" in str(p))
    assert not (tmp_path / "run" / "hypothesis").exists(), "hypothesis wrote into the per-run directory"
