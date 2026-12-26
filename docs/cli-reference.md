# bmk CLI reference

Every command, option and exit code. The `make` targets are thin wrappers over these;
see [make-targets.md](make-targets.md) for the mapping.


The CLI leverages [rich-click](https://github.com/ewels/rich-click) so help output, validation errors, and prompts render with Rich styling while keeping the familiar Click ergonomics. All commands accept `-h` / `--help`.

Entry points: `bmk`, `mk`, `python -m bmk`.

### Global Options

These options go **before** the subcommand name:

| Option                           | Type                | Default | Description                                                         |
|----------------------------------|---------------------|---------|---------------------------------------------------------------------|
| `--version`                      | flag                | -       | Print version and exit                                              |
| `--traceback` / `--no-traceback` | flag                | `False` | Show full Python traceback on errors                                |
| `--profile NAME`                 | string              | `None`  | Load configuration from a named profile (e.g. `production`, `test`) |
| `--set SECTION.KEY=VALUE`        | string (repeatable) | -       | Override a configuration setting; can be given multiple times       |
| `--env-file PATH`                | path                | `None`  | Read this `.env` file instead of searching upward for one           |
| `-h`, `--help`                   | flag                | -       | Show help and exit                                                  |

```bash
bmk --version
bmk --traceback fail
bmk --profile production config
bmk --set lib_log_rich.console_level=DEBUG --set email.timeout=30 config
bmk --env-file ./ci.env config
```

Profile names: alphanumeric, hyphens, underscores; max 64 characters; must start with a letter or digit. Windows reserved names (CON, PRN, ...) are rejected.

---

### test

Run the project test suite via the stage runner. All extra arguments are forwarded to the pipeline's stages.

|                  |                                                                                                         |
|------------------|---------------------------------------------------------------------------------------------------------|
| **Aliases**      | `t`                                                                                                     |
| **Options**      | `--human`  -  use human-readable text output instead of JSON                                            |
| **Arguments**    | `[ARGS]...`  -  forwarded to the pipeline's stages (unlimited, unprocessed)                             |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=test`, `BMK_OUTPUT_FORMAT`, `BMK_PACKAGE_NAME` (if configured)   |
| **Exit codes**   | `0` success, `78` the configuration did not load (nothing runs), or the first failing stage's exit code |

Tool output defaults to **JSON** (machine-readable). JSON mode is designed for LLM-driven
workflows where minimizing output tokens and context window consumption matters. The
stage runner captures all tool output and only shows it when a stage fails. On success,
a single JSON summary line is emitted: `{"result":"pass","stages":N,"scripts":N}`.
Dependency checking runs silently, Makefile version updates are auto-accepted, and
pytest uses `--tb=short -q --no-header` for concise failure output. Use `--human` for
full verbose output. The `BMK_OUTPUT_FORMAT` environment variable (`json` or `text`, in any
case) can also control output format; `--human` takes precedence over the env var. Any other
non-empty value runs JSON mode and prints one warning naming it on stderr.

**Note:** `make test --human` does not work because Make intercepts `--` flags.
Use `make test-human` (alias `make th`) instead.

Pipeline resolution: the built-in `test` pipeline, with a `[tool.bmk.pipelines.test]` overlay applied if the project defines one.

When the project's `[tool.ci].os` lists a `windows-*` runner, the last stage (`windows_tests`, after
every Linux check, never beside one) runs the suite on the Windows host - see
[test-windows](#test-windows). A project that lists Windows while bmk has no `[windows]` config fails
that stage with exit `2` and one line naming the section; `BMK_SKIP_WINDOWS=1` skips it for one run
(one stderr line says so). Without a `windows-*` runner the stage does nothing.

A project whose `[tool.ci].os` lists NOTHING BUT `windows-*` runners is tested only there - see
[Windows-only projects](#windows-only-projects).

```bash
bmk test
bmk t
bmk test --human
bmk test --verbose -k test_login
BMK_OUTPUT_FORMAT=text bmk test
BMK_SKIP_WINDOWS=1 bmk test
```

---

### test-windows

Run the project's pytest suite on the Windows host named in bmk's `[windows]` config, reading the
source straight from the share this machine mounts (`windows.local_share_root` here,
`windows.share_unc` there). Over ssh (key only, `BatchMode=yes`) bmk copies a PowerShell agent to the
host, which maps the share to `windows.drive`, syncs a venv of its own from `uv.lock`
(`uv sync --frozen`, the newest `Programming Language :: Python :: X.Y` classifier, the `dev` extra
when declared) and runs pytest with `make test`'s marker filter (`exclude-markers`, combined with the
project's own `-m`) and its xdist decision. The share password is read from `windows.password_file`
and sent on ssh's stdin only.

Nothing is written into the project tree: the venv lives in `%LOCALAPPDATA%\bmk\venvs\<project>-<hash
of its share path>` (kept between runs), its bytecode cache beside it in `<venv>.pyc` (kept too, so a
Python child a test starts reuses compiled modules instead of compiling every import), hypothesis's
storage directory in `<venv>.hypothesis` (kept too, so its unicode tables are built once rather than
in every pytest worker of every run, where the build trips the `too_slow` health check; `FRESH=1`
removes both with the venv), and coverage data goes to a per-run `%LOCALAPPDATA%\bmk\runs\<run-id>`
that is deleted at the end (runs older than 24 h are swept).

Runs never wait for each other. Two checkouts (two worktrees) have different share paths and so
different venvs. Runs of ONE checkout at the same time each take the first venv nobody is using -
`<project>-<hash>`, then `<project>-<hash>.1`, `.2` - and say so in one line; a run alone reuses the
first, warm one. A run holds its venv by keeping `<venv>.lock` open, so a killed run frees it at
once. `--fresh` rebuilds the venv the run gets. Coverage is not measured on Windows (`--no-cov` when
pytest-cov is loaded), because the Linux run enforces the floor; a
[Windows-only project](#windows-only-projects) has no Linux run, so its floor is enforced here.
pyright is not re-run: `make test` already type-checks every `[tool.ci].os` platform.

This command runs the gate whatever `[tool.ci].os` says and ignores `BMK_SKIP_WINDOWS`. The whole
remote run is bounded by `windows.timeout_seconds`; past it the ssh session is killed. When the
session ends early (the time limit, Ctrl-C, a killed bmk, a lost connection), the agent ends the
programs it started and cleans up.

|                |                                                                                                                                                                                                                                        |
|----------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **Options**    | `--human`  -  text output instead of JSON; `--fresh`  -  delete the Windows-side venv first                                                                                                                                            |
| **Config**     | `[windows]`: `host`, `user`, `ssh_key`, `share_unc`, `local_share_root`, `password_file`, `drive` (default `W:`), `timeout_seconds` (default 3600), [`hosts`, `workday_host`, `busy_percent`, `copy_hosts`](#several-windows-machines) |
| **Exit codes** | `0` passed on Windows, `1` tests failed there, `2` the gate could not run (config, ssh, share mapping, venv sync, timeout)                                                                                                             |

```bash
bmk test-windows
bmk test-windows --fresh --human
bmk --set windows.timeout_seconds=600 test-windows
```

#### Several Windows machines

`windows.hosts` names machines that share the work, for example two workstations somebody uses. They
all take the same `user`, `ssh_key`, `share_unc` and `drive`. Before each run (the test gate, each
`test-all` cell, the integration tests, each Windows executable) bmk asks all of them at once over
ssh whether the screen is locked and how loaded the CPU is, and picks one in this order:

1. machines below `windows.busy_percent` CPU load (default 80) before busy ones;
2. a locked machine before one in use;
3. from Monday to Friday, `windows.workday_host`;
4. the order of `windows.hosts`.

When all of them are busy, the least loaded one is taken. Runs never wait for a machine, and none is
reserved, so runs started at the same moment can pick the same one. bmk prints the machine and the
reason. A machine that does not answer is passed over
and reported in one `WARNING` line on stderr, on a green run as well.
`windows.host` is tried last, so it can name a slower spare machine. A machine that fails before
the run starts there (the copy over scp or the share mapping) hands it to the next one; a run that
started is never repeated elsewhere, so a red suite stays red.

The machines in `windows.copy_hosts` run the tests from a copy instead of from the share. bmk sends
one archive with every file git tracks or would add, as it is on disk, plus `uv.lock` and the root
`.env` even when they are ignored, and a git directory holding HEAD and the index but no history,
tags or remotes. The agent unpacks it on the machine's own disk and deletes it when the run ends. The
share is not mapped for such a run. Executable builds always read the share.

```toml
[windows]
host = "spare"
hosts = ["desk", "home"]
workday_host = "home"
copy_hosts = ["home"]
```

`hosts` alone decides which machines are used: a name in `workday_host` or `copy_hosts` that `hosts`
does not list has no effect. So a project whose tests need one machine only sets
`WINDOWS__HOSTS=["desk"]` in its `.env`, and one run takes `--set 'windows.hosts=["desk"]'`.

#### Windows-only projects

A project is Windows-only when every entry of `[tool.ci].os` names a `windows-*` runner:

```toml
[tool.ci]
os = ["windows-latest"]
```

An empty or missing list does not count, nor does one with a label that names no OS (`self-hosted`).
When bmk runs on another OS, such a project's tests run on the `[windows]` host and nowhere else:

| Command                | On this machine                                                    | On the Windows host                                                       |
|------------------------|--------------------------------------------------------------------|---------------------------------------------------------------------------|
| `make test`            | every check except pytest; the `pytest` stage says in one line why | the suite, with the project's coverage floor (`fail_under`)               |
| `make testintegration` | nothing                                                            | the tests marked `integration`                                            |
| `make test-all`        | pyright for each declared Python                                   | pytest for each declared Python, one version after another, own venv each |
| `make codecov`         | unchanged: it runs the suite here to make its report               | nothing                                                                   |

`BMK_SKIP_WINDOWS=1` is refused with exit `2`, because no test at all would run, and so is a missing
`[windows]` config; `test-all` refuses both before it builds any venv. `make test` also exits `2` for
a `fail_under` above 0 when the project's pytest cannot measure coverage: pytest-cov is not loaded, or
the project's own options pass `--no-cov`. A `test-all` cell whose Windows run could not be done is an
ERROR, so no pass is recorded for `make release`. After Ctrl-C no further version is started on the
host.

`make test` writes no `coverage.xml` for such a project: the coverage is measured on the host and only
printed there.

On Windows itself bmk runs the tests locally and needs no `[windows]` config for them: the `pytest`
stage is the Windows run, and the `windows_tests` stage passes.

An [overlay](pipelines.md) that removes or replaces the `windows_tests` stage of `make test` keeps the
suite on this machine, since a pipeline without either would pass with no test run.

---

### build-exe

Compile the project into standalone executables with [Nuitka](https://nuitka.net). It builds the
targets the project's `[tool.bmk.nuitka]` table lists (see
[pyproject-reference.md](pyproject-reference.md#executables-toolbmknuitka)), or only the ones
`--target` names, listed in the table or not. A project without the table can still test-build with
`--target`; the executable then runs the first `[project.scripts]` entry, or the one `--entry` names.
A table with `executables` builds each of them for every target; `--entry NAME` builds only that
one, with its own `nuitka-args` when the table lists it.

Each executable is one file, or with `form = "folder"` in the table a folder packed as one `.zip`
(Windows) or `.tar.gz` (Linux). A project without the table always builds one file.

Targets are `<os>-<arch>[-<base>]`:

| Target                           | Built                                                                    |
|----------------------------------|--------------------------------------------------------------------------|
| `windows-x86_64`                 | on the host of bmk's `[windows]` section, with MSVC (VS Build Tools)     |
| `linux-x86_64-manylinux`         | in `nuitka.manylinux_image` (default manylinux_2_28, glibc 2.28)         |
| `linux-x86_64-manylinux_2_<N>`   | in `quay.io/pypa/manylinux_2_<N>_x86_64`                                 |
| `linux-x86_64-debian`            | in `python:<nuitka.python>-slim-<nuitka.debian_newest>` (default trixie) |
| `linux-x86_64-debian-<codename>` | in that Debian release's `python` image                                  |
| `<os>-aarch64[-<base>]`          | refused: only x86_64 is built so far                                     |

A Linux binary runs on the glibc it was linked against and every newer one, so a manylinux build
reaches older distributions and a Debian build the newest. Each Linux target runs in its own docker
container: the project's files (tracked plus untracked-not-ignored, as they are in the working
tree) are copied in, a venv is synced from `uv.lock` (`uv sync --frozen --no-dev`, or a plain
install when there is no lock), Nuitka compiles, and the result must answer
`--version` before it counts (a folder once more from an unpacked copy of its archive).
The glibc in the file name is read inside the container. The Windows target goes through the same share and agent as [test-windows](#test-windows) and is smoke-tested
the same way on the Windows host. A window program (`--windows-console-mode=disable`) gets the same
smoke test, so it must exit 0 on `--version` without a console.

Every executable is compiled on ONE Python minor, `nuitka.python` (default `3.15`), and the project
must declare its `Programming Language :: Python :: X.Y` classifier; without it nothing builds.

File names are `<entry>-<version>-windows-x86_64.exe` and `<entry>-<version>-linux-x86_64-glibc<X.Y>`;
a folder's archive ends in `.zip` or `.tar.gz` instead.
A build from a working tree with uncommitted changes carries `+dirty` after the version
(`mytool-1.2.3+dirty-linux-x86_64-glibc2.41`), so it cannot pass for a release file, and is never
cached. A clean tree's build is cached in `<git common dir>/bmk/nuitka/cache`, one entry per
executable and per value of the `[nuitka]` settings, so two executables of one entry point are
built apart and a changed setting builds afresh. The 4 working trees used last are kept, each with
every entry it holds: a build copied from the cache counts as use, two commits with the same tree
share one place, and the tree a run just built is never pruned. Building the same commit with the
same settings again copies it from there.

An executable's name (its `[project.scripts]` key) names its files, so it must be a plain file
name: it starts with a letter or digit, holds only letters, digits and `. _ + -`, and is at most 64
characters. Any other name is refused before anything is built, exit 78, whether it comes from the
table, an `executables` item, `--entry` or the first `[project.scripts]` name. The version goes into
the file names too, so one with an epoch (`1!2.0`) or over 105 characters (98 with
`form = "folder"`) is refused before anything is built, exit 22.

Output is a JSON manifest (`ok`, `entry`, `entries`, `version`, `dirty`, `assets` with `entry`,
`target`, `file`, `glibc`, `size` and `sha256`, and `failed` with each failure's `entry`, `target`,
`problem` and last log lines), or with `--human` one line per built file (`built`, the target, the
path, its size and SHA-256) and one per failure (`FAILED`, the target, the problem) followed by its
last log lines, each after `| `, the build logs streaming to stderr as they come. `entries` lists every executable the run set out to build, a failed one
included (the assets' `entry` names the ones it built), and `entry` is the first of them. With
several executables, a `--human` failure line names the executable before the target.

|  |  |
|---|---|
| **Options** | `--target TARGET` (repeatable)  -  build only these; `--entry NAME`  -  build only this `[project.scripts]` name; `--out DIR`  -  default `dist/exe`; `--list-targets`  -  the target forms and which build here; `--human`  -  text output |
| **Make** | `make build-exe`, `make build-exe TARGET=linux-x86_64-debian`, `make build-exe TARGET="windows-x86_64 linux-x86_64-manylinux"` |
| **Config** | `[nuitka]`: `python`, `nuitka`, `manylinux_image`, `debian_newest`, `timeout_seconds` (per target); `[windows]` for the Windows target |
| **Needs** | Linux targets: docker and uv on PATH. Windows target: bmk's `[windows]` section and a project below `windows.local_share_root` |
| **Exit codes** | `0` every target built, `1` a target failed (build or smoke test), `2` it cannot build here (no docker or uv, no Windows host, outside git, no classifier for `nuitka.python`, an aarch64 target), `22` a `[project].version` bmk would not release or a file name cannot carry, `78` a bad target name, executable name, `[nuitka]` section or `[tool.bmk.nuitka]` table |

```bash
bmk build-exe --list-targets
bmk build-exe --human
bmk build-exe --target linux-x86_64-debian-bookworm --out /tmp/exe
make build-exe TARGET=windows-x86_64
```

---

### testintegration

Run integration tests only (tests marked `@pytest.mark.integration`) - the long-running / external
lane. The quick `make test` runs everything except `integration` (unit + `local_only`); see
[DEVELOPMENT.md "Test Markers"](DEVELOPMENT.md#test-markers-and-what-each-command-runs) for how the
`local_only` / `integration` / `os_*` markers and `[tool.scripts.test].exclude-markers` fit together.
A [Windows-only project](#windows-only-projects) runs them on the Windows host.

|                  |                                                                               |
|------------------|-------------------------------------------------------------------------------|
| **Aliases**      | `testi`, `ti`                                                                 |
| **Options**      | `--human`  -  use human-readable text output instead of JSON                  |
| **Arguments**    | `[ARGS]...`  -  forwarded to the pipeline's stages                            |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=test_integration`, `BMK_OUTPUT_FORMAT` |
| **Exit codes**   | `0` success, or the first failing stage's exit code                           |

Tool output defaults to **JSON**. In JSON mode, output is captured and only shown on failure. Use `--human` for full verbose output. See [test](#test) for details on output format control.

```bash
bmk testintegration
bmk testi --human
bmk ti
```

---

### build

Build Python wheel and sdist artifacts.

|                  |                                                        |
|------------------|--------------------------------------------------------|
| **Aliases**      | `bld`                                                  |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=bld`            |
| **Exit codes**   | `0` success, `2` script not found, or script exit code |

```bash
bmk build
bmk bld
```

---

### clean

Remove build artifacts, caches, and temporary files. Patterns are read from `[tool.clean].patterns` in `pyproject.toml` or built-in defaults.

|                  |                                                        |
|------------------|--------------------------------------------------------|
| **Aliases**      | `cln`, `cl`                                            |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=clean`          |
| **Exit codes**   | `0` success, `2` script not found, or script exit code |

```bash
bmk clean
bmk cln
bmk cl
```

---

### run

Run the project CLI via uvx with automatic local dependency discovery. All arguments are forwarded to the project CLI.

|                  |                                                        |
|------------------|--------------------------------------------------------|
| **Arguments**    | `[ARGS]...`  -  forwarded to the project CLI           |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=run`            |
| **Exit codes**   | `0` success, `2` script not found, or script exit code |

```bash
bmk run --help
bmk run info
bmk run --version
```

---

### commit

Create a git commit with a timestamped message. The message format is `YYYY-MM-DD HH:MM:SS - <message>`. All positional words are joined into the message.

|                  |                                                              |
|------------------|--------------------------------------------------------------|
| **Aliases**      | `c`                                                          |
| **Arguments**    | `[MESSAGE]...`  -  commit message parts (joined with spaces) |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=commit`               |
| **Exit codes**   | `0` success, `2` script not found, or script exit code       |

```bash
bmk commit fix login redirect bug
bmk c quick patch
```

---

### push

Raise outdated dependency floors (the `deps_update` pipeline, as `make test` starts), build and
run the test suite in parallel, clean, commit every change in the work tree (`git add -A`), and
push to the remote.

|                  |                                                                                                                                |
|------------------|--------------------------------------------------------------------------------------------------------------------------------|
| **Aliases**      | `psh`, `p`                                                                                                                     |
| **Arguments**    | `[MESSAGE]...`  -  commit message (default: `chores`)                                                                          |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=push`, `BMK_GIT_REMOTE` (default: `origin`), `BMK_GIT_BRANCH` (default: current branch) |
| **Exit codes**   | `0` success, `2` script not found, or script exit code                                                                         |

```bash
bmk push update readme
bmk psh
bmk p
```

---

### bump

Bump the project version. This is a command group with subcommands for each version part.

|             |            |
|-------------|------------|
| **Aliases** | `bmp`, `b` |

#### Subcommands

| Subcommand | Alias | Description                  | `BMK_COMMAND_PREFIX` |
|------------|-------|------------------------------|----------------------|
| `major`    | `ma`  | Bump major version (X+1).0.0 | `bump_major`         |
| `minor`    | `m`   | Bump minor version X.(Y+1).0 | `bump_minor`         |
| `patch`    | `p`   | Bump patch version X.Y.(Z+1) | `bump_patch`         |

```bash
bmk bump patch
bmk bump minor
bmk bump major
bmk bmp p            # short form
bmk b m              # shortest form
```

---

### release

Create a versioned release with git tag and release entry.

The branch and the tag are pushed with git, so any remote works. The release entry is made on the
server that the remote's push URL names:

| Remote                               | Release entry                                                                 |
|--------------------------------------|-------------------------------------------------------------------------------|
| github.com                           | through the `gh` CLI; without `gh` none is made                               |
| a host with a `[gitea.<host>]` table | through that Gitea's API; a table that cannot be used stops the release       |
| another ssh alias of github.com      | as github.com                                                                 |
| anything else                        | none; one line names the setting that would enable it, and the exit code is 0 |

The first row that fits decides, for `ship` too: a table named after an ssh alias counts even when
the alias leads to github.com.

The URL is the one git would push to, after its `insteadOf` and `pushInsteadOf` settings, also when
`--remote` gives a URL in place of a name. git pushes to every push URL a remote has; the first one
decides where the release entry is made.

`<host>` is the host name in the remote's URL, or the ssh alias when the URL uses one. The table
belongs in the user or host configuration; a value from a `.env` file is refused, since the table
decides where a token is sent (see [CONFIG.md](../CONFIG.md#env-file-support)):

```toml
[gitea."git.example.com"]                     # ssh://git@git.example.com:2222/acme/tool.git
api_url = "https://git.example.com/api/v1"
token_file = "~/.credentials/gitea-token"     # one line; the token may write to the repository

[gitea.forge]                                 # forge:acme/tool.git
api_url = "https://git.example.com/api/v1"
token_file = "~/.credentials/gitea-token"
```

`token_file` is an absolute path, or one starting with `~/`, in a folder that exists. Anything else
is refused with a message that names the setting and not its value, because the value may be the
token itself, pasted in place of its path.

A table that cannot be used stops every release to that host before anything is pushed or tagged,
with or without executables: a refused value, a token file that is missing, unreadable or empty, or
proxy and CA settings that no HTTPS client can be made with. The same goes for a `[gitea]` section
that is broken as a whole (`gitea = 5`, or `api_url` directly below `[gitea]`): it may have been
meant for any host, so it stops a release to every host that is not on GitHub and has no table of
its own. When the configuration cannot be loaded at all (a syntax error in a file, a refused `LOG_*`
value, a project's `.env` with a malformed key), bmk cannot know its tables, and a release to any
host that is not on GitHub stops too; `bmk config` shows the reason.

No configuration a project brings can send the token to another server, and the stage that sends the
token loads no Python module through `PYTHONPATH`, `PYTHONHOME` or the current directory, so none
from the project, unless the project is installed in the same Python environment as bmk. That is no
protection from the project's own code: whatever you run of it under your account, such as its
tests, a git hook or a pipeline stage it defines, can read the token file as you can.

A request to an `http://` address never goes through a proxy, which could read the token. For
`https://` the proxy variables (`HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`) and the CA variables
(`SSL_CERT_FILE`, `SSL_CERT_DIR`) count. A SOCKS proxy is not supported: a variable that names one
stops the release, even when `NO_PROXY` exempts the server.

A request may take 60 seconds in all. An upload may take as long as the line needs: it is given up
when no further piece of the file could be sent for 60 seconds, or when the server's answer is not
complete 15 minutes after the last piece was read from the file.

A redirect from the server is reported, not followed: a renamed repository answers one, and the
remote's URL is then out of date. When the server refuses the entry, `release` exits 1 with the tag
already pushed; running `make release` again makes it. An entry that exists for the tag gets the new
title and notes; one that is a draft stays a draft.

`release` refuses, before it pushes or tags anything, a commit whose content has no recorded
`test-all` pass: `make test` checks only the newest declared Python, so `test-all` (every declared
Python) is what vouches for the oldest. A passing `test-all` on a clean work tree records the
commit's tree in the repository's common git dir; the commit `make push` adds on an already
committed tree keeps the same tree, so it keeps the pass. Run `make test-all` on the commit, then
`make release`, or use `make ship`, which runs it when needed.

A project with a `[tool.bmk.nuitka]` table also gets its executables attached. The release's first
stage, `build_exe`, requires a server that can hold the release entry (`gh` on PATH for GitHub, a
usable `[gitea.<host>]` table and token file for a Gitea), a clean work tree (untracked files count:
the build copies them) and the `test-all` pass, then builds every executable of the table for every target as
[build-exe](#build-exe) does, from the cache when the same commit was built before. A target that
fails stops the release before anything is pushed or tagged. The executables, a `SHA256SUMS` file
and a manifest bound to the commit's tree and version wait in `<git common dir>/bmk/nuitka/release`;
after making the release entry, `release` checks each file against the manifest, adds one line
per executable to the release notes (for Linux, the glibc it needs and the image it was built on)
and uploads them, replacing attached files of the same name (on a Gitea the old file is deleted only
after the new one is stored). When an upload fails, `release` exits 1 with
the tag already pushed; running `make release` again uploads them. A project without the table
passes the stage untouched.

|                  |                                                        |
|------------------|--------------------------------------------------------|
| **Aliases**      | `rel`, `r`                                             |
| **Arguments**    | `[ARGS]...`  -  forwarded to the pipeline's stages     |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=rel`            |
| **Exit codes**   | `0` success, `2` script not found, or script exit code |

```bash
bmk release
bmk rel
bmk r
```

---

### dependencies

Check and manage project dependencies. Without a subcommand, lists dependencies. The `-u` flag triggers an update.

**Git-sourced dependencies** (private repos): use PEP 440 direct references in
`[project.dependencies]`:

```toml
"my_private_lib @ git+https://github.com/MyOrg/my_private_lib.git",
```

These are automatically skipped during PyPI version comparison. Authentication is handled
by global git config URL rewriting:

```bash
git config --global url."https://<token>@github.com/MyOrg/".insteadOf "https://github.com/MyOrg/"
```

In JSON mode (`BMK_OUTPUT_FORMAT=json`, the default), dependency checking and updating
runs silently -- no per-dependency output, no report, no summary. Dependencies are still
checked and updated, just without console output. In text mode (`--human` or
`BMK_OUTPUT_FORMAT=text`), the full dependency report is displayed.

|             |             |
|-------------|-------------|
| **Aliases** | `deps`, `d` |

| Option           | Type | Default | Description                  |
|------------------|------|---------|------------------------------|
| `-u`, `--update` | flag | `False` | Update outdated dependencies |

#### Subcommands

| Subcommand | Alias | Description                                     | `BMK_COMMAND_PREFIX` |
|------------|-------|-------------------------------------------------|----------------------|
| `update`   | `u`   | Update outdated dependencies to latest versions | `deps_update`        |

```bash
bmk dependencies          # list deps
bmk deps -u               # update deps
bmk d update              # explicit update subcommand
bmk deps u                # short form
```

---

### codecov

Upload the coverage report to Codecov.

The token is discovered by checking `CODECOV_TOKEN` in the environment first, then
searching for a `.env` file starting from the project directory and walking up to the
filesystem root.

If no token is found, the upload is **skipped gracefully**  -  a bright red warning is
printed to stderr and the command exits with code 0 (success). This means `make test`
will not fail in environments where no Codecov token is available.

|                  |                                                        |
|------------------|--------------------------------------------------------|
| **Aliases**      | `coverage`, `cov`                                      |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=cov`            |
| **Exit codes**   | `0` success, `2` script not found, or script exit code |

```bash
bmk codecov
bmk coverage
bmk cov
```

---

### custom

Run a user-defined pipeline by name. Custom pipelines are defined declaratively under `[tool.bmk.pipelines.<name>]` in `pyproject.toml` or in `bmk_makescripts/stages.toml`. If no pipeline is defined for the name, a clear error is printed.

|                  |                                                                                                                                               |
|------------------|-----------------------------------------------------------------------------------------------------------------------------------------------|
| **Arguments**    | `COMMAND_NAME` (required)  -  the command prefix to match, `[ARGS]...`  -  forwarded to the pipeline's stages                                 |
| **Env vars set** | `BMK_PROJECT_DIR`, `BMK_COMMAND_PREFIX=<COMMAND_NAME>`, `BMK_PACKAGE_NAME` (if configured)                                                    |
| **Exit codes**   | `0` success, `2` no pipeline defined for the name, `78` the configuration did not load (nothing runs), or the first failing stage's exit code |

Define the pipeline under `[tool.bmk.pipelines.<name>]` in `pyproject.toml` or `bmk_makescripts/stages.toml`. Each stage has a `name`, an `order`, and an `argv` list; stages run in order (equal orders run in parallel).

```bash
bmk custom deploy                  # runs the 'deploy' pipeline
bmk custom deploy --verbose        # forward --verbose to the stages
bmk custom migrate --dry-run       # any overlay-defined pipeline works
bmk custom nonexistent             # -> error: not found
```

---

### config

Display the current merged configuration from all sources.

|                          |                                                                         |
|--------------------------|-------------------------------------------------------------------------|
| **Pass-through profile** | Inherits `--profile` from global options; can be overridden per-command |

| Option           | Type                    | Default | Description                                                 |
|------------------|-------------------------|---------|-------------------------------------------------------------|
| `--format`       | choice: `human`, `json` | `human` | Output format                                               |
| `--section NAME` | string                  | `None`  | Show only a specific section (e.g. `lib_log_rich`, `email`) |
| `--profile NAME` | string                  | `None`  | Override profile from the root command                      |

```bash
bmk config
bmk config --format json
bmk config --section email
bmk config --profile production --format json
bmk --set lib_log_rich.console_level=DEBUG config
```

---

### config-deploy

Deploy default configuration templates to system or user directories.

| Option                               | Type                                                 | Default | Description                                             |
|--------------------------------------|------------------------------------------------------|---------|---------------------------------------------------------|
| `--target`                           | choice: `app`, `host`, `user` (repeatable, required) | -       | Target layer(s) to deploy to                            |
| `--force`                            | flag                                                 | `False` | Overwrite existing configuration files                  |
| `--profile NAME`                     | string                                               | `None`  | Override profile from the root command                  |
| `--permissions` / `--no-permissions` | flag                                                 | enabled | Set Unix permissions (app/host: 755/644, user: 700/600) |
| `--dir-mode`                         | octal string                                         | `None`  | Override directory mode (e.g. `750`, `0o750`)           |
| `--file-mode`                        | octal string                                         | `None`  | Override file mode (e.g. `640`, `0o640`)                |

Deploy targets (without profile):

| Target | Path                                    |
|--------|-----------------------------------------|
| `app`  | `/etc/xdg/{slug}/config.toml`           |
| `host` | `/etc/xdg/{slug}/hosts/{hostname}.toml` |
| `user` | `~/.config/{slug}/config.toml`          |

With `--profile production`, a `profile/production/` directory is inserted into each path.

```bash
bmk config-deploy --target app
bmk config-deploy --target user --target host
bmk config-deploy --target user --profile production --force
bmk config-deploy --target user --file-mode 640 --dir-mode 750
bmk config-deploy --target app --no-permissions
```

---

### config-generate-examples

Generate example configuration files in a target directory.

| Option          | Type                      | Default | Description                      |
|-----------------|---------------------------|---------|----------------------------------|
| `--destination` | directory path (required) | -       | Directory to write example files |
| `--force`       | flag                      | `False` | Overwrite existing files         |

```bash
bmk config-generate-examples --destination ./examples
bmk config-generate-examples --destination /tmp/bmk-examples --force
```

---

### logdemo

Run a logging demonstration to preview log output at various levels.

| Option    | Type   | Default   | Description              |
|-----------|--------|-----------|--------------------------|
| `--theme` | string | `classic` | Logging theme to preview |

```bash
bmk logdemo
bmk logdemo --theme modern
bmk --set lib_log_rich.console_level=DEBUG logdemo
```

---

### send-email

Send an email using configured SMTP settings. Supports plain text, HTML, multiple recipients, and file attachments.

| Option                                                                 | Type                | Default     | Description                                         |
|------------------------------------------------------------------------|---------------------|-------------|-----------------------------------------------------|
| `--to`                                                                 | string (repeatable) | from config | Recipient email address                             |
| `--subject`                                                            | string (required)   | -           | Email subject line                                  |
| `--body`                                                               | string              | `""`        | Plain-text email body                               |
| `--body-html`                                                          | string              | `""`        | HTML email body (sent as multipart with plain text) |
| `--from`                                                               | string              | from config | Override sender address                             |
| `--attachment`                                                         | path (repeatable)   | -           | File to attach                                      |
| `--smtp-host`                                                          | string (repeatable) | from config | Override SMTP host(s), format `host:port`           |
| `--smtp-username`                                                      | string              | from config | Override SMTP username                              |
| `--smtp-password`                                                      | string              | from config | Override SMTP password                              |
| `--use-starttls` / `--no-use-starttls`                                 | flag                | from config | Override STARTTLS setting                           |
| `--timeout`                                                            | float               | from config | Override socket timeout in seconds                  |
| `--raise-on-missing-attachments` / `--no-raise-on-missing-attachments` | flag                | from config | Error on missing attachment files                   |
| `--raise-on-invalid-recipient` / `--no-raise-on-invalid-recipient`     | flag                | from config | Error on invalid recipient addresses                |

| Exit code | Meaning                                                                                                                    |
|-----------|----------------------------------------------------------------------------------------------------------------------------|
| `0`       | Success                                                                                                                    |
| `2`       | Attachment file not found                                                                                                  |
| `22`      | Invalid argument (bad address, etc.)                                                                                       |
| `69`      | SMTP delivery failure                                                                                                      |
| `77`      | Attachment refused by btx_lib_mail's security checks                                                                       |
| `78`      | Configuration error (no SMTP hosts, sender or recipients, an invalid `[email]` section, or the configuration did not load) |

```bash
bmk send-email --to user@example.com --subject "Test" --body "Hello"
bmk send-email --to a@b.com --to c@d.com --subject "Report" \
    --body "See attached." --body-html "<h1>Report</h1>" \
    --attachment report.pdf --attachment data.csv
bmk send-email --smtp-host smtp.custom.com:465 --no-use-starttls \
    --to user@example.com --subject "Via custom SMTP" --body "Test"
```

---

### send-notification

Send a simple plain-text notification email.

| Option                                                             | Type                | Default     | Description                          |
|--------------------------------------------------------------------|---------------------|-------------|--------------------------------------|
| `--to`                                                             | string (repeatable) | from config | Recipient email address              |
| `--subject`                                                        | string (required)   | -           | Notification subject line            |
| `--message`                                                        | string (required)   | -           | Notification message (plain text)    |
| `--from`                                                           | string              | from config | Override sender address              |
| `--smtp-host`                                                      | string (repeatable) | from config | Override SMTP host(s)                |
| `--smtp-username`                                                  | string              | from config | Override SMTP username               |
| `--smtp-password`                                                  | string              | from config | Override SMTP password               |
| `--use-starttls` / `--no-use-starttls`                             | flag                | from config | Override STARTTLS setting            |
| `--timeout`                                                        | float               | from config | Override socket timeout in seconds   |
| `--raise-on-invalid-recipient` / `--no-raise-on-invalid-recipient` | flag                | from config | Error on invalid recipient addresses |

```bash
bmk send-notification --to ops@example.com --subject "Deploy OK" --message "All good"
bmk send-notification --to a@b.com --to c@d.com --subject "Alert" --message "Disk 90%"
```

---

### info

Print resolved package metadata (version, author, paths, Python version).

```bash
bmk info
```

---

### ship

Push, release, and wait for the release workflow. The local gate that `push` runs (`make test`:
Linux, plus Windows when `[tool.ci].os` lists it) is the release gate; GitHub CI does not run on
a push, and `ship` waits for it only when `--ci` asks for a dispatched run. After the tag, `ship`
waits for the workflow named by `--release-workflow` only when that workflow starts on a tag push
or a release event (the public template's PyPI publish); a dispatch-only release workflow is not
waited for.

Between the push (and the `--ci` run) and the tag, `ship` runs `test-all` when the pushed content
has no recorded `test-all` pass, since `release` refuses such content; a failing `test-all` stops
`ship` before the tag, with the push already done.

```bash
bmk ship                                     # or: make ship / make sh
bmk ship --ci                                # dispatch CI on the pushed branch, wait, then release
bmk ship --ci-workflow CI --release-workflow Release
```

| Option               | Description                                                           |
|----------------------|-----------------------------------------------------------------------|
| `--ci`               | Dispatch the CI workflow and wait for it to pass before the tag       |
| `--ci-workflow`      | Workflow name `--ci` dispatches                                       |
| `--release-workflow` | Workflow to wait for after the tag, when it starts on the release tag |

The waits need the GitHub CLI (`gh`). Without it `ship` still pushes and releases and says the
release workflow was not watched; `--ci` without `gh` is refused before anything is pushed. For a
remote that is not on GitHub `ship` watches no workflow and says so, and refuses `--ci` before
anything is pushed. What `release` would refuse about the remote's server is refused before
`ship`'s push too: a `[gitea]` table that cannot be used, or a project with a `[tool.bmk.nuitka]`
table and no server that takes its executables (on GitHub, no `gh`).

`ship` takes a commit message like `push` does. Give it via `MSG="..."` from make, not
`ARGS=`, since `ship` also takes the options above.

Alias: `sh`.

---

### fail

Trigger an intentional failure to test error handling. Combine with `--traceback` to see the full stack trace.

```bash
bmk fail
bmk --traceback fail
```

---

### Exit Codes

All commands use POSIX-conventional exit codes:

| Code  | Name               | Meaning                                                     |
|-------|--------------------|-------------------------------------------------------------|
| `0`   | SUCCESS            | Command completed successfully                              |
| `1`   | GENERAL_ERROR      | Unspecified failure                                         |
| `2`   | FILE_NOT_FOUND     | Script or file not found (errno ENOENT)                     |
| `13`  | PERMISSION_DENIED  | Insufficient permissions (errno EACCES)                     |
| `22`  | INVALID_ARGUMENT   | Bad input value (errno EINVAL)                              |
| `69`  | SMTP_FAILURE       | Email delivery failed (sysexits EX_UNAVAILABLE)             |
| `77`  | ATTACHMENT_REFUSED | An attachment refused by the mail library's security checks |
| `78`  | CONFIG_ERROR       | Configuration error (sysexits EX_CONFIG)                    |
| `110` | TIMEOUT            | Operation timed out (ETIMEDOUT)                             |
| `130` | SIGNAL_INT         | Interrupted by SIGINT (Ctrl+C)                              |
| `141` | BROKEN_PIPE        | Broken pipe (SIGPIPE)                                       |
| `143` | SIGNAL_TERM        | Terminated by SIGTERM                                       |

#### Exit Code Behaviour

**Signal handling:** `lib_cli_exit_tools` installs signal handlers at CLI startup
that translate SIGINT and SIGTERM into structured exceptions with correct POSIX exit
codes (128 + signal number). Ctrl+C produces exit code 130; `kill -TERM` produces 143.

**Subprocess signal propagation:** When a subprocess is killed by a signal, Python
reports its return code as a negative value (e.g., `-2` for SIGINT). bmk normalises
these to the POSIX `128+N` convention before propagating, so `bmk test` exits 130
(not -2) when the test script is interrupted.

**Stage exit codes:** The stage runner propagates the actual exit code from the first
failing stage. If a stage exits 42, `bmk test` exits 42 (not a generic 1). SIGINT/SIGTERM
handlers terminate running child processes during parallel execution and exit with the
correct signal code (130 for SIGINT, 143 for SIGTERM).

---

### Command Alias Quick Reference

| Full command          | Aliases           |
|-----------------------|-------------------|
| `test`                | `t`               |
| `testintegration`     | `testi`, `ti`     |
| `build`               | `bld`             |
| `clean`               | `cln`, `cl`       |
| `commit`              | `c`               |
| `push`                | `psh`, `p`        |
| `bump`                | `bmp`, `b`        |
| `bump major`          | `bump ma`         |
| `bump minor`          | `bump m`          |
| `bump patch`          | `bump p`          |
| `release`             | `rel`, `r`        |
| `dependencies`        | `deps`, `d`       |
| `dependencies update` | `deps u`          |
| `codecov`             | `coverage`, `cov` |

---

