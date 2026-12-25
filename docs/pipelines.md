# Pipelines and stages

How a bmk command is built from stages, and how to change one.


Arguments after the target name are forwarded automatically (e.g. `make push fix login bug`).
Flags must go through `ARGS` (`make test ARGS="--verbose"`), since a bare `--verbose` would be
parsed by `make` itself.
Global options: `--traceback`, `--profile NAME`, `--set SECTION.KEY=VALUE`.

### Commit messages: use `MSG="..."`

`make push fix login bug` is fine for a plain one-line message. For anything else, use `MSG`:

```bash
make push MSG="fix(cli): subject line

Body with (parens), a ; and a literal $HOME - all of it safe."
```

`MSG` reaches bmk through the environment (`BMK_COMMIT_MESSAGE`), so the message is never
re-parsed and arrives byte for byte, newlines included. `git commit` turns the first line into
the subject and the rest into the body.

Do not pass a message in `ARGS="..."`. `ARGS` is expanded into the make recipe and handed to
`bash`, which parses your prose as code: `fix(cli): x` is a syntax error, `a; b` runs `b`, and a
backtick or `$(...)` executes. A newline in `ARGS` is rejected with an error, because make would
otherwise commit a truncated subject and then run the remainder as a command.

Every built-in command runs in cross-OS Python, so bmk works natively on Windows with no shell or PowerShell dependency. 
You still need a `make` implementation installed (e.g. [GnuWin32 Make](https://gnuwin32.sourceforge.net/packages/make.htm) or `choco install make`) to use the Makefile entry point.

- **Staged execution** - stages are grouped by order number. Stages run sequentially (fail-fast); stages sharing an order run in parallel.

  Example: `bmk test` executes the bundled test pipeline:

| Stage | Execution    | Scripts                                                                                                                                                                                      |
|-------|--------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 010   | sequential   | `update_deps`                                                                                                                                                                                |
| 015   | sequential   | `uv_lock`                                                                                                                                                                                    |
| 020   | sequential   | `ruff_format_apply`                                                                                                                                                                          |
| 030   | sequential   | `ruff_fix_apply`                                                                                                                                                                             |
| 040   | **parallel** | `ruff_format_check`, `ruff_lint`, `pyright`, `bandit`, `pip_audit`, `lint_imports`, `psscriptanalyzer`, `pytest`, `shellcheck`, `envcheck`                                                   |
| 050   | sequential   | `windows_tests` (the suite on a machine of `[windows]`; does nothing unless `[tool.ci].os` lists a `windows-*` runner; when it lists only those, the `pytest` stage above runs nothing here) |

- **Child processes keep the caller's environment**  -  the `envcheck` stage fails on every `subprocess` / `asyncio` call in the project's own `.py` files whose `env=` may not hold the caller's environment: on Windows a child started without `SystemRoot` dies before it runs (WinError 10106 on importing asyncio, or Python's "failed to get random numbers"). A dict built from scratch (`env={"PATH": ...}`) fails, and so does a value the check cannot follow. It follows local assignments, closures, module constants, helper returns (defined in the same file or imported from another module of the project, re-exports by a package `__init__.py` included), same-module callers of a parameter, and pytest fixtures (the same file, then each `conftest.py` up to the project root), and accepts `os.environ`, a copy or merge of it, a comprehension over it, an allowlist comprehension that keeps `SYSTEMROOT`, and `None`. Every finding prints the rewrite that clears it, usually `env={**os.environ, ...}`; there is no opt-out marker and no switch.
- **JSON-by-default output**  -  in JSON mode (the default), the stage runner captures all tool output and only displays it when a stage fails. On success, it emits a single JSON summary line (`{"result":"pass","stages":N,"scripts":N}`). Dependency checking runs silently, Makefile version updates are auto-accepted, and pytest uses `--tb=short -q --no-header`. Use `--human` on `test`/`testintegration` commands for full verbose output, or set `BMK_OUTPUT_FORMAT=text`. Note: `make test --human` does not work because Make intercepts `--` flags  -  use `make test-human` or `make th` instead.
- **Dependency isolation**  -  bmk and your project never share a dependency tree. bmk is installed once per machine, in uv's own tool dir, holding bmk's toolchain and nothing of yours. Your dependencies live in the project's own `.venv`, which bmk provisions and syncs from your `uv.lock`, and that is the environment your tests, pyright and pip-audit all run against. Because bmk's env contains none of your packages, one project's dependencies can never resolve against another's - or against bmk's. bmk is re-resolved on every `make`, so a new release is picked up automatically; both directories are disposable and gitignored.
- **Project venv, synced before every gate**  -  bmk creates the project's venv if absent and syncs it from `uv.lock` before any command that touches the Python environment: it runs `uv lock`, then `uv sync --locked`, so the venv holds exactly what the lock pins and CI installs. Only when no lock can be made does it install from `pyproject.toml` instead. Installs and gates target that venv only  -  never bmk's own, never the venv active in your shell  -  so no project can install its dependencies into a shared environment it does not own. The sync removes packages the lock no longer pins, so a drifted venv cannot make pip-audit report CVEs the project does not actually resolve. Set `UV_PROJECT_ENVIRONMENT` to use a different path (e.g. `.venv-win` when one checkout is shared between operating systems), or `BMK_NO_VENV_SYNC=1` to skip provisioning (and the re-sync `deps_update` runs after its `uv lock --upgrade`). Packages installed into the venv by hand do not survive a sync. `clean` does not remove the venv  -  delete it by hand when you want it gone.
- **One bmk provisions a venv at a time**  -  the provisioning is serialised across processes by an exclusive lock, so a subagent's `make test` beside your own, or `test-all` beside `test`, can no longer pull the environment out from under a running gate. Unguarded, that failure was silent: provisioning never raises, so the losing gate degraded to a different interpreter and type-checked, audited and tested the wrong environment with nothing in its output saying so. The lock covers the sync only, never a whole gate  -  a gate-lifetime lock would deadlock bmk against itself, since `push` runs the test pipeline and `test-all` spawns a cell per Python version inside one process tree. Its scope is one venv path, so the version matrix still provisions its cells in parallel. Lock files live in `BMK_VENV_LOCK_DIR` (default `~/.cache/bmk/venv-locks`), outside every repository, and `BMK_VENV_LOCK_TIMEOUT` (default 600s) bounds the wait; on timeout bmk changes nothing and says so on stderr. Editing `pyproject.toml` while a gate is already running is still unguarded.
- **bmk's own environment is not rebuilt under a running gate**  -  bmk installs itself once per machine, into uv's tool dir, and the Makefile upgrades that environment before every target. Every bmk holds a shared lock on it for its lifetime, and the upgrade takes the same lock exclusively, so a `make` in one repo waits instead of deleting site-packages out from under a gate running in another. Readers never exclude each other, so two repos still gate concurrently. The wait is bounded: an upgrade that cannot get the lock is skipped (the next `make` picks it up), while a repair that cannot get it fails rather than continuing on a damaged environment. `BMK_TOOL_LOCK=0` disables the guard. Two cases it cannot cover, by construction: a repo whose Makefile predates this is an unguarded writer until its next `make` regenerates it, and a hand-run `uv tool install bmk` is unguarded always - so when a command fails and the environment turns out to have been replaced mid-run, bmk says so instead of leaving an ImportError in its own dependencies to look like a flake.
- **The venv stays out of git**  -  bmk gitignores the venv it creates (respecting any rule you already have) and, if git is tracking a venv, drops it from the index while leaving the files on disk. A tracked venv would otherwise show thousands of modified files after every sync.
- **The venv stays out of the type-check**  -  pyright's `exclude` REPLACES its defaults (`**/node_modules`, `**/__pycache__`, `**/.*`) rather than extending them, so a project that excludes anything of its own loses the rule that kept dot-directories out - and would then type-check bmk's venvs, thousands of files, in strict mode. bmk appends the venv names to `[tool.pyright].exclude` when they are missing, and leaves the config alone when there is no `exclude` key (the defaults already cover it) or an `include` list narrows the scope.
- **Type-checked for every OS CI runs on**  -  pyright checks one platform per run, so a host-only check passes code whose types break on another OS (`os.geteuid()` under Windows' stubs). The `pyright` stage covers each OS family in `[tool.ci].os` (`ubuntu-*` -> Linux, `windows-*` -> Windows, `macos-*` -> Darwin), the key the CI workflow builds its OS matrix from; with no such key it checks the host only. The main pyright config runs the way CI runs it: once per declared platform with `--pythonplatform`, or, when the project pins `pythonPlatform` (in `pyrightconfig.json` or `[tool.pyright]`), once under that pin and never forced onto another platform. A declared platform's own arm, `pyrightconfig.<platform>.json` in the project root (`pyrightconfig.windows.json`, say), runs too, through `--project`, so a project that keeps OS-specific modules out of one platform's check does it with an arm rather than by being red.
- **Built-in commands**  -  `test`, `build`, `clean`, `run`, `push`, `release`, `bump`, `coverage`, and more.
- **Custom commands**  -  `bmk custom <name>` runs a user-defined pipeline defined via a TOML overlay.
- **Per-project overrides** - define pipelines under `[tool.bmk.pipelines]` in `pyproject.toml` (or `bmk_makescripts/stages.toml`) to add, remove, or replace stages.
- **Layered configuration** with lib_layered_config (defaults -> app -> host -> user -> .env -> env).
- **Rich CLI output** styled with rich-click and structured logging via lib_log_rich.
- **Private repository dependencies**  -  PEP 440 direct references (`pkg @ git+https://...`) in `[project.dependencies]` are automatically skipped during PyPI version checking. Authentication is handled by global git config URL rewriting.
- **A raised floor stays installable on every supported Python**  -  the dependency update raises a floor only to the newest release that still installs on the OLDEST Python the project supports: the lowest `Programming Language :: Python :: X.Y` classifier that `requires-python` admits, since the classifiers are what CI's matrix and bmk's venv are built from; without classifiers, `requires-python`'s own lower bound (one with no lower bound, such as `<4`, states no oldest Python, so the floor follows the latest release), checked against each release's own `Requires-Python` and skipping yanked releases. A release that drops that Python would otherwise make the requirement unresolvable there, and `test-all` would build that version's venv without its dev extras. A requirement whose marker limits it to newer Pythons (`; python_version >= '3.11'`) follows those Pythons instead, so a python-version-split pair of requirements each keeps its own floor current. When even the current floor is the newest such release, the dependency is reported pinned. A floor already above that release, so that nothing the requirement admits installs on the oldest Python, is lowered to it and reported outdated: an unresolvable floor is the one case in which the update lowers a floor. Newer Pythons keep installing the newest release, since a floor is only a minimum. Each package's PyPI document is read once per check; when its release list cannot be read, the floor is kept and the dependency reported as an error.
- **An exact pin is left as written**  -  a requirement that names one release (`pkg==1.5.0`, `pkg===1.5.0`) is never raised or lowered by the dependency update, whichever rule above would move it; it is reported pinned. A wildcard (`pkg==1.*`) and `~=` are ranges, and their floor moves like any other.
- **Email notifications**  -  send plain-text or HTML emails with attachments via btx-lib-mail.
- **Exit-code helpers** powered by lib_cli_exit_tools for clean POSIX exit semantics.


### Python 3.10+ Baseline

- The project targets **Python 3.10 and newer**.
- bmk declares its whole toolchain (pytest, ruff, pyright, bandit, ...) as **runtime**
  dependencies, by design - it ships no `[dev]` extra, because those tools ARE the product.
  See `docs/pyproject-reference.md` and the grouped rationale in `pyproject.toml`. Floors are
  kept at current stable releases; consult `pyproject.toml` for the authoritative values
  rather than repeating them here, where they go stale.
- CI workflows exercise GitHub's rolling runner images (`ubuntu-latest`,
  `macos-latest`, `windows-latest`) and cover CPython 3.10 through 3.14
  alongside the latest available 3.x release provided by Actions.

---

