# Review checklist - venv.md example floor 3.12 (2026-12-07)

Change: the `[project]` example in `references/venv.md` reads `requires-python = ">=3.12"` with a
`Programming Language :: Python :: 3.12` classifier, and the sentence after it names `>=3.12`.
It mirrors the marketplace copy of this skill, where every documentation example below 3.12 was
raised to 3.12; the two copies are byte-identical again (the marketplace's mirror check compares
them). bmk's own floor is untouched.

- [x] Decisions: none - a value in an illustrative example; no rule of the skill changes.
- [x] Ledger (marketplace copy): `skill_decisions.py check devops-bmk` 0 findings; no live rule
      names the example's floor.
- [x] RED/GREEN: not run. The example demonstrates that `requires-python` is a floor that never
      names the newest version; the point holds for any floor value, and the prose around it is
      unchanged except the quoted value.
- [x] ASCII only, no history lines, no private hosts or paths.
