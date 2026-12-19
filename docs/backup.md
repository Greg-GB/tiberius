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

## Restore

A backup is a plain SQLite file — restoring is copying it back (or pointing
`--db` at it). The restore drill in the tests does exactly this: copy the backup
to a fresh path, then confirm the fact count (`stats`) and a sample query
(`search`) survive the round trip.

## Non-goals

- No scheduled or automatic backups: this is a verb, run when you want a copy.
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

## Implementation notes

- `_sqlite_backup(src, dst)` in `cli.py` does the copy + finalize; `_backup`
  resolves the sources, stamps the filenames, and verifies each copy. The verb
  is dispatched before the `MemoryStore` opens — it works on raw files and needs
  no retrieval.
- The dream path resolves through `resolve_dream_db_path`; a `ValueError`
  (unconfigured) is caught and treated as "no dream queue", not a failure.
- `datetime`/`timezone` are imported at module scope for the UTC stamp.