"""The ``envcheck`` gate: subprocess calls whose ``env=`` drops the caller's environment.

The analysis is exercised on real files written into ``tmp_path`` (a test project), the
messages and exit codes through ``main``, and the stage itself through the real argv
builder and ``run_argv`` - no part of the scanner is patched.
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
import textwrap
from typing import TYPE_CHECKING

import pydantic_core
import pytest

from bmk.adapters.stagerunner import tools
from bmk.adapters.stagerunner.actions import run_argv
from bmk.adapters.stagerunner.helpers._envcheck import check_project, main
from bmk.adapters.stagerunner.helpers._envscan import Cause, EnvSite, SourceIndex, Verdict, scan_file
from bmk.adapters.stagerunner.model import StageContext
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.domain.enums import ToolOutputFormat

if TYPE_CHECKING:
    from pathlib import Path

# The two control files the check was first measured against: every site carries the label
# the analysis must give it (21 sites), and `os` is deliberately NOT imported in the positive
# one, so `os.environ` there is not the environment.
CONTROL_POSITIVE = """\
import subprocess
import subprocess as sp
from subprocess import run as r
import asyncio


def a():
    subprocess.run(["x"], env={"PATH": "/bin"})  # expect: risky
    sp.Popen(["x"], env=dict(PATH="/bin"))  # expect: risky
    r(["x"], env={"A": "1", "B": "2"})  # expect: risky


def b():
    env = {"LANG": "C"}
    subprocess.check_output(["x"], env=env)  # expect: risky


def c():
    base = {"A": "1"}
    subprocess.call(["x"], env={**base, "B": "2"})  # expect: risky


async def d():
    await asyncio.create_subprocess_exec("x", env={"A": "1"})  # expect: risky


def _mk():
    return {"PATH": "/usr/bin"}


def e():
    subprocess.check_call(["x"], env=_mk())  # expect: risky


def f(flag):
    subprocess.run(["x"], env={"A": "1"} if flag else None)  # expect: risky
    subprocess.run(["x"], env={"A": "1"} if flag else os.environ)  # expect: unknown
"""

CONTROL_NEGATIVE = """\
import os
import subprocess
from os import environ


def a():
    subprocess.run(["x"], env={**os.environ, "A": "1"})  # expect: merged
    subprocess.run(["x"], env=os.environ.copy())  # expect: merged
    subprocess.run(["x"], env=dict(os.environ, A="1"))  # expect: merged
    subprocess.run(["x"], env=os.environ | {"A": "1"})  # expect: merged
    subprocess.run(["x"], env={**environ})  # expect: merged
    subprocess.run(["x"], env=None)  # expect: none
    subprocess.run(["x"])  # (no env: not a site)
    subprocess.run(["x"], extra={"env": 1})  # (no env kw: not a site)


def b():
    env = os.environ.copy()
    env["A"] = "1"
    subprocess.run(["x"], env=env)  # expect: merged


def c(env):
    subprocess.run(["x"], env=env)  # expect: unknown


def d(cfg):
    subprocess.run(["x"], env=cfg.env)  # expect: unknown
    subprocess.run(["x"], env={k: v for k, v in os.environ.items() if k != "X"})  # expect: filtered


def other():
    run(["x"], env={"A": "1"})  # not subprocess: not a site
    foo.run(["x"], env={"A": "1"})  # not subprocess: not a site


def e(flag, extra):
    run_env = {**os.environ, **extra} if flag else None
    subprocess.run(["x"], env=run_env)  # expect: merged


def _merged_env(extra):
    if not extra:
        return None
    return {**os.environ, **extra}


def f():
    subprocess.run(["x"], env=_merged_env({}))  # expect: merged
"""

_EXPECT = re.compile(r"# expect: (\w+)")


def _expected_label(line: str) -> str:
    match = _EXPECT.search(line)
    assert match is not None, f"a site without an expected label: {line!r}"
    return match.group(1)


def _write(root: Path, files: dict[str, str]) -> None:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")


def _sites(root: Path, files: dict[str, str], target: str = "mod.py") -> list[EnvSite]:
    _write(root, files)
    sites = scan_file(SourceIndex(root), root / target)
    assert sites is not None
    return sites


def _verdicts(root: Path, files: dict[str, str], target: str = "mod.py") -> list[Verdict]:
    return [site.reading.verdict for site in _sites(root, files, target)]


# --- the controls ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("source", "count"), [(CONTROL_POSITIVE, 9), (CONTROL_NEGATIVE, 12)], ids=["positive", "negative"]
)
def test_every_control_site_gets_its_expected_label(tmp_path: Path, source: str, count: int) -> None:
    sites = _sites(tmp_path, {"mod.py": source})
    lines = source.splitlines()

    labels = [(site.line, site.reading.verdict.value) for site in sites]
    expected = [(site.line, _expected_label(lines[site.line - 1])) for site in sites]

    assert len(sites) == count
    assert labels == expected


# --- tracing rules --------------------------------------------------------------------------


_MERGED_FIXTURE = """
    import os
    import pytest

    @pytest.fixture
    def child_env(tmp_path):
        return {**os.environ, "XDG_CONFIG_HOME": str(tmp_path)}
"""

_TEST_USING_FIXTURE = """
    import subprocess

    def test_it(child_env):
        subprocess.run(["x"], env=child_env)
"""


@pytest.mark.os_agnostic
def test_a_fixture_in_the_same_file_resolves_to_its_return_value(tmp_path: Path) -> None:
    source = _MERGED_FIXTURE + _TEST_USING_FIXTURE
    assert _verdicts(tmp_path, {"mod.py": source}) == [Verdict.MERGED]


@pytest.mark.os_agnostic
def test_a_fixture_in_a_parent_conftest_resolves_to_its_return_value(tmp_path: Path) -> None:
    files = {"tests/conftest.py": _MERGED_FIXTURE, "tests/unit/test_mod.py": _TEST_USING_FIXTURE}
    assert _verdicts(tmp_path, files, "tests/unit/test_mod.py") == [Verdict.MERGED]


@pytest.mark.os_agnostic
def test_a_risky_fixture_in_a_conftest_is_risky(tmp_path: Path) -> None:
    conftest = """
        import pytest

        @pytest.fixture()
        def child_env():
            yield {"PATH": "/bin"}
    """
    files = {"tests/conftest.py": conftest, "tests/test_mod.py": _TEST_USING_FIXTURE}
    assert _verdicts(tmp_path, files, "tests/test_mod.py") == [Verdict.RISKY]


@pytest.mark.os_agnostic
def test_the_nearest_fixture_wins_and_a_named_fixture_is_found_by_its_name(tmp_path: Path) -> None:
    outer = """
        import pytest

        @pytest.fixture
        def child_env():
            return {"PATH": "/bin"}
    """
    inner = """
        import os
        import pytest

        @pytest.fixture(name="child_env")
        def _merged():
            return {**os.environ}
    """
    files = {"conftest.py": outer, "tests/conftest.py": inner, "tests/test_mod.py": _TEST_USING_FIXTURE}
    assert _verdicts(tmp_path, files, "tests/test_mod.py") == [Verdict.MERGED]


@pytest.mark.os_agnostic
def test_a_parameter_without_a_fixture_or_caller_stays_unknown(tmp_path: Path) -> None:
    sites = _sites(tmp_path, {"mod.py": _TEST_USING_FIXTURE})
    assert [s.reading.verdict for s in sites] == [Verdict.UNKNOWN]
    assert sites[0].reading.cause is Cause.PARAMETER


_CALLERS = """
    import os
    import subprocess

    def launch(argv, env=None):
        subprocess.run(argv, env=env)

    def main():
        launch(["a"])
        launch(["b"], env={{**os.environ, "A": "1"}})
        launch(["c"], {extra})
"""


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("extra", "verdict"),
    [
        ('os.environ | {"B": "2"}', Verdict.MERGED),
        ("None", Verdict.MERGED),
        ('{"PATH": "/bin"}', Verdict.UNKNOWN),
    ],
    ids=["all-merged", "default-and-none", "one-caller-risky"],
)
def test_a_parameter_resolves_to_what_every_same_module_caller_passes(
    tmp_path: Path, extra: str, verdict: Verdict
) -> None:
    assert _verdicts(tmp_path, {"mod.py": _CALLERS.format(extra=extra)}) == [verdict]


@pytest.mark.os_agnostic
def test_a_parameter_whose_only_caller_passes_a_risky_dict_is_risky(tmp_path: Path) -> None:
    source = """
        import subprocess

        def launch(env):
            subprocess.run(["x"], env=env)

        def main():
            launch({"PATH": "/bin"})
    """
    assert _verdicts(tmp_path, {"mod.py": source}) == [Verdict.RISKY]


@pytest.mark.os_agnostic
def test_a_method_parameter_resolves_through_self_calls(tmp_path: Path) -> None:
    source = """
        import os
        import subprocess

        class Runner:
            def _spawn(self, env):
                subprocess.run(["x"], env=env)

            def go(self):
                self._spawn({**os.environ})
    """
    assert _verdicts(tmp_path, {"mod.py": source}) == [Verdict.MERGED]


@pytest.mark.os_agnostic
def test_a_function_passed_around_keeps_its_parameter_unknown(tmp_path: Path) -> None:
    source = """
        import os
        import subprocess

        def launch(env):
            subprocess.run(["x"], env=env)

        def main(register):
            launch({**os.environ})
            register(launch)
    """
    sites = _sites(tmp_path, {"mod.py": source})
    assert [s.reading.verdict for s in sites] == [Verdict.UNKNOWN]
    assert sites[0].reading.detail.endswith("|escapes")


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("expression", "verdict"),
    [
        ("env or os.environ", Verdict.MERGED),
        ('env or {"A": "1"}', Verdict.RISKY),
    ],
    ids=["or-environ", "or-literal"],
)
def test_or_is_safe_only_when_every_operand_that_can_be_the_result_is(
    tmp_path: Path, expression: str, verdict: Verdict
) -> None:
    source = f"""
        import os
        import subprocess

        def launch(env=None):
            subprocess.run(["x"], env={expression})

        def main():
            launch()
    """
    assert _verdicts(tmp_path, {"mod.py": source}) == [verdict]


_ALLOWLIST = """
    import os
    import subprocess

    KEEP = ("PATH", "HOME", {extra})

    def child_env(environ):
        return {{name: environ[name] for name in KEEP if name in environ}}

    def main():
        subprocess.run(["x"], env=child_env(os.environ))
"""


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("extra", "verdict"),
    [('"SYSTEMROOT"', Verdict.FILTERED), ('"SystemRoot"', Verdict.FILTERED), ('"LANG"', Verdict.RISKY)],
    ids=["with-systemroot", "any-case", "without-systemroot"],
)
def test_an_allowlist_comprehension_is_safe_only_when_it_keeps_systemroot(
    tmp_path: Path, extra: str, verdict: Verdict
) -> None:
    sites = _sites(tmp_path, {"mod.py": _ALLOWLIST.format(extra=extra)})
    assert [s.reading.verdict for s in sites] == [verdict]
    if verdict is Verdict.RISKY:
        assert sites[0].reading.cause is Cause.ALLOWLIST_WITHOUT_SYSTEMROOT


@pytest.mark.os_agnostic
def test_an_allowlist_that_reads_values_from_elsewhere_is_risky(tmp_path: Path) -> None:
    source = """
        import subprocess

        KEEP = ("SYSTEMROOT", "PATH")

        def main(values):
            subprocess.run(["x"], env={k: values[k] for k in KEEP})
    """
    assert _verdicts(tmp_path, {"mod.py": source}) == [Verdict.RISKY]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("keep", "verdict"), [('("SYSTEMROOT", "PATH")', Verdict.FILTERED), ('("PATH",)', Verdict.RISKY)]
)
def test_a_membership_filter_over_the_environment_is_an_allowlist(tmp_path: Path, keep: str, verdict: Verdict) -> None:
    source = f"""
        import os
        import subprocess

        def main():
            subprocess.run(["x"], env={{k: v for k, v in os.environ.items() if k in {keep}}})
    """
    assert _verdicts(tmp_path, {"mod.py": source}) == [verdict]


@pytest.mark.os_agnostic
def test_closures_module_constants_unpacking_and_kwargs_are_followed(tmp_path: Path) -> None:
    source = """
        import os
        import subprocess

        BASE = {**os.environ, "LANG": "C"}

        def _pair():
            return "repo", {**os.environ}

        def _only(**variables):
            return variables

        def closure():
            run_env = {**os.environ}
            def go():
                subprocess.run(["x"], env=run_env)
            go()

        def constant():
            subprocess.run(["x"], env=BASE)

        def unpacked():
            repo, env = _pair()
            subprocess.run(["x"], env=env)

        def keywords():
            subprocess.run(["x"], env=_only(PATH="/bin"))
    """
    assert _verdicts(tmp_path, {"mod.py": source}) == [Verdict.MERGED, Verdict.MERGED, Verdict.MERGED, Verdict.RISKY]


# --- helpers imported from another project module ------------------------------------------

_MERGING_HELPER = """
    import os

    def child_env():
        return {**os.environ, "LANG": "C"}
"""

_LITERAL_HELPER = """
    def child_env():
        return {"PATH": "/bin"}
"""

# (files, the file holding the call) for each way a call can reach a helper defined elsewhere.
_CROSS_MODULE_SHAPES = {
    "relative-from": (
        {
            "pkg/__init__.py": "",
            "pkg/mod.py": """
            import subprocess
            from .helpers import child_env

            subprocess.run(["x"], env=child_env())
        """,
        },
        "pkg/mod.py",
    ),
    "absolute-from-src-layout": (
        {
            "src/pkg/__init__.py": "",
            "src/pkg/mod.py": """
            import subprocess
            from pkg.helpers import child_env

            subprocess.run(["x"], env=child_env())
        """,
        },
        "src/pkg/mod.py",
    ),
    "module-attribute": (
        {
            "pkg/__init__.py": "",
            "pkg/mod.py": """
            import subprocess
            from pkg import helpers

            subprocess.run(["x"], env=helpers.child_env())
        """,
        },
        "pkg/mod.py",
    ),
    "dotted-import-alias": (
        {
            "pkg/__init__.py": "",
            "pkg/mod.py": """
            import subprocess
            import pkg.helpers as h

            subprocess.run(["x"], env=h.child_env())
        """,
        },
        "pkg/mod.py",
    ),
    "re-exported-by-init": (
        {
            "pkg/__init__.py": "from .helpers import child_env\n",
            "pkg/sub/__init__.py": "",
            "pkg/sub/mod.py": """
            import subprocess
            from pkg import child_env

            subprocess.run(["x"], env=child_env())
        """,
        },
        "pkg/sub/mod.py",
    ),
}


def _helper_path(files: dict[str, str]) -> str:
    return "src/pkg/helpers.py" if "src/pkg/__init__.py" in files else "pkg/helpers.py"


@pytest.mark.os_agnostic
@pytest.mark.parametrize("shape", sorted(_CROSS_MODULE_SHAPES))
@pytest.mark.parametrize(
    ("helper", "verdict"),
    [(_MERGING_HELPER, Verdict.MERGED), (_LITERAL_HELPER, Verdict.RISKY)],
    ids=["merges", "literal"],
)
def test_a_helper_imported_from_another_project_module_is_followed(
    tmp_path: Path, shape: str, helper: str, verdict: Verdict
) -> None:
    files, target = _CROSS_MODULE_SHAPES[shape]
    assert _verdicts(tmp_path, {**files, _helper_path(files): helper}, target) == [verdict]


_ARGUMENT_HELPER = """
    import os

    BASE = {**os.environ}

    def merged(extra):
        return {**os.environ, **extra}

    def passthrough(env):
        return env

    def defaulted(env=BASE):
        return env
"""


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("call", "verdict"),
    [
        ('merged({"A": "1"})', Verdict.MERGED),
        ('passthrough({"A": "1"})', Verdict.RISKY),
        ("passthrough(LOCAL)", Verdict.MERGED),
        ("defaulted()", Verdict.MERGED),
    ],
    ids=[
        "merges-its-argument",
        "returns-a-literal-argument",
        "argument-is-a-caller-constant",
        "default-in-helper-module",
    ],
)
def test_a_cross_module_helper_binds_arguments_in_the_caller_and_defaults_in_its_own_module(
    tmp_path: Path, call: str, verdict: Verdict
) -> None:
    caller = f"""
        import os
        import subprocess
        from .helpers import merged, passthrough, defaulted

        LOCAL = os.environ.copy()

        subprocess.run(["x"], env={call})
    """
    files = {"pkg/__init__.py": "", "pkg/helpers.py": _ARGUMENT_HELPER, "pkg/mod.py": caller}
    assert _verdicts(tmp_path, files, "pkg/mod.py") == [verdict]


@pytest.mark.os_agnostic
def test_the_allowlist_helper_shape_of_a_real_project_is_followed_across_modules(tmp_path: Path) -> None:
    helper = """
        import os
        import sys

        _WINDOWS_START_VARIABLES = ("SYSTEMROOT",)

        def child_environment(env):
            if env is None:
                return None
            given = dict(env)
            carried = {name: os.environ[name] for name in _WINDOWS_START_VARIABLES if _lacks(given, name)}
            return {**carried, **given}

        def _lacks(env, name):
            return sys.platform == "win32" and name in os.environ and name not in env
    """
    caller = """
        import subprocess
        from .process_exec import child_environment

        def start(argv, env):
            subprocess.Popen(argv, env=child_environment(env))

        def main():
            start(["x"], {"A": "1"})
    """
    files = {"pkg/__init__.py": "", "pkg/process_exec.py": helper, "pkg/tree.py": caller}
    assert [v.safe for v in _verdicts(tmp_path, files, "pkg/tree.py")] == [True]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "importer",
    ["from somelib import child_env", "from .missing import child_env", "from ...outside import child_env"],
    ids=["third-party", "no-such-module", "above-the-project"],
)
def test_a_helper_whose_module_is_not_in_the_project_stays_unknown(tmp_path: Path, importer: str) -> None:
    caller = f"""
        import subprocess
        {importer}

        subprocess.run(["x"], env=child_env())
    """
    files = {"pkg/__init__.py": "", "pkg/mod.py": caller, "somelib.py.txt": _MERGING_HELPER}
    assert _verdicts(tmp_path, files, "pkg/mod.py") == [Verdict.UNKNOWN]


# --- messages, output and exit codes --------------------------------------------------------


def _finding_for(tmp_path: Path, source: str) -> dict[str, object]:
    _write(tmp_path, {"mod.py": source})
    report = check_project(tmp_path)
    assert len(report.findings) == 1
    return report.findings[0].__dict__


@pytest.mark.os_agnostic
def test_a_risky_literal_names_the_merge_it_must_become(tmp_path: Path) -> None:
    finding = _finding_for(tmp_path, 'import subprocess\nsubprocess.run(["x"], env={"PATH": "/bin"})\n')

    assert finding["kind"] == "risky"
    assert "SystemRoot" in str(finding["reason"])
    assert "env={**os.environ, <the same keys>}" in str(finding["remedy"])


@pytest.mark.os_agnostic
def test_an_unknown_parameter_names_its_function_and_what_the_check_follows(tmp_path: Path) -> None:
    finding = _finding_for(tmp_path, "import subprocess\ndef spawn(env):\n    subprocess.run(['x'], env=env)\n")

    assert finding["kind"] == "unknown"
    assert "parameter `env` of spawn()" in str(finding["reason"])
    assert "same-module callers and pytest fixtures" in str(finding["remedy"])
    assert "env={**os.environ, **env}" in str(finding["remedy"])


@pytest.mark.os_agnostic
def test_an_allowlist_without_systemroot_says_to_add_it(tmp_path: Path) -> None:
    finding = _finding_for(tmp_path, _ALLOWLIST.format(extra='"LANG"'))

    assert finding["kind"] == "risky"
    assert 'Add "SYSTEMROOT" to KEEP' in str(finding["remedy"])
    assert "os.environ" in str(finding["remedy"])


@pytest.mark.os_agnostic
def test_an_untraceable_value_points_at_os_environ(tmp_path: Path) -> None:
    finding = _finding_for(tmp_path, "import subprocess\ndef go(cfg):\n    return subprocess.run(['x'], env=cfg.env)\n")

    assert finding["kind"] == "unknown"
    assert "cannot see whether `cfg.env`" in str(finding["reason"])
    assert "env={**os.environ, **cfg.env}" in str(finding["remedy"])


# (env= expression in a function taking `env` or `cfg`, kind, the exact merge the remedy proposes).
_MERGE_SHAPES = [
    pytest.param(
        "env",
        "unknown",
        "env={**os.environ, **env} (if it may be None, keep that case: env=None if env is None else {**os.environ, **env})",
        id="parameter-itself",
    ),
    pytest.param("dict(env)", "unknown", "env={**os.environ, **env}", id="dict-copy-names-the-parameter"),
    pytest.param("env.copy()", "unknown", "env={**os.environ, **env}", id="copy-method-names-the-parameter"),
    pytest.param("copy.copy(env)", "unknown", "env={**os.environ, **env}", id="copy-module-names-the-parameter"),
    pytest.param(
        "child_environment(env)", "unknown", "env={**os.environ, **child_environment(env)}", id="helper-call-as-is"
    ),
    pytest.param(
        "dict(env) if env is not None else None",
        "unknown",
        "env=None if env is None else {**os.environ, **env}",
        id="guarded-copy",
    ),
    pytest.param(
        "None if env is None else dict(env)",
        "unknown",
        "env=None if env is None else {**os.environ, **env}",
        id="guarded-copy-reversed",
    ),
    pytest.param(
        "dict(env) if cfg is not None else None",
        "unknown",
        "env={**os.environ, **(dict(env) if cfg is not None else {})}",
        id="guard-on-another-name-merges-empty",
    ),
    pytest.param("env or None", "unknown", "env={**os.environ, **(env or {})}", id="or-none-merges-empty"),
    pytest.param("cfg.env", "unknown", "env={**os.environ, **cfg.env}", id="untraced-attribute"),
    pytest.param("dict(A='1')", "risky", "env={**os.environ, **dict(A='1')}", id="risky-built-dict"),
]

_SHAPE_MODULE = """\
import copy
import subprocess


def child_environment(env):
    return env


def spawn(env, cfg):
    subprocess.run(["x"], env={expression})
"""


def _proposed_lines(remedy: str) -> list[str]:
    """Every ``env=`` value the remedy offers: the merge, and the None-keeping alternative if any."""
    tail = re.split(r"merge here: |Start from os\.environ: ", remedy)[-1]
    tail = tail.removesuffix(".").removesuffix(" or dict(os.environ, ...)")
    merge, _, alternative = tail.partition(" (if it may be None, keep that case: ")
    lines = [merge, alternative.removesuffix(")")] if alternative else [merge]
    return [line.removeprefix("env=") for line in lines]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("expression", "kind", "merge"), _MERGE_SHAPES)
def test_the_remedy_proposes_a_merge_fitting_the_expression_shape(
    tmp_path: Path, expression: str, kind: str, merge: str
) -> None:
    finding = _finding_for(tmp_path, _SHAPE_MODULE.format(expression=expression))

    assert finding["kind"] == kind
    remedy = str(finding["remedy"])
    assert merge in remedy
    assert remedy.count("is None") == merge.count("is None")


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("expression", "kind", "merge"), _MERGE_SHAPES)
def test_every_line_a_remedy_proposes_is_valid_python(tmp_path: Path, expression: str, kind: str, merge: str) -> None:
    del kind, merge
    finding = _finding_for(tmp_path, _SHAPE_MODULE.format(expression=expression))

    proposed = _proposed_lines(str(finding["remedy"]))
    assert proposed
    for line in proposed:
        ast.parse(line, mode="eval")


def _run_helper(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "bmk.adapters.stagerunner.helpers._envcheck", "--project-dir", str(project), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


@pytest.mark.os_agnostic
def test_json_mode_prints_one_object_and_exits_1_on_findings(tmp_path: Path) -> None:
    _write(tmp_path, {"mod.py": 'import subprocess\nsubprocess.run(["x"], env={"A": "1"})\n', "ok.py": "x = 1\n"})

    done = _run_helper(tmp_path, "--output-format", "json")

    assert done.returncode == 1, done.stderr
    payload = pydantic_core.from_json(done.stdout)
    assert payload["files"] == 2
    [finding] = payload["findings"]
    assert set(finding) == {"path", "line", "call", "expression", "kind", "reason", "remedy"}
    assert (finding["path"], finding["line"], finding["call"], finding["kind"]) == (
        "mod.py",
        2,
        "subprocess.run",
        "risky",
    )


@pytest.mark.os_agnostic
def test_text_mode_prints_location_reason_remedy_and_a_summary(tmp_path: Path) -> None:
    _write(tmp_path, {"mod.py": 'import subprocess\nsubprocess.run(["x"], env={"A": "1"})\n'})

    done = _run_helper(tmp_path)

    assert done.returncode == 1
    lines = done.stdout.splitlines()
    assert lines[0] == "mod.py:2: subprocess.run env={'A': '1'}"
    assert lines[1].startswith("    reason: ")
    assert lines[2].startswith("    remedy: ")
    assert lines[-1] == "envcheck: 1 findings (1 risky, 0 unknown) in 1 .py files"


@pytest.mark.os_agnostic
def test_a_clean_project_and_a_project_without_python_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    clean = tmp_path / "clean"
    _write(clean, {"mod.py": "import os, subprocess\nsubprocess.run(['x'], env={**os.environ})\n"})

    assert main(project_dir=empty) == 0
    assert main(project_dir=clean, output_format=ToolOutputFormat.JSON) == 0
    assert pydantic_core.from_json(capsys.readouterr().out.splitlines()[-1]) == {"findings": [], "files": 1}


@pytest.mark.os_agnostic
def test_examining_no_file_while_the_project_has_python_is_a_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, {"broken.py": "def (:\n"})

    assert main(project_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert "skipped" in err
    assert "examined 0 .py files" in err


@pytest.mark.os_agnostic
def test_an_unparsable_file_is_named_and_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, {"broken.py": "def (:\n", "ok.py": "x = 1\n"})

    assert main(project_dir=tmp_path) == 0
    assert "broken.py" in capsys.readouterr().err


@pytest.mark.os_agnostic
def test_a_gitignored_file_is_not_examined(tmp_path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    subprocess.run([git, "init", "-q", str(tmp_path)], check=True, capture_output=True, timeout=60)
    _write(
        tmp_path,
        {".gitignore": "scratch/\n", "scratch/probe.py": 'import subprocess\nsubprocess.run(["x"], env={"A": "1"})\n'},
    )

    report = check_project(tmp_path)

    assert (report.findings, report.files) == ([], 0)


# --- the stage ------------------------------------------------------------------------------


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("source", "rc"), [("x = 1\n", 0), ('import subprocess\nsubprocess.run(["x"], env={})\n', 1)])
def test_the_stage_runs_the_helper_and_fails_on_a_finding(tmp_path: Path, source: str, rc: int) -> None:
    _write(tmp_path, {"mod.py": source})
    ctx = StageContext(
        project_dir=tmp_path,
        args=(),
        output_format=ToolOutputFormat.JSON,
        python_cmd=sys.executable,
        package_name="x",
        env={},
        show_warnings=True,
    )
    sink = CapturingSink()

    assert run_argv(tools.envcheck_argv(ctx), ctx, sink) == rc
    payload = pydantic_core.from_json(sink.getvalue().splitlines()[-1])
    assert payload["files"] == 1
    assert len(payload["findings"]) == rc
