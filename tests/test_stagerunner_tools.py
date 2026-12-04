"""Tests for tool argv builders (JSON vs text flags, helper-script invocation)."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner import tools
from bmk.adapters.stagerunner.model import StageContext
from bmk.domain.enums import ToolOutputFormat

if TYPE_CHECKING:
    from pathlib import Path


def _ctx(
    tmp_path: Path, output_format: ToolOutputFormat = ToolOutputFormat.JSON, *, args: tuple[str, ...] = ()
) -> StageContext:
    return StageContext(
        project_dir=tmp_path,
        args=args,
        output_format=output_format,
        python_cmd="/usr/bin/python3",
        package_name="",
        env={},
        show_warnings=True,
    )


def test_ruff_lint_argv_json_flag(tmp_path: Path) -> None:
    assert tools.ruff_lint_argv(_ctx(tmp_path, ToolOutputFormat.JSON)) == [
        "ruff",
        "check",
        "--no-cache",
        "--output-format",
        "json",
        ".",
    ]
    assert tools.ruff_lint_argv(_ctx(tmp_path, ToolOutputFormat.TEXT)) == ["ruff", "check", "--no-cache", "."]


def test_ruff_format_argvs(tmp_path: Path) -> None:
    assert tools.ruff_format_apply_argv(_ctx(tmp_path)) == ["ruff", "format", "."]
    assert tools.ruff_fix_apply_argv(_ctx(tmp_path)) == ["ruff", "check", "--no-cache", "--fix", "."]
    assert tools.ruff_format_check_argv(_ctx(tmp_path)) == ["ruff", "format", "--check", "."]


# Both imports are third-party until a root `conftest.py` appears; then `conftest` is first-party
# and the block is unsorted. Only the import CLASSIFICATION changes, never this file's bytes, which
# is the case ruff's per-file content cache cannot see.
_RECLASSIFIED_IMPORTS = "import conftest\nimport pytest\n\nprint(conftest, pytest)\n"


def _project_whose_imports_get_reclassified(root: Path) -> Path:
    """A ruff project linted once (cache written), then given the root module that reclassifies."""
    (root / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["I"]\n', encoding="utf-8")
    test_file = root / "tests" / "test_x.py"
    test_file.parent.mkdir()
    test_file.write_text(_RECLASSIFIED_IMPORTS, encoding="utf-8")
    first = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "."], cwd=root, capture_output=True, text=True, check=False
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert (root / ".ruff_cache").is_dir()
    (root / "conftest.py").write_text("X = 1\n", encoding="utf-8")
    return test_file


def _run_ruff_stage(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    # `python -m ruff` resolves the ruff installed beside the running interpreter, so the test does
    # not depend on which `ruff` comes first on PATH.
    assert argv[0] == "ruff"
    return subprocess.run(
        [sys.executable, "-m", "ruff", *argv[1:]], cwd=cwd, capture_output=True, text=True, check=False
    )


@pytest.mark.os_agnostic
def test_ruff_lint_stage_reports_an_import_reclassified_by_a_new_root_module(tmp_path: Path) -> None:
    _project_whose_imports_get_reclassified(tmp_path)

    result = _run_ruff_stage(tools.ruff_lint_argv(_ctx(tmp_path, ToolOutputFormat.TEXT)), tmp_path)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "I001" in result.stdout


@pytest.mark.os_agnostic
def test_ruff_fix_stage_reorders_an_import_reclassified_by_a_new_root_module(tmp_path: Path) -> None:
    test_file = _project_whose_imports_get_reclassified(tmp_path)

    result = _run_ruff_stage(tools.ruff_fix_apply_argv(_ctx(tmp_path)), tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert test_file.read_text(encoding="utf-8").startswith("import pytest\n\nimport conftest\n")


def test_bandit_argv_uses_package_name_and_format(tmp_path: Path) -> None:
    ctx_json = dataclasses.replace(_ctx(tmp_path, ToolOutputFormat.JSON), package_name="acme")
    assert tools.bandit_argv(ctx_json) == ["bandit", "-r", "-c", "pyproject.toml", "-f", "json", "src/acme"]
    ctx_text = dataclasses.replace(_ctx(tmp_path, ToolOutputFormat.TEXT), package_name="acme")
    assert tools.bandit_argv(ctx_text) == ["bandit", "-r", "-c", "pyproject.toml", "-q", "src/acme"]


def test_bandit_argv_derives_package_name(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "der-ived"\n', encoding="utf-8")
    assert tools.bandit_argv(_ctx(tmp_path, ToolOutputFormat.TEXT))[-1] == "src/der_ived"


def _with_venv(tmp_path: Path) -> Path:
    """Give tmp_path a resolvable project venv; returns its interpreter path."""
    venv = tmp_path / ".venv"
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    python.write_text("", encoding="utf-8")
    (venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    return python


def test_pyright_argv_json_flag(tmp_path: Path) -> None:
    # No project venv resolves here, so there is nothing to pin at.
    assert tools.pyright_argv(_ctx(tmp_path, ToolOutputFormat.JSON)) == ["pyright", "--outputjson"]
    assert tools.pyright_argv(_ctx(tmp_path, ToolOutputFormat.TEXT)) == ["pyright"]


def test_pyright_argv_pins_the_project_interpreter(tmp_path: Path) -> None:
    """pyright must be told which interpreter to analyse against.

    pyright does NOT honour VIRTUAL_ENV (verified against pyright 1.1.x): with no
    ``--pythonpath`` it resolves an interpreter from PATH, and bmk prepends its OWN
    tool-bin to PATH, so an unpinned pyright type-checks against bmk's environment
    instead of the one the project declares. That is the same defect the pytest stage
    already guards against, and it is invisible whenever bmk's env happens to carry the
    project's imports - it only surfaces on a dependency bmk lacks.
    """
    python = _with_venv(tmp_path)

    argv = tools.pyright_argv(_ctx(tmp_path, ToolOutputFormat.TEXT))

    assert argv == ["pyright", "--pythonpath", str(python)]


def test_pyright_argv_pins_the_interpreter_in_json_mode_too(tmp_path: Path) -> None:
    python = _with_venv(tmp_path)

    argv = tools.pyright_argv(_ctx(tmp_path, ToolOutputFormat.JSON))

    assert argv == ["pyright", "--pythonpath", str(python), "--outputjson"]


def test_lint_imports_argv(tmp_path: Path) -> None:
    assert tools.lint_imports_argv(_ctx(tmp_path)) == ["lint-imports"]


def test_pip_audit_argv_with_ignores_and_json(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.pip-audit]\nignore-vulns = ["GHSA-x"]\n', encoding="utf-8")
    assert tools.pip_audit_argv(_ctx(tmp_path, ToolOutputFormat.JSON)) == [
        "pip-audit",
        "--skip-editable",
        "--ignore-vuln=GHSA-x",
        "-f",
        "json",
    ]
    assert tools.pip_audit_argv(_ctx(tmp_path, ToolOutputFormat.TEXT)) == [
        "pip-audit",
        "--skip-editable",
        "--ignore-vuln=GHSA-x",
    ]


@pytest.mark.parametrize("fmt", [ToolOutputFormat.JSON, ToolOutputFormat.TEXT])
def test_pip_audit_never_looks_up_the_project_s_own_editable_install(tmp_path: Path, fmt: ToolOutputFormat) -> None:
    """The project sits in its venv as an editable install, and pip-audit would ask PyPI for it.

    For an unpublished project that lookup is a 404 pip-audit skips - until PyPI's edge answers
    503 instead, and the gate goes red with nothing wrong in the tree. ``--skip-editable`` drops the
    package before the query is built (pip-audit 2.10.1, ``_service/pypi.py``: a skipped dependency
    returns before the URL). Its dependencies are not editable, so they are still audited.
    """
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    assert "--skip-editable" in tools.pip_audit_argv(_ctx(tmp_path, fmt))


def test_ensure_audit_pip_argv_targets_pinned_interpreter(tmp_path: Path) -> None:
    ctx = dataclasses.replace(_ctx(tmp_path), env={"PIPAPI_PYTHON_LOCATION": "/proj/.venv/bin/python"})
    assert tools.ensure_audit_pip_argv(ctx) == [
        "uv",
        "pip",
        "install",
        "--python",
        "/proj/.venv/bin/python",
        "--upgrade",
        "pip",
    ]


def test_ensure_audit_pip_argv_falls_back_to_python_cmd(tmp_path: Path) -> None:
    # No PIPAPI_PYTHON_LOCATION pinned -> target bmk's own interpreter (ctx.python_cmd).
    ctx = _ctx(tmp_path)  # env={} in the helper
    assert tools.ensure_audit_pip_argv(ctx) == [
        "uv",
        "pip",
        "install",
        "--python",
        "/usr/bin/python3",
        "--upgrade",
        "pip",
    ]


def test_pytest_cov_argv(tmp_path: Path) -> None:
    argv = tools.pytest_cov_argv(_ctx(tmp_path, ToolOutputFormat.JSON))
    assert argv[0] == "/usr/bin/python3"
    assert argv[1].endswith("_coverage.py")
    assert argv[2:] == ["--run", "--project-dir", str(tmp_path), "--output-format", "json"]


def test_coverage_run_argv_no_json_flag(tmp_path: Path) -> None:
    argv = tools.coverage_run_argv(_ctx(tmp_path, ToolOutputFormat.JSON))
    assert argv[1].endswith("_coverage.py")
    assert argv[2:] == ["--run", "--project-dir", str(tmp_path)]


def test_shellcheck_and_pssa_forward_args(tmp_path: Path) -> None:
    sc = tools.shellcheck_argv(_ctx(tmp_path, ToolOutputFormat.JSON, args=("--extra",)))
    assert sc[1].endswith("_shellcheck.py")
    assert "--project-dir" in sc and "--output-format" in sc and sc[-1] == "--extra"
    pssa = tools.psscriptanalyzer_argv(_ctx(tmp_path, ToolOutputFormat.TEXT, args=("--x",)))
    assert pssa[1].endswith("_psscriptanalyzer.py")
    assert "--output-format" not in pssa and pssa[-1] == "--x"


def test_envcheck_argv_runs_the_helper_on_the_project_and_forwards_args(tmp_path: Path) -> None:
    as_json = tools.envcheck_argv(_ctx(tmp_path, ToolOutputFormat.JSON, args=("--extra",)))
    assert as_json[0] == "/usr/bin/python3"
    assert as_json[1].endswith("_envcheck.py")
    assert as_json[2:] == ["--project-dir", str(tmp_path), "--output-format", "json", "--extra"]
    as_text = tools.envcheck_argv(_ctx(tmp_path, ToolOutputFormat.TEXT))
    assert as_text[2:] == ["--project-dir", str(tmp_path)]


def test_integration_pytest_argv(tmp_path: Path) -> None:
    assert tools.integration_pytest_argv(_ctx(tmp_path, args=("-k", "smoke"))) == [
        "pytest",
        "-m",
        "integration",
        "--tb=short",
        "-q",
        "-k",
        "smoke",
    ]
