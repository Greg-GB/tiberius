# Raw retention: lossy extraction vs. an opt-in raw-turn archive

Status: **shipped** — v0.14.0 (2026-12-27). One standalone doc per branch (no roadmap index).
This is a decision doc: no code ships with it; the posture decision lands at
PR review.

## Problem

Tiberius distills at write time. `extract` consumes session text and stores
only the matched statement (docs/auto-extract.md: "the matched statement is
stored, not the whole message"); the raw turn is never persisted. The
documented upgrade path for extraction quality is an LLM pass (ARCHITECTURE.md
known gaps: "Regex entity/statement extraction: … upgrade path is an LLM pass
(marked in code)"). But a re-run needs a source: `reextract` rebuilds entity
links from stored fact content (docs/reextract.md) — it cannot re-derive
facts. Sessions already distilled are gone from the store's reach.

So the question this doc answers: **where does the source of truth live, and
does the store need it?** Three postures, one recommendation.

## Current state: what is stored, what is lost

At the write boundary (`extract_statements` → `add_fact`, the settle handler,
the provider's session-end hook):

- **Stored**: the matched statement (20–400 chars, precision-first pattern
  set), its category, trust, tags, entities, origin, timestamps, HRR vector.
  Explicit `add`/`add_batch` writes store what the caller gives them.
- **Lost**: everything else in the turn — the surrounding conversation, the
  statements no pattern matched, the user's own words for facts the regex
  mangled, the context that would disambiguate a re-extraction. A turn with
  no pattern match leaves nothing behind at all.

The loss is deliberate: precision-first is the safety property that makes
automatic writes acceptable (docs/auto-extract.md). The cost surfaces only
when the extractor improves — the improvement applies to future sessions,
never retroactively.

## Options

### 1. Status quo (lossy distillation)

The store is a distilled index, nothing more. Extraction upgrades apply
forward-only. Zero privacy surface, zero new storage, zero new verbs.

**Cost**: a future LLM pass can only re-derive facts from sessions the
*harness* still keeps (option 3's territory) or from future sessions. Stores
distilled before an upgrade carry the old extractor's ceiling forever —
facts the regex missed stay missed unless restated.

### 2. Opt-in raw-turn archive (in-store)

An append-only archive beside the distilled facts: raw turns, origin-tagged,
redaction-gated, **off by default** (the repo's zero-behavior-change
contract — the same gating shape as broad extract). A better extractor
re-derives the store from history instead of from the harness's leftovers.

**Costs**:

- *Privacy density.* Facts are curated statements; raw turns are everything —
  tokens pasted mid-conversation, third parties' names and claims, secrets
  typed before anyone thought to redact. The store DB is the most-copied,
  most-backed-up artifact in this system (docs/backup.md snapshots it; the
  public-repo incident class in provenance.md/dream-share.md is exactly about
  it escaping). An archive multiplies that surface inside the one file that
  must never leak.
- *Lifecycle.* Facts have a full management surface (remove, supersede,
  hygiene, merge). Raw turns would need their own retention story from day
  one: append-only means deletion is a wipe verb, and "the archive" becomes
  a second store with its own invariants.
- *Backup inheritance.* `backup` snapshots the store file; an archive rides
  every snapshot and every copy of it, silently.

### 3. Harness-side retention (raw log stays with the harness)

The harnesses already persist session text on this box: OpenCode keeps
session records (the adapter reads them at runtime — `ctx.session.get`,
`ctx.session.context`), pi keeps session JSONL files
(`ctx.sessionManager.getSessionFile`), and the Hermes provider is handed
messages at session end by a harness that keeps its own session storage.
Tiberius adds **no storage**: a future re-extraction pass consumes harness
exports on demand, user-invoked, outside the store.

**Costs**:

- *Coupling.* Harness session formats drift (OpenCode V1→V2 already did);
  a reindex tool reads formats it does not own.
- *Retention is not ours.* The harness may compact (compaction summaries
  replace raw turns) or the user may delete sessions. The source of truth
  exists under someone else's retention policy — Tiberius cannot promise it.
- *Cross-harness inconsistency.* The same conversation distilled by different
  harnesses leaves different raw remainders.

## Privacy implications (and how an archive would inherit the precedents)

The repo stores patterns for *personal* memory in a *public* repo's tooling.
Two disciplines already exist and any raw-retention mechanism inherits both:

1. **Redaction backstop — refuse, never scrub** (docs/dream-share.md):
   export refuses token/path/email-shaped content with a report; silent
   scrubbing is rejected because it changes meaning and curation is the
   sender's job. A raw archive would gate at *write* time: a turn matching
   the same shapes is skipped and counted (the write path must never block —
   the store's standing invariant), never partially stored. The scan is a
   backstop, not a promise: redaction at write time cannot catch what no
   shape recognizes, which is the density argument against option 2.
2. **Scan-before-push** (AGENTS.md #7): the store DB is never published;
   the archive lives in that DB, so the discipline is unchanged — but the
   blast radius of a violated discipline grows from "curated facts" to
   "everything ever said".

Third-party data is the sharpest edge: a fact is the *user's* durable
statement; a raw turn contains the conversation counterpart's words too.
No consent machinery for that exists anywhere in this system, and option 2
would create the exposure without the means to manage it.

## Re-extract mechanics (any source, same pipeline)

Whichever source a future extractor reads — a harness export (option 3) or a
hypothetical archive (option 2) — the consumption path is identical, and the
store's existing machinery covers the duplication hazards:

1. **Turns → candidates**: the better extractor (an LLM pass, per the known
   gap) proposes statements from raw text; same 20–400 bounds, same
   question/ephemeral guards as the regex set.
2. **Dedupe**: exact re-derivations die on the content-unique column (`add`
   returns the existing id — re-runs are idempotent by construction).
   Near-duplicates surface through the existing `find_duplicates`
   `possible_duplicates` report — report-only, the caller decides, exactly
   as today.
3. **Trust discipline**: re-derived facts are model output, not user speech.
   The broad-extract precedent applies directly — write below the recall
   floor (0.2), invisible to normal recall until the user's own feedback
   promotes them (docs/auto-extract.md). A re-derivation never outranks a
   stated fact on ranking alone.
4. **Provenance**: the origin tag names the extractor generation
   (e.g. `reextract-llm`), so `stats` can separate what the regex era wrote
   from what the model era re-derived, and the hygiene sweep can reap either.
5. **No fact is rewritten in place**: re-extraction only adds (and lets
   feedback/hygiene manage the result). The distilled store is append-friendly
   history, not a mutable projection — supersede remains the correction path.

## Recommendation

**Adopt option 3 (harness-side retention) as the posture; decline option 2
(the in-store archive) for now.**

The store stays a distilled index. The raw source of truth remains where it
already is — the harnesses' own session storage on this box — and a future
LLM re-extraction pass consumes it through an explicit, user-invoked reindex
path (a separate tool reading harness exports; nothing in the store changes).
This keeps the privacy surface flat, the storage flat, and the verb surface
flat, while preserving the upgrade path the known gaps promise: when the LLM
pass lands, there is a source to re-run over for as long as the harnesses
keep their sessions.

Option 2 is not rejected on principle — it is rejected on evidence-free
privacy cost. It stays a documented escape hatch with containment rules
written down *before* any code exists: opt-in per store, off by default;
write-time redaction gate (skip-and-count, never partial, never blocking);
excluded from dream-share bundles by construction; a wipe verb from day one;
backup inheritance stated, not discovered.

### Revisit conditions (what would flip the decision)

- Harness retention proves unreliable in practice — compaction or session
  deletion erases turns before a re-extraction pass can consume them, and
  users demonstrably want in-store history.
- The dream-pass/LLM re-extraction work lands and the harness-export path
  measurably fails to cover it (formats churn faster than the pass can
  track).
- A retention requirement arrives from the other direction (a user who wants
  their own raw history kept, deliberately, with the wipe verb and the
  redaction gate in place).

Until one of those is on the table, the lossy write boundary is a feature:
it is why automatic extraction is safe to run at all.

## What this is NOT

- **Not a transcript store.** No posture here puts full conversation text in
  the store; the distilled index stays the store's only content.
- **Not a sync server.** Raw remainders stay on the box they were spoken
  on; nothing replicates turns or sessions between machines (the store is
  per-box by design, docs/backup.md is a snapshot, not replication).
- **Not a network feature.** The engine gains no endpoints and no external
  dependency (AGENTS.md #5); a reindex path reads local harness files, and
  any future archive is local-only.
- **Not a code change.** This doc decides a posture; the reindex tool and
  the LLM pass are separate future work, each landing behind its own design
  and review.