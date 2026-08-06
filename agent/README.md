# Agent-neutral automation

`agent/skills/` is the single source of truth for repository-aware agents. Each skill delegates
repeatable work to the standard-library `labctl` CLI instead of duplicating shell recipes.

Adapters under `.claude/skills/` contain only discovery metadata and a pointer here. Validate the
one-to-one mapping with `py -3` on Windows or `python3` on macOS/Linux (Python 3.11+):

```text
<python> agent/sync_skills.py --check
```

Run without `--check` to regenerate adapters after adding or renaming a canonical skill.
