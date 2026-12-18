# Hermes adapter

Hermes discovers plugins by scanning `$HERMES_HOME/plugins/` (default `~/.hermes/plugins/`)
for a directory with a `plugin.yaml`. `name: tiberius` in that file is the identifier;
`provider.py` implements the `MemoryProvider` contract, which is what `hermes memory
setup` lists.

The agent surface — the `fact_store` actions (`add`, `search`, `probe`,
`show`, `entities`, `related`, `reason`, `brief`, `drift`, `contradict`,
`update`, `remove`, `list`, `stats`, `checkpoint`, `handoff`, `supersede`,
`merge`, `hygiene`, `add_batch`), the `fact_feedback` tool, per-turn prefetch,
and session-end extraction — is the same operation surface as the other
adapters; [`tools.md`](tools.md) is the canonical reference. (Handoff is manual
on Hermes — `handoff set`/`show`/`clear`; the auto-surfacing and checkpoint
promotion live in the OpenCode and Pi adapters, which own the session
lifecycle.)

## Install

```bash
git clone https://github.com/Greg-GB/tiberius ~/.hermes/plugins/tiberius
```

Enable it in `config.yaml`:

```yaml
plugins:
  enabled: [tiberius]
```

Then pick it as your memory provider:

```bash
hermes memory setup    # select "tiberius"
```

Config in `config.yaml` under `plugins.tiberius`:

| Key | Default | Description |
|-----|---------|-------------|
| `db_path` | `$HERMES_HOME/tiberius_store.db` | SQLite database path |
| `read_stores` | unset | read-only shared stores that `search`/`probe` span (YAML list of paths, or comma-separated; `$HERMES_HOME` expands) — cross-profile recall, one writer many readers (`docs/cross-store.md`) |
| `auto_extract` | `false` | Auto-extract facts at session end |
| `broad_extract` | `false` | With `auto_extract`: also harvest broad sentence-initial declaratives ("the server is at …", "we use X for Y"); written below the recall floor (trust 0.2) and promoted by feedback, capped at 0.6 (`docs/auto-extract.md`) |
| `default_trust` | `0.5` | Default trust score for new facts |
| `hrr_dim` | `1024` | HRR vector dimensions |
| `skill_dirs` | unset | skill catalog dirs (`<skill>/SKILL.md`, category-nested layouts OK) — when set: `skill-sync` at session start, a trust-floor + per-turn ranked skill block in the prefetch, and session-end usage feedback for skills the model loads (`skill_view`). Unset: zero behavior change |
| `skills_top` | `3` (when `skill_dirs` set) | per-turn skill block: top-k for the current query (new skills only — deduped per session, shared with the floor) |
| `skills_floor` | `2` (when `skill_dirs` set) | session-start skill block: top-N catalog skills by trust |

Optional: the repo's cross-harness usage skill
(`skills/tiberius-usage/SKILL.md`) teaches the agent how to use the memory
well — recall before answering, store only durable facts, rate recall
quality. Put it where Hermes discovers skills (e.g. symlink it into
`$HERMES_HOME/skills/`); with `skill_dirs` set it also joins the ranked
skill catalog.

## Uninstall

1. Remove `tiberius` from `plugins.enabled` in `config.yaml` — and switch the
   memory provider first (`hermes memory setup`) if tiberius is the active one.
2. Delete the clone: `rm -rf ~/.hermes/plugins/tiberius`.
3. Restart the gateway so it stops loading the plugin.
4. **The database stays.** Uninstalling only stops Hermes reading and writing —
   the file at `db_path` (default `~/.hermes/tiberius_store.db`) is untouched.
   Keep it as a backup, or delete it if you want the memory gone.

Back to the [README](../README.md).
