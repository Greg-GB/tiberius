# OpenCode adapter (native V2 plugin)

`opencode/index.ts` is a native OpenCode V2 plugin. Every operation shells out
to the Python CLI in a local subprocess — the core never runs inside the node
process, and nothing crosses the network. **Runtime-verified against live
OpenCode 2.0.28** (2026-10-26; `memory_brief` 2026-10-29;
`memory_drift` / `memory_show` / `memory_entities` 2026-10-30;
`memory_search` / `memory_brief` `since` windows 2026-10-30; directory
handoff surfacing, OpenCode 2.5.1, 2026-12-17): the
tool set of the time (thirteen, now nineteen), context injection, and
session-end extraction were observed working end-to-end; the
verified payload shapes are documented in
[`ARCHITECTURE.md`](../ARCHITECTURE.md). Back to the [README](../README.md).

## Install

```bash
# 1. get the repo — it must live on the same host/container as OpenCode
git clone https://github.com/Greg-GB/tiberius /opt/tiberius

# 2. python3 with stdlib sqlite3 (see [Prerequisites](../README.md#prerequisites))
python3 -c "import sqlite3; print(sqlite3.sqlite_version)"

# optional: HRR reranking (the engine degrades to keyword mode without it)
pip install numpy
```

Alternative to cloning: `pip install 'hermes-plugin-tiberius @ git+https://github.com/Greg-GB/tiberius'`
(the distribution name is a Hermes legacy — the importable package is `tiberius`, and the
install also puts a `tiberius` console command on PATH). With a pip install the `pythonpath`
option below is not needed.

Smoke-test the engine directly before wiring the plugin (the repo's parent
must be on `PYTHONPATH` — the same requirement the `pythonpath` option
handles):

```bash
PYTHONPATH=/opt python3 -m tiberius.cli --db /opt/tiberius/memory.db add "tiberius smoke test"
PYTHONPATH=/opt python3 -m tiberius.cli --db /opt/tiberius/memory.db search "smoke"
```

Both print JSON; the search should find the fact you just added. Remove it
again with `remove <fact_id>` when you're done.

Then add a plugin entry to OpenCode's config — either the global
`~/.config/opencode/opencode.json` or a project-level `opencode.json` next to
your project:

```jsonc
{
  "plugins": [{
    "package": "file:///opt/tiberius/opencode",   // local directory (npm/GitHub packages work too)
    "options": {
      "db": "/opt/tiberius/memory.db",      // default: ~/.tiberius/memory.db
      "pythonpath": "/opt"                  // only if `tiberius` isn't importable yet: the repo's PARENT
    }
  }]
}
```

Restart OpenCode — or just wait: plugin files and config hot-reload without a
restart.

## Options

| Key | Default | Description |
|-----|---------|-------------|
| `db` | `~/.tiberius/memory.db` | SQLite database file (created on first use) |
| `engine` | `["python3", "-m", "tiberius.cli"]` | argv used to launch the engine |
| `pythonpath` | inherited from the environment | `PYTHONPATH` for the engine; set it to the repo parent so `python3 -m tiberius.cli` resolves |
| `injectTop` | `4` | facts injected into the system prompt at session start |
| `injectPerTurn` | `true` | per-turn injection (default): each new user message is searched and newly relevant facts (up to 3 per turn, deduped per session) are injected — query-conditioned recall, matching the Hermes provider's per-turn prefetch. Set `false` for a one-shot session-start push instead |
| `skillDirs` | unset | directories of `<skill-name>/SKILL.md` subdirs — a skill catalog. When set: `skill-sync` at session start, a trust-floor skill block at session start, a per-turn ranked skill search, and two new tools (`memory_skill_search` / `memory_skill_load`). Unset: zero behavior change (no skill calls, blocks, or tools) |
| `skillsTop` | `3` (when `skillDirs` set) | per-turn skill search top-k (new skills only — deduped per session, shared with the floor) |
| `skillsFloor` | `2` (when `skillDirs` set) | session-start skill block: top-N catalog skills by trust |
| `dreamDb` | unset | dream mark store path (a `$HERMES_HOME` placeholder expands from the environment; the engine's default is `$HERMES_HOME/dream.db`) — when set: the per-turn handler records salient failures (repeated tool errors, user corrections) as `dream mark` engine calls (`docs/dreaming.md`). Unset: zero behavior change (no marks) |

## What the agent gets

- **Nineteen tools**: `memory_search` / `memory_brief` / `memory_drift` /
  `memory_probe` / `memory_show` / `memory_entities` / `memory_related` /
  `memory_reason` / `memory_add` / `memory_add_batch` /
  `memory_feedback` / `memory_update` / `memory_remove` / `memory_list` /
  `memory_stats` / `memory_checkpoint` / `memory_handoff` / `memory_supersede` /
  `memory_merge`
  — the same operation surface as the Pi extension and the Hermes provider;
  [`tools.md`](tools.md) is the canonical per-tool reference (what each
  action does, which surfaces exist per harness, the maintenance and
  skill-catalog details).
- **Skill catalog** (with `skillDirs` set — otherwise zero behavior change):
  skills are synced into the store as facts (`skill-sync` at session start),
  injected as a ranked block (trust floor at session start, top-k for the
  current turn), and loadable by body with `memory_skill_load` for skills the
  built-in `skill` tool does not index (`memory_skill_search` is the search
  channel). Loading a skill records usage feedback, so often-used skills rise
  in trust.
- **Context injection**: by default, every new user message is searched and
  newly relevant facts (up to 3 per turn, deduped per session) are appended
  to the system prompt — query-conditioned recall, matching the Hermes
  provider's per-turn prefetch. Set `injectPerTurn: false` for the one-shot
  variant: the top `injectTop` facts for the session's first message, then
  the tools.
- **Directory handoff** ([design](handoff.md)): the session directory's active
  handoff — the previous session's structured state — is loaded on the session's
  first dispatch and pushed into the system prompt ahead of the recall block, so
  a new session in a directory starts oriented without being asked. A checkpoint
  set through `memory_checkpoint` is promoted to the directory's handoff when the
  turn completes (OpenCode has no session-shutdown hook; the completed-turn event
  is the closest surface, and promoting as soon as the turn ends also survives a
  crash).
- **Session-end extraction**: when an execution succeeds (or is interrupted),
  statements like "I prefer X" / "the project uses Y" are regex-extracted from
  the user's messages. Idempotent — facts dedupe on exact content, so
  re-running per completed turn is safe.
- **A usage skill**: `skills/tiberius-usage/SKILL.md` teaches the agent how
  to recall, store, and rate facts well. OpenCode does not auto-discover the
  repo's `skills/` directory — register it in `opencode.json`:

  ```jsonc
  { "skills": ["/opt/tiberius/skills"] }   // absolute path to the repo's skills dir
  ```

## Data and persistence

The store is a single SQLite file (WAL mode) at `options.db` (default
`~/.tiberius/memory.db`). **Put it on persistent storage** — if the file lives
on ephemeral container storage, memory dies with the container. Multiple
OpenCode instances on the same host may share one file: SQLite serializes
writers behind a 10s busy timeout.

## Failure modes

Memory must never break model dispatch: every engine call has a 30s timeout
and is caught. Tool calls return `{"error": ...}` when the engine fails
(including the CLI's own structured errors, e.g. feedback on an unknown
`fact_id`); context injection and extraction simply skip. In-flight engine
subprocesses are killed when the plugin unloads, so a restart can't leave a
python process holding the DB write-lock.

## Uninstall

1. Remove the plugin's `plugins` entry — and its `skills` entry, if you
   registered it — from `opencode.json`. The config hot-reloads, so the
   agent loses the `memory_*` tools without a restart.
2. Optionally delete the repo clone (e.g. `rm -rf /opt/tiberius`).
3. **The database stays.** Uninstalling only stops the agent reading and
   writing — the file at `options.db` (default `~/.tiberius/memory.db`) is
   untouched. Keep it as a backup, or delete it if you want the memory gone.

## Development

```bash
cd opencode && npm ci && npm run typecheck && npm test
```


Back to the [README](../README.md).
