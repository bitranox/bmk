# Folder executables: a program folder packed as one archive

**Goal:** a project can ship its Nuitka executable as a folder in one archive instead of a onefile
executable. Onefile stays the default, and a project that does not set the new key gets exactly what
it gets today.

**Why:** a onefile executable unpacks itself into a temporary folder at every start and leaves that
folder behind when it is killed. A folder starts from where it lies.

## What the user sees

```toml
[tool.bmk.nuitka]
targets = ["windows-x86_64", "linux-x86_64-manylinux"]
form = "folder"      # default "onefile"
```

| Form      | Windows asset                     | Linux asset                                  |
|-----------|-----------------------------------|----------------------------------------------|
| `onefile` | `mytool-1.2.3-windows-x86_64.exe` | `mytool-1.2.3-linux-x86_64-glibc2.28`        |
| `folder`  | `mytool-1.2.3-windows-x86_64.zip` | `mytool-1.2.3-linux-x86_64-glibc2.28.tar.gz` |

The archive holds one top folder, `mytool-1.2.3/`, with `mytool.exe` (Linux: `mytool.bin`) and the files
it needs. `SHA256SUMS`, `release.json` and the upload treat the archive like any other asset.

## Decisions

1. **One key for the whole table**, not one per executable: no project needs both forms at once.
2. **Zip on Windows, tar.gz on Linux.** Windows opens a zip without extra software. A zip unpacked
   by many Linux tools loses the executable bit; a tar keeps it, and symbolic links too.
3. **The version is in the top folder's name**, so a new version unpacked beside an old one never
   mixes with its files.
4. **The archive is tested, not the build folder.** The build host unpacks the finished archive into an
   empty folder and runs `--version` from there. The program does not run before it is packed: what
   it writes beside itself on its first start would end up in the archive.
5. **The archive is made on the build host**, by the build Python's own `zipfile` module (run with
   `-I`) or by `tar`. The unit that crosses the share, goes into the cache and is measured stays one file.
6. **The cache key names the form only when it is `folder`**, so no cached onefile build is rebuilt.
7. **`--output-folder-name` is refused in `nuitka-args` with `form = "folder"`**, also abbreviated: it
   would move the folder bmk packs. With onefile it stays accepted, as today. `--mode`, `--onefile`
   and `--standalone` stay refused in both forms; with `folder` the message says so.
8. **A version may have 98 characters with `folder`** (105 with onefile), because `.tar.gz` makes the
   longest file name 7 characters longer.
9. **Two executables in one project give two archives**, each with its own folder. Sharing one folder
   needs Nuitka's multi-program build and is not part of this.
10. **On Linux the program in the folder is `<entry>.bin`**, on Windows `<entry>.exe`. Measured: with
    a program named like the package whose data files it ships, Nuitka stops with "data file to be
    placed in distribution as 'mytool' conflicts with executable 'mytool'". `.bin` is Nuitka's own
    default ending.
11. **The archive's name comes from its own function, `folder_asset_name`**, not from a `form`
    parameter of `asset_name`: that one already has five parameters, the most the lint rule PLR0913
    allows here.

## What can go wrong, and what happens

| Case                                                         | Result                                                                |
|--------------------------------------------------------------|-----------------------------------------------------------------------|
| `form` misspelt, or not a string                             | refused before anything builds, exit 78, naming the two values        |
| Nuitka ends with 0 but there is no program in its folder     | the target fails and names the missing file                           |
| Packing or unpacking fails (disk full)                       | the target fails with the step's name and the log's last lines        |
| The program does not start from the unpacked archive         | the target fails at the `--version` step                              |
| An archive from an earlier build lies in the output folder   | removed first, as with onefile                                        |
| `form` changed between two builds of the same commit         | impossible for a clean tree (the file is part of it); the key differs |
| A virus scanner holds a new file open on Windows             | the folder is copied under its final name, not renamed                |
| `--entry` or `--target` in a project without the table       | onefile, as today                                                     |

## Tasks

Each task is test first, ends with `make test` and one commit.

- [x] **1. Names and settings.** `ExeForm` (`onefile`, `folder`) in `domain/enums.py`; `form` in
  `version_name_problem` and `folder_asset_name` (decision 11; `domain/exe_target.py`); the `form` key and the
  `--output-folder-name` refusal in `nuitka/settings.py`; `form` in `BuildPlan` (`nuitka/plan.py`).
  Tests: both names per system, the 98 and 105 limits at and one past the edge, a bad `form`, the
  refusal per form and abbreviated, no `form` key gives `onefile`.
- [x] **2. Carrying it through.** `form` in `cache_key`, `run_builds`, `DispatchingBuilder` and the
  release-notes line ("unpack it and run `mytool.exe`"). Tests: the onefile key equals a key recorded
  from today's code, the folder key differs, a folder asset passes through cache, `release.json` and
  the upload list.
- [x] **3. Linux build.** `linux_build.sh` and `linux.py`: standalone build, pack, unpack, `--version`,
  copy out. Tests: the command line, the result line, and a real docker build whose archive is
  unpacked and run (exec bit and top folder checked).
- [x] **4. Windows build.** `BuildAgentRequest`, `windows.py` and `agent.ps1`: the same steps. Tests: the
  request, a stale archive, a missing archive, and a real build on the Windows host.
- [x] **5. Documents.** `docs/pyproject-reference.md`, `docs/cli-reference.md`, `docs/make-targets.md`,
  `docs/systemdesign/module_reference.md`, `README.md`, `CHANGELOG.md`, and the `devops-bmk` skill page,
  which today says bmk has no folder build. The skill's copy in the bitranox-skills repository follows
  with the release.
- [x] **6. Proof.** Build sysdelta for Windows with `form = "folder"` from a scratch copy, unpack it and
  run it; then one review of the whole branch and its fixes.

## Limits

- Python 3.10 stays bmk's floor; the tests run on Linux, Windows and macOS.
- Existing onefile tests stay unchanged. One that has to change is a finding, not an edit.
- Nothing is pushed, tagged or released without a separate go.
