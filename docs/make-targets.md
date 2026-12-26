# make targets

The Makefile bmk installs is a thin wrapper: each target calls the bmk command of the
same name. See [cli-reference.md](cli-reference.md) for the options each accepts.

| Command | Options / Subcommands | Description |
|---|---|---|
| `make test\|t` | `[--human]` | Run test suite (lint, format, type-check, pytest) on the newest declared Python; pytest runs in parallel when the project's venv has pytest-xdist |
| `make test-all` | `[--human]` | Run pytest + pyright on EVERY declared Python version (the matrix), plus a free-threaded `X.Yt` cell per `[tool.ci] free-threaded` entry, in parallel unless capped by `[tool.scripts.test-all] workers`; a pass on a clean tree is recorded for `make release` |
| `make test-windows` | `[FRESH=1]` | Run pytest on the `[windows]` host or the best free one of `windows.hosts` (see `bmk test-windows`); `FRESH=1` rebuilds the Windows-side venv. `make test` runs it last on its own when `[tool.ci].os` lists a `windows-*` runner (`BMK_SKIP_WINDOWS=1` skips that). A project that lists only `windows-*` runners has all its tests run there, those of `test-all` and `testintegration` included |
| `make test-human\|th` |  | Run test suite with human-readable output |
| `make testintegration\|testi\|ti` | `[--human]` | Run integration tests only (`pytest -m integration`) |
| `make testintegration-human\|tih` |  | Run integration tests with human-readable output |
| `make codecov\|coverage\|cov` |  | Upload coverage report to Codecov |
| `make build\|bld` |  | Build wheel and sdist artifacts |
| `make build-exe` | `[TARGET="t1 t2"]` `[ARGS="--out DIR --human"]` | Compile standalone executables with Nuitka for the `[tool.bmk.nuitka]` targets, or only the named ones (see `bmk build-exe`) |
| `make clean\|cln\|cl` |  | Remove build artifacts and caches (KEEPS the venvs) |
| `make clean-all` |  | Remove build artifacts, caches AND every virtual environment (`.venv*`) |
| `make run` |  | Run the project CLI |
| `make bump-patch` |  | Bump patch version X.Y.(Z+1) |
| `make bump-minor` |  | Bump minor version X.(Y+1).0 |
| `make bump-major` |  | Bump major version (X+1).0.0 |
| `make bump\|bmp\|b` | subcommands: `[major\|ma]` `[minor\|m]` `[patch\|p]` | Bump patch version (default) |
| `make commit\|c` | `[MESSAGE...]` or `MSG="..."`; env: `BMK_COMMIT_MESSAGE` | Create a git commit with timestamped message |
| `make push\|psh\|p` | `[MESSAGE...]` or `MSG="..."`; env: `BMK_GIT_REMOTE` (=origin), `BMK_GIT_BRANCH` (=current) | Run tests, commit, and push to remote |
| `make release\|rel\|r` |  | Tag `v` + the project version, push, make the release entry (GitHub via `gh`, or a configured Gitea); refuses content with no recorded `make test-all` pass; builds and attaches the `[tool.bmk.nuitka]` executables |
| `make ship\|sh` | `[--ci]` `[--ci-workflow NAME]` `[--release-workflow NAME]`; `[MESSAGE...]` or `MSG="..."` | Push, run `test-all` when the pushed content has no recorded pass, release, wait for a tag-triggered release workflow; `--ci` waits for a dispatched CI run first |
| `make dependencies\|deps\|d` | `[--update\|-u]`; subcommands: `[update\|u]` | Check and list project dependencies |
| `make dependencies-update` |  | Update dependencies to latest versions |
| `make config` | `[--format {human\|json}]` `[--section SECTION]` | Show current merged configuration |
| `make config-deploy` | `[--target {app\|host\|user}]` `[--force]` `[--[no-]permissions]` | Deploy configuration to system/user directories |
| `make config-generate-examples` | `[--destination PATH]` `[--force]` | Generate example configuration files |
| `make send-email` | `[--subject]` `[--body\|--body-html]` `[--to]` `[--attachment]` | Send an email via configured SMTP |
| `make send-notification` | `[--subject]` `[--message]` `[--to]` `[--from]` | Send a plain-text notification email |
| `make custom` | `<name> [args...]` | Run a user-defined pipeline |
| `bmk install` |  | Install or update the bmk Makefile in cwd |
| `make ensure` | `[--dry-run]` `[--strict]` | Install missing external tools for this OS |
| `make info` |  | Print resolved package metadata |
| `make version-current` |  | Print current version |
| `make dev` |  | Install package with dev extras (editable) |
| `make install` |  | Editable install (no dev extras) |
