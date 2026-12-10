# Nuitka executables on the GitHub release - design

Status: approved 2026-12-03; probes B0 done (results below). Implementation: B1.

## Goal

A project marks in `pyproject.toml` that it ships standalone executables. bmk compiles them with
Nuitka (onefile) for each listed target, smoke-tests each one, and `make release` attaches them
to the GitHub release. `bmk build-exe` builds any target on request, without a release, for
testing.

## Why one Linux build per glibc floor, not per distribution

A Linux binary runs on the glibc it was linked against and every newer one, never an older one.
One build per CPU architecture, made on the oldest glibc to support, therefore covers every newer
distribution at once. Two Linux builds per architecture are shipped by decision:

* `manylinux`: the manylinux_2_28 image, glibc 2.28 (widest reach).
* `debian`: the newest Debian stable (today trixie, glibc 2.41), the floor of the current release.

The glibc version is read inside the build container and goes into the asset's file name.

## The project table

```toml
[tool.bmk.nuitka]
targets = [
  "windows-x86_64",            # the Windows host of bmk's [windows] section, MSVC
  "linux-x86_64-manylinux",    # manylinux image from bmk config (default manylinux_2_28)
  "linux-x86_64-debian",       # newest Debian stable from bmk config (today trixie)
  # "linux-x86_64-debian-bookworm",   # a pinned Debian release, by codename
  # "linux-x86_64-manylinux_2_34",    # an exact manylinux floor
]
entry = "mytool"                         # optional: a [project.scripts] name; default the first
nuitka-args = ["--include-package-data=mytool"]   # optional, extra flags (--name=value)
```

Several executables from one project (a console and a window program) are listed under
`executables` instead of `entry`, each built for every target; an item's own `nuitka-args` come
after the table's:

```toml
executables = [
  { entry = "mytool" },
  { entry = "mytoolw", nuitka-args = ["--windows-console-mode=disable"] },
]
```

`nuitka-args` refuses what bmk sets itself (the build mode, the output directory and file name, the
file to compile), abbreviated or not, and a bare word or `--`, which Nuitka would read as the file
to compile.

Target grammar: `<os>-<arch>[-<base>]`.

| Part   | Values                                                                    |
|--------|---------------------------------------------------------------------------|
| `os`   | `windows`, `linux`                                                        |
| `arch` | `x86_64`, `aarch64`                                                       |
| `base` | Linux only: `manylinux`, `manylinux_2_<N>`, `debian`, `debian-<codename>` |

Refused before anything builds: an unknown or malformed name, a duplicate, a `base` on Windows or
none on Linux, and an `entry` not in `[project.scripts]` (exit 78); a target with no build path on
this machine (exit 2). `aarch64` has no build path yet, so listing it is refused with that reason.

Executables are compiled only on one Python minor, bmk config `nuitka.python` (default `3.15`). A
project whose classifiers lack `Programming Language :: Python :: 3.15` is refused with that
reason before anything builds.

## bmk configuration (`[nuitka]`)

| Key               | Default                                | Meaning                                     |
|-------------------|----------------------------------------|---------------------------------------------|
| `python`          | `"3.15"`                               | the minor every executable is compiled on   |
| `nuitka`          | `">=4.4.1"`                            | the Nuitka requirement installed per build  |
| `manylinux_image` | `"quay.io/pypa/manylinux_2_28_x86_64"` | the image behind base `manylinux`           |
| `debian_newest`   | `"trixie"`                             | the codename behind base `debian`           |
| `timeout_seconds` | `3600`                                 | the bound on one target's build, smoke test |

The Windows build reuses the `[windows]` section (host, user, key, share) of the test gate.

## Asset names

* `mytool-1.2.3-windows-x86_64.exe`
* `mytool-1.2.3-linux-x86_64-glibc2.28` (manylinux)
* `mytool-1.2.3-linux-x86_64-glibc2.41` (Debian 13)
* `SHA256SUMS` over all of them.

A build of a dirty tree carries `+dirty` in the version part (`mytool-1.2.3+dirty-...`) and is
never cached, so it cannot be mistaken for a release file. The release notes gain one line per
asset, e.g. "`mytool-1.2.3-linux-x86_64-glibc2.41`: Linux x86_64, needs glibc 2.41 or newer
(built on python:3.15-slim-trixie)".

## Builds

**Linux:** `docker run --rm` the base image with the project mounted read-only and a build script
shipped in. Inside: install a C compiler and patchelf where the image lacks them (Debian), unpack
the static libpython on manylinux, make a venv from the project plus Nuitka, write a launcher for
the entry, run `nuitka --mode=onefile`, read the glibc with `os.confstr("CS_GNU_LIBC_VERSION")`,
run `<exe> --version` there as the smoke test, and copy the executable out. Nothing is written into
the project tree.

**Windows:** the `build` mode of the test gate's agent (`agent.ps1`, the same transport: copied
over ssh, run with `-File`, password and request on stdin, bounded by `nuitka.timeout_seconds`).
The source is staged below the git common dir, which the host reaches through the share: map the
share, make a local venv, run `nuitka --mode=onefile --msvc=latest`, smoke-test `--version`, copy
the exe back into the staged run directory on the share, purge the local run dir in a `finally`.

**Cache:** a clean tree's builds under `<git common dir>/bmk/nuitka/cache/<tree>-<settings>/`,
one directory per target holding the binary and its `facts.json` (written last; a hit is
re-measured against it). The key covers the tree hash, the executable's name and every setting that shapes a
binary (build Python, Nuitka specifier, base images, entry point, extra Nuitka arguments). The 4
trees used last are kept, each with every entry it holds, and the tree a run just built is never
pruned, so a release that stopped after its builds, run again on the same commit, copies every
executable instead of compiling.

## Commands

* `bmk build-exe [--target T ...] [--entry NAME] [--out DIR]`, make form
  `make build-exe TARGET=T`. Builds the working tree as it is, dirty included. With no `--target`
  it builds the table's list; a project without the table can still test-build with `--target`.
  It builds every executable of the table, or only the one `--entry` names.
  Output goes to `--out` (default `dist/exe/`), and one manifest line per file to stdout or the
  JSON envelope.
* `bmk build-exe --list-targets`: the grammar, the bases the current config resolves, and which
  targets have a build path on this machine.
* `make release` on a project with the table: its first stage, `build_exe` (in-process, since it
  needs bmk's `[nuitka]` and `[windows]` sections), requires `gh`, a clean tree (untracked files
  count) and a test-all pass, then builds or reuses every target into
  `<git common dir>/bmk/nuitka/release` with `SHA256SUMS` and `release.json`; any failure stops
  the release with nothing pushed. The release stage checks the manifest belongs to this tree and
  version before pushing, and after `gh release create` writes the notes and uploads the assets
  plus `SHA256SUMS` with `gh release upload --clobber`. A failed upload fails the release; running
  it again uploads from the cache. `ship` inherits this through release.

Exit codes of `bmk build-exe`: 0 every target built, 1 a target failed, 2 it cannot build here
(no docker or uv, no Windows host, the share out of reach, outside git, no 3.15 classifier), 22
or 78 a bad argument or configuration.

Memory: only file paths are held; uploads stream from disk.

## Probe results (B0, 2026-12-03)

Pilot: btx_lib_mail's CLI (4.6.4), Nuitka 4.4.1, onefile, scripts in `nuitka-probe/`.

| Target                 | Interpreter                              | Size (bytes) | Runs on                          |
|------------------------|------------------------------------------|--------------|----------------------------------|
| linux-x86_64-debian    | python:3.15-slim-trixie, CPython 3.15.2  | 21,560,088   | glibc 2.41+; refused by bookworm |
| linux-x86_64-manylinux | manylinux_2_28 `/opt/python/cp315-cp315` | 18,898,408   | glibc 2.28+ (AlmaLinux 8 up)     |
| windows-x86_64         | uv's CPython 3.15.2, MSVC 14.3           | 19,274,240   | Windows (smoke test on the host) |

Findings the implementation must carry:

* The Debian slim image has no C compiler: install `gcc` and `patchelf`.
* The manylinux CPython has no shared libpython. Nuitka refuses ("Automatic detection of static
  libpython failed") until `/opt/_internal/static-libs-for-embedding-only.tar.xz` is unpacked.
* On Windows, `--msvc=latest` finds the Build Tools through vswhere; `cl.exe` need not be on PATH.
* Windows PowerShell 5.1 under `$ErrorActionPreference = 'Stop'` dies on a native tool's stderr
  progress line (uv): run native calls under `Continue` and check `$LASTEXITCODE`.
* A Nuitka log redirected with `*>` in Windows PowerShell 5.1 is UTF-16.
* Build times were 6 to 20 minutes per target under load, so `timeout_seconds` defaults to an hour
  and the release builds run before anything is pushed.

## Out of scope

Code signing of the Windows executable, macOS, musl/Alpine. `aarch64` comes later with its own
build path.
