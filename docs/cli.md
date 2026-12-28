# CLI reference (any other harness)

The Python core is the engine behind every adapter — Hermes, OpenCode, and Pi
all shell out to (or import) `python3 -m tiberius.cli`. Any other harness can
talk to the same store the same way; all output is JSON.

The verb groups, at a glance (full syntax below):

| Group | Verbs | Design |
|-------|-------|--------|
| Recall | `search` `probe` `show` `entities` `related` `reason` `brief` `drift` | [brief](brief.md), [drift](drift.md), [show](show.md), [entities](entities.md) |
| Write | `add` `add-batch` `update` `remove` `supersede` `merge` | [merge](merge.md), [supersede](supersede.md), [batch](batch.md) |
| Browse + train | `list` `stats` `feedback` | [stats](stats.md) |
| Store backup | `backup` `backup-sweep` | [backup](backup.md) |
| Maintenance | `hygiene` `contradict` `reextract` | [hygiene](hygiene.md), [reextract](reextract.md) |
| Handoff | `checkpoint` `handoff` | [checkpoint](checkpoint.md), [handoff](handoff.md) |
| Skills | `skill-sync` | [skill-retrieval](skill-retrieval.md) |
| Extraction | `extract` | — |
| Capture | `distill` | [distill](distill.md) |
| Dreaming | `dream` (`mark` `list` `done` `prune` `target` `share`) | [dreaming](dreaming.md), [dream-share](dream-share.md) |

## Usage

The repo dir must be importable as package `tiberius` (its parent on `PYTHONPATH`), then:

```bash
python3 -m tiberius.cli --version   # tiberius X.Y.Z (python A.B.C, numpy V|not installed)
python3 -m tiberius.cli --db PATH search "query" [--top N] [--since S]
python3 -m tiberius.cli --db PATH probe "entity" [entity ...]
python3 -m tiberius.cli --db PATH show <fact_id>
python3 -m tiberius.cli --db PATH entities [--top N]
python3 -m tiberius.cli --db PATH related "entity"
python3 -m tiberius.cli --db PATH reason "a" "b"
python3 -m tiberius.cli --db PATH brief "query" [--budget N] [--since S]
python3 -m tiberius.cli --db PATH drift "project" [--since S] [--budget N] [--top N] [--support T]
python3 -m tiberius.cli --db PATH contradict [--category C] [--threshold T] [--top N]
python3 -m tiberius.cli --db PATH reextract [fact_id] [--apply]   # entity-link repair; dry-run default (docs/reextract.md)
python3 -m tiberius.cli --db PATH add "fact" [--category C] [--tags a,b] [--origin O]
echo '["fact", {"content": "fact", "category": "project"}]' | python3 -m tiberius.cli --db PATH add-batch
python3 -m tiberius.cli --db PATH feedback <id|id,...> helpful|unhelpful
python3 -m tiberius.cli --db PATH remove <id>
python3 -m tiberius.cli --db PATH update <id> [--content TEXT] [--tags a,b] [--category C] [--trust-delta T]
python3 -m tiberius.cli --db PATH supersede <id> "replacement statement" [--category C] [--tags a,b]
python3 -m tiberius.cli --db PATH merge <from_id> <into_id>
python3 -m tiberius.cli --db PATH hygiene [--limit N] [--max-words N] [--min-trust T] [--apply orphans]
python3 -m tiberius.cli --db PATH list [--category C] [--min-trust T] [--since 30m|2h|7d|2w|YYYY-MM-DD] [--top N] [--order trust|retrieval|recent|stale] [--origin O] [--exclude-origin O]
python3 -m tiberius.cli --db PATH stats
python3 -m tiberius.cli --db PATH backup [--dest DIR] [--no-dream]   # consistent backup of the store + dream queue (docs/backup.md)
python3 -m tiberius.cli --db PATH backup-sweep [--dest DIR] [--interval-hours H] [--keep N] [--no-dream]   # scheduled backup: snapshot when stale + rotate (docs/backup.md)
python3 -m tiberius.cli --db PATH checkpoint set <session> "task: …" ["decision: …" ...]
python3 -m tiberius.cli --db PATH checkpoint show <session>
python3 -m tiberius.cli --db PATH checkpoint clear <session>
python3 -m tiberius.cli --db PATH handoff set [--scope DIR] "task: …" ["next: …" ...]   # default scope = cwd
python3 -m tiberius.cli --db PATH handoff show [--scope DIR]
python3 -m tiberius.cli --db PATH handoff clear [--scope DIR]
python3 -m tiberius.cli --db PATH handoff promote <session> [--scope DIR]   # move a session's checkpoint into the directory's handoff
python3 -m tiberius.cli --db PATH skill-sync --dir DIR [--dir DIR ...] [--prune]
echo '[{"role":"user","content":"..."}]' | python3 -m tiberius.cli --db PATH extract
python3 -m tiberius.cli --db PATH distill --board KEY [--since W] [--dry-run] --board-url URL --token-file FILE   # capture pipeline: mine board done-notes into the store (docs/distill.md)
python3 -m tiberius.cli --db PATH distill --report [--board KEY]   # board-harvest metrics: weekly harvest + promotion counts
python3 -m tiberius.cli dream mark --source hermes --session ID --event TYPE --turn TID --summary "..." --evidence "..." [--fact-ids 1,2]
python3 -m tiberius.cli dream list [--status pending|done] [--limit N]
python3 -m tiberius.cli dream done <mark_id>
python3 -m tiberius.cli dream prune [--days 14]
python3 -m tiberius.cli dream target [--project PROFILE]
python3 -m tiberius.cli dream share export --agent NAME [--facts 12,17] [--retract 5] [--report "…"] [--with-vectors] [--out FILE]
python3 -m tiberius.cli dream share import BUNDLE.json [--map FOREIGN=LOCAL] [--trust-floor 0.3]
```

DB path: `--db` > `$TIBERIUS_DB` > `~/.tiberius/memory.db`. All output is JSON.

`skill-sync` upserts one `skill`-category fact per `<skill-name>/SKILL.md`
subdir (content `<name>: <description>`, tags `skill-id:` / `skill-dir:` plus
optional `triggers:` frontmatter) — the shared catalog behind the OpenCode
plugin's `skillDirs` option and the Hermes provider's `skill_dirs` config
(design: `docs/skill-retrieval.md`). Idempotent; `--prune` (off by default) removes
catalog facts whose id no longer appears in the given dirs.

Or skip the PYTHONPATH entirely: `pip install 'hermes-plugin-tiberius @ git+https://github.com/Greg-GB/tiberius'`
installs the package `tiberius` plus a `tiberius` console command — `tiberius search "deploy"`
works as-is (the distribution name is a Hermes legacy; the importable package and the
command are both clean `tiberius`). `python3 -m tiberius.cli` remains the zero-install form.

### For agents

The tool descriptions say what each operation does;
[skills/tiberius-usage/SKILL.md](../skills/tiberius-usage/SKILL.md) says how to
use them *well* — when to recall, what to store, and the feedback loop that
keeps the store accurate. Install it by copying the file into your agent's
skills directory (or referencing it from your agent instructions).

Back to the [README](../README.md).
