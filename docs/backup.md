# `backup`: consistent store + dream-queue snapshot

Status: **shipped** — v0.13.1 (2026-12-19). One standalone doc per branch (no roadmap index).

## Problem

The store is a single SQLite file in WAL mode that the agent writes to while it
runs. The habit for protecting it was `cp memory.db memory.backup-pre-*.db` —
but a plain copy of a live WAL-mode database is **not** a consistent snapshot:
it can miss the last un-checkpointed transactions (and the `-wal`/`-shm` state
that accompanies them), so the "backup" restores to a torn or stale store. There
was no first-class verb; the README could only tell users to hand-roll SQLite's
backup API or wait for the agent to be idle. The crown jewel deserved a real
backup path.

## Design

One new verb, `backup`, that copies every Tiberius SQLite file with the online
backup API and verifies each copy before reporting:

| args | effect |
|---|---|
| `backup [--dest DIR] [--no-dream]` | consistent copy of the memory store (+ dream queue) |
| `backup-sweep [--dest DIR] [--interval-hours H] [--keep N] [--no-dream]` | scheduled snapshot when the newest one is stale + rotate to keep-N (§Scheduled regime) |

- **Online backup API** (`Connection.backup`), never a file copy: it takes a
  transactionally-consistent snapshot even while another connection holds the
  database — the same mechanism `eval/run_eval.py` uses to back a live store up
  before reading it.
- **Finalized to a single file**: each copy is checkpointed (`wal_checkpoint
  (TRUNCATE)`) and left in DELETE journal mode, so it stands alone — no
  `-wal`/`-shm` companions that a bare copy or a restore on another host would
  silently lose.
- **Verified**: every copy is checked with `PRAGMA integrity_check` plus a
  content count (`facts` for the store, `marks` for the queue) before the verb
  reports success.
- **Dream queue is optional**: copied only when its path resolves and the file
  exists, so a store with no dream history backs up cleanly instead of failing.
  `--no-dream` skips it explicitly.

Output (JSON — the house contract):

```json
{"timestamp": "20261219T162214Z", "dest": "/path/to/store", "backups": [
  {"kind": "memory", "source": "…/memory.db", "backup": "…/memory.backup-20261219T162214Z.db",
   "bytes": 106496, "integrity": "ok", "table": "facts", "rows": 2},
  {"kind": "dream", "source": "…/dream.db", "backup": "…/dream.backup-20261219T162214Z.db",
   "bytes": 12288, "integrity": "ok", "table": "marks", "rows": 1}]}
```

Default `--dest` is the memory store's own directory; filenames are
`<stem>.backup-<UTC stamp>.db`. An unresolvable or absent dream queue is skipped,
not an error; a missing memory store is an error (`{"error": …}`, exit 1).

## Scheduled regime (`backup-sweep`)

The `backup` verb is the manual surface; `backup-sweep` is the automatic one.
The shape follows the cursus in-gateway precedent (LIA-1305, owner decision):
the policy lives in tested code and travels with it — no crontab, no host
machinery, never fatal, the next tick retries.

**The regime (defaults):**

| knob | default | overrides (precedence: flags > env > store `pi.json` > default) |
|---|---|---|
| cadence | 24 h | `--interval-hours` / `TIBERIUS_BACKUP_INTERVAL_HOURS` / `backup_interval_hours` |
| destination | `<store dir>/backups` | `--dest` / `TIBERIUS_BACKUP_DEST` / `backup_dest` |
| retention | newest 14 per kind | `--keep` / `TIBERIUS_BACKUP_KEEP` / `backup_keep` |

**The trigger:** the pi extension calls `backup-sweep` on session start and on
every `agent_settled` (pi/index.ts) — fire-and-forget, its own deadline
(`BACKUP_SWEEP_TIMEOUT_MS`); a failed sweep is logged and the next tick
retries. The store only changes when an agent writes, and settle is exactly
when writing stops, so the age gate turns an event trigger into a daily
regime. The age check lives in the engine — one source of truth for the
regime — so the hook stays a thin trigger. The dream path reaches the engine
the same way — `TIBERIUS_DREAM_DB` in the child's env — so the queue rides the
snapshot (a subcommand-level `--dream-db` flag would be refused by argparse:
it is a main-parser option).

**One sweep at a time:** two pi instances share one store (the elected poller
and its followers all load the extension). A non-blocking `flock` on
`<dest>/.sweep.lock` makes a concurrent sweep report and return — the holder's
snapshot makes the next tick see fresh. flock dies with the process, so a
crashed sweep can never wedge the regime. (Windows has no flock: the sweep
runs unlocked there.)

**The paper trail:** every sweep that causes an event appends one line to
`<dest>/sweep.log` (`swept <file> (<bytes> bytes, <rows> rows, integrity ok)`
or `failed: <error>`). The snapshot files carry the age themselves — the
filename's UTC stamp is the authority, mtime the fallback for unparseable
names. A stale sentinel (newest snapshot older than the interval while the
agent is active) is the diagnosis surface for a wedged regime; running
`backup-sweep` by hand reports the age and the reason either way.

**What it survives:** container rebuilds (the dest sits on the store's own
persistent volume) and store corruption (every snapshot is verified at
creation and restores as a plain SQLite file). It does NOT survive box loss —
the off-box copy (restic or a peer push) is the LIA-973 follow-up,
deliberately not part of this regime.

## Restore

A backup is a plain SQLite file — restoring is copying it back (or pointing
`--db` at it). The restore drill in the tests does exactly this: copy the backup
to a fresh path, then confirm the fact count (`stats`) and a sample query
(`search`) survive the round trip.

## Non-goals

- No off-box copy in the regime itself: the sweep backs up to the store's own
  volume (§Scheduled regime); the remote copy is the LIA-973 follow-up.
- No compression or encryption: the copy is a byte-faithful SQLite file.
- No cross-store bundling: `dream share export` is the curated, schema-versioned
  exchange between agents; `backup` is the raw, restorable snapshot of this store.

## Tests

- `test_cli_backup_produces_a_restorable_copy` (CLI): two facts in, one
  memory-only backup out — `integrity: ok`, `rows: 2`, no `-wal`/`-shm`
  companions; a bare copy of the backup restores to `stats.total == 2` and the
  sample query returns the fact.
- `test_cli_backup_includes_the_dream_queue` (CLI): with a dream mark present,
  the backup carries both `memory` and `dream` entries (`marks`, `rows: 1`,
  `integrity: ok`); `--no-dream` backs up the memory store alone.
- The sweep family (CLI): first snapshot into an empty dest, skip on a fresh
  one, take on a stale one (the filename stamp is the age authority),
  rotate-to-keep-N (the just-written snapshot is never rotated away), the
  flags > env > `pi.json` > defaults precedence, a held lock yielding the sweep,
  and the two error shapes (missing store, unwritable dest). The pi hook tests
  assert the trigger: session start and settle ask for a snapshot, and a
  failing sweep never breaks session start, injection, or settle.

## Implementation notes

- `_sqlite_backup(src, dst)` in `cli.py` does the copy + finalize; `_backup`
  resolves the sources, stamps the filenames, and verifies each copy. The verb
  is dispatched before the `MemoryStore` opens — it works on raw files and needs
  no retrieval.
- The sweep shares the backup core: `_perform_backup` (extracted from `_backup`)
  takes the verified snapshot; `_backup_sweep` adds the regime (`_backup_regime`),
  the age gate (`_backup_files`), the rotation (`_rotate_backups`, grouped by
  filename stem so a differently-named store rotates too), the lock, and the
  log (`_sweep_log`). The pi hook is a fire-and-forget trigger — the regime
  never lives in the extension.
- The dream path resolves through `resolve_dream_db_path`; a `ValueError`
  (unconfigured) is caught and treated as "no dream queue", not a failure.
- `datetime`/`timezone` are imported at module scope for the UTC stamp.