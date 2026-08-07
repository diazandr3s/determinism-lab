# Contributing

This repository is under authenticated internal development and has no public-source license.
Contribution access does not grant redistribution rights.

## Change workflow

1. Create a topic branch or worktree; do not develop on the protected main branch.
2. Keep unrelated local changes intact and never commit registries, results, models, engines,
   credentials, addresses, aliases, or serials.
3. Update the descriptor catalog and effective-manifest contract with behavior changes.
4. Add tests at the lowest interface plus the relevant cross-platform/topology contract tests.
5. Run the controller checks from `README.md` and the applicable C++/hardware gates from
   `docs/release/release-checklist.md`.
6. Update canonical `agent/skills/`, then run `<python> agent/sync_skills.py --check` with Python
   3.11–3.14 (choose `py -3.14`, `-3.13`, `-3.12`, or `-3.11` explicitly on Windows; use a
   `python3` whose version is `>=3.11,<3.15` on macOS/Linux); never edit an adapter procedure
   independently.
7. Update `CHANGELOG.md`, support matrix, architecture contracts, and third-party inventory when affected.

Changes that can alter measured numbers require evidence from both topologies and review by the
measurement and software owner roles in `OWNERSHIP.md`. New platform profiles remain experimental
until a hardware release gate establishes their facts.

Do not run tests that mutate shared hardware without the device owner's approval. Controller unit,
syntax, catalog, link, skill, and mocked-SSH tests are safe by default.
