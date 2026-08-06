# Agent-neutral automation

`agent/skills/` is the single source of truth for repository-aware agents. Each skill delegates
repeatable work to the standard-library `labctl` CLI instead of duplicating shell recipes.

Adapters under `.claude/skills/` contain only discovery metadata and a pointer here. Validate the
one-to-one mapping with Python 3.11–3.14. On Windows select an installed supported version
explicitly (`py -3.14`, `py -3.13`, `py -3.12`, or `py -3.11`); on macOS/Linux use a `python3`
whose version is `>=3.11,<3.15`:

```text
<python> agent/sync_skills.py --check
```

Run without `--check` to update owned adapters after changing a canonical skill. Use `--prune`
only when intentionally removing stale generated adapters; personal agent files are preserved.
