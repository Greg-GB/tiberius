# Entity re-extraction (cleanup path)

Status: **proposed** — feature branch `feat/reextract` (LIA-937). One standalone
doc per branch (no roadmap index).

## Problem

The entity resolver over-extracted for most of the project's life: prose words,
sentence-initial fragments, and run-on chunks became entities
(fixed resolver-side in v0.10.x, #106 — new facts are clean). But the fix only
governs writes: facts stored earlier keep their junk links, and the entity graph
is recall's backbone — junk entities dilute probe/related/reason (a fact linked
to "(the project" surfaces for unrelated queries through related(), and the
top-N entity lists are unreadable). One live store carried 83 junk-ish entity
names against 318 facts.

`update_fact` already re-extracts on `--content` (so a hand-fixed fact cleans
itself), but there was no way to clean the backlog.

## Design

`store.reextract_entities(fact_id=None, dry_run=False)` — the backlog path:

- **Targets**: one fact by id, or every LIVE (non-superseded) fact. Superseded
  rows are history and are never touched.
- **Skip rule**: facts linked to any NAMESPACED entity (a name containing `:`)
  are left untouched. Those links were written explicitly by dream-share bundle
  import (`_link_explicit_entities`), and regex re-extraction would drop the
  peer namespace and cross-wire the shared key space — the exact hazard
  documented in docs/dream-share.md. The skip count is reported
  (`skipped_namespaced`).
- **Rebuild**: per target fact — delete its `fact_entities` links, re-run
  extraction (same code path as `add_fact`: AKA spans + the fixed resolver),
  re-link. Entities left with zero links are then pruned
  (`prune_orphan_entities` — single-fact entities are NOT pruned; they are
  young, not debt).
- **Dry run** (the default): computes the diff WITHOUT writing — extracted
  names resolve against EXISTING entities only (nothing is created), and the
  report carries `facts_would_change`, `links_dropped`, `links_would_add`
  (including names that would be created), and `top_dropped` (the entity names
  that would lose their only links, with counts). Report shape:

  | mode | keys |
  |---|---|
  | `dry_run` | `mode, facts_scanned, skipped_namespaced, facts_would_change, links_dropped, links_would_add, top_dropped` |
  | `apply` | `mode, facts_scanned, skipped_namespaced, facts_reextracted, orphans_pruned` |

## Surface

CLI `reextract [fact_id] [--apply]` — dry-run by default, `--apply` writes
(same hygiene discipline: the report is the default, the write is explicit).
JSON on stdout, exit 0; no new tool action. `hygiene` is unchanged — reextract
is a repair operation, not a health report.

## What it does NOT do

- No content changes. Facts, trust, timestamps, FTS are untouched — only
  `fact_entities` links (and zero-link entities) move.
- No alias removal: aliases live on the entity row and survive a rebuild
  (`X aka Y` re-links X with Y still recorded).
- No cross-store writes: reextract runs on the writable store only (the CLI
  opens the store read-write as always; a read-only shared store is not a
  target).

## Tests

1. Dry run: diff reported, nothing written (links + entities intact).
2. Apply: junk link gone, orphan junk entity pruned, legit links rebuilt.
3. Namespaced (dream-share) facts skipped, counted in `skipped_namespaced`.
4. AKA alias survives a rebuild.
5. Superseded facts: full scan skips them; a targeted scan of a superseded id
   scans nothing.
6. CLI: dry-run default, `--apply` writes, junk entity gone from `entities`.

## Ceiling

Re-extraction uses the current resolver, so a fact whose *good* entities were
all lowercase mid-sentence names may lose them (the resolver's known ceiling —
upgrade path is the LLM pass, same as everywhere else). The dry-run report is
the safety net: read `top_dropped` before applying.
