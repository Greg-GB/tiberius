# Directory handoff (cross-session orientation)

Status: **shipped** — v0.13.0 (2026-12-18). One standalone doc per branch (no roadmap index).

## Problem

A checkpoint is keyed on a **session id** (`docs/checkpoint.md`). That id dies
with the session: a new session — even in the same working directory — does not
know it, so it cannot `checkpoint show` its way back into the previous session's
state. The user re-explains, or the agent re-derives "where were we" from a
prose summary.

The store already has a durable, directory-scoped shape we can key on: the
**working directory**. Two sessions in the same directory are, almost by
definition, working on the same thing. A handoff scoped to the directory lets
the next session find the previous one's structured state **without knowing the
old session id** — and surface it without being asked.

## Design

One new action, `handoff`, with four operations:

| op | args | effect |
|---|---|---|
| `set` | `facts` (string[], 1-8), optional `scope` | replace the scope's handoff |
| `show` | optional `scope` | read the scope's active handoff |
| `clear` | optional `scope` | delete the scope's handoff |
| `promote` | `session`, optional `scope` | MOVE the session's checkpoint into the scope's handoff |

Rules:

1. **Scope key = the working directory.** `scope` is a directory path. The CLI
   and the provider default it to `realpath(cwd)`; the harness adapters pass
   their session's directory explicitly (a session can run in a subdirectory, so
   "the server process cwd" is not a safe default there). One active handoff per
   scope — the latest `set`/`promote` is the whole story.
2. **Shape:** each handoff fact is one line, imperative or declarative:
   `task: …`, `decision: …`, `state: …`, `next: …`. The prefix is content, not a
   schema — the reader is an agent. Same 1-8 line bound and comma rule as
   `checkpoint` (a comma in the scope would make the tag cross scopes).
3. **Tagging:** facts carry `category = "handoff"` and
   `tags = "handoff:<scope>"`. Retrieval is a tag-filtered `list` (newest
   first), never a token search — a handoff is looked up by directory, not
   recalled.
4. **`promote` MOVES, it does not copy.** `add_facts` dedupes on
   `UNIQUE(content)` and returns the existing row untouched, so a copied line
   identical to its checkpoint row would come back as a "duplicate" and never
   carry the `handoff:<scope>` tag — the handoff would silently miss it. A
   move keeps content, entities, vectors, origin and timestamps: the handoff's
   age IS the checkpoint's age.
5. **Promote order is the safety.** Retag the session's checkpoint rows FIRST,
   then delete the scope's *other* handoff rows (everything except the rows just
   retagged). A double promote (a shutdown that fires twice) finds no checkpoint
   rows on the second call and is a no-op that keeps the handoff; a session with
   no checkpoint is likewise a no-op (the scope's previous handoff survives).

Surfaces:

- `store.py` — `set_handoff`, `promote_checkpoint`.
- `cli.py` — `handoff set [--scope DIR] "task: …" …`, `handoff show [--scope
  DIR]`, `handoff clear [--scope DIR]`, `handoff promote <session> [--scope DIR]`.
- `provider.py` — `handoff` action (op dispatch), `scope` param defaulting to
  the process cwd.
- `opencode/index.ts` — `memory_handoff` tool; auto-surfacing on the session's
  first dispatch; checkpoint promotion on the completed-turn event.
- `pi/index.ts` — `memory_handoff` tool; auto-surfacing at `session_start`;
  checkpoint promotion at `session_shutdown`.

## Auto-surfacing (the point of the feature)

A new session in a directory **shows the handoff without being asked**:

- **pi** loads `handoff show --scope <cwd>` once at `session_start` (marked
  before the call — outage discipline: a down engine skips the load rather than
  re-delaying every later start) and renders the block at the TOP of the
  cumulative memory section, ahead of any recalled fact.
- **OpenCode** loads it on the session's first dispatch (context hook), scoped to
  the session record's directory, and pushes the block into the system prompt
  ahead of the recall block. One load + one session lookup per session.

The block is an **age marker, not a TTL** — the decision was "show how old the
handoff is and let the reader decide whether it still applies":

```
Directory handoff from earlier work in this directory (2d old) — verify before acting:
- task: ship the AcmeWidget
- next: write tests
```

The age is the **oldest row's** `age_days` (a handoff is written in one `set`, so
all rows share an age in practice); per-row `stale` markers ride along when a
staleness threshold is configured.

## Auto-promotion (checkpoint → handoff)

A checkpoint set through the tool is promoted to the directory's handoff when
the session ends, so the next session is oriented even if the agent never called
`handoff set`:

- **pi** promotes at `session_shutdown` — before the engine children are killed,
  best-effort with a short deadline (`PROMOTE_TIMEOUT_MS`); a hung engine cannot
  stall the host's quit.
- **OpenCode** has no session-shutdown hook, so promotion rides the completed-turn
  event (`session.execution.succeeded`/`interrupted`). The `memory_checkpoint`
  tool marks the session **dirty** on a successful `set`; the completed-turn loop
  promotes dirty sessions and clears the flag only after a successful promote (a
  down engine retries on the next completed turn — the promote is idempotent).

**Limitation (documented, not fixed):** OpenCode's dirty gate is keyed on the
*tool*. A checkpoint written through the raw CLI (`tiberius.cli checkpoint set …`)
does not mark the session dirty, so OpenCode will not auto-promote it. pi has no
such gate — it promotes the session's checkpoint unconditionally at shutdown.

## Usage pattern

End of a session: `checkpoint set` (already the habit) — the adapters promote it
to the directory's handoff automatically. Start of the next session in the same
directory: the handoff is already surfaced at the top of the memory block; act on
it after verifying it still applies. An agent that wants to hand off *without* a
checkpoint calls `handoff set` directly.

## Non-goals

- **No TTL / no expiry.** A handoff stays until the next `set`/`promote` or an
  explicit `clear`. Staleness is annotation only (the age marker above).
- No automatic compaction hook — the agent decides when to checkpoint; the
  adapters only move an existing checkpoint.
- No cross-scope merge or diff of handoffs; one scope (directory) at a time.
- Handoff facts are excluded from `brief` by default — they are session state,
  not durable knowledge, read via `handoff show`, never injected by a pack (same
  rule as `checkpoint`; the exclusion covers both `brief` tiers and the `total`
  marker).
- **Inherited ceiling:** a handoff line whose content exactly matches an existing
  fact is deduped by `add_facts` (UNIQUE(content)) and so never carries the
  handoff tag — the same ceiling `checkpoint set` has. A handoff is a pointer to
  current state, not a backup of arbitrary text.

## Tests

- set → show roundtrip (content, order, tags, category); second `set` replaces.
- `clear` removes; `show` on an unknown scope returns empty, not error.
- `promote` moves (retags) checkpoint rows; double promote is a no-op that keeps
  the handoff; promote with no checkpoint is a no-op.
- CLI + provider + OpenCode + pi argv pins.
- Auto-surfacing: the block leads the section/system prompt; one load per session;
  a down engine skips the load.
- OpenCode dirty gate: a tool-set checkpoint promotes on the completed turn; a
  second completed turn does not re-promote.
- `brief` excludes category `handoff` facts.