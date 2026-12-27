# Pi adapter (native extension)

`pi/index.ts` is a native [Pi](https://github.com/earendil-works/pi) extension. Every
operation shells out to the Python CLI in a local subprocess — the core never runs
inside the node process, and nothing crosses the network. **Runtime-verified against
live pi 1.7.0**: tool registration, per-run section injection, and extraction were
observed working end-to-end (the model quoted back the injected `tiberius` section
verbatim, sourced from a real CLI search over a real store). Directory handoff
surfacing + checkpoint promotion (2026-12-17) and the backup-sweep hook
(2026-12-26) are unit-verified only — no pi host was available for live
verification.

## Install

**One command** (pi ≥ 1.7) — install as a [Pi package](https://github.com/earendil-works/pi/blob/main/docs/packages.md) straight from git:

```bash
pi install git:github.com/Greg-GB/tiberius@v0.14.0
```

Pi fetches the repo, installs the extension's runtime dependency (typebox), and registers the extension in `~/.pi/agent/settings.json` — no manual clone, no settings edit. Pin a version tag for stability, or `@main` to track the latest. The Python engine is a separate matter either way: the extension shells out to `python3 -m tiberius.cli`, so the host needs an importable `tiberius` (a clone, or `pip install 'hermes-plugin-tiberius @ git+https://github.com/Greg-GB/tiberius'`) with the [`pythonpath` option](#options) below pointing at it.

**Manual** (clone + register yourself):

```bash
# 1. get the repo — it must live on the same host/container as pi
git clone https://github.com/Greg-GB/tiberius /opt/tiberius

# 2. install the extension's dependencies (the pi runtime types + typebox;
#    at runtime pi resolves its own modules, this is what makes the
#    extension loadable and typecheckable)
cd /opt/tiberius/pi && npm install

# 3. python3 with stdlib sqlite3 (see [Prerequisites](../README.md#prerequisites))
python3 -c "import sqlite3; print(sqlite3.sqlite_version)"

# optional: HRR reranking (the engine degrades to keyword mode without it)
pip install numpy
```

Smoke-test the engine directly before wiring the extension (the repo's parent
must be on `PYTHONPATH` — the same requirement the `pythonpath` option
handles):

```bash
PYTHONPATH=/opt python3 -m tiberius.cli --db /opt/tiberius/memory.db add "tiberius smoke test"
PYTHONPATH=/opt python3 -m tiberius.cli --db /opt/tiberius/memory.db search "smoke"
```

Then register the extension (the one-command install already did this) — either in pi's settings (`~/.pi/agent/settings.json`) or per-invocation:

```jsonc
// ~/.pi/agent/settings.json
{
  "extensions": ["/opt/tiberius/pi"]   // the directory (its package.json points at index.ts)
}
```

```bash
pi -e /opt/tiberius/pi/index.ts        # per-session, no settings change
```

## Options

Options are read from `~/.tiberius/pi.json` (all keys optional), with environment
overrides `TIBERIUS_DB` / `TIBERIUS_ENGINE` / `TIBERIUS_DREAM_DB` winning over the
file. A `$HERMES_HOME` placeholder in paths expands from the environment.

| Key | Default | Description |
|-----|---------|-------------|
| `db` | `~/.tiberius/memory.db` | SQLite database file (created on first use) |
| `engine` | `["python3", "-m", "tiberius.cli"]` | argv used to launch the engine (JSON array) |
| `pythonpath` | inherited from the environment | `PYTHONPATH` for the engine; set it to the repo parent so `python3 -m tiberius.cli` resolves |
| `injectPerTurn` | `true` | per-run injection (default): each new user message is searched and newly relevant facts (up to 3 per run, deduped per session) are added to a cumulative `tiberius` system-prompt section. Set `false` for a one-shot first-run push of the top `injectTop` facts |
| `injectTop` | `4` | facts pushed by the one-shot mode (`injectPerTurn: false`) |
| `injectSessionCap` | `20` | session-level cap on injected fact lines — the section is append-only, and this is the bound that keeps a long session from growing it without end |
| `broadExtract` | `false` | settle-time extraction also harvests broad sentence-initial declaratives; they are written below the recall floor (trust 0.2) and join recall only after helpful feedback, capped at 0.6 (`docs/auto-extract.md`) |
| `skillDirs` | unset | directories of `<skill-name>/SKILL.md` subdirs — a skill catalog. When set: `skill-sync` at session start, a trust-floor skill block on the first run, a per-run ranked skill search, two extra tools (`memory_skill_search` / `memory_skill_load`), and the dirs are handed to pi's native skill discovery. Unset: zero behavior change |
| `skillsTop` | `3` (when `skillDirs` set) | per-run skill search top-k (new skills only — deduped per session, shared with the floor) |
| `skillsFloor` | `2` (when `skillDirs` set) | first-run skill block: top-N catalog skills by trust |
| `dreamDb` | unset | dream mark store path (the engine's default is `$HERMES_HOME/dream.db`) — when set: the settled handler records salient failures (repeated tool errors, user corrections) as `dream mark` engine calls (`docs/dreaming.md`). Unset: zero behavior change (no marks) |

Set `TIBERIUS_PI_DEBUG=1` to have the extension log its best-effort paths
(injection, sync, feedback, dream marks) to pi's console when they fail.

## What the agent gets

- **Nineteen tools**: `memory_search` / `memory_brief` / `memory_drift` /
  `memory_probe` / `memory_show` / `memory_entities` / `memory_related` /
  `memory_reason` / `memory_add` / `memory_add_batch` /
  `memory_feedback` / `memory_update` / `memory_remove` / `memory_list` /
  `memory_stats` / `memory_checkpoint` / `memory_handoff` / `memory_supersede` /
  `memory_merge`
  — the same operation surface as the OpenCode plugin and the Hermes provider;
  [`tools.md`](tools.md) is the canonical per-tool reference. Writes are
  stamped `--origin pi` for provenance (`docs/provenance.md`).
- **Skill catalog** (with `skillDirs` set — otherwise zero behavior change):
  skills are synced into the store as facts (`skill-sync` at session start),
  injected as a ranked block (trust floor on the first run, top-k for the
  current run), loadable by body with `memory_skill_load`, and indexed by pi's
  **native skill system** (`resources_discover` contributes the dirs) — so pi's
  built-in skill discovery finds them too. Loading a skill records usage
  feedback, so often-used skills rise in trust.
- **Context injection**: by default, each new user message is searched and
  newly relevant facts are appended to a cumulative `tiberius`
  system-prompt **section** — pi diffs sections against what the model already
  has and patches only the delta, so the cached prompt prefix survives (the
  cache-friendly path, vs. replacing the whole system prompt each turn). Set
  `injectPerTurn: false` for the one-shot variant: the top `injectTop` facts
  for the session's first message, then the tools. The section is bounded by
  `injectSessionCap` fact lines per session, and on the first run a store with
  fewer than 10 facts gets a "Store is new" bootstrap note, so an empty search
  reads as "nothing stored yet" rather than "nothing relevant".
- **Directory handoff** ([design](handoff.md)): the working directory's active
  handoff — the previous session's structured state — is loaded at `session_start`
  and rendered at the top of the `tiberius` section, so a new session in a
  directory starts oriented without being asked. At `session_shutdown` the
  session's checkpoint is promoted to the directory's handoff (best-effort,
  before the engine children are killed), so the next session is oriented even
  if the agent never called `memory_handoff` directly.
- **Settle extraction**: when the agent settles (pi's final-idle signal),
  statements like "I prefer X" / "the project uses Y" are regex-extracted from
  the new user messages. Idempotent — facts dedupe on exact content, so
  re-running per settled turn is safe. With `broadExtract`, broad sentence-initial
  declaratives ("the server is at …") are harvested too, written below the recall
  floor so they only surface after the feedback loop validates them
  (`docs/auto-extract.md`). The same pass records skill-usage
  feedback (`feedback <id> helpful`, once per skill per session) and — with
  `dreamDb` set — dream marks for salient failures.
- **Backup sweep**: on `session_start` and every settled turn the extension
  fires `backup-sweep` (fire-and-forget, own deadline); the engine owns the
  whole regime — dest (`<store dir>/backups`), 24 h interval, keep-14
  retention, `.sweep.lock` one-at-a-time — so the hook stays a thin trigger.
  A failed sweep is logged and the next tick retries. Manual surface:
  `tiberius backup` (`docs/backup.md`).
- **Dreaming** (with `dreamDb` set): salient failures are marked
  automatically at settle into the dream queue (no in-session agent action),
  the bundled `skills/pi/tiberius-dreaming` skill (add `skills/pi/` to
  `skillDirs`) is the on-demand consolidation pass, and
  `dreams/sweep-prompt-pi.md` is the opt-in nightly sweep (`pi -p`)
  (`docs/dreaming.md`).
- **A usage skill**: `skills/tiberius-usage/SKILL.md` teaches the agent how to
  recall, store, and rate facts well. Add the repo's `skills/` dir to pi's
  skill discovery (settings `skills` list) if you want it auto-loaded.

## Data and persistence

The store is a single SQLite file (WAL mode) at the `db` option (default
`~/.tiberius/memory.db`). **Put it on persistent storage** —
if the file lives on ephemeral container storage, memory dies with the
container. Multiple agents on the same host may share one file: SQLite
serializes writers behind a 10s busy timeout.

## Failure modes

Memory must never break model dispatch: every engine call is time-boxed (30s
for tools, 10s for injection) and caught. Tool calls return `{"error": ...}`
when the engine fails (including the CLI's own structured errors, e.g.
feedback on an unknown `fact_id`); injection and extraction simply skip. The
engine spawns as its own process group, and in-flight children are killed
(whole group) on session shutdown or extension teardown, so a quit can't
leave a python process holding the DB write-lock.

## Uninstall

1. Remove the extension from pi's settings (or stop passing `-e`). The agent
   loses the `memory_*` tools and the `tiberius` section on the next session.
2. Optionally delete the repo clone (e.g. `rm -rf /opt/tiberius`).
3. **The database stays.** Uninstalling only stops the agent reading and
   writing — the file at the `db` option (default `~/.tiberius/memory.db`) is
   untouched. Keep it as a backup, or delete it if you want the memory gone.

## Development

```bash
cd pi && npm ci && npm run typecheck && npm test
```

The tests run a fake engine (`tests/fake-engine.mjs`) that mimics the CLI's
output contract with deterministic fixtures — no Python, no DB, no network.


Back to the [README](../README.md).
