# Several Nuitka executables per project Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use bitranox:process-agents-subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let `[tool.bmk.nuitka]` list several executables, each with its own entry and optional
extra Nuitka arguments, so one project ships a console program and a window program
(`mytool`, `mytoolw`) from the same code through `bmk build-exe` and `make release`.

**Architecture:** The table, the build plan and the run carry a tuple of executables instead of
one entry; a table without the new `executables` key yields exactly one executable with today's
arguments. `run_builds` loops executables, then targets; `build_targets` gives each executable its
own `DispatchingBuilder` (entry point, arguments) behind one router (`EntryBuilders`) and, for a
clean tree, its own cache entry. Asset names, `release.json` and the smoke step are unchanged; the
`build-exe` manifest adds `entries` and a per-asset `entry`. The original feature design is
`docs/plans/2026-12-03-nuitka-executables-design.md`.

**Tech Stack:** Python 3.10+, pydantic v2 (settings models), pytest, pyright strict, ruff,
import-linter, bmk's own `make test` gate.

## Global Constraints

- **Python floor:** `requires-python = ">=3.10"` (pyproject.toml); CI runs Linux, Windows and
  macOS (`[tool.ci].os`). No 3.11+ only syntax or stdlib.
- **Gate:** `make test` (bmk) is the pass criterion for every task, run as
  `BMK_SKIP_WINDOWS=1 make test` where the Windows stage would need the shared Windows host. Read
  its exit status from its own process (`make test > log 2>&1; echo "rc=$?"`), never through a
  pipe into `tail` or `head`. Never start it in the background with a trailing `&`.
- **`uv.lock`:** `make test` refreshes dependency floors and may rewrite `uv.lock`. Do not stage it
  with a task's commit; if the branch must carry it, commit it on its own as
  `chore(deps): ...` before the branch is merged, never revert it.
- **shfmt:** the gate's tool environment resolves the newest shfmt (3.15 when this plan was
  written), whose output for a `|| {` block differs from 3.14's. Task 0 removes the one such block
  the base holds; do not write new `|| {` blocks in shell files.
- **Public repo:** no company, product, host, share or user names in code, tests, docs or commit
  messages; examples use `mytool` and `mytoolw`.
- **No attribution:** no `Co-Authored-By`, no "Generated with" footer, no Claude or AI mention in
  any commit or text.
- **Commit messages:** written to a file in one call, committed with `git commit -F <file>` in a
  later call.
- **Text:** ASCII punctuation only (no em-dashes, no curly quotes).
- **No version bump, no release, no push.** CHANGELOG entries go under `## [Unreleased]`.
- **Do not edit `skills/devops-bmk/`** in this repo or in the skills marketplace; Task 5 ends with
  the text for it as a hand-off block.
- **Tests:** drive the real entry points (`load_nuitka_project`, `plan_build`, `run_builds`,
  `build_exe`, the release stage); never monkeypatch bmk internals. The only replaced edges are
  the injected builder (`Machine.builder`) and the docker runner (`Machine.docker_runner`, added in
  Task 2), both ports bmk already passes in.

### How a patch step works

Every code and docs change in this plan is a patch block labelled `<!-- patch: LABEL -->`. Save
this helper once, outside the repo, as `$SCRATCH/plan_patch.py` (`$SCRATCH` is a directory you
create for this work; do not use `$TMPDIR`, which can be empty):

```python
"""Write the patch block labelled LABEL in the plan to stdout."""

import sys
from pathlib import Path

plan, label = Path(sys.argv[1]), sys.argv[2]
lines = plan.read_text(encoding="utf-8").splitlines(keepends=True)
start = lines.index(f"<!-- patch: {label} -->\n") + 2
end = lines.index("````\n", start)
sys.stdout.write("".join(lines[start:end]))
```

A step then extracts its block and applies it from the repo root:
`python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md LABEL > "$SCRATCH/LABEL.patch" && git apply "$SCRATCH/LABEL.patch"`.
The blocks were taken from a scratch build of every task; the Self-Review notes show that
applying them in order to `a2b46cb` reproduces each task's tree exactly. If `git apply --check`
refuses a block, STOP: the base moved.

Each task applies its test patch first (RED), then its source patch (GREEN). Test commands use the
project venv: `.venv/bin/python -m pytest -q -p no:cacheprovider <file>`.

## Decisions

Each was taken while building the tasks; the reason follows the decision.

- **D1. One source of truth, no shim.** `BuildPlan` and `NuitkaProject` lose `entry`,
  `entry_point` and `nuitka_args`; they hold `executables` instead (`NuitkaProject` keeps the
  table-wide `nuitka_args`). The tests that pinned the old fields read the same values through
  the new shape (`plan.executables[0]...`); no expected value changes. A compatibility property
  would keep two ways to read the same thing.
- **D2. Build order is executable-major:** every target of the first executable, then the next.
  The release notes, `SHA256SUMS` and the manifest list assets in that order.
- **D3. One router, unchanged protocols.** `EntryBuilders` routes a build to the executable's own
  builder by the `name` argument `TargetBuilder` already has, so `run_builds`, `TargetBuilder` and
  `CachedBuilder` keep their signatures. An injected `Machine.builder` serves every executable.
- **D4. One `run_id` for the whole run.** Builds are sequential; a Linux container is removed after
  each build and the Windows run directory in `finally`, so two executables never share live
  state.
- **D5. Cache key unchanged.** It already covers the entry point and the arguments. Two entries with
  the same entry point and the same arguments share a cache entry; that is harmless because the
  build script and the Windows agent do not use the executable's name inside the build (the name
  only names the output file, and the cache slot is per target).
  Reversed by Group B (R4-F1, R2-F2): each build is given its name as the output file name, which
  Nuitka writes into a Windows binary's version resources when a version-info flag is given, so a
  shared entry shipped the other executable's binary; the cache key now holds the name.
- **D6. `release.json` schema unchanged.** `StagedAsset` (`file`, `target`, `size`, `sha256`,
  `note`) already names each file, and the file name carries the entry; the release notes list
  every file. Adding an `entry` key would break the `extra="forbid"` reader of an older bmk.
- **D7. Manifest keys.** `entry` stays (the first executable's), `entries` lists all, each asset and
  each failure gains `entry`. Single-executable consumers see every key they saw before with the
  same meaning.
- **D8. Failure lines name the executable only when several are planned**
  (`FailedTarget.label(several=...)`), so single-executable output stays byte-identical.
- **D9. Item validation.** An item is `{ entry = "...", nuitka-args = [...] }` with
  `extra="forbid"` and no `populate_by_name` (written only as TOML, so `nuitka_args` is a
  misspelling). The reserved-flag check is shared with the table. `entry` beside `executables` is
  refused by presence (`entry = ""` counts), so an empty `entry` cannot slip through.
- **D10. `--entry X`** builds X alone: with its own arguments when the table lists X, otherwise
  with the table-wide arguments only (and bmk's package-data flag for X's package).
- **D11. A docker port on `Machine`** (`docker_runner`, default `docker_run`) is the test seam that
  lets `build_exe` run the production `DispatchingBuilder` per executable without docker; it is
  the external edge, not a bmk internal.
- **D12. Smoke step unchanged.** Every build runs the executable with `--version` and needs exit 0;
  a window program (`--windows-console-mode=disable`) gets the same check, documented in Task 5.
  `agent.ps1` and `linux_build.sh` are not touched. Nuitka's own option parser accepts
  `--windows-console-mode` on non-Windows targets and acts on it only on Windows (read in the
  Nuitka 4.4.1 source, `Options.py`; not exercised by a build).

## File structure

- `src/bmk/adapters/stagerunner/nuitka/settings.py`: the `[tool.bmk.nuitka]` models; gains
  `NuitkaExecutable`, the item model `_ExecutableTable`, the list checks.
- `src/bmk/adapters/stagerunner/nuitka/plan.py`: `ExecutablePlan`, per-executable arguments and the
  `--entry` choice.
- `src/bmk/adapters/stagerunner/nuitka/run.py`: the executable x target loop; `entry` on
  `BuiltAsset` and `FailedTarget`; `FailedTarget.label`.
- `src/bmk/adapters/stagerunner/nuitka/builders.py`: `EntryBuilders`.
- `src/bmk/adapters/stagerunner/nuitka/command.py`: one production builder and cache entry per
  executable, `Machine.docker_runner`, the manifest.
- `src/bmk/adapters/stagerunner/nuitka/release.py`: failure lines.
- `src/bmk/adapters/cli/commands/buildexe_cmd.py`: `--entry` help text.
- Docs: `docs/pyproject-reference.md`, `docs/cli-reference.md`, `CHANGELOG.md`.

---
### Task 0: Keep the probe script stable across shfmt versions

The base commit `a2b46cb` does not pass `make test` with the shfmt the gate resolves today
(shfmt-py 4.3.0, shfmt 3.15.0; `uv.lock` pins 4.2.0, 3.14.1): 3.15 indents the `|| {` block in
`docs/plans/nuitka-probe/build.sh` one level deeper, and 3.14 and 3.12 reject 3.15's output. An
`if ! ...; then ... fi` formats the same in 3.12, 3.14.1 and 3.15.0 (checked with all three; the
original file under 3.15 gives rc 1).

**Files:**
- Modify: `docs/plans/nuitka-probe/build.sh`

**Interfaces:**
- Consumes: nothing.
- Produces: nothing; a green base for the later tasks.

**Out of scope** - do NOT touch, though they look related:
- `uv.lock` / `pyproject.toml` pins of shfmt-py - the gate's tool environment, not the project
  lock, decides the shfmt version; pinning would only hide the next formatter change.
- `src/bmk/adapters/stagerunner/nuitka/linux_build.sh` - formats the same under every version.

**STOP conditions** - stop and report rather than improvise, if:
- `git apply --check` refuses the block (the file changed on the base);
- `make test` fails at this task's state on anything but this file.

- [ ] **Step 1: Rewrite the build failure block as an if statement**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t0 > "$SCRATCH/t0.patch" && git apply --check "$SCRATCH/t0.patch" && git apply "$SCRATCH/t0.patch" && git status --short`

<!-- patch: t0 -->
````diff
diff --git a/docs/plans/nuitka-probe/build.sh b/docs/plans/nuitka-probe/build.sh
index 54a6537..3448040 100644
--- a/docs/plans/nuitka-probe/build.sh
+++ b/docs/plans/nuitka-probe/build.sh
@@ -38,12 +38,12 @@ module=${entry%%:*}
 func=${entry#*:}
 printf 'import sys\nfrom %s import %s\nsys.exit(%s())\n' "$module" "$func" "$func" >/tmp/launcher.py
 /tmp/venv/bin/python -m nuitka --version | head -1 | sed 's/^/PROBE nuitka /'
-/tmp/venv/bin/python -m nuitka --mode=onefile --assume-yes-for-downloads \
-    --output-dir=/tmp/build --output-filename="$name" /tmp/launcher.py >/tmp/nuitka.log 2>&1 || {
+if ! /tmp/venv/bin/python -m nuitka --mode=onefile --assume-yes-for-downloads \
+    --output-dir=/tmp/build --output-filename="$name" /tmp/launcher.py >/tmp/nuitka.log 2>&1; then
     echo "PROBE BUILD FAILED"
     tail -40 /tmp/nuitka.log
     exit 1
-}
+fi
 end=$(date +%s)
 echo "PROBE build seconds $((end - start))"
 ls -l "/tmp/build/$name" | awk '{print "PROBE size", $5}'
````

- [ ] **Step 2: Run the whole gate at this task's state**

Run: `BMK_SKIP_WINDOWS=1 make test > "$SCRATCH/gate-t0.log" 2>&1; echo "rc=$?"`, then read
`$SCRATCH/gate-t0.log`.

Expected: `rc=0`, and the log holds `{"result":"pass","stages":6,"scripts":15}`.
- [ ] **Step 3: Write the commit message to a file**

Write this text, unchanged, to `$SCRATCH/msg0.txt` with your editor or the Write tool (never
`git commit -m`; the text holds backticks):

```text
chore(docs): keep the nuitka probe script stable across shfmt 3.12 to 3.15

shfmt 3.15 (shfmt-py 4.3.0) indents a '|| {' block one level deeper than
3.14 and older, and each version rejects the other's output, so the shell
linter stage of make test failed on docs/plans/nuitka-probe/build.sh with
the newest shfmt. An 'if ! ...; then ... fi' formats the same in all of them.
```

- [ ] **Step 4: Commit**

Run (a separate call from the step above):
`git add docs/plans/nuitka-probe/build.sh && git commit -F "$SCRATCH/msg0.txt" && git show --stat HEAD`

Expected: the stat lists exactly the files under **Files:** above (plus nothing else; `uv.lock`
is not in it, see Global Constraints).

### Task 1: Carry a list of executables through the plan and the run

A pure restructuring: one executable per table, same arguments, same output; the run, the builders
and the cache are ready for several.

**Files:**
- Modify: `src/bmk/adapters/stagerunner/nuitka/settings.py`
- Modify: `src/bmk/adapters/stagerunner/nuitka/plan.py`
- Modify: `src/bmk/adapters/stagerunner/nuitka/run.py`
- Modify: `src/bmk/adapters/stagerunner/nuitka/builders.py`
- Modify: `src/bmk/adapters/stagerunner/nuitka/command.py`
- Test: `tests/test_nuitka_settings.py`, `tests/test_nuitka_plan.py`, `tests/test_nuitka_run.py`,
  `tests/test_nuitka_builders.py`, `tests/nuitka_e2e_project.py`

**Interfaces:**
- Consumes: nothing new.
- Produces:
  - `settings.NuitkaExecutable(BaseModel, frozen)`: `entry: str`, `entry_point: str`,
    `nuitka_args: tuple[str, ...] = ()` (in `__all__`).
  - `settings.NuitkaProject`: `targets: tuple[ExeTarget, ...]`,
    `executables: tuple[NuitkaExecutable, ...]`, `nuitka_args: tuple[str, ...] = ()` (table-wide),
    `include_package_data: bool = True`. `entry` and `entry_point` are gone.
  - `plan.ExecutablePlan(NamedTuple)`: `entry: str`, `entry_point: str`,
    `nuitka_args: tuple[str, ...] = ()` (the full argument list for that executable, bmk's
    package-data flag first). In `__all__`.
  - `plan.BuildPlan(NamedTuple)`: `targets`, `executables: tuple[ExecutablePlan, ...]`, `version`,
    `dirty`.
  - `plan._executable_plan(executable: NuitkaExecutable, shared: tuple[str, ...], *, with_data: bool) -> ExecutablePlan`
    (private; Task 2 calls it from `plan_build`).
  - `run.BuiltAsset(entry, target, path, glibc, size, sha256)` and
    `run.FailedTarget(entry, target, problem, tail=())`: `entry` is the new first field.
  - `builders.EntryBuilders(by_entry: Mapping[str, TargetBuilder])`, frozen dataclass, callable as a
    `TargetBuilder`; routes by `name`. In `__all__`.
  - `command._entry_builders(plan, production, *, settings, tree, cache_root) -> EntryBuilders`.

**Out of scope** - do NOT touch, though they look related:
- `cache.py` - the key already covers entry point and arguments (Decision D5).
- `staged.py` / `release.json` - schema unchanged (Decision D6).
- `linux.py`, `linux_build.sh`, `agent.ps1`, `windows_build.py` - a build still receives one name,
  one entry point, one argument list.

**STOP conditions** - stop and report rather than improvise, if:
- the code at the paths above does not match the patch context (`git apply --check` refuses);
- a step's verification fails twice after one reasonable fix attempt;
- the change turns out to need a file that is not listed in **Files:**;
- any existing test needs an expected VALUE changed (only accessors may change here).

- [ ] **Step 1: Change the tests to the new shape and add the run and router tests**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t1-tests > "$SCRATCH/t1-tests.patch" && git apply --check "$SCRATCH/t1-tests.patch" && git apply "$SCRATCH/t1-tests.patch" && git status --short`

<!-- patch: t1-tests -->
````diff
diff --git a/tests/nuitka_e2e_project.py b/tests/nuitka_e2e_project.py
index 33f8dce..6a087d5 100644
--- a/tests/nuitka_e2e_project.py
+++ b/tests/nuitka_e2e_project.py
@@ -81,4 +81,4 @@ def planned_nuitka_args(root: Path) -> tuple[str, ...]:
     config = load_pyproject_config(root / "pyproject.toml")
     paths = BuildPaths(docker=True, windows=True)
     plan = plan_build(config, requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=paths)
-    return plan.nuitka_args
+    return plan.executables[0].nuitka_args
diff --git a/tests/test_nuitka_builders.py b/tests/test_nuitka_builders.py
index b8d72e3..6c2d08c 100644
--- a/tests/test_nuitka_builders.py
+++ b/tests/test_nuitka_builders.py
@@ -9,7 +9,8 @@ from typing import TYPE_CHECKING
 import pytest
 
 from bmk.adapters.stagerunner.bounded import Bounded
-from bmk.adapters.stagerunner.nuitka.builders import DispatchingBuilder
+from bmk.adapters.stagerunner.nuitka.builders import DispatchingBuilder, EntryBuilders
+from bmk.adapters.stagerunner.nuitka.result import BuildResult
 from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
 from bmk.adapters.stagerunner.output import CapturingSink, OutputSink
 from bmk.adapters.stagerunner.windows.gate import (
@@ -25,6 +26,8 @@ from bmk.domain.exe_target import ExeTarget
 if TYPE_CHECKING:
     from collections.abc import Callable
 
+    from bmk.adapters.stagerunner.nuitka.run import TargetBuilder
+
 
 class _FakeDocker:
     def __init__(self) -> None:
@@ -140,3 +143,24 @@ def test_a_missing_build_path_is_a_failed_result_not_a_crash(
 
     assert not result.ok
     assert reason in result.problem
+
+
+def _labelled(label: str, calls: list[tuple[str, str]]) -> TargetBuilder:
+    def build(target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
+        del source_dir, out_dir
+        calls.append((label, name))
+        return BuildResult(ok=False, problem=f"{label} {target.name}")
+
+    return build
+
+
+@pytest.mark.os_agnostic
+def test_each_executable_goes_to_the_builder_made_for_it(tmp_path: Path) -> None:
+    calls: list[tuple[str, str]] = []
+    builder = EntryBuilders({"mytool": _labelled("console", calls), "mytoolw": _labelled("window", calls)})
+    target = ExeTarget.parse("windows-x86_64")
+
+    problems = [builder(target, source_dir=tmp_path, out_dir=tmp_path, name=n).problem for n in ("mytoolw", "mytool")]
+
+    assert problems == ["window windows-x86_64", "console windows-x86_64"]
+    assert calls == [("window", "mytoolw"), ("console", "mytool")]
diff --git a/tests/test_nuitka_plan.py b/tests/test_nuitka_plan.py
index 15030ee..6742a39 100644
--- a/tests/test_nuitka_plan.py
+++ b/tests/test_nuitka_plan.py
@@ -7,7 +7,7 @@ from typing import Any
 import pytest
 
 from bmk.adapters.stagerunner.helpers._toml_config import PyprojectConfig
-from bmk.adapters.stagerunner.nuitka.plan import BuildPaths, plan_build
+from bmk.adapters.stagerunner.nuitka.plan import BuildPaths, BuildPlan, ExecutablePlan, plan_build
 from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
 from bmk.domain.errors import ConfigurationError, InvalidProjectVersionError, RefusalError
 from bmk.domain.exe_target import ExeTarget
@@ -36,6 +36,11 @@ def _targets(*names: str) -> tuple[ExeTarget, ...]:
     return tuple(ExeTarget.parse(name) for name in names)
 
 
+def _only(plan: BuildPlan) -> ExecutablePlan:
+    assert len(plan.executables) == 1
+    return plan.executables[0]
+
+
 @pytest.mark.os_agnostic
 def test_the_table_decides_targets_entry_and_extra_arguments() -> None:
     table = {
@@ -49,8 +54,8 @@ def test_the_table_decides_targets_entry_and_extra_arguments() -> None:
     )
 
     assert plan.targets == _targets("windows-x86_64", "linux-x86_64-manylinux")
-    assert (plan.entry, plan.entry_point) == ("mytool-admin", "mytool.admin:main")
-    assert plan.nuitka_args == ("--include-package-data=mytool", "--lto=no")
+    assert (_only(plan).entry, _only(plan).entry_point) == ("mytool-admin", "mytool.admin:main")
+    assert _only(plan).nuitka_args == ("--include-package-data=mytool", "--lto=no")
     assert (plan.version, plan.dirty) == ("1.2.3", False)
 
 
@@ -65,7 +70,7 @@ def test_the_entry_package_s_data_files_are_included_by_default() -> None:
         paths=_ALL_PATHS,
     )
 
-    assert plan.nuitka_args == ("--include-package-data=mytool",)
+    assert _only(plan).nuitka_args == ("--include-package-data=mytool",)
 
 
 @pytest.mark.os_agnostic
@@ -76,7 +81,7 @@ def test_include_package_data_false_leaves_the_package_data_out() -> None:
         _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
     )
 
-    assert plan.nuitka_args == ("--lto=no",)
+    assert _only(plan).nuitka_args == ("--lto=no",)
 
 
 @pytest.mark.os_agnostic
@@ -92,7 +97,7 @@ def test_a_project_that_names_its_package_data_itself_gets_no_second_flag(own: s
         _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
     )
 
-    assert plan.nuitka_args == (own,)
+    assert _only(plan).nuitka_args == (own,)
 
 
 @pytest.mark.os_agnostic
@@ -103,7 +108,7 @@ def test_another_package_s_data_flag_does_not_replace_the_entry_package_s() -> N
         _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
     )
 
-    assert plan.nuitka_args == ("--include-package-data=mytool", "--include-package-data=mytoolkit")
+    assert _only(plan).nuitka_args == ("--include-package-data=mytool", "--include-package-data=mytoolkit")
 
 
 @pytest.mark.os_agnostic
@@ -120,7 +125,7 @@ def test_requested_targets_replace_the_table_and_keep_its_entry() -> None:
     )
 
     assert plan.targets == _targets("linux-x86_64-debian-bookworm")
-    assert (plan.entry, plan.dirty) == ("mytool-admin", True)
+    assert (_only(plan).entry, plan.dirty) == ("mytool-admin", True)
 
 
 @pytest.mark.os_agnostic
@@ -129,8 +134,8 @@ def test_a_project_without_the_table_builds_a_requested_target_from_its_first_sc
         _config(), requested=("windows-x86_64",), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
     )
 
-    assert (plan.entry, plan.entry_point) == ("mytool", "mytool.cli:main")
-    assert plan.nuitka_args == ("--include-package-data=mytool",)
+    assert (_only(plan).entry, _only(plan).entry_point) == ("mytool", "mytool.cli:main")
+    assert _only(plan).nuitka_args == ("--include-package-data=mytool",)
 
 
 @pytest.mark.os_agnostic
@@ -144,7 +149,7 @@ def test_an_explicit_entry_wins_over_the_table() -> None:
         paths=_ALL_PATHS,
     )
 
-    assert plan.entry_point == "mytool.cli:main"
+    assert _only(plan).entry_point == "mytool.cli:main"
 
 
 @pytest.mark.os_agnostic
diff --git a/tests/test_nuitka_run.py b/tests/test_nuitka_run.py
index dab04b6..5f89baf 100644
--- a/tests/test_nuitka_run.py
+++ b/tests/test_nuitka_run.py
@@ -7,7 +7,7 @@ from typing import TYPE_CHECKING
 
 import pytest
 
-from bmk.adapters.stagerunner.nuitka.plan import BuildPlan
+from bmk.adapters.stagerunner.nuitka.plan import BuildPlan, ExecutablePlan
 from bmk.adapters.stagerunner.nuitka.result import BuildResult, measure
 from bmk.adapters.stagerunner.nuitka.run import run_builds
 from bmk.domain.enums import ExeOS
@@ -19,11 +19,10 @@ if TYPE_CHECKING:
 _GLIBC = {"manylinux": "2.28", "manylinux_2_28": "2.28", "debian": "2.41"}
 
 
-def _plan(*names: str, dirty: bool = False) -> BuildPlan:
+def _plan(*names: str, dirty: bool = False, entries: tuple[str, ...] = ("mytool",)) -> BuildPlan:
     return BuildPlan(
         targets=tuple(ExeTarget.parse(name) for name in names),
-        entry="mytool",
-        entry_point="mytool.cli:main",
+        executables=tuple(ExecutablePlan(entry=entry, entry_point="mytool.cli:main") for entry in entries),
         version="1.2.3",
         dirty=dirty,
     )
@@ -42,9 +41,11 @@ class _FakeBuilder:
     def __init__(self, *, failing: tuple[str, ...] = ()) -> None:
         self.failing = failing
         self.seen: list[tuple[str, list[str]]] = []
+        self.names: list[str] = []
 
     def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
         self.seen.append((target.name, sorted(p.relative_to(source_dir).as_posix() for p in source_dir.rglob("*.py"))))
+        self.names.append(name)
         if target.name in self.failing:
             return BuildResult(ok=False, problem=f"{target.name} broke", tail=("last line",))
         out_dir.mkdir(parents=True, exist_ok=True)
@@ -80,6 +81,51 @@ def test_each_target_lands_under_its_asset_name_with_its_facts(tmp_path: Path) -
     assert [seen for _, seen in builder.seen] == [["src/mytool/cli.py"], ["src/mytool/cli.py"]]
 
 
+@pytest.mark.os_agnostic
+def test_every_executable_is_built_for_every_target_under_its_own_name(tmp_path: Path) -> None:
+    builder = _FakeBuilder()
+
+    report = run_builds(
+        _plan("windows-x86_64", "linux-x86_64-debian", entries=("mytool", "mytoolw")),
+        project_dir=_project(tmp_path / "proj"),
+        work_root=tmp_path / "work",
+        out_dir=tmp_path / "dist",
+        builder=builder,
+        run_id="r1",
+    )
+
+    assert report.failed == ()
+    assert [(a.entry, a.target.name, a.path.name) for a in report.built] == [
+        ("mytool", "windows-x86_64", "mytool-1.2.3-windows-x86_64.exe"),
+        ("mytool", "linux-x86_64-debian", "mytool-1.2.3-linux-x86_64-glibc2.41"),
+        ("mytoolw", "windows-x86_64", "mytoolw-1.2.3-windows-x86_64.exe"),
+        ("mytoolw", "linux-x86_64-debian", "mytoolw-1.2.3-linux-x86_64-glibc2.41"),
+    ]
+    assert builder.names == ["mytool", "mytool", "mytoolw", "mytoolw"]
+    assert len(builder.seen) == 4
+
+
+@pytest.mark.os_agnostic
+def test_a_target_failing_for_one_executable_does_not_stop_the_next_executable(tmp_path: Path) -> None:
+    report = run_builds(
+        _plan("linux-x86_64-manylinux", "windows-x86_64", entries=("mytool", "mytoolw")),
+        project_dir=_project(tmp_path / "proj"),
+        work_root=tmp_path / "work",
+        out_dir=tmp_path / "dist",
+        builder=_FakeBuilder(failing=("linux-x86_64-manylinux",)),
+        run_id="r1",
+    )
+
+    assert [(a.entry, a.target.name) for a in report.built] == [
+        ("mytool", "windows-x86_64"),
+        ("mytoolw", "windows-x86_64"),
+    ]
+    assert [(f.entry, f.target.name, f.problem) for f in report.failed] == [
+        ("mytool", "linux-x86_64-manylinux", "linux-x86_64-manylinux broke"),
+        ("mytoolw", "linux-x86_64-manylinux", "linux-x86_64-manylinux broke"),
+    ]
+
+
 @pytest.mark.os_agnostic
 def test_a_dirty_tree_marks_every_asset(tmp_path: Path) -> None:
     report = run_builds(
diff --git a/tests/test_nuitka_settings.py b/tests/test_nuitka_settings.py
index 6d46113..df6d450 100644
--- a/tests/test_nuitka_settings.py
+++ b/tests/test_nuitka_settings.py
@@ -7,6 +7,7 @@ from typing import Any
 import pytest
 
 from bmk.adapters.stagerunner.nuitka.settings import (
+    NuitkaExecutable,
     NuitkaSettings,
     load_nuitka_project,
     parse_nuitka_settings,
@@ -41,8 +42,7 @@ def test_the_table_reads_targets_entry_and_extra_arguments() -> None:
 
     assert project is not None
     assert project.targets == (ExeTarget.parse("windows-x86_64"), ExeTarget.parse("linux-x86_64-debian"))
-    assert project.entry == "mytool-admin"
-    assert project.entry_point == "mytool.admin:run"
+    assert project.executables == (NuitkaExecutable(entry="mytool-admin", entry_point="mytool.admin:run"),)
     assert project.nuitka_args == ("--include-package-data=mytool",)
     assert project.include_package_data is True
 
@@ -62,7 +62,7 @@ def test_without_an_entry_the_first_console_script_is_built() -> None:
     project = load_nuitka_project({"nuitka": {"targets": ["windows-x86_64"]}}, scripts=_SCRIPTS)
 
     assert project is not None
-    assert (project.entry, project.entry_point) == ("mytool", "mytool.cli:main")
+    assert project.executables == (NuitkaExecutable(entry="mytool", entry_point="mytool.cli:main"),)
 
 
 @pytest.mark.os_agnostic
````

- [ ] **Step 2: Run the tests to see them fail**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_nuitka_run.py tests/test_nuitka_builders.py tests/test_nuitka_plan.py tests/test_nuitka_settings.py`

Expected: collection errors, for example
`ImportError: cannot import name 'ExecutablePlan' from 'bmk.adapters.stagerunner.nuitka.plan'` and
`cannot import name 'NuitkaExecutable' from 'bmk.adapters.stagerunner.nuitka.settings'`. (This task
only reshapes; the behaviour it adds is pinned at assertion level by the mutation arms T1-A1 to
T1-A5 below.)

- [ ] **Step 3: Reshape the models, the plan, the run, the router and the command**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t1-src > "$SCRATCH/t1-src.patch" && git apply --check "$SCRATCH/t1-src.patch" && git apply "$SCRATCH/t1-src.patch" && git status --short`

<!-- patch: t1-src -->
````diff
diff --git a/src/bmk/adapters/stagerunner/nuitka/builders.py b/src/bmk/adapters/stagerunner/nuitka/builders.py
index 684c508..30255d4 100644
--- a/src/bmk/adapters/stagerunner/nuitka/builders.py
+++ b/src/bmk/adapters/stagerunner/nuitka/builders.py
@@ -2,6 +2,7 @@
 
 Contents:
     * :class:`DispatchingBuilder` - a :class:`~.run.TargetBuilder` over both build paths.
+    * :class:`EntryBuilders` - a :class:`~.run.TargetBuilder` that hands each executable to its own builder.
 """
 
 from __future__ import annotations
@@ -17,6 +18,7 @@ from .result import BuildResult
 from .windows import WindowsBuildRequest, build_windows
 
 if TYPE_CHECKING:
+    from collections.abc import Mapping
     from pathlib import Path
 
     from bmk.domain.exe_target import ExeTarget
@@ -25,9 +27,10 @@ if TYPE_CHECKING:
     from ..windows.gate import RemoteRunner
     from ..windows.settings import WindowsSettings
     from .linux import DockerRun
+    from .run import TargetBuilder
     from .settings import NuitkaSettings
 
-__all__ = ["DispatchingBuilder"]
+__all__ = ["DispatchingBuilder", "EntryBuilders"]
 
 
 @dataclass(frozen=True)
@@ -102,3 +105,19 @@ class DispatchingBuilder:
             nuitka_args=self.nuitka_args,
         )
         return build_linux(request, self.settings, run=self.docker, uv_binary=self.uv_binary, sink=self.sink)
+
+
+@dataclass(frozen=True)
+class EntryBuilders:
+    """Builds each executable of a run with the builder made for it (its entry point, its arguments).
+
+    Attributes:
+        by_entry: One builder per executable, keyed by the executable's entry; the run passes the
+            entry as the binary's ``name``.
+    """
+
+    by_entry: Mapping[str, TargetBuilder]
+
+    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
+        """Build ``target`` for the executable named ``name`` with that executable's builder."""
+        return self.by_entry[name](target, source_dir=source_dir, out_dir=out_dir, name=name)
diff --git a/src/bmk/adapters/stagerunner/nuitka/command.py b/src/bmk/adapters/stagerunner/nuitka/command.py
index 93ec193..abf0a08 100644
--- a/src/bmk/adapters/stagerunner/nuitka/command.py
+++ b/src/bmk/adapters/stagerunner/nuitka/command.py
@@ -42,7 +42,7 @@ from ..helpers._toml_config import load_pyproject_config
 from ..output import PassthroughSink
 from ..windows.gate import WindowsRefusedError, read_password, share_relative_path
 from ..windows.settings import parse_windows_config
-from .builders import DispatchingBuilder
+from .builders import DispatchingBuilder, EntryBuilders
 from .cache import CachedBuilder, cache_key, prune_cache
 from .linux import image_for
 from .plan import BuildPaths, BuildPlan, plan_build
@@ -53,8 +53,11 @@ if sys.platform != "win32":  # the caller's ids exist only on POSIX; docker on W
     from os import getgid, getuid
 
 if TYPE_CHECKING:
+    from collections.abc import Callable
+
     from ..output import OutputSink, SupportsWrite
     from ..windows.settings import WindowsConfig, WindowsSettings
+    from .plan import ExecutablePlan
 
 __all__ = [
     "BuildExeOptions",
@@ -188,21 +191,22 @@ def build_targets(
     work_root = state / "nuitka"
     password = _windows_password(plan, windows.settings, work_root)
     run_id = uuid.uuid4().hex[:12]
-    builder = machine.builder or DispatchingBuilder(
-        settings=settings,
-        run_id=run_id,
-        entry_point=plan.entry_point,
-        sink=sink,
-        nuitka_args=plan.nuitka_args,
-        uv_binary=machine.uv_binary,
-        owner=machine.owner,
-        windows=windows.settings,
-        password=password,
-    )
+
+    def production(executable: ExecutablePlan) -> TargetBuilder:
+        return machine.builder or DispatchingBuilder(
+            settings=settings,
+            run_id=run_id,
+            entry_point=executable.entry_point,
+            sink=sink,
+            nuitka_args=executable.nuitka_args,
+            uv_binary=machine.uv_binary,
+            owner=machine.owner,
+            windows=windows.settings,
+            password=password,
+        )
+
     cache_root = work_root / "cache"
-    if tree is not None:
-        key = cache_key(tree, settings=settings, entry_point=plan.entry_point, nuitka_args=plan.nuitka_args)
-        builder = CachedBuilder(builder, entry_dir=cache_root / key)
+    builder = _entry_builders(plan, production, settings=settings, tree=tree, cache_root=cache_root)
     report = run_builds(
         plan, project_dir=project_dir, work_root=work_root, out_dir=request.out_dir, builder=builder, run_id=run_id
     )
@@ -250,6 +254,27 @@ def build_exe(
     return 1 if outcome.report.failed else 0
 
 
+def _entry_builders(
+    plan: BuildPlan,
+    production: Callable[[ExecutablePlan], TargetBuilder],
+    *,
+    settings: NuitkaSettings,
+    tree: str | None,
+    cache_root: Path,
+) -> EntryBuilders:
+    """One builder per executable; for a clean tree each reads and fills its own cache entry."""
+    builders: dict[str, TargetBuilder] = {}
+    for executable in plan.executables:
+        builder = production(executable)
+        if tree is not None:
+            key = cache_key(
+                tree, settings=settings, entry_point=executable.entry_point, nuitka_args=executable.nuitka_args
+            )
+            builder = CachedBuilder(builder, entry_dir=cache_root / key)
+        builders[executable.entry] = builder
+    return EntryBuilders(builders)
+
+
 def _windows_password(plan: BuildPlan, windows: WindowsSettings | None, work_root: Path) -> str:
     """The share password when a Windows target is planned, after checking the host can reach the work root."""
     if windows is None or not any(target.os is ExeOS.WINDOWS for target in plan.targets):
@@ -274,7 +299,7 @@ def _render(plan: BuildPlan, report: RunReport, *, human: bool) -> str:
         return "".join(f"{line}\n" for line in lines)
     document = {
         "ok": not report.failed,
-        "entry": plan.entry,
+        "entry": plan.executables[0].entry,
         "version": plan.version,
         "dirty": plan.dirty,
         "assets": [
diff --git a/src/bmk/adapters/stagerunner/nuitka/plan.py b/src/bmk/adapters/stagerunner/nuitka/plan.py
index a18fc13..2edb8ae 100644
--- a/src/bmk/adapters/stagerunner/nuitka/plan.py
+++ b/src/bmk/adapters/stagerunner/nuitka/plan.py
@@ -7,7 +7,8 @@ path for. The last kind names every such target in one message rather than the f
 
 Contents:
     * :class:`BuildPaths` - which build paths this machine has.
-    * :class:`BuildPlan` - the resolved targets, entry, version and extra Nuitka arguments.
+    * :class:`ExecutablePlan` - one executable: its entry and its full extra Nuitka arguments.
+    * :class:`BuildPlan` - the resolved targets, executables and version.
     * :func:`plan_build` - resolve and refuse.
 """
 
@@ -20,13 +21,13 @@ from bmk.domain.errors import ConfigurationError, RefusalError
 from bmk.domain.exe_target import ExeTarget, ExeTargetError
 from bmk.domain.version import parse_project_version
 
-from .settings import load_nuitka_project, require_build_python, resolve_entry
+from .settings import NuitkaExecutable, load_nuitka_project, require_build_python, resolve_entry
 
 if TYPE_CHECKING:
     from ..helpers._toml_config import PyprojectConfig
     from .settings import NuitkaSettings
 
-__all__ = ["BuildPaths", "BuildPlan", "plan_build"]
+__all__ = ["BuildPaths", "BuildPlan", "ExecutablePlan", "plan_build"]
 
 _PYTHON_CLASSIFIER = "Programming Language :: Python :: "
 _PACKAGE_DATA = "--include-package-data="
@@ -47,25 +48,36 @@ class BuildPaths(NamedTuple):
     windows_refused: tuple[str, ...] = ()
 
 
+class ExecutablePlan(NamedTuple):
+    """One executable of a run, built for every target of the run.
+
+    Attributes:
+        entry: The console script it runs; it names its asset files.
+        entry_point: That script's ``module:function``.
+        nuitka_args: The Nuitka arguments beyond bmk's fixed ones: the entry package's data flag
+            (unless the table turns it off or names it itself), then the table's arguments for
+            every executable, then this executable's own.
+    """
+
+    entry: str
+    entry_point: str
+    nuitka_args: tuple[str, ...] = ()
+
+
 class BuildPlan(NamedTuple):
     """One run's executables.
 
     Attributes:
         targets: The targets, in the order they were listed.
-        entry: The console script the executables run; it names the asset files.
-        entry_point: That script's ``module:function``.
+        executables: The executables, in the order they were listed; each is built for every target.
         version: The project's version.
         dirty: The working tree has uncommitted changes, so the assets carry ``+dirty``.
-        nuitka_args: The Nuitka arguments beyond bmk's fixed ones: the entry package's data flag
-            (unless the table turns it off or names it itself), then the table's own arguments.
     """
 
     targets: tuple[ExeTarget, ...]
-    entry: str
-    entry_point: str
+    executables: tuple[ExecutablePlan, ...]
     version: str
     dirty: bool
-    nuitka_args: tuple[str, ...] = ()
 
 
 def plan_build(
@@ -106,22 +118,28 @@ def plan_build(
     version = str(parse_project_version(config.project.version))
     if entry or table is None:
         name, entry_point = resolve_entry(entry, scripts=scripts)
+        chosen: tuple[NuitkaExecutable, ...] = (NuitkaExecutable(entry=name, entry_point=entry_point),)
     else:
-        name, entry_point = table.entry, table.entry_point
+        chosen = table.executables
     require_build_python(_declared_minors(config.project.classifiers), python=settings.python)
     _require_build_paths(targets, paths)
-    own_args = table.nuitka_args if table else ()
+    shared = table.nuitka_args if table else ()
     with_data = table.include_package_data if table else True
     return BuildPlan(
         targets=targets,
-        entry=name,
-        entry_point=entry_point,
+        executables=tuple(_executable_plan(executable, shared, with_data=with_data) for executable in chosen),
         version=version,
         dirty=dirty,
-        nuitka_args=_package_data_args(entry_point, own_args) + own_args if with_data else own_args,
     )
 
 
+def _executable_plan(executable: NuitkaExecutable, shared: tuple[str, ...], *, with_data: bool) -> ExecutablePlan:
+    """One executable's plan: its own arguments after the table's, the package-data flag first."""
+    own_args = shared + executable.nuitka_args
+    data = _package_data_args(executable.entry_point, own_args) if with_data else ()
+    return ExecutablePlan(entry=executable.entry, entry_point=executable.entry_point, nuitka_args=data + own_args)
+
+
 def _package_data_args(entry_point: str, own_args: tuple[str, ...]) -> tuple[str, ...]:
     """The flag that ships the entry package's data files, unless the project names that package itself.
 
diff --git a/src/bmk/adapters/stagerunner/nuitka/run.py b/src/bmk/adapters/stagerunner/nuitka/run.py
index af329c4..d535aba 100644
--- a/src/bmk/adapters/stagerunner/nuitka/run.py
+++ b/src/bmk/adapters/stagerunner/nuitka/run.py
@@ -1,17 +1,18 @@
-"""One build run: stage the source once, build every target, put each binary under its asset name.
+"""One build run: stage the source once, build every executable for every target, name each binary.
 
-The source is staged into ``<work_root>/work-<run_id>/src`` and every target builds into ``out``
-beside it, one after the other, so the Windows host reaches both through the share when the work
+The source is staged into ``<work_root>/work-<run_id>/src`` and every executable builds for every
+target into ``out`` beside it, one after the other (all targets of the first executable, then the
+next executable), so the Windows host reaches both through the share when the work
 root lies below it. A successful binary is moved into the output directory under its asset name
 before the next target builds; the whole work directory is removed afterwards, also when a build
 fails or the run is interrupted.
 
-A failed target does not stop the others: the report lists what was built and what failed, and
+A failed build does not stop the others: the report lists what was built and what failed, and
 the caller decides the exit code. Two targets whose binaries would share one asset name (two
 Linux bases on the same glibc) never overwrite each other: the later one is reported as failed.
 
 Contents:
-    * :class:`TargetBuilder` - builds one target (the Linux or the Windows builder, wired by the caller).
+    * :class:`TargetBuilder` - builds one target of one executable (wired by the caller).
     * :class:`BuiltAsset`, :class:`FailedTarget`, :class:`RunReport` - what a run produced.
     * :func:`run_builds` - run one plan.
 """
@@ -37,7 +38,11 @@ __all__ = ["BuiltAsset", "FailedTarget", "RunReport", "TargetBuilder", "run_buil
 
 
 class TargetBuilder(Protocol):
-    """Builds one target from the staged source into ``out_dir``, the binary named ``name``."""
+    """Builds one target from the staged source into ``out_dir``, the binary named ``name``.
+
+    ``name`` is the executable's entry, so a builder that serves several executables tells them
+    apart by it.
+    """
 
     def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult: ...
 
@@ -46,6 +51,7 @@ class BuiltAsset(NamedTuple):
     """One binary under its asset name.
 
     Attributes:
+        entry: The executable's entry (its console script).
         target: The target it was built for.
         path: The file in the output directory.
         glibc: The glibc a Linux binary needs; empty for Windows.
@@ -53,6 +59,7 @@ class BuiltAsset(NamedTuple):
         sha256: Its SHA-256 in hex.
     """
 
+    entry: str
     target: ExeTarget
     path: Path
     glibc: str
@@ -61,21 +68,23 @@ class BuiltAsset(NamedTuple):
 
 
 class FailedTarget(NamedTuple):
-    """One target that produced no asset.
+    """One executable's target that produced no asset.
 
     Attributes:
+        entry: The executable's entry (its console script).
         target: The target.
         problem: Why, in one line.
         tail: The last lines of its build log; empty when no build ran.
     """
 
+    entry: str
     target: ExeTarget
     problem: str
     tail: tuple[str, ...] = ()
 
 
 class RunReport(NamedTuple):
-    """What one run produced, in the plan's target order.
+    """What one run produced, in the plan's executable order, then its target order.
 
     Attributes:
         built: The assets.
@@ -89,14 +98,14 @@ class RunReport(NamedTuple):
 def run_builds(
     plan: BuildPlan, *, project_dir: Path, work_root: Path, out_dir: Path, builder: TargetBuilder, run_id: str
 ) -> RunReport:
-    """Build every target of ``plan`` and put each binary under its asset name in ``out_dir``.
+    """Build every executable of ``plan`` for every target and put each binary under its asset name.
 
     Args:
         plan: What to build.
         project_dir: The project whose own files are staged.
         work_root: Where the run's work directory is made; below the share for a Windows target.
         out_dir: Where the assets go; created when missing, an asset of the same name replaced.
-        builder: Builds one target.
+        builder: Builds one target of one executable, told apart by the binary's name.
         run_id: Names the work directory.
 
     Returns:
@@ -109,31 +118,33 @@ def run_builds(
         out_dir.mkdir(parents=True, exist_ok=True)
         built: list[BuiltAsset] = []
         failed: list[FailedTarget] = []
-        for target in plan.targets:
-            result = builder(target, source_dir=source_dir, out_dir=work / "out", name=plan.entry)
-            outcome = _build_one(plan, target, result, out_dir, built)
-            if isinstance(outcome, BuiltAsset):
-                built.append(outcome)
-            else:
-                failed.append(outcome)
+        for entry in (executable.entry for executable in plan.executables):
+            for target in plan.targets:
+                result = builder(target, source_dir=source_dir, out_dir=work / "out", name=entry)
+                outcome = _build_one(result, plan=plan, entry=entry, target=target, out_dir=out_dir, built=built)
+                if isinstance(outcome, BuiltAsset):
+                    built.append(outcome)
+                else:
+                    failed.append(outcome)
         return RunReport(built=tuple(built), failed=tuple(failed))
     finally:
         shutil.rmtree(work, ignore_errors=True)
 
 
 def _build_one(
-    plan: BuildPlan, target: ExeTarget, result: BuildResult, out_dir: Path, built: list[BuiltAsset]
+    result: BuildResult, *, plan: BuildPlan, entry: str, target: ExeTarget, out_dir: Path, built: list[BuiltAsset]
 ) -> BuiltAsset | FailedTarget:
     """Move a successful binary under its asset name, or say why there is none."""
     if not result.ok or result.path is None:
-        return FailedTarget(target, result.problem or "the build produced no binary", result.tail)
+        return FailedTarget(entry, target, result.problem or "the build produced no binary", result.tail)
     try:
-        name = asset_name(plan.entry, plan.version, target, glibc=result.glibc or None, dirty=plan.dirty)
+        name = asset_name(entry, plan.version, target, glibc=result.glibc or None, dirty=plan.dirty)
     except ExeTargetError as exc:
-        return FailedTarget(target, str(exc), result.tail)
+        return FailedTarget(entry, target, str(exc), result.tail)
     earlier = next((asset for asset in built if asset.path.name == name), None)
     if earlier is not None:
-        return FailedTarget(target, f"its asset {name} is the one {earlier.target.name} already produced", result.tail)
+        problem = f"its asset {name} is the one {earlier.target.name} already produced"
+        return FailedTarget(entry, target, problem, result.tail)
     destination = out_dir / name
     shutil.move(result.path, destination)
-    return BuiltAsset(target, destination, result.glibc, result.size, result.sha256)
+    return BuiltAsset(entry, target, destination, result.glibc, result.size, result.sha256)
diff --git a/src/bmk/adapters/stagerunner/nuitka/settings.py b/src/bmk/adapters/stagerunner/nuitka/settings.py
index f4ed8c9..bb1cd80 100644
--- a/src/bmk/adapters/stagerunner/nuitka/settings.py
+++ b/src/bmk/adapters/stagerunner/nuitka/settings.py
@@ -6,7 +6,8 @@ The project table is read only by the commands that build executables (``build-e
 refused value, each naming its key, never a validation library's own text.
 
 Contents:
-    * :class:`NuitkaProject` - the validated project table, its entry resolved.
+    * :class:`NuitkaExecutable` - one executable of the table, its entry resolved.
+    * :class:`NuitkaProject` - the validated project table, its entries resolved.
     * :class:`NuitkaSettings` - bmk's ``[nuitka]`` section, all defaults today's values.
     * :func:`load_nuitka_project` - the raw ``[tool.bmk]`` table as a :class:`NuitkaProject`.
     * :func:`parse_nuitka_settings` - the raw ``[nuitka]`` section as :class:`NuitkaSettings`.
@@ -30,6 +31,7 @@ if TYPE_CHECKING:
     from pydantic_core import ErrorDetails
 
 __all__ = [
+    "NuitkaExecutable",
     "NuitkaProject",
     "NuitkaSettings",
     "load_nuitka_project",
@@ -87,23 +89,38 @@ class _ProjectTable(BaseModel):
         return value
 
 
-class NuitkaProject(BaseModel):
-    """A project's executables: what to build, from which console script, with which extras.
+class NuitkaExecutable(BaseModel):
+    """One executable: the console script it runs and the Nuitka arguments only it gets.
 
     Attributes:
-        targets: The targets a release builds, in the order listed.
-        entry: The console script the executable runs (a ``[project.scripts]`` name).
+        entry: The console script the executable runs (a ``[project.scripts]`` name); it names
+            the executable's files.
         entry_point: That script's ``module:function``.
-        nuitka_args: Extra Nuitka arguments, passed through verbatim.
-        include_package_data: Whether bmk adds the entry package's data files to the build.
+        nuitka_args: Nuitka arguments for this executable alone, passed after the table's own.
     """
 
     model_config = ConfigDict(frozen=True)
 
-    targets: tuple[ExeTarget, ...]
     entry: str
     entry_point: str
     nuitka_args: tuple[str, ...] = ()
+
+
+class NuitkaProject(BaseModel):
+    """A project's executables: what to build, from which console scripts, with which extras.
+
+    Attributes:
+        targets: The targets a release builds, in the order listed.
+        executables: The executables, in the order listed; at least one.
+        nuitka_args: Extra Nuitka arguments for every executable, passed through verbatim.
+        include_package_data: Whether bmk adds each entry package's data files to the build.
+    """
+
+    model_config = ConfigDict(frozen=True)
+
+    targets: tuple[ExeTarget, ...]
+    executables: tuple[NuitkaExecutable, ...]
+    nuitka_args: tuple[str, ...] = ()
     include_package_data: bool = True
 
 
@@ -169,7 +186,7 @@ def load_nuitka_project(tool_bmk: Mapping[str, Any], *, scripts: Mapping[str, st
         scripts: The project's ``[project.scripts]``.
 
     Returns:
-        The validated table with its entry resolved, or None when the table is absent.
+        The validated table with its entries resolved, or None when the table is absent.
 
     Raises:
         ConfigurationError: The table is malformed; one line per problem, each naming its key.
@@ -187,8 +204,7 @@ def load_nuitka_project(tool_bmk: Mapping[str, Any], *, scripts: Mapping[str, st
     entry, entry_point = resolve_entry(table.entry, scripts=scripts, where=_TABLE)
     return NuitkaProject(
         targets=table.targets,
-        entry=entry,
-        entry_point=entry_point,
+        executables=(NuitkaExecutable(entry=entry, entry_point=entry_point),),
         nuitka_args=table.nuitka_args,
         include_package_data=table.include_package_data,
     )
````

- [ ] **Step 4: Run the tests to see them pass**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_nuitka_run.py tests/test_nuitka_builders.py tests/test_nuitka_plan.py tests/test_nuitka_settings.py tests/test_nuitka_command.py tests/test_nuitka_release.py`

Expected: all pass, no failures.

- [ ] **Step 5: Run the whole gate at this task's state**

Run: `BMK_SKIP_WINDOWS=1 make test > "$SCRATCH/gate-t1.log" 2>&1; echo "rc=$?"`, then read
`$SCRATCH/gate-t1.log`.

Expected: `rc=0`, and the log holds `{"result":"pass","stages":6,"scripts":15}`.
- [ ] **Step 6: Write the commit message to a file**

Write this text, unchanged, to `$SCRATCH/msg1.txt` with your editor or the Write tool (never
`git commit -m`; the text holds backticks):

```text
refactor(nuitka): carry a list of executables through the plan and the run

The project table, the build plan and the run now hold executables
(entry, entry point, Nuitka arguments) instead of one entry. A table
without the new key still plans exactly one executable with the same
arguments as before. run_builds builds every executable for every target,
each asset and failure names its executable, and build_targets gives each
executable its own builder and, for a clean tree, its own cache entry.
```

- [ ] **Step 7: Commit**

Run (a separate call from the step above):
`git add src/bmk/adapters/stagerunner/nuitka tests/test_nuitka_settings.py tests/test_nuitka_plan.py tests/test_nuitka_run.py tests/test_nuitka_builders.py tests/nuitka_e2e_project.py && git commit -F "$SCRATCH/msg1.txt" && git show --stat HEAD`

Expected: the stat lists exactly the files under **Files:** above (plus nothing else; `uv.lock`
is not in it, see Global Constraints).

### Task 2: Read `executables` from the table and build each with its own arguments

**Files:**
- Modify: `src/bmk/adapters/stagerunner/nuitka/settings.py`
- Modify: `src/bmk/adapters/stagerunner/nuitka/plan.py`
- Modify: `src/bmk/adapters/stagerunner/nuitka/command.py`
- Test: `tests/test_nuitka_settings.py`, `tests/test_nuitka_plan.py`, `tests/test_nuitka_command.py`

**Interfaces:**
- Consumes: `NuitkaExecutable`, `NuitkaProject`, `ExecutablePlan`, `_executable_plan`,
  `EntryBuilders`, `_entry_builders` from Task 1.
- Produces:
  - `[tool.bmk.nuitka] executables = [{ entry = "...", nuitka-args = [...] }, ...]`.
  - `NuitkaProject.executable(entry: str) -> NuitkaExecutable | None`.
  - `plan._chosen_executables(table: NuitkaProject | None, *, entry: str, scripts: Mapping[str, str]) -> tuple[NuitkaExecutable, ...]`.
  - `command.Machine.docker_runner: DockerRun = docker_run` (last field, so positional use of
    `Machine` is unchanged).
  - Refusal texts (each one line, `ValueError`/`ConfigError` text as `load_nuitka_project`
    already renders it), for example
    `[tool.bmk.nuitka]: tool.bmk.nuitka.executables: entry 'mytool' is listed twice`. The full list
    is the parametrize table in the test patch.

**Out of scope** - do NOT touch, though they look related:
- the manifest (`_render`) - Task 3.
- `release.py` - Task 4; the release stage already builds every executable once this task lands.
- the table-level `populate_by_name=True` on `_ProjectTable`, which accepts `nuitka_args` and
  `include_package_data` spelled with underscores: pre-existing, reported, not changed here.

**STOP conditions** - stop and report rather than improvise, if:
- `git apply --check` refuses a block;
- a refusal message in the test table reads differently from what pydantic renders (do not loosen
  the test to a substring; report the text);
- a step's verification fails twice after one reasonable fix attempt;
- the change turns out to need a file that is not listed in **Files:**.

- [ ] **Step 1: Add the table, plan and per-executable build tests**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t2-tests > "$SCRATCH/t2-tests.patch" && git apply --check "$SCRATCH/t2-tests.patch" && git apply "$SCRATCH/t2-tests.patch" && git status --short`

<!-- patch: t2-tests -->
````diff
diff --git a/tests/test_nuitka_command.py b/tests/test_nuitka_command.py
index 00f75ba..ead847c 100644
--- a/tests/test_nuitka_command.py
+++ b/tests/test_nuitka_command.py
@@ -5,18 +5,20 @@ from __future__ import annotations
 import io
 import os
 import subprocess
+from pathlib import Path
 from typing import TYPE_CHECKING
 
 import orjson
 import pytest
 
+from bmk.adapters.stagerunner.bounded import Bounded
 from bmk.adapters.stagerunner.nuitka.command import BuildExeOptions, Machine, build_exe, describe_targets
 from bmk.adapters.stagerunner.nuitka.result import BuildResult, measure
 from bmk.domain.enums import ExeOS
 from bmk.domain.errors import RefusalError
 
 if TYPE_CHECKING:
-    from pathlib import Path
+    from collections.abc import Callable
 
     from bmk.domain.exe_target import ExeTarget
 
@@ -36,10 +38,33 @@ def _git(repo: Path, *args: str) -> None:
     subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
 
 
-def _repo(root: Path) -> Path:
+_TWO_EXECUTABLES = """\
+[project]
+name = "mytool"
+version = "1.2.3"
+classifiers = ["Programming Language :: Python :: 3.15"]
+
+[project.scripts]
+mytool = "mytool.cli:main"
+mytoolw = "mytool.cli:main"
+
+[tool.bmk.nuitka]
+targets = ["linux-x86_64-manylinux"]
+nuitka-args = ["--enable-plugin=tk-inter"]
+executables = [
+    { entry = "mytool" },
+    { entry = "mytoolw", nuitka-args = ["--windows-console-mode=disable"] },
+]
+"""
+_DATA = "--include-package-data=mytool"
+_SHARED = "--enable-plugin=tk-inter"
+_WINDOW = "--windows-console-mode=disable"
+
+
+def _repo(root: Path, *, pyproject: str = _PYPROJECT) -> Path:
     (root / "src" / "mytool").mkdir(parents=True)
     (root / "src" / "mytool" / "cli.py").write_text("def main(): pass\n", encoding="utf-8")
-    (root / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
+    (root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
     (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
     _git(root, "init", "-q")
     _git(root, "add", "-A")
@@ -64,6 +89,23 @@ class _FakeBuilder:
         return BuildResult(ok=True, path=binary, glibc="" if windows else "2.28", size=size, sha256=sha256)
 
 
+class _FakeDocker:
+    """Stands in for ``docker run``: writes the binary the build script would and records what it was asked."""
+
+    def __init__(self) -> None:
+        self.builds: list[tuple[str, str, tuple[str, ...]]] = []
+
+    def __call__(self, argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]) -> Bounded:
+        script = argv.index("sh")
+        name, entry_point, args = argv[script + 3], argv[script + 4], tuple(argv[script + 6 :])
+        self.builds.append((name, entry_point, args))
+        mounts = [argv[at + 1] for at, arg in enumerate(argv) if arg == "-v"]
+        out_dir = Path(next(m for m in mounts if m.endswith(":/out")).removesuffix(":/out"))
+        (out_dir / name).write_bytes(" ".join((name, *args)).encode())
+        on_line(f"BMK_NUITKA_RESULT glibc=2.28 file={name}")
+        return Bounded(rc=0, timed_out=False)
+
+
 def _machine(project: Path, builder: _FakeBuilder) -> Machine:
     return Machine(docker=True, uv_binary=project / "uv", builder=builder)
 
@@ -274,3 +316,33 @@ def test_a_clean_build_prunes_the_cache_to_the_entries_used_last(tmp_path: Path)
     assert len(kept) == 4
     assert {"e2", "e3", "e4"} <= kept
     assert kept.isdisjoint({"e0", "e1"})
+
+
+@pytest.mark.os_agnostic
+def test_each_executable_is_built_with_its_own_arguments_and_cached_apart(tmp_path: Path) -> None:
+    project = _repo(tmp_path / "proj", pyproject=_TWO_EXECUTABLES)
+    docker = _FakeDocker()
+    machine = Machine(docker=True, uv_binary=project / "uv", docker_runner=docker)
+    dist = project / "dist" / "exe"
+
+    for run in range(2):
+        out = io.StringIO()
+        code = build_exe(project, BuildExeOptions(), sections=_NO_WINDOWS, out=out, machine=machine)
+        manifest = orjson.loads(out.getvalue())
+        console = (dist / "mytool-1.2.3-linux-x86_64-glibc2.28").read_bytes()
+        window = (dist / "mytoolw-1.2.3-linux-x86_64-glibc2.28").read_bytes()
+        (project / "dist").rename(tmp_path / f"dist{run}")
+
+        assert code == 0
+        assert [Path(a["file"]).name for a in manifest["assets"]] == [
+            "mytool-1.2.3-linux-x86_64-glibc2.28",
+            "mytoolw-1.2.3-linux-x86_64-glibc2.28",
+        ]
+        assert console == f"mytool {_DATA} {_SHARED}".encode()
+        assert window == f"mytoolw {_DATA} {_SHARED} {_WINDOW}".encode()
+
+    assert docker.builds == [
+        ("mytool", "mytool.cli:main", (_DATA, _SHARED)),
+        ("mytoolw", "mytool.cli:main", (_DATA, _SHARED, _WINDOW)),
+    ]
+    assert len(list((project / ".git" / "bmk" / "nuitka" / "cache").iterdir())) == 2
diff --git a/tests/test_nuitka_plan.py b/tests/test_nuitka_plan.py
index 6742a39..1552442 100644
--- a/tests/test_nuitka_plan.py
+++ b/tests/test_nuitka_plan.py
@@ -24,7 +24,7 @@ def _config(
             "name": "mytool",
             "version": version,
             "classifiers": _CLASSIFIERS if classifiers is None else classifiers,
-            "scripts": {"mytool": "mytool.cli:main", "mytool-admin": "mytool.admin:main"},
+            "scripts": {"mytool": "mytool.cli:main", "mytool-admin": "mytool.admin:main", "mytoolw": "mytool.gui:main"},
         },
     }
     if table is not None:
@@ -59,6 +59,78 @@ def test_the_table_decides_targets_entry_and_extra_arguments() -> None:
     assert (plan.version, plan.dirty) == ("1.2.3", False)
 
 
+_TWO_EXECUTABLES = {
+    "targets": ["windows-x86_64", "linux-x86_64-manylinux"],
+    "nuitka-args": ["--enable-plugin=tk-inter"],
+    "executables": [{"entry": "mytool"}, {"entry": "mytoolw", "nuitka-args": ["--windows-console-mode=disable"]}],
+}
+_DATA = "--include-package-data=mytool"
+_SHARED = "--enable-plugin=tk-inter"
+_WINDOW = "--windows-console-mode=disable"
+
+
+@pytest.mark.os_agnostic
+def test_every_listed_executable_gets_the_shared_arguments_then_its_own() -> None:
+    plan = plan_build(
+        _config(table=_TWO_EXECUTABLES),
+        requested=(),
+        entry="",
+        dirty=False,
+        settings=NuitkaSettings(),
+        paths=_ALL_PATHS,
+    )
+
+    assert plan.targets == _targets("windows-x86_64", "linux-x86_64-manylinux")
+    assert plan.executables == (
+        ExecutablePlan(entry="mytool", entry_point="mytool.cli:main", nuitka_args=(_DATA, _SHARED)),
+        ExecutablePlan(entry="mytoolw", entry_point="mytool.gui:main", nuitka_args=(_DATA, _SHARED, _WINDOW)),
+    )
+
+
+@pytest.mark.os_agnostic
+def test_an_executable_s_own_package_data_flag_replaces_bmk_s_for_that_executable_only() -> None:
+    own = "--include-package-data=mytool:*.toml"
+    table = {
+        "targets": ["windows-x86_64"],
+        "executables": [{"entry": "mytool"}, {"entry": "mytoolw", "nuitka-args": [own]}],
+    }
+
+    plan = plan_build(
+        _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
+    )
+
+    assert [executable.nuitka_args for executable in plan.executables] == [(_DATA,), (own,)]
+
+
+@pytest.mark.os_agnostic
+@pytest.mark.parametrize(
+    ("entry", "expected"),
+    [
+        (
+            "mytoolw",
+            ExecutablePlan(entry="mytoolw", entry_point="mytool.gui:main", nuitka_args=(_DATA, _SHARED, _WINDOW)),
+        ),
+        ("mytool", ExecutablePlan(entry="mytool", entry_point="mytool.cli:main", nuitka_args=(_DATA, _SHARED))),
+        (
+            "mytool-admin",
+            ExecutablePlan(entry="mytool-admin", entry_point="mytool.admin:main", nuitka_args=(_DATA, _SHARED)),
+        ),
+    ],
+    ids=["listed-with-own-args", "listed-without-own-args", "not-listed"],
+)
+def test_an_explicit_entry_builds_that_executable_alone(entry: str, expected: ExecutablePlan) -> None:
+    plan = plan_build(
+        _config(table=_TWO_EXECUTABLES),
+        requested=(),
+        entry=entry,
+        dirty=False,
+        settings=NuitkaSettings(),
+        paths=_ALL_PATHS,
+    )
+
+    assert plan.executables == (expected,)
+
+
 @pytest.mark.os_agnostic
 def test_the_entry_package_s_data_files_are_included_by_default() -> None:
     plan = plan_build(
diff --git a/tests/test_nuitka_settings.py b/tests/test_nuitka_settings.py
index df6d450..4e16c59 100644
--- a/tests/test_nuitka_settings.py
+++ b/tests/test_nuitka_settings.py
@@ -116,6 +116,108 @@ def test_a_table_that_is_not_a_table_is_refused() -> None:
         load_nuitka_project({"nuitka": ["windows-x86_64"]}, scripts=_SCRIPTS)
 
 
+_TWO_SCRIPTS = {"mytool": "mytool.cli:main", "mytoolw": "mytool.gui:main"}
+
+
+@pytest.mark.os_agnostic
+def test_executables_list_each_entry_with_its_own_arguments_after_the_shared_ones() -> None:
+    project = load_nuitka_project(
+        {
+            "nuitka": {
+                "targets": ["windows-x86_64"],
+                "nuitka-args": ["--enable-plugin=tk-inter"],
+                "executables": [
+                    {"entry": "mytool"},
+                    {"entry": "mytoolw", "nuitka-args": ["--windows-console-mode=disable"]},
+                ],
+            }
+        },
+        scripts=_TWO_SCRIPTS,
+    )
+
+    assert project is not None
+    assert project.executables == (
+        NuitkaExecutable(entry="mytool", entry_point="mytool.cli:main"),
+        NuitkaExecutable(
+            entry="mytoolw", entry_point="mytool.gui:main", nuitka_args=("--windows-console-mode=disable",)
+        ),
+    )
+    assert project.nuitka_args == ("--enable-plugin=tk-inter",)
+    assert project.executable("mytoolw") == project.executables[1]
+    assert project.executable("mytool-admin") is None
+
+
+_WINDOWS = ["windows-x86_64"]
+
+
+@pytest.mark.os_agnostic
+@pytest.mark.parametrize(
+    ("table", "message"),
+    [
+        (
+            {"targets": _WINDOWS, "entry": "mytool", "executables": [{"entry": "mytoolw"}]},
+            "[tool.bmk.nuitka]: tool.bmk.nuitka: set entry or executables, not both "
+            "(with executables, every entry is listed there)",
+        ),
+        (
+            {"targets": _WINDOWS, "entry": "", "executables": [{"entry": "mytoolw"}]},
+            "[tool.bmk.nuitka]: tool.bmk.nuitka: set entry or executables, not both "
+            "(with executables, every entry is listed there)",
+        ),
+        (
+            {"targets": _WINDOWS, "executables": []},
+            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables: list at least one executable, or leave the key out",
+        ),
+        (
+            {"targets": _WINDOWS, "executables": [{"entry": "mytool"}, {"entry": "mytool"}]},
+            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables: entry 'mytool' is listed twice",
+        ),
+        (
+            {"targets": _WINDOWS, "executables": ["mytool"]},
+            '[tool.bmk.nuitka]: tool.bmk.nuitka.executables: each item is a table such as { entry = "mytool" }',
+        ),
+        (
+            {"targets": _WINDOWS, "executables": [{"nuitka-args": ["--lto=no"]}]},
+            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables.entry: Field required",
+        ),
+        (
+            {"targets": _WINDOWS, "executables": [{"entry": ""}]},
+            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables.entry: String should have at least 1 character",
+        ),
+        (
+            {"targets": _WINDOWS, "executables": [{"entry": "mytool", "nuitka_args": ["--lto=no"]}]},
+            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables.nuitka_args: Extra inputs are not permitted",
+        ),
+        (
+            {"targets": _WINDOWS, "executables": [{"entry": "mytool", "nuitka-args": ["--output-filename=x"]}]},
+            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables.nuitka-args: "
+            "--output-filename is set by bmk (onefile, its own output directory and file name)",
+        ),
+        (
+            {"targets": _WINDOWS, "executables": [{"entry": "mytool"}, {"entry": "nope"}]},
+            "[tool.bmk.nuitka] executables: entry 'nope' is not in [project.scripts] (declared: 'mytool', 'mytoolw')",
+        ),
+    ],
+    ids=[
+        "entry-and-executables",
+        "empty-entry-and-executables",
+        "empty-list",
+        "entry-twice",
+        "item-not-a-table",
+        "item-without-entry",
+        "item-empty-entry",
+        "item-unknown-key",
+        "item-reserved-flag",
+        "item-unknown-entry",
+    ],
+)
+def test_a_bad_executables_list_is_refused_in_one_line_naming_its_key(table: dict[str, Any], message: str) -> None:
+    with pytest.raises(ConfigurationError) as caught:
+        load_nuitka_project({"nuitka": table}, scripts=_TWO_SCRIPTS)
+
+    assert str(caught.value) == message
+
+
 @pytest.mark.os_agnostic
 def test_an_entry_resolves_without_the_table() -> None:
     assert resolve_entry("", scripts=_SCRIPTS) == ("mytool", "mytool.cli:main")
````

- [ ] **Step 2: Run the tests to see them fail**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_nuitka_settings.py tests/test_nuitka_plan.py tests/test_nuitka_command.py`

Expected: `tests/test_nuitka_settings.py` 11 failed, 39 passed (the new list test and all ten
refusal cases); `tests/test_nuitka_plan.py` 5 failed, 23 passed; `tests/test_nuitka_command.py` 1
failed, 12 passed with
`TypeError: Machine.__new__() got an unexpected keyword argument 'docker_runner'`. In the settings
file the refusal cases fail on the message, for example
`[item-reserved-flag]` and `[item-unknown-entry]`; in the plan file
`test_an_explicit_entry_builds_that_executable_alone[...]` fails on the argument tuple.

- [ ] **Step 3: Add the item model, the list checks, the --entry choice and the docker port**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t2-src > "$SCRATCH/t2-src.patch" && git apply --check "$SCRATCH/t2-src.patch" && git apply "$SCRATCH/t2-src.patch" && git status --short`

<!-- patch: t2-src -->
````diff
diff --git a/src/bmk/adapters/stagerunner/nuitka/command.py b/src/bmk/adapters/stagerunner/nuitka/command.py
index abf0a08..9211330 100644
--- a/src/bmk/adapters/stagerunner/nuitka/command.py
+++ b/src/bmk/adapters/stagerunner/nuitka/command.py
@@ -44,7 +44,7 @@ from ..windows.gate import WindowsRefusedError, read_password, share_relative_pa
 from ..windows.settings import parse_windows_config
 from .builders import DispatchingBuilder, EntryBuilders
 from .cache import CachedBuilder, cache_key, prune_cache
-from .linux import image_for
+from .linux import docker_run, image_for
 from .plan import BuildPaths, BuildPlan, plan_build
 from .run import RunReport, TargetBuilder, run_builds
 from .settings import NuitkaSettings, parse_nuitka_settings
@@ -57,6 +57,7 @@ if TYPE_CHECKING:
 
     from ..output import OutputSink, SupportsWrite
     from ..windows.settings import WindowsConfig, WindowsSettings
+    from .linux import DockerRun
     from .plan import ExecutablePlan
 
 __all__ = [
@@ -97,12 +98,15 @@ class Machine(NamedTuple):
         uv_binary: The uv binary to mount into Linux containers; None when there is none.
         owner: ``uid:gid`` a Linux binary is handed back to; empty on Windows.
         builder: Replaces the production builder (tests); None builds for real.
+        docker_runner: Runs one Linux build container; a test replaces it to see what each
+            executable's build is asked for while the production builders stay in place.
     """
 
     docker: bool
     uv_binary: Path | None
     owner: str = ""
     builder: TargetBuilder | None = None
+    docker_runner: DockerRun = docker_run
 
     @classmethod
     def detect(cls) -> Machine:
@@ -203,6 +207,7 @@ def build_targets(
             owner=machine.owner,
             windows=windows.settings,
             password=password,
+            docker=machine.docker_runner,
         )
 
     cache_root = work_root / "cache"
diff --git a/src/bmk/adapters/stagerunner/nuitka/plan.py b/src/bmk/adapters/stagerunner/nuitka/plan.py
index 2edb8ae..9a6b66e 100644
--- a/src/bmk/adapters/stagerunner/nuitka/plan.py
+++ b/src/bmk/adapters/stagerunner/nuitka/plan.py
@@ -24,8 +24,10 @@ from bmk.domain.version import parse_project_version
 from .settings import NuitkaExecutable, load_nuitka_project, require_build_python, resolve_entry
 
 if TYPE_CHECKING:
+    from collections.abc import Mapping
+
     from ..helpers._toml_config import PyprojectConfig
-    from .settings import NuitkaSettings
+    from .settings import NuitkaProject, NuitkaSettings
 
 __all__ = ["BuildPaths", "BuildPlan", "ExecutablePlan", "plan_build"]
 
@@ -94,7 +96,8 @@ def plan_build(
     Args:
         config: The project's ``pyproject.toml``.
         requested: Target names from ``--target``; empty builds the table's list.
-        entry: A console script from ``--entry``; empty takes the table's, else the first one.
+        entry: A console script from ``--entry``, built alone (with its own Nuitka arguments when
+            the table lists it); empty builds the table's executables, else the first script.
         dirty: Whether the working tree has uncommitted changes.
         settings: bmk's ``[nuitka]`` section.
         paths: The build paths this machine has.
@@ -116,11 +119,7 @@ def plan_build(
         raise ConfigurationError("no targets: list them in [tool.bmk.nuitka] targets or pass --target")
     # The version names every executable, so it must be one bmk also tags and releases.
     version = str(parse_project_version(config.project.version))
-    if entry or table is None:
-        name, entry_point = resolve_entry(entry, scripts=scripts)
-        chosen: tuple[NuitkaExecutable, ...] = (NuitkaExecutable(entry=name, entry_point=entry_point),)
-    else:
-        chosen = table.executables
+    chosen = _chosen_executables(table, entry=entry, scripts=scripts)
     require_build_python(_declared_minors(config.project.classifiers), python=settings.python)
     _require_build_paths(targets, paths)
     shared = table.nuitka_args if table else ()
@@ -133,6 +132,20 @@ def plan_build(
     )
 
 
+def _chosen_executables(
+    table: NuitkaProject | None, *, entry: str, scripts: Mapping[str, str]
+) -> tuple[NuitkaExecutable, ...]:
+    """The executables to build: the one ``--entry`` names, else the table's, else the first script.
+
+    An entry the table lists keeps its own Nuitka arguments; any other gets only the table's.
+    """
+    if table is not None and not entry:
+        return table.executables
+    name, entry_point = resolve_entry(entry, scripts=scripts)
+    listed = table.executable(name) if table is not None else None
+    return (listed or NuitkaExecutable(entry=name, entry_point=entry_point),)
+
+
 def _executable_plan(executable: NuitkaExecutable, shared: tuple[str, ...], *, with_data: bool) -> ExecutablePlan:
     """One executable's plan: its own arguments after the table's, the package-data flag first."""
     own_args = shared + executable.nuitka_args
diff --git a/src/bmk/adapters/stagerunner/nuitka/settings.py b/src/bmk/adapters/stagerunner/nuitka/settings.py
index bb1cd80..0f99497 100644
--- a/src/bmk/adapters/stagerunner/nuitka/settings.py
+++ b/src/bmk/adapters/stagerunner/nuitka/settings.py
@@ -22,7 +22,16 @@ from collections.abc import Mapping
 from typing import TYPE_CHECKING, Annotated, Any, cast
 
 from packaging.specifiers import InvalidSpecifier, SpecifierSet
-from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, ValidationError, field_validator
+from pydantic import (
+    BaseModel,
+    BeforeValidator,
+    ConfigDict,
+    Field,
+    StrictBool,
+    ValidationError,
+    field_validator,
+    model_validator,
+)
 
 from bmk.domain.errors import ConfigurationError, RefusalError
 from bmk.domain.exe_target import ExeTarget
@@ -57,6 +66,40 @@ def _target_list(value: object) -> object:
     return tuple(ExeTarget.parse(name) if isinstance(name, str) else name for name in names)
 
 
+def _item_table(value: object) -> object:
+    # A bare string or number as an item would otherwise be refused in the validation library's
+    # words, which name bmk's private model; say what an item looks like instead.
+    if isinstance(value, Mapping):
+        return cast("Mapping[str, object]", value)
+    msg = 'each item is a table such as { entry = "mytool" }'
+    raise ValueError(msg)
+
+
+def _refuse_reserved(args: tuple[str, ...]) -> tuple[str, ...]:
+    """``args`` unchanged, or a refusal naming the first flag bmk sets itself."""
+    for arg in args:
+        flag = arg.split("=", 1)[0]
+        if flag in _RESERVED_ARGS:
+            msg = f"{flag} is set by bmk (onefile, its own output directory and file name)"
+            raise ValueError(msg)
+    return args
+
+
+class _ExecutableTable(BaseModel):
+    """One item of ``executables`` as written; an unknown key is refused so a misspelt one cannot hide."""
+
+    # No populate_by_name: written as TOML only, so nuitka_args is a misspelling, not a field.
+    model_config = ConfigDict(frozen=True, extra="forbid")
+
+    entry: Annotated[str, Field(min_length=1)]
+    nuitka_args: tuple[str, ...] = Field(default=(), alias="nuitka-args")
+
+    @field_validator("nuitka_args", mode="after")
+    @classmethod
+    def _not_reserved(cls, value: tuple[str, ...]) -> tuple[str, ...]:
+        return _refuse_reserved(value)
+
+
 class _ProjectTable(BaseModel):
     """The table as written; an unknown key is refused so a misspelt one cannot hide."""
 
@@ -64,6 +107,7 @@ class _ProjectTable(BaseModel):
 
     targets: Annotated[tuple[ExeTarget, ...], BeforeValidator(_target_list), Field(min_length=1)]
     entry: str = ""
+    executables: tuple[Annotated[_ExecutableTable, BeforeValidator(_item_table)], ...] = ()
     nuitka_args: tuple[str, ...] = Field(default=(), alias="nuitka-args")
     include_package_data: StrictBool = Field(default=True, alias="include-package-data")
 
@@ -81,13 +125,32 @@ class _ProjectTable(BaseModel):
     @field_validator("nuitka_args", mode="after")
     @classmethod
     def _not_reserved(cls, value: tuple[str, ...]) -> tuple[str, ...]:
-        for arg in value:
-            flag = arg.split("=", 1)[0]
-            if flag in _RESERVED_ARGS:
-                msg = f"{flag} is set by bmk (onefile, its own output directory and file name)"
+        return _refuse_reserved(value)
+
+    @field_validator("executables", mode="after")
+    @classmethod
+    def _entries_once(cls, value: tuple[_ExecutableTable, ...]) -> tuple[_ExecutableTable, ...]:
+        # Runs only when the key is written, so an empty list here was written, not defaulted.
+        if not value:
+            msg = "list at least one executable, or leave the key out"
+            raise ValueError(msg)
+        seen: set[str] = set()
+        for item in value:
+            if item.entry in seen:
+                msg = f"entry {item.entry!r} is listed twice"
                 raise ValueError(msg)
+            seen.add(item.entry)
         return value
 
+    @model_validator(mode="after")
+    def _one_way_to_name_entries(self) -> _ProjectTable:
+        # An entry beside the list would leave a reader guessing which one builds; the list wins
+        # nothing silently, so both together are refused.
+        if self.executables and "entry" in self.model_fields_set:
+            msg = "set entry or executables, not both (with executables, every entry is listed there)"
+            raise ValueError(msg)
+        return self
+
 
 class NuitkaExecutable(BaseModel):
     """One executable: the console script it runs and the Nuitka arguments only it gets.
@@ -123,6 +186,10 @@ class NuitkaProject(BaseModel):
     nuitka_args: tuple[str, ...] = ()
     include_package_data: bool = True
 
+    def executable(self, entry: str) -> NuitkaExecutable | None:
+        """The listed executable whose entry is ``entry``, or None when none is."""
+        return next((executable for executable in self.executables if executable.entry == entry), None)
+
 
 class NuitkaSettings(BaseModel):
     """bmk's ``[nuitka]`` section; an unknown key is refused.
@@ -201,15 +268,26 @@ def load_nuitka_project(tool_bmk: Mapping[str, Any], *, scripts: Mapping[str, st
     except ValidationError as exc:
         problems = "; ".join(_problem("tool.bmk.nuitka", item) for item in exc.errors(include_url=False))
         raise ConfigurationError(f"{_TABLE}: {problems}") from None
-    entry, entry_point = resolve_entry(table.entry, scripts=scripts, where=_TABLE)
     return NuitkaProject(
         targets=table.targets,
-        executables=(NuitkaExecutable(entry=entry, entry_point=entry_point),),
+        executables=_executables(table, scripts=scripts),
         nuitka_args=table.nuitka_args,
         include_package_data=table.include_package_data,
     )
 
 
+def _executables(table: _ProjectTable, *, scripts: Mapping[str, str]) -> tuple[NuitkaExecutable, ...]:
+    """The table's executables with their entries resolved: the listed ones, else the one ``entry`` names."""
+    if not table.executables:
+        entry, entry_point = resolve_entry(table.entry, scripts=scripts, where=_TABLE)
+        return (NuitkaExecutable(entry=entry, entry_point=entry_point),)
+    resolved: list[NuitkaExecutable] = []
+    for item in table.executables:
+        entry, entry_point = resolve_entry(item.entry, scripts=scripts, where=f"{_TABLE} executables")
+        resolved.append(NuitkaExecutable(entry=entry, entry_point=entry_point, nuitka_args=item.nuitka_args))
+    return tuple(resolved)
+
+
 def resolve_entry(entry: str, *, scripts: Mapping[str, str], where: str = "--entry") -> tuple[str, str]:
     """A console script name and its ``module:function``; an empty name means the first one.
 
````

- [ ] **Step 4: Run the tests to see them pass**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_nuitka_settings.py tests/test_nuitka_plan.py tests/test_nuitka_command.py tests/test_nuitka_run.py tests/test_nuitka_release.py`

Expected: all pass.

- [ ] **Step 5: Run the whole gate at this task's state**

Run: `BMK_SKIP_WINDOWS=1 make test > "$SCRATCH/gate-t2.log" 2>&1; echo "rc=$?"`, then read
`$SCRATCH/gate-t2.log`.

Expected: `rc=0`, and the log holds `{"result":"pass","stages":6,"scripts":15}`.
- [ ] **Step 6: Write the commit message to a file**

Write this text, unchanged, to `$SCRATCH/msg2.txt` with your editor or the Write tool (never
`git commit -m`; the text holds backticks):

```text
feat(nuitka): build several executables from one [tool.bmk.nuitka] table

An `executables` list names each executable's entry and, optionally, the
Nuitka arguments only it gets, appended after the table's own
`nuitka-args` (a console program and a window program from the same code).
Each item is checked like `entry`; an unknown key, an entry listed twice,
an empty list, and `entry` beside `executables` are refused, each in one
line naming its key. `--entry` builds that one executable, with its own
arguments when the table lists it. A table without `executables` plans
exactly as before.

Machine gains `docker_runner`, the port the Linux builds run their
container through, so a test can drive the production builders and see the
entry point and Nuitka arguments each executable's build is given, and that
each executable gets its own cache entry.
```

- [ ] **Step 7: Commit**

Run (a separate call from the step above):
`git add src/bmk/adapters/stagerunner/nuitka tests/test_nuitka_settings.py tests/test_nuitka_plan.py tests/test_nuitka_command.py && git commit -F "$SCRATCH/msg2.txt" && git show --stat HEAD`

Expected: the stat lists exactly the files under **Files:** above (plus nothing else; `uv.lock`
is not in it, see Global Constraints).

### Task 3: Name each executable in the `build-exe` manifest

**Files:**
- Modify: `src/bmk/adapters/stagerunner/nuitka/run.py`
- Modify: `src/bmk/adapters/stagerunner/nuitka/command.py`
- Test: `tests/test_nuitka_command.py`

**Interfaces:**
- Consumes: `BuiltAsset.entry`, `FailedTarget.entry` (Task 1), `Machine.docker_runner` (Task 2).
- Produces:
  - `FailedTarget.label(*, several: bool) -> str`: `"<entry> <target>"` when `several`, else
    `"<target>"`. Task 4 uses it.
  - JSON manifest: `ok`, `entry` (first executable), `entries` (all, in table order), `version`,
    `dirty`, `assets[]` with `entry`, `target`, `file`, `glibc`, `size`, `sha256`, `failed[]` with
    `entry`, `target`, `problem`, `tail`.
  - `--human`: a `FAILED` line names `<entry> <target>` only when the plan holds several
    executables.

**Out of scope** - do NOT touch, though they look related:
- the `built` line of `--human` output: the file path it prints already carries the entry.
- `describe_targets` (`--list-targets`): about targets, not executables.

**STOP conditions** - stop and report rather than improvise, if:
- `git apply --check` refuses a block;
- an existing manifest key would change meaning for a single executable;
- a step's verification fails twice after one reasonable fix attempt.

- [ ] **Step 1: Pin the new manifest keys and the failure label**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t3-tests > "$SCRATCH/t3-tests.patch" && git apply --check "$SCRATCH/t3-tests.patch" && git apply "$SCRATCH/t3-tests.patch" && git status --short`

<!-- patch: t3-tests -->
````diff
diff --git a/tests/test_nuitka_command.py b/tests/test_nuitka_command.py
index ead847c..88a7e33 100644
--- a/tests/test_nuitka_command.py
+++ b/tests/test_nuitka_command.py
@@ -135,8 +135,10 @@ def test_a_clean_tree_builds_into_dist_exe_and_prints_a_json_manifest(tmp_path:
         "1.2.3",
         "mytool",
     )
+    assert manifest["entries"] == ["mytool"]
     assert manifest["assets"] == [
         {
+            "entry": "mytool",
             "target": "linux-x86_64-manylinux",
             "file": str(asset),
             "glibc": "2.28",
@@ -175,7 +177,7 @@ def test_a_failed_target_exits_1_and_is_listed_with_its_log_tail(tmp_path: Path)
     assert code == 1
     assert (manifest["ok"], manifest["assets"]) == (False, [])
     assert manifest["failed"] == [
-        {"target": "linux-x86_64-manylinux", "problem": "compiler exploded", "tail": ["cc: error"]}
+        {"entry": "mytool", "target": "linux-x86_64-manylinux", "problem": "compiler exploded", "tail": ["cc: error"]}
     ]
 
 
@@ -334,9 +336,10 @@ def test_each_executable_is_built_with_its_own_arguments_and_cached_apart(tmp_pa
         (project / "dist").rename(tmp_path / f"dist{run}")
 
         assert code == 0
-        assert [Path(a["file"]).name for a in manifest["assets"]] == [
-            "mytool-1.2.3-linux-x86_64-glibc2.28",
-            "mytoolw-1.2.3-linux-x86_64-glibc2.28",
+        assert (manifest["entry"], manifest["entries"]) == ("mytool", ["mytool", "mytoolw"])
+        assert [(a["entry"], Path(a["file"]).name) for a in manifest["assets"]] == [
+            ("mytool", "mytool-1.2.3-linux-x86_64-glibc2.28"),
+            ("mytoolw", "mytoolw-1.2.3-linux-x86_64-glibc2.28"),
         ]
         assert console == f"mytool {_DATA} {_SHARED}".encode()
         assert window == f"mytoolw {_DATA} {_SHARED} {_WINDOW}".encode()
@@ -346,3 +349,27 @@ def test_each_executable_is_built_with_its_own_arguments_and_cached_apart(tmp_pa
         ("mytoolw", "mytool.cli:main", (_DATA, _SHARED, _WINDOW)),
     ]
     assert len(list((project / ".git" / "bmk" / "nuitka" / "cache").iterdir())) == 2
+
+
+@pytest.mark.os_agnostic
+def test_a_failure_names_its_executable_when_the_run_builds_several(tmp_path: Path) -> None:
+    project = _repo(tmp_path / "proj", pyproject=_TWO_EXECUTABLES)
+    requested = ("linux-x86_64-manylinux", "linux-x86_64-debian")
+    failing = _FakeBuilder(failing=("linux-x86_64-debian",))
+
+    code, printed = _run(project, BuildExeOptions(requested=requested, human=True), failing)
+    _, manifest = _run(project, BuildExeOptions(requested=requested), failing)
+
+    lines = printed.splitlines()
+    assert code == 1
+    assert [line.split()[1] for line in lines[:2]] == ["linux-x86_64-manylinux", "linux-x86_64-manylinux"]
+    assert lines[2:] == [
+        f"FAILED  {'mytool linux-x86_64-debian':<32} compiler exploded",
+        "        | cc: error",
+        f"FAILED  {'mytoolw linux-x86_64-debian':<32} compiler exploded",
+        "        | cc: error",
+    ]
+    assert [(f["entry"], f["target"]) for f in orjson.loads(manifest)["failed"]] == [
+        ("mytool", "linux-x86_64-debian"),
+        ("mytoolw", "linux-x86_64-debian"),
+    ]
````

- [ ] **Step 2: Run the tests to see them fail**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_nuitka_command.py`

Expected: 4 failed, 10 passed: `KeyError: 'entries'` in
`test_a_clean_tree_builds_into_dist_exe_and_prints_a_json_manifest` and
`test_each_executable_is_built_with_its_own_arguments_and_cached_apart`, an `AssertionError` on the
`failed` list (no `entry`) in `test_a_failed_target_exits_1_and_is_listed_with_its_log_tail`, and
`AssertionError: assert ['FAILED  lin... | cc: error'] == ['FAILED  myt... | cc: error']` in
`test_a_failure_names_its_executable_when_the_run_builds_several`.

- [ ] **Step 3: Add the label and the manifest keys**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t3-src > "$SCRATCH/t3-src.patch" && git apply --check "$SCRATCH/t3-src.patch" && git apply "$SCRATCH/t3-src.patch" && git status --short`

<!-- patch: t3-src -->
````diff
diff --git a/src/bmk/adapters/stagerunner/nuitka/command.py b/src/bmk/adapters/stagerunner/nuitka/command.py
index 9211330..54ebeb5 100644
--- a/src/bmk/adapters/stagerunner/nuitka/command.py
+++ b/src/bmk/adapters/stagerunner/nuitka/command.py
@@ -292,26 +292,42 @@ def _windows_password(plan: BuildPlan, windows: WindowsSettings | None, work_roo
 
 
 def _render(plan: BuildPlan, report: RunReport, *, human: bool) -> str:
-    """The manifest: JSON, or one text line per asset and per failure."""
+    """The manifest: JSON, or one text line per asset and per failure.
+
+    ``entry`` is the first executable's entry, as it was when a run built only one; ``entries``
+    lists every executable's, and each asset and failure names its own.
+    """
+    several = len(plan.executables) > 1
     if human:
         lines = [
             f"built   {asset.target.name:<32} {asset.path}  ({asset.size} bytes, sha256 {asset.sha256})"
             for asset in report.built
         ]
         for failure in report.failed:
-            lines.append(f"FAILED  {failure.target.name:<32} {failure.problem}")
+            lines.append(f"FAILED  {failure.label(several=several):<32} {failure.problem}")
             lines.extend(f"        | {line}" for line in failure.tail)
         return "".join(f"{line}\n" for line in lines)
     document = {
         "ok": not report.failed,
         "entry": plan.executables[0].entry,
+        "entries": [executable.entry for executable in plan.executables],
         "version": plan.version,
         "dirty": plan.dirty,
         "assets": [
-            {"target": a.target.name, "file": str(a.path), "glibc": a.glibc, "size": a.size, "sha256": a.sha256}
+            {
+                "entry": a.entry,
+                "target": a.target.name,
+                "file": str(a.path),
+                "glibc": a.glibc,
+                "size": a.size,
+                "sha256": a.sha256,
+            }
             for a in report.built
         ],
-        "failed": [{"target": f.target.name, "problem": f.problem, "tail": list(f.tail)} for f in report.failed],
+        "failed": [
+            {"entry": f.entry, "target": f.target.name, "problem": f.problem, "tail": list(f.tail)}
+            for f in report.failed
+        ],
     }
     return orjson.dumps(document, option=orjson.OPT_INDENT_2).decode("utf-8") + "\n"
 
diff --git a/src/bmk/adapters/stagerunner/nuitka/run.py b/src/bmk/adapters/stagerunner/nuitka/run.py
index d535aba..74899f3 100644
--- a/src/bmk/adapters/stagerunner/nuitka/run.py
+++ b/src/bmk/adapters/stagerunner/nuitka/run.py
@@ -82,6 +82,17 @@ class FailedTarget(NamedTuple):
     problem: str
     tail: tuple[str, ...] = ()
 
+    def label(self, *, several: bool) -> str:
+        """The target's name, led by the executable's entry when the run builds several executables.
+
+        Example:
+            >>> from bmk.domain.exe_target import ExeTarget
+            >>> failure = FailedTarget("mytoolw", ExeTarget.parse("windows-x86_64"), "smoke failed")
+            >>> failure.label(several=False), failure.label(several=True)
+            ('windows-x86_64', 'mytoolw windows-x86_64')
+        """
+        return f"{self.entry} {self.target.name}" if several else self.target.name
+
 
 class RunReport(NamedTuple):
     """What one run produced, in the plan's executable order, then its target order.
````

- [ ] **Step 4: Run the tests to see them pass**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_nuitka_command.py tests/test_nuitka_run.py tests/test_cli_build_exe_cmd.py` and
`.venv/bin/python -m pytest -q -p no:cacheprovider --doctest-modules src/bmk/adapters/stagerunner/nuitka`

Expected: all pass (the second run includes the new `FailedTarget.label` doctest).

- [ ] **Step 5: Run the whole gate at this task's state**

Run: `BMK_SKIP_WINDOWS=1 make test > "$SCRATCH/gate-t3.log" 2>&1; echo "rc=$?"`, then read
`$SCRATCH/gate-t3.log`.

Expected: `rc=0`, and the log holds `{"result":"pass","stages":6,"scripts":15}`.
- [ ] **Step 6: Write the commit message to a file**

Write this text, unchanged, to `$SCRATCH/msg3.txt` with your editor or the Write tool (never
`git commit -m`; the text holds backticks):

```text
feat(nuitka): name each executable in the build-exe manifest

The JSON manifest keeps every key it had and adds `entries` (every
executable's entry, in the table's order) and an `entry` on each asset and
each failure; the top-level `entry` stays the first executable's. With
--human, a failure line leads with the executable's entry when the run
builds several executables, and reads as before when it builds one.
```

- [ ] **Step 7: Commit**

Run (a separate call from the step above):
`git add src/bmk/adapters/stagerunner/nuitka tests/test_nuitka_command.py && git commit -F "$SCRATCH/msg3.txt" && git show --stat HEAD`

Expected: the stat lists exactly the files under **Files:** above (plus nothing else; `uv.lock`
is not in it, see Global Constraints).

### Task 4: Stage every executable of a release in one manifest

`make release`'s build stage already builds every executable once Task 2 lands; this task pins
that every asset goes into one `release.json`, one `SHA256SUMS` and one line each in the release
notes, and names the executable in a failure line when several are built.

**Files:**
- Modify: `src/bmk/adapters/stagerunner/nuitka/release.py`
- Test: `tests/test_nuitka_release.py`

**Interfaces:**
- Consumes: `FailedTarget.label` (Task 3); `staged.read_staged`, `staged.release_notes`
  (unchanged).
- Produces: release failure lines `[release] <entry> <target> failed: <problem>` when several
  executables are planned, `[release] <target> failed: <problem>` otherwise.

**Out of scope** - do NOT touch, though they look related:
- `staged.py` (`StagedAsset`, `release.json`, `release_notes`): schema unchanged (Decision D6).
- `helpers/_release.py`: uploads whatever `read_staged` lists.

**STOP conditions** - stop and report rather than improvise, if:
- `git apply --check` refuses a block;
- `release.json` would need a new key to list several executables;
- a step's verification fails twice after one reasonable fix attempt.

- [ ] **Step 1: Pin the staged manifest and the release failure lines**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t4-tests > "$SCRATCH/t4-tests.patch" && git apply --check "$SCRATCH/t4-tests.patch" && git apply "$SCRATCH/t4-tests.patch" && git status --short`

<!-- patch: t4-tests -->
````diff
diff --git a/tests/test_nuitka_release.py b/tests/test_nuitka_release.py
index 20a46e2..7178664 100644
--- a/tests/test_nuitka_release.py
+++ b/tests/test_nuitka_release.py
@@ -23,7 +23,7 @@ from bmk.adapters.stagerunner.model import StageContext
 from bmk.adapters.stagerunner.nuitka.command import Machine
 from bmk.adapters.stagerunner.nuitka.release import ReleaseBuildAction
 from bmk.adapters.stagerunner.nuitka.result import BuildResult, measure
-from bmk.adapters.stagerunner.nuitka.staged import ReleaseAssetsError, read_staged, release_staging_dir
+from bmk.adapters.stagerunner.nuitka.staged import ReleaseAssetsError, read_staged, release_notes, release_staging_dir
 from bmk.adapters.stagerunner.output import CapturingSink
 from bmk.domain.enums import ToolOutputFormat
 
@@ -42,6 +42,11 @@ classifiers = ["Programming Language :: Python :: 3.15"]
 mytool = "mytool.cli:main"
 """
 _TABLE = '\n[tool.bmk.nuitka]\ntargets = ["linux-x86_64-manylinux", "linux-x86_64-debian"]\n'
+_TWO_EXECUTABLES = (
+    _PYPROJECT.replace('mytool = "mytool.cli:main"\n', 'mytool = "mytool.cli:main"\nmytoolw = "mytool.cli:main"\n')
+    + _TABLE
+    + 'executables = [{ entry = "mytool" }, { entry = "mytoolw", nuitka-args = ["--windows-console-mode=disable"] }]\n'
+)
 _MANYLINUX = "mytool-1.2.3-linux-x86_64-glibc2.28"
 _DEBIAN = "mytool-1.2.3-linux-x86_64-glibc2.41"
 
@@ -66,10 +71,11 @@ class _FakeBuilder:
         return BuildResult(ok=True, path=binary, glibc=glibc, size=size, sha256=sha256)
 
 
-def _project(root: Path, run_git: Callable[..., None], *, table: bool = True) -> Path:
+def _project(root: Path, run_git: Callable[..., None], *, table: bool = True, pyproject: str = "") -> Path:
     (root / "src" / "mytool").mkdir(parents=True)
     (root / "src" / "mytool" / "cli.py").write_text("def main(): pass\n", encoding="utf-8")
-    (root / "pyproject.toml").write_text(_PYPROJECT + (_TABLE if table else ""), encoding="utf-8")
+    text = pyproject or _PYPROJECT + (_TABLE if table else "")
+    (root / "pyproject.toml").write_text(text, encoding="utf-8")
     run_git("add", "-A")
     run_git("commit", "-q", "-m", "init")
     return root
@@ -200,6 +206,57 @@ def test_a_failed_target_stops_the_release_and_stages_no_manifest(
     assert not (staging / "release.json").exists()
 
 
+@pytest.mark.os_agnostic
+def test_the_stage_builds_every_executable_for_every_target_into_one_manifest(
+    tmp_path: Path, git_project: Callable[..., None]
+) -> None:
+    project = _project(tmp_path, git_project, pyproject=_TWO_EXECUTABLES)
+    _passed_test_all(project)
+    window_manylinux = _MANYLINUX.replace("mytool-", "mytoolw-")
+    window_debian = _DEBIAN.replace("mytool-", "mytoolw-")
+    files = [_MANYLINUX, _DEBIAN, window_manylinux, window_debian]
+
+    code, printed = _run_stage(project, _FakeBuilder())
+
+    staging = release_staging_dir(project)
+    assert staging is not None
+    assert code == 0
+    assert printed == f"[release] built the executables for 1.2.3: {', '.join(files)}\n"
+    manifest = json.loads((staging / "release.json").read_text(encoding="utf-8"))
+    assert sorted(manifest) == ["assets", "tree", "version"]
+    assert [sorted(asset) for asset in manifest["assets"]] == [["file", "note", "sha256", "size", "target"]] * 4
+    assert [(asset["file"], asset["target"]) for asset in manifest["assets"]] == [
+        (_MANYLINUX, "linux-x86_64-manylinux"),
+        (_DEBIAN, "linux-x86_64-debian"),
+        (window_manylinux, "linux-x86_64-manylinux"),
+        (window_debian, "linux-x86_64-debian"),
+    ]
+    staged = read_staged(project, version="1.2.3")
+    assert staged is not None
+    assert staged[1] == [*(staging / name for name in files), staging / "SHA256SUMS"]
+    notes = release_notes("v1.2.3", staged[0]).splitlines()
+    assert [line.split("`")[1] for line in notes if line.startswith("- ")] == files
+
+
+@pytest.mark.os_agnostic
+def test_a_failed_build_names_its_executable_when_the_release_builds_several(
+    tmp_path: Path, git_project: Callable[..., None]
+) -> None:
+    project = _project(tmp_path, git_project, pyproject=_TWO_EXECUTABLES)
+    _passed_test_all(project)
+
+    code, printed = _run_stage(project, _FakeBuilder(failing=("linux-x86_64-debian",)))
+
+    assert code == 1
+    assert printed == (
+        "[release] mytool linux-x86_64-debian failed: compiler exploded\n"
+        "[release]   | cc: error\n"
+        "[release] mytoolw linux-x86_64-debian failed: compiler exploded\n"
+        "[release]   | cc: error\n"
+        "[release] nothing was pushed or tagged\n"
+    )
+
+
 # ---------------------------------------------------------------------------
 # Reading the staged executables back
 # ---------------------------------------------------------------------------
````

- [ ] **Step 2: Run the tests to see them fail**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_nuitka_release.py`

Expected: 1 failed, 14 passed:
`test_a_failed_build_names_its_executable_when_the_release_builds_several` fails with the diff
`- [release] mytool linux-x86_64-debian failed: compiler exploded` /
`+ [release] linux-x86_64-debian failed: compiler exploded`.
`test_the_stage_builds_every_executable_for_every_target_into_one_manifest` already passes: the
behaviour came with Tasks 1 and 2, and this test pins it (its RED is the mutation arm T1-A3).

- [ ] **Step 3: Name the executable in a release failure line**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t4-src > "$SCRATCH/t4-src.patch" && git apply --check "$SCRATCH/t4-src.patch" && git apply "$SCRATCH/t4-src.patch" && git status --short`

<!-- patch: t4-src -->
````diff
diff --git a/src/bmk/adapters/stagerunner/nuitka/release.py b/src/bmk/adapters/stagerunner/nuitka/release.py
index 6e29d30..26ecc7a 100644
--- a/src/bmk/adapters/stagerunner/nuitka/release.py
+++ b/src/bmk/adapters/stagerunner/nuitka/release.py
@@ -3,7 +3,7 @@
 ``make release`` (and ``ship``, through it) runs this stage first. For a project with a
 ``[tool.bmk.nuitka]`` table it requires gh (the executables are attached to the GitHub release),
 a clean tree (untracked files count, since the build copies them), and a test-all pass for that
-tree, then builds every target of the table into ``<git common dir>/bmk/nuitka/release`` and
+tree, then builds every executable of the table for every target into ``<git common dir>/bmk/nuitka/release`` and
 stages the manifest beside them (:mod:`.staged`). A target that fails stops the release before
 anything is pushed or tagged. A project without the table passes the stage untouched.
 
@@ -67,8 +67,9 @@ class ReleaseBuildAction:
             sink.write(f"[release] {exc}\n[release] nothing was pushed or tagged\n")
             return 1
         if outcome.report.failed:
+            several = len(outcome.plan.executables) > 1
             for failure in outcome.report.failed:
-                sink.write(f"[release] {failure.target.name} failed: {failure.problem}\n")
+                sink.write(f"[release] {failure.label(several=several)} failed: {failure.problem}\n")
                 sink.write("".join(f"[release]   | {line}\n" for line in failure.tail))
             sink.write("[release] nothing was pushed or tagged\n")
             return 1
````

- [ ] **Step 4: Run the tests to see them pass**

Run: `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_nuitka_release.py`

Expected: 15 passed.

- [ ] **Step 5: Run the whole gate at this task's state**

Run: `BMK_SKIP_WINDOWS=1 make test > "$SCRATCH/gate-t4.log" 2>&1; echo "rc=$?"`, then read
`$SCRATCH/gate-t4.log`.

Expected: `rc=0`, and the log holds `{"result":"pass","stages":6,"scripts":15}`.
- [ ] **Step 6: Write the commit message to a file**

Write this text, unchanged, to `$SCRATCH/msg4.txt` with your editor or the Write tool (never
`git commit -m`; the text holds backticks):

```text
feat(nuitka): stage every executable of a release in one manifest

make release's build stage builds each executable of the table for every
target and stages all of them in one release.json and SHA256SUMS; the
release notes get one line per file. release.json keeps its schema (tree,
version, assets with file, target, size, sha256, note). A failed build's
line leads with its executable's entry when the release builds several.
```

- [ ] **Step 7: Commit**

Run (a separate call from the step above):
`git add src/bmk/adapters/stagerunner/nuitka/release.py tests/test_nuitka_release.py && git commit -F "$SCRATCH/msg4.txt" && git show --stat HEAD`

Expected: the stat lists exactly the files under **Files:** above (plus nothing else; `uv.lock`
is not in it, see Global Constraints).

### Task 5: Document `executables`, the manifest keys and the window smoke test

**Files:**
- Modify: `docs/pyproject-reference.md` (the `[tool.bmk.nuitka]` key table and an example)
- Modify: `docs/cli-reference.md` (build-exe and release sections)
- Modify: `CHANGELOG.md` (`## [Unreleased]`)
- Modify: `src/bmk/adapters/cli/commands/buildexe_cmd.py` (`--entry` help text)

**Interfaces:**
- Consumes: the behaviour of Tasks 1 to 4.
- Produces: docs only; `bmk build-exe --help` shows
  `Build only this [project.scripts] name; default every executable of the table, else the first script.`

**Out of scope** - do NOT touch, though they look related:
- `skills/devops-bmk/references/windows-and-executables.md` - the brief forbids editing the skill;
  its new text is the hand-off block below.
- `README.md` - it does not document `[tool.bmk.nuitka]`.
- `pyproject.toml` version, `__init__conf__.py`, `.claude-plugin/plugin.json` - no bump.

**STOP conditions** - stop and report rather than improvise, if:
- `git apply --check` refuses a block;
- `CHANGELOG.md` no longer has an empty `## [Unreleased]` directly above the newest release.

- [ ] **Step 1: Write the docs, the CHANGELOG entry and the help text**

Run: `python3 "$SCRATCH/plan_patch.py" docs/plans/2026-12-10-nuitka-executables.md t5 > "$SCRATCH/t5.patch" && git apply --check "$SCRATCH/t5.patch" && git apply "$SCRATCH/t5.patch" && git status --short`

<!-- patch: t5 -->
````diff
diff --git a/CHANGELOG.md b/CHANGELOG.md
index 81ba9fe..8a53d64 100644
--- a/CHANGELOG.md
+++ b/CHANGELOG.md
@@ -6,6 +6,19 @@ the [Keep a Changelog](https://keepachangelog.com/) format.
 
 ## [Unreleased]
 
+### Added
+
+- `[tool.bmk.nuitka] executables` builds several executables from one project, each for every
+  target, such as a console program and a window program from the same code:
+  `executables = [{ entry = "mytool" }, { entry = "mytoolw", nuitka-args = ["--windows-console-mode=disable"] }]`.
+  An item's own `nuitka-args` come after the table's. Each executable's files are named after its
+  entry, and `make release` attaches all of them, listed in one `release.json` and one
+  `SHA256SUMS`. An unknown key in an item, an entry listed twice, an empty list and `entry` beside
+  `executables` are refused. `bmk build-exe --entry NAME` builds only that executable, with its own
+  arguments when the table lists it. The `build-exe` JSON manifest adds `entries` and an `entry` on
+  each asset and failure; a table without `executables` builds exactly as before. A window program
+  must exit 0 on `--version` without a console, since every build runs it once as a smoke test.
+
 ## [3.39.1] - 2026-12-07
 
 ### Changed
diff --git a/docs/cli-reference.md b/docs/cli-reference.md
index 628545d..ec69f9e 100644
--- a/docs/cli-reference.md
+++ b/docs/cli-reference.md
@@ -126,6 +126,8 @@ targets the project's `[tool.bmk.nuitka]` table lists (see
 [pyproject-reference.md](pyproject-reference.md#executables-toolbmknuitka)), or only the ones
 `--target` names, listed in the table or not. A project without the table can still test-build with
 `--target`; the executable then runs the first `[project.scripts]` entry, or the one `--entry` names.
+A table with `executables` builds each of them for every target; `--entry NAME` builds only that
+one, with its own `nuitka-args` when the table lists it.
 
 Targets are `<os>-<arch>[-<base>]`:
 
@@ -145,7 +147,8 @@ tree) are copied in, a venv is synced from `uv.lock` (`uv sync --frozen --no-dev
 install when there is no lock), Nuitka compiles in onefile mode, and the result must answer
 `--version` before it counts. The glibc in the file name is read inside the container. The Windows
 target goes through the same share and agent as [test-windows](#test-windows) and is smoke-tested
-the same way on the Windows host.
+the same way on the Windows host. A window program (`--windows-console-mode=disable`) gets the same
+smoke test, so it must exit 0 on `--version` without a console.
 
 Every executable is compiled on ONE Python minor, `nuitka.python` (default `3.15`), and the project
 must declare its `Programming Language :: Python :: X.Y` classifier; without it nothing builds.
@@ -156,13 +159,15 @@ A build from a working tree with uncommitted changes carries `+dirty` after the
 cached. A clean tree's build is cached in `<git common dir>/bmk/nuitka/cache` (the newest 4 keys
 kept); building the same commit with the same settings again copies it from there.
 
-Output is a JSON manifest (`ok`, `entry`, `version`, `dirty`, `assets` with `target`, `file`,
-`glibc`, `size` and `sha256`, and `failed` with each failure's last log lines), or with `--human`
-one line per executable, the build logs streaming to stderr as they come.
+Output is a JSON manifest (`ok`, `entry`, `entries`, `version`, `dirty`, `assets` with `entry`,
+`target`, `file`, `glibc`, `size` and `sha256`, and `failed` with each failure's `entry`, `target`,
+`problem` and last log lines), or with `--human` one line per executable, the build logs streaming
+to stderr as they come. `entries` lists every executable the run built, and `entry` is the first of
+them. With several executables, a `--human` failure line names the executable before the target.
 
 |  |  |
 |---|---|
-| **Options** | `--target TARGET` (repeatable)  -  build only these; `--entry NAME`  -  the `[project.scripts]` name to compile; `--out DIR`  -  default `dist/exe`; `--list-targets`  -  the target forms and which build here; `--human`  -  text output |
+| **Options** | `--target TARGET` (repeatable)  -  build only these; `--entry NAME`  -  build only this `[project.scripts]` name; `--out DIR`  -  default `dist/exe`; `--list-targets`  -  the target forms and which build here; `--human`  -  text output |
 | **Make** | `make build-exe`, `make build-exe TARGET=linux-x86_64-debian`, `make build-exe TARGET="windows-x86_64 linux-x86_64-manylinux"` |
 | **Config** | `[nuitka]`: `python`, `nuitka`, `manylinux_image`, `debian_newest`, `timeout_seconds` (per target); `[windows]` for the Windows target |
 | **Needs** | Linux targets: docker and uv on PATH. Windows target: bmk's `[windows]` section and a project below `windows.local_share_root` |
@@ -333,7 +338,7 @@ committed tree keeps the same tree, so it keeps the pass. Run `make test-all` on
 
 A project with a `[tool.bmk.nuitka]` table also gets its executables attached. The release's first
 stage, `build_exe`, requires `gh` on PATH, a clean work tree (untracked files count: the build
-copies them) and the `test-all` pass, then builds every target of the table as
+copies them) and the `test-all` pass, then builds every executable of the table for every target as
 [build-exe](#build-exe) does, from the cache when the same commit was built before. A target that
 fails stops the release before anything is pushed or tagged. The executables, a `SHA256SUMS` file
 and a manifest bound to the commit's tree and version wait in `<git common dir>/bmk/nuitka/release`;
diff --git a/docs/pyproject-reference.md b/docs/pyproject-reference.md
index 68b0866..390147a 100644
--- a/docs/pyproject-reference.md
+++ b/docs/pyproject-reference.md
@@ -318,9 +318,28 @@ include-package-data = true     # optional: ship the entry package's data files
 | Key | Default | Meaning |
 |---|---|---|
 | `targets` | required, at least one | Target names, each once: `windows-x86_64`, `linux-x86_64-manylinux`, `linux-x86_64-manylinux_2_<N>`, `linux-x86_64-debian`, `linux-x86_64-debian-<codename>`. An `aarch64` target is accepted here and refused when it would build. |
-| `entry` | the first `[project.scripts]` entry | The console script the executable runs. Its value must be `module:function` (no extras, no attribute after the colon). |
-| `nuitka-args` | none | Extra Nuitka arguments. `--mode`, `--onefile`, `--standalone`, `--output-dir` and `--output-filename` are refused: bmk sets them. |
-| `include-package-data` | `true` | bmk passes `--include-package-data=<package>` for the top-level package of the entry point, so a package that reads its own data files at run time (a `defaultconfig.toml`) works compiled. `false` leaves it out; a `nuitka-args` entry for that package, with or without a `:pattern`, replaces bmk's. |
+| `entry` | the first `[project.scripts]` entry | The console script the executable runs. Its value must be `module:function` (no extras, no attribute after the colon). Not together with `executables`. |
+| `executables` | one executable, from `entry` | Several executables, each built for every target: a list of tables with `entry` (required, a `[project.scripts]` name, each listed once) and `nuitka-args` (optional, passed after the table's own `nuitka-args`, the same flags refused). An empty list or an unknown key in an item is refused. |
+| `nuitka-args` | none | Extra Nuitka arguments for every executable. `--mode`, `--onefile`, `--standalone`, `--output-dir` and `--output-filename` are refused: bmk sets them. |
+| `include-package-data` | `true` | bmk passes `--include-package-data=<package>` for the top-level package of each entry point, so a package that reads its own data files at run time (a `defaultconfig.toml`) works compiled. `false` leaves it out; a `nuitka-args` entry for that package, with or without a `:pattern`, in the table or in the executable's own list, replaces bmk's. |
+
+A project that ships two executables from the same code, such as a console program and a window
+program (the `python.exe` and `pythonw.exe` pair), lists them under `executables`:
+
+```toml
+[tool.bmk.nuitka]
+targets = ["windows-x86_64"]
+nuitka-args = ["--enable-plugin=tk-inter"]   # every executable
+executables = [
+    { entry = "mytool" },
+    { entry = "mytoolw", nuitka-args = ["--windows-console-mode=disable"] },
+]
+```
+
+Each executable's files are named after its entry (`mytool-1.2.3-windows-x86_64.exe`,
+`mytoolw-1.2.3-windows-x86_64.exe`). Every build runs the executable once with `--version` and
+fails that target when it does not exit 0, so a window program must also exit 0 on `--version`
+without a console.
 
 Unlike the rest of this page, this table is strict: an unknown or misspelt key, a malformed value
 or an unknown target is refused (`bmk build-exe` exits 78, `make release` stops before it pushes)
diff --git a/src/bmk/adapters/cli/commands/buildexe_cmd.py b/src/bmk/adapters/cli/commands/buildexe_cmd.py
index ac71ff8..d40e558 100644
--- a/src/bmk/adapters/cli/commands/buildexe_cmd.py
+++ b/src/bmk/adapters/cli/commands/buildexe_cmd.py
@@ -44,7 +44,11 @@ _CANNOT_RUN = 2
     metavar="TARGET",
     help="Build only this target (repeatable), listed in the project's table or not, e.g. linux-x86_64-debian.",
 )
-@option("--entry", default="", help="The [project.scripts] name to compile; default the table's, else the first.")
+@option(
+    "--entry",
+    default="",
+    help="Build only this [project.scripts] name; default every executable of the table, else the first script.",
+)
 @option(
     "--out",
     "out_dir",
````

- [ ] **Step 2: Check the help text and the text rules**

Run: `.venv/bin/python -m bmk build-exe --help > "$SCRATCH/help.txt" 2>&1; echo "rc=$?"`, then read
the `--entry` row of `$SCRATCH/help.txt`.
Run: `git diff -U0 | grep '^+' | grep -nP '[^\x00-\x7F]'; echo "nonascii=$?"`

Expected: `rc=0`, the row reads "Build only this [project.scripts] name; default every executable
of the table, else the first script."; `nonascii=1` (no non-ASCII character added).

- [ ] **Step 3: Run the whole gate at this task's state**

Run: `BMK_SKIP_WINDOWS=1 make test > "$SCRATCH/gate-t5.log" 2>&1; echo "rc=$?"`, then read
`$SCRATCH/gate-t5.log`.

Expected: `rc=0`, and the log holds `{"result":"pass","stages":6,"scripts":15}`.
- [ ] **Step 4: Write the commit message to a file**

Write this text, unchanged, to `$SCRATCH/msg5.txt` with your editor or the Write tool (never
`git commit -m`; the text holds backticks):

```text
docs(nuitka): document executables, the manifest keys and the window smoke test

pyproject-reference.md describes [tool.bmk.nuitka] executables with a
console and window program example; cli-reference.md describes how
build-exe and release build every executable, the manifest's entries and
per-asset entry keys, and that a window program must exit 0 on --version
without a console. The --entry help text says it builds that one
executable. CHANGELOG entry under Unreleased.
```

- [ ] **Step 5: Commit**

Run (a separate call from the step above):
`git add CHANGELOG.md docs src/bmk/adapters/cli/commands/buildexe_cmd.py && git commit -F "$SCRATCH/msg5.txt" && git show --stat HEAD`

Expected: the stat lists exactly the files under **Files:** above (plus nothing else; `uv.lock`
is not in it, see Global Constraints).

- [ ] **Step 6: Hand the skill text over (do not apply it here)**

The devops-bmk skill page `skills/devops-bmk/references/windows-and-executables.md` in this repo
has a twin in the skills marketplace, `plugins/bitranox/skills/devops-bmk/references/` (published
there byte for byte the same), and the marketplace's repo gate refuses a commit that changes one
copy without the other. Both need this addition, which also states the executable-name rule and how
the cache keeps trees, applied together by whoever owns the skill, with the plugin version bump
that a skill change requires. It applies cleanly to the page at `a2b46cb` (`git apply --check`):

<!-- patch: handoff -->
````diff
diff --git a/skills/devops-bmk/references/windows-and-executables.md b/skills/devops-bmk/references/windows-and-executables.md
index b7d7d30..4ff16b9 100644
--- a/skills/devops-bmk/references/windows-and-executables.md
+++ b/skills/devops-bmk/references/windows-and-executables.md
@@ -52,6 +52,32 @@ include-package-data = true # optional (default): ship the entry package's data
   CLI that reads its own `defaultconfig.toml` runs compiled (without it the compile succeeds and
   the binary dies on start). `include-package-data = false` turns it off; a `nuitka-args` entry
   naming that package, with or without a `:pattern`, replaces bmk's flag.
+- Several executables from one project (a console and a window program, like `python.exe` and
+  `pythonw.exe`) go under `executables` instead of `entry` (the two together are refused):
+
+  ```toml
+  [tool.bmk.nuitka]
+  targets = ["windows-x86_64"]
+  nuitka-args = ["--enable-plugin=tk-inter"]   # every executable
+  executables = [
+      { entry = "mytool" },
+      { entry = "mytoolw", nuitka-args = ["--windows-console-mode=disable"] },
+  ]
+  ```
+
+  Each is built for every target, named after its entry (`mytoolw-1.2.3-windows-x86_64.exe`) and
+  cached apart; `make release` attaches all of them, in one `release.json` and one `SHA256SUMS`.
+  An item's `nuitka-args` come after the table's. An unknown item key, an entry listed twice and
+  an empty list are refused. `ARGS="--entry mytoolw"` builds that one alone, with its own
+  arguments. The `build-exe` JSON adds `entries` and an `entry` on each asset and failure. Every
+  build runs the executable once with `--version`, so a window program must exit 0 on `--version`
+  without a console.
+- An executable's name (its `[project.scripts]` key) names its files, so it must be a plain file
+  name: a letter or digit first, then only letters, digits and `. _ + -`, at most 64 characters.
+  Any other name is refused before anything builds, exit 78, from `entry`, an `executables` item,
+  `ARGS="--entry NAME"` and the first `[project.scripts]` name alike. The version goes into the
+  file names too: one with an epoch (`1!2.0`) or over 105 characters is refused the same way, exit
+  22.
 
 - Targets are `<os>-<arch>[-<base>]`. Linux targets build in docker on this machine (docker and uv
   on PATH): `manylinux` is the oldest-glibc build (manylinux_2_28 by default, for old
@@ -70,7 +96,9 @@ include-package-data = true # optional (default): ship the entry package's data
   newer (the glibc of the container it was built in, read there), `mytool-1.2.3-windows-x86_64.exe`
   on Windows. A build from a tree with uncommitted changes carries `+dirty` after the version
   (`mytool-1.2.3+dirty-linux-x86_64-glibc2.41`) and is never cached; a clean tree's build is
-  cached, so the same commit builds again in seconds.
+  cached, so the same commit builds again in seconds. The cache keeps the 4 working trees used
+  last, each with all its entries (one per executable and per `[nuitka]` settings), and never
+  the tree a run just built; a build copied from the cache counts as use.
 - `make build-exe TARGET=linux-x86_64-debian-bookworm` (bmk: `bmk build-exe --target ...`, which
   repeats) builds only the named targets, listed in the table or not, from the working tree as it
   is; a project without the table can test-build this way too (the executable runs the first
@@ -79,7 +107,8 @@ include-package-data = true # optional (default): ship the entry package's data
   every target form and whether this machine can build it.
 - Exit codes: 0 every target built, 1 a target failed (its last log lines are in the output), 2 it
   cannot build here (no docker or uv, no `[windows]` host, no classifier for the build Python, an
-  aarch64 target), 22 a `[project].version` bmk would not release, 78 a bad target name or table.
+  aarch64 target), 22 a `[project].version` bmk would not release or a file name cannot carry, 78
+  a bad target name, executable name or table.
   Through `make` every failure reads 2, so run `bmk build-exe` when the code matters.
 - `make release` on such a project also needs `gh`, a clean tree (untracked files count) and the
   `test-all` pass; one failed target stops it before anything is pushed. When the upload fails after
````

---

## Self-Review notes

The drafter BUILT every task: each task is one commit in a scratch clone of `a2b46cb`, every patch
block above is `git diff` output of those commits, and the checks below ran there. Every
`make test` ran as `BMK_SKIP_WINDOWS=1 make test` (the Windows stage needs the shared Windows
host); the Windows and macOS CI cells were not run.

### 1. Spec coverage

| Requirement (brief)                                                          | Task | Pinned by                                                                                                                                                                              |
|------------------------------------------------------------------------------|------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 1 `entry` + `nuitka-args` per item, appended, reserved flags refused         | 2    | `test_executables_list_each_entry_with_its_own_arguments_after_the_shared_ones`, `test_every_listed_executable_gets_the_shared_arguments_then_its_own`                                 |
| 1 unknown key, entry twice, `entry` with `executables`, empty list: one line | 2    | `test_a_bad_executables_list_is_refused_in_one_line_naming_its_key` (10 exact messages)                                                                                                |
| 2 without `executables`, as today                                            | 1    | every pre-existing settings, plan, run, command and release test, values unchanged                                                                                                     |
| 3 one executable per entry; `--entry X` alone, own args if listed            | 2    | `test_an_explicit_entry_builds_that_executable_alone` (listed with args, listed without, not listed)                                                                                   |
| 4 every executable x target, own builder, own cache entry, names, no stop    | 1, 2 | `test_every_executable_is_built_for_every_target_under_its_own_name`, `..._does_not_stop_the_next_executable`, `test_each_executable_is_built_with_its_own_arguments_and_cached_apart` |
| 5 one `release.json`, schema compatible, notes name each file                | 4    | `test_the_stage_builds_every_executable_for_every_target_into_one_manifest` (asserts the exact key sets)                                                                               |
| 6 manifest keeps keys, adds `entries` and per-asset `entry`                  | 3    | `test_a_clean_tree_builds_into_dist_exe_and_prints_a_json_manifest`, `test_each_executable_...`, `test_a_failure_names_its_executable_...`                                             |
| 7 smoke step unchanged; window exe must exit 0 on `--version`                | 5    | docs (pyproject-reference, cli-reference, CHANGELOG); no code change                                                                                                                   |
| 8 docs, CHANGELOG, skill hand-off, no bump                                   | 5    | Task 5 patch and hand-off block                                                                                                                                                        |
| 9 real entry points, assertion-level RED, battery                            | 1-4  | RED outputs in each Step 2; battery below                                                                                                                                              |
| 10 public repo, no attribution, `-F` messages, ASCII                         | all  | `grep -P '[^\x00-\x7F]'` over every patch block: 0 lines                                                                                                                               |

### 2-4. Placeholders, type consistency, absence checks

A scan of this file for `TBD`, `TODO`, `implement later`, `fill in`, `appropriate`,
`Similar to Task` finds none in the plan's own text. Names and types across tasks are those of the
built code, since every block is a diff of it. No step uses a "grep must print nothing" check.

### 5. Observable pass criteria

Each task's criterion is the gate's own verdict line in its log
(`{"result":"pass","stages":6,"scripts":15}`) and the pytest counts in Step 2 and Step 4; the
manifest and release behaviour is read from the JSON a test parses, not from prose.

### 7. Memory and time bound

The caller-sized input is the `[tool.bmk.nuitka]` table: E executables and T targets. The plan holds
one `ExecutablePlan` and one builder per executable (a few short strings each); the run holds one
`BuiltAsset` or `FailedTarget` per build (E x T small records, as before per target), and each
build streams its log line by line as before. The list checks walk the items once
(`_entries_once` keeps a set of seen entries). Nothing reads a file or stream whose size the
caller controls that it did not read before.

### 8. Each task stands on its own

Each task's state was gated alone (the commit chain applies one task at a time):

| State                  | Commit    | `make test` (BMK_SKIP_WINDOWS=1)                                           |
|------------------------|-----------|----------------------------------------------------------------------------|
| base                   | `a2b46cb` | RED: `shfmt found formatting differences` (shfmt-py 4.3.0), Task 0's cause |
| Task 0                 | `3892a57` | ALL GATES PASSED, `{"result":"pass","stages":6,"scripts":15}`              |
| Task 1                 | `50b6b4e` | ALL GATES PASSED, `{"result":"pass","stages":6,"scripts":15}`              |
| Task 2                 | `664b4e9` | ALL GATES PASSED, `{"result":"pass","stages":6,"scripts":15}`              |
| Task 3                 | `b2b8e94` | ALL GATES PASSED, `{"result":"pass","stages":6,"scripts":15}`              |
| Task 4                 | `fb12e85` | ALL GATES PASSED, `{"result":"pass","stages":6,"scripts":15}`              |
| Task 5 (last)          | `ea99321` | ALL GATES PASSED, `{"result":"pass","stages":6,"scripts":15}`              |
| Task 5 + planted error | -         | GATE RED, `1 failed, 3383 passed, 1 skipped`: the gate sees an assertion   |

Tasks 3 to 5 were gated on commits `0984fea`, `1012e2c`, `3999e10` of a first chain whose trees
are byte-identical to `b2b8e94`, `fb12e85`, `ea99321` (same `git rev-parse <c>^{tree}`); only
Task 2 changed in the rebuild described under item 9, and it was gated again. The planted error
changed one expected name in `test_every_executable_is_built_for_every_target_under_its_own_name`
to `PLANTED`; the gate failed on exactly that assertion.

### 9. Run the plan's code

**Replay.** `replay.py` (scratch, not part of the plan) clones the scratch repo, checks out
`a2b46cb`, applies this plan's patch blocks task by task with `git apply`, and compares each
task's tree with the task's commit:

```text
Task 0: MATCH tree 2fe2d0c8f21f == 3892a57^{tree}
Task 1: MATCH tree 605454b4f03c == 50b6b4e^{tree}
Task 2: MATCH tree 4b369aa50e2f == 664b4e9^{tree}
Task 3: MATCH tree 686c07d5fa27 == b2b8e94^{tree}
Task 4: MATCH tree de1862405b76 == fb12e85^{tree}
Task 5: MATCH tree a83eaf7c71a7 == ea99321^{tree}
```

With one character planted in the plan (`"entries"` to `"entriez"` in the Task 3 source block),
the same replay reports it and exits 1:

```text
Task 0: MATCH tree 2fe2d0c8f21f == 3892a57^{tree}
Task 1: MATCH tree 605454b4f03c == 50b6b4e^{tree}
Task 2: MATCH tree 4b369aa50e2f == 664b4e9^{tree}
Task 3: MISMATCH tree 3460e2659733 != b2b8e94^{tree} 686c07d5fa27; differing: ['src/bmk/adapters/stagerunner/nuitka/command.py']
Task 4: MISMATCH tree ce57ab4941db != fb12e85^{tree} de1862405b76; differing: ['src/bmk/adapters/stagerunner/nuitka/command.py']
Task 5: MISMATCH tree 912959728bd3 != ea99321^{tree} a83eaf7c71a7; differing: ['src/bmk/adapters/stagerunner/nuitka/command.py']
```

The `plan_patch.py` helper in Global Constraints, extracted from this file, writes the `t3-src`
block byte-identical to the scratch diff (`cmp` silent).

**Mutation battery** (`compuse-toolbox/scripts/mutation_arm.py --battery`, tests:
`test_nuitka_run.py`, `test_nuitka_builders.py`, `test_nuitka_settings.py`, `test_nuitka_plan.py`,
`test_nuitka_command.py`, `test_nuitka_release.py`; baseline GREEN first and last in every run).
Each arm was run at the state of the task that adds its code, with only the tests that exist
there, and again at the last task:

| Arm                                                                   | At its task | At Task 4/5 |
|-----------------------------------------------------------------------|-------------|-------------|
| T1-A1 run passes the first entry as every name                        | KILLED      | KILLED      |
| T1-A2 failure carries the first entry                                 | KILLED      | KILLED      |
| T1-A3 asset named after the first entry                               | KILLED      | KILLED      |
| T1-A4 built asset carries the first entry                             | KILLED      | KILLED      |
| T1-A5 EntryBuilders always uses the first builder                     | KILLED      | KILLED      |
| T1-A6 every executable gets the first executable's production builder | see below   | KILLED      |
| T1-A7 cache key from the first executable's arguments                 | see below   | KILLED      |
| T1-A8 DispatchingBuilder gets no per-executable arguments             | see below   | KILLED      |
| T1-A9 own arguments before the shared ones                            | see below   | KILLED      |
| T2-B1 an entry listed twice is accepted                               | KILLED      | KILLED      |
| T2-B2 an empty executables list is accepted                           | KILLED      | KILLED      |
| T2-B3 entry beside executables checked by value, not by presence      | KILLED      | KILLED      |
| T2-B4 an item's reserved flag is accepted                             | KILLED      | KILLED      |
| T2-B5 a non-table item reaches the library's own message              | KILLED      | KILLED      |
| T2-B6 an item's unknown key is ignored                                | KILLED      | KILLED      |
| T2-B7 an empty item entry falls back to the first script              | KILLED      | KILLED      |
| T2-B8 an item's unknown entry is reported as the table's              | KILLED      | KILLED      |
| T2-B9 an item's own arguments are dropped                             | KILLED      | KILLED      |
| T2-B10 --entry never looks the entry up in the table                  | KILLED      | KILLED      |
| T2-B11 --entry is ignored when the table exists                       | KILLED      | KILLED      |
| T2-B12 NuitkaProject.executable matches the wrong entry               | KILLED      | KILLED      |
| T3-C1 a failure always names its entry                                | KILLED      | KILLED      |
| T3-C2 human output never names the entry                              | KILLED      | KILLED      |
| T3-C3 entries lists only the first                                    | KILLED      | KILLED      |
| T3-C4 every asset names the first entry                               | KILLED      | KILLED      |
| T3-C5 every failure names the first entry                             | KILLED      | KILLED      |
| T4-D1 release failure lines never name the entry                      | KILLED      | KILLED      |

T1-A6 to T1-A9 at the Task 1 state SURVIVE, and they are equivalent there: Task 1 can only ever
plan one executable with no arguments of its own, so "the first executable" is "the executable"
and its own argument tuple is empty. They are killed from Task 2 on (the battery at `664b4e9`
reports all 21 arms of Tasks 1 and 2 KILLED). A first build of this plan had the
`Machine.docker_runner` port and its test in Task 3; the per-state battery showed T1-A6 to T1-A8
surviving through Task 2, so the port and the test moved into Task 2, where the per-executable
production wiring first matters.

The per-task RED of each Step 2 was run by applying that task's test patch to the previous
task's commit; the counts and messages quoted there are from those runs.

### What this plan does not prove

- No real Nuitka build ran (docker and the Windows host were replaced by the builder and docker
  ports). That a `--windows-console-mode=disable` build exits 0 on `--version` with no console is
  a requirement on the project, documented, not measured here.
- The Windows and macOS CI cells did not run; the change adds no OS-specific code.
