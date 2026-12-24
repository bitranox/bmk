# devops-bmk: projects tested only on Windows (2026-12-24)

Change: `references/windows-and-executables.md`, Windows tests section, gains a bullet with
sub-bullets on a project whose `[tool.ci].os` lists nothing but `windows-*` runners: what
`make test`, `make testintegration`, `make test-all` and `make codecov` run where, where the
coverage floor is enforced and what it needs, the refused `BMK_SKIP_WINDOWS=1`, and the bmk version
that has it. The skip bullet points at the exception; the "coverage on Linux only" and "`test-all`
on Linux only" sentences name it. SKILL.md's routing row and `references/output-format.md` name the
new case.

- [x] Step 0b: `skill_decisions.py show devops-bmk --kind rejected,removed --full` read; no entry
      touches the Windows stage or `[tool.ci].os`.
- [x] Skill type: reference. Test: an application scenario (a Windows-only project on a Linux
      machine: which check runs where, a push while the host is down, the coverage floor, 3.14 in
      `test-all`, `testintegration` and `codecov`), six questions, quote or NOT IN TEXT.
- [x] Commands executed on a sample Windows-only project before GREEN: `bmk test` exit 0 with the
      suite and the coverage floor on Windows, `bmk testintegration` exit 0 on Windows,
      `bmk test-all` exit 0 for 3.14 and 3.15, `BMK_SKIP_WINDOWS=1 bmk testintegration` exit 2 with
      the refusal, `bmk test` exit 1 with a test that fails on Windows.
- [x] RED (page before the change, headless, no tools), opus and haiku: both answered that pytest
      also runs on Linux, that `BMK_SKIP_WINDOWS=1 make push` pushes, and that `test-all` runs 3.14
      on Linux; both found nothing on the floor, `testintegration` or `codecov`.
- [x] GREEN round 1, opus and haiku: all six answers right, and both named the same two gaps: the
      skip bullet still said without exception that the push goes through, and nothing said what
      `make push` does after the refusal.
- [x] Fix round: the skip bullet points at the exception, the refusal names `make push` and that
      nothing is pushed, one sub-bullet per command, the missing pytest-cov outcome.
- [x] GREEN round 2, opus and haiku: all six answers right with quotes, no unresolved
      contradiction. Remaining wording gaps closed afterwards without another probe: "all three"
      became the command names, the refused skip names exit 2, "no gated push" became "`make push`
      cannot pass".
- [x] Declined gaps (round 2):
  - Which Python the pyright cells use, and how the host gets a 3.14 interpreter: covered by
    `references/venv.md` for the cells, and uv installs the interpreter on the host.
  - Whether `make test-windows` alone enforces the floor: no reader decision depends on it.
- [x] Review round, after the code changed (`--no-cov` with a floor, bmk run on Windows itself, an
      overlay without `windows_tests`, proof of a run from `coverage.xml`): GREEN round 3, opus and
      haiku, five new questions, all right with quotes. One gap closed afterwards without another
      probe: the passing verdict "includes the Windows run" now names the overlay as the exception.
- [x] Tiers: opus and haiku, RED and three GREEN rounds, 8 cells.
- [x] No session narrative, no host names or addresses added.
- [x] Decisions: none - the pages describe what bmk 3.41.0 does; no rule of the skill was chosen or dropped.
