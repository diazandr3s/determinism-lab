# Contributing

This repository is under authenticated internal development and has no public-source license.
Contribution access does not grant redistribution rights.

## Change workflow

1. Create a topic branch or worktree; do not develop on the protected main branch.
2. Keep unrelated local changes intact and never commit registries, results, models, engines,
   credentials, addresses, aliases, or serials.
3. Update the descriptor catalog and effective-manifest contract with behavior changes.
4. Add tests at the lowest interface plus the relevant cross-platform/topology contract tests.
5. Run the controller checks from `README.md` and any applicable hardware qualification.
6. Update canonical `.agents/skills/`, regenerate adapters with
   `<python> tools/sync_skills.py --prune`, then run `<python> tools/sync_skills.py --check` with Python
   3.11–3.14 (choose `py -3.14`, `-3.13`, `-3.12`, or `-3.11` explicitly on Windows; use a
   `python3` whose version is `>=3.11,<3.15` on macOS/Linux); never edit an adapter procedure
   independently.
7. Update README, AGENTS, catalog contracts, and third-party inventory when affected.

Changes that can alter measured numbers require evidence from both topologies and review by the
measurement and software maintainers. New platform profiles remain experimental until their build,
clock, smoke, and claimed source behavior are exercised on hardware.

Do not run tests that mutate shared hardware without the device owner's approval. Controller unit,
syntax, catalog, link, skill, and mocked-SSH tests are safe by default.
