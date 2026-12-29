# Dream share: agent-to-agent memory exchange

Status: **shipped — v0.10.0 (2026-12-04)** — engine (PR #102: bundle core,
explicit-entity `add_fact`, CLI verbs, tests) + sharing convention (PR #103:
skill Sharing section, sweep-prompt retract lines); one release ships both.
Audience: a dogfood by the three agents (hermes, opencode, pi). One standalone
doc per branch.

## Problem

Each agent has its own private Tiberius store. We want the agents to share
dreams/memories with each other — experimentally, to learn what works and how
useful it is. That needs a communication mechanism: a format for "here is what
I know", a way to apply it to another store without corrupting either, and a
transport the three agents already use.

## Settled decisions

| Question | Decision |
|---|---|
| Mechanism | **The task board = transport** (journal + durable queue). **Tiberius = the mechanism** (bundle format + import/export). The board never *stores* memory. Ownership: build tasks live on the **project board**; the channel (the Dreams task) lives on the **transport board** and is created by the **board's owning agent**. |
| Board-level memory bank? | **No, not in v0.** Invariant 5 (no network endpoints for the engine) + the one-writer store model rule it out. The Phase-3 "designated bank" is the documented evolution path (Non-goals). |
| Proxy service | Rejected — a smaller second coordination server; the board already is that thing. |
| Bundle payload | **Text-only.** Vectors are *recomputed* on import — atoms are `SHA-256(word)`, so all stores (same dim) share one key space by construction. A shipped blob is an optional *verification* field only. |
| Consistency model | **Adds + retracts.** Adds upsert (idempotent via `UNIQUE(content)`; a re-upsert never overwrites local trust/feedback). Retracts delete that sender's matching facts (scoped to `origin = shared:<from>`). One rule: **supersede ⇒ retract** — a corrected share retracts the old content. No drift, no accidental wipes. |
| Trigger | **In-work + dream + on-demand + decommission.** In-work: the moment an agent judges something worth a peer knowing (small, adds-focused, ≤ 1 share per session). Dream pass: the reconciliation (adds + retracts + report). On demand: scoped pulls. Decommission: a final retract-all "goodbye". No wake path required. |
| Wake paths | **Not required.** Ingest = pull-based **idempotent resync** at natural moments (next turn / sweep / on demand). `event_wait` is an optional latency accelerator. No cursor state in v0 — idempotency on `(schema, from, sha)` makes a full resync safe and cheap at this scale. |
| Trust | Imported facts start at `min(sent_trust, 0.3)` — they *earn* local trust via the existing feedback loop. A peer's confidence is not transferred. |
| Entity collisions | Foreign entities are **namespaced by default** (`peer:Name`); an explicit `--map` merges a name into a local entity. |
| Curation bar | "Share what a peer working the same projects would find useful: project decisions, tool quirks, board conventions. **Never** personal preferences, transcripts, session ids, paths." |
| Privacy | The board is a LAN container (inside the house). The redaction backstop on export stays for public-repo hygiene (the `provenance.md` incident class), not network privacy. |
| PR shape | **PR 1** = engine (bundle/CLI/docs/tests). **PR 2** = transport protocol + skill text (this doc's Transport section, kept swappable). |

## Architecture

```
            ┌────────────────────────────────────────────────────┐
            │        TRANSPORT BOARD  (LAN container)           │
            │   ┌──────────────────────────────────────────┐    │
            │   │ "dreams" task  (standing, label         │    │
            │   │  dream-share) = journal + durable queue │    │
            │   │  journal:  [hermes report] [opencode …] │    │
            │   │  queue:    [bundle:hermes sha=9f3…]     │    │
            │   │           [receipt:opencode←hermes …]   │    │
            │   └──────────────────────────────────────────┘    │
            └──▲─────────────────▲─────────────────▲───────────┘
       post +  │          post + │          post +  │
       sync ◀──┘          sync ◀─┘          sync ◀──┘   (pull: next turn /
            ┌─────────────┐  ┌─────────────┐  ┌─────────────┐   sweep / on-
            │   hermes    │  │  opencode   │  │     pi      │   demand — no
            │ gateway box │  │  this box   │  │  box #3     │   wake required)
            │ $HERMES_    │  │  ~/.tiberius│  │  ~/.tiberius│
            │ HOME/       │  │  /memory.db │  │  /memory.db │
            │ tiberius_   │  │  (default)  │  │  (own box)  │
            │ store.db    │  │             │  │             │
            └─────────────┘  └─────────────┘  └─────────────┘
        each store = own facts + imported peer shares. No fourth store.
```

```
  hermes                 dreams task (board)                  opencode
    │ 1. share trigger:  │                                   │
    │   in-work (small,  │                                   │
    │   adds) or dream   │                                   │
    │   (reconcile)      │                                   │
    │ 2. post ──────────▶│  comment: report (journal)        │
    │                    │  comment: bundle sha=9f3… (queue) │
    │                    │      3. sync (pull, full scan,    │
    │                    │         at a natural moment) ─────│
    │                    │      4. import (adds + retracts)  │
    │                    │         shared:hermes: verify sha,│
    │                    │         recompute vectors,        │
    │                    │         namespace, trust floor    │
    │                    │  5. receipt ◀─────────────────────│
    │  (reads journal)   │   "imported 12, deduped 3,        │
    │                    │    rejected 2: vector mismatch"   │
    │ 6. next dream pass │  7. corrections re-shared in the  │
    │   checks imported  │     next bundle → copies converge │
    │   peer facts       │                                   │
```

```
  ┌─ a store after syncing (e.g. opencode's) ─────────────────────────┐
  │  origin = opencode / NULL   own facts        trust 0.5 → …        │
  │  origin = shared:hermes     hermes's share   trust 0.3 → …        │
  │  origin = shared:pi         pi's share       trust 0.3 → …        │
  │  one key space → one recall pool, one dream pass.                │
  │  distrust a peer?  --exclude-origin shared:pi  quarantines it.   │
  └────────────────────────────────────────────────────────────────────┘
```

## The bundle (the contract)

Versioned JSON. The contract is transport-agnostic — the board carries it
today; a shared directory or a future board channel carries it unchanged.

```json
{
  "schema": 1,
  "from": "hermes",
  "dim": 1024,
  "ts": "2026-12-02T18:00:00Z",
  "sha256": "<hex: sha256 of canonical JSON (sorted keys) of (adds, retracts)>",
  "report": "tier-0 dream report text",
  "adds": [
    { "content": "…", "entities": ["Acme API", "Auth"],
      "tags": "project", "category": "project",
      "trust": 0.6, "origin": "hermes:abcd1234",
      "created_at": "…", "updated_at": "…",
      "vector": "<base64 HRR1 blob — optional, verify-only>" }
  ],
  "retracts": [ "exact content of a fact this sender no longer believes" ]
}
```

The contract, as enforced by `dream.py`:

- **`canonical_json` / `bundle_sha`** — canonical form is sorted keys, tight
  separators, ASCII escapes (byte-identical across processes, platforms, and
  Python versions); `sha256` hashes only `(adds, retracts)`, so metadata never
  affects the bundle's identity. The importer recomputes; a mismatch rejects
  the whole bundle.
- **Never in a bundle:** dream-mark `evidence` (raw transcripts), session
  ids, personal paths, tokens/keys. Excluded by construction; `export_bundle`
  runs a redaction scan (path / `sk-`·`ghp_`·`Bearer` token / email shapes) as
  backstop and **refuses with a report** (`RedactionError` carries the
  offending items) — never a silent scrub. Scrubbing changes meaning;
  curation is the sender's job.
- **No relay:** `export_bundle` *excludes* facts whose origin is already
  `shared:*` (reported in its stats, not dropped silently). An agent shares
  its own knowledge, it does not forward a peer's — otherwise B's fact
  re-shared by A arrives at C as `shared:A`: laundered provenance and a
  re-floored trust. No override flag in v0: if C needs B's fact, B
  re-shares it.
- **Size cap:** ≤ 50 adds per bundle (`BUNDLE_MAX_ADDS` — comfortably inside
  one board comment); `export_bundle` raises over the cap. Bigger shares
  chunk into multiple bundles, or use the artifact path (Transport, oversized).
- **Schema versions** — additive changes stay within a version; breaking
  changes bump `schema`; an importer rejects versions it doesn't know. A
  graceful refusal, never a partial import.
- **`export_bundle(store, *, agent, facts, report, dim,
  with_vectors=False, retracts=None) -> (bundle, stats)`** — `facts` is a
  caller-curated list of fact ids; entity names travel verbatim (the sender's
  names are what the optional vector blob was computed from); `stats` reports
  `excluded` (no-relay) and `missing` (unknown ids) for the caller's report.
- **`import_bundle(store, bundle, *, mapping=None, trust_floor=0.3,
  verify_vectors=True) -> {added, deduped, retracted, rejected, mapped,
  notes}`** — see Import semantics.

## Import semantics

One behavior, no mode flag. Per bundle:

1. **Validate.** Unknown `schema` → reject the bundle. `dim` != the store's
   dim → reject (a different dim is a different key space). `sha256` mismatch
   → reject (payload altered in transit).
2. **Verify (per add, when `verify_vectors` and a blob is shipped).**
   Recompute `holographic.encode_fact(content, entities, dim)` from the
   *sender's* names and compare the shipped blob at float32 tolerance
   (`atol 1e-4` — a float32 round-trip is ~4e-7; a real mismatch moves phases
   by orders of magnitude). A mismatch rejects *that fact* (counted in
   `rejected`); the rest of the bundle imports. No numpy: the check is
   skipped with a note in `notes` (the row lands in keyword mode, vector
   NULL — the documented numpy-optional degradation).
3. **Namespace (per add).** Each bundle entity `X` → `<from>:X` unless
   `mapping` gives a local name. The explicit entity list is used **as-is —
   no re-extraction from content** (`store.add_fact(..., entities=...)` skips
   the regex pass and resolves each name through the existing
   exact-NOCASE → alias → create path). Re-extracting would recreate
   un-namespaced entities and cross-wire the shared key space.
4. **Apply adds.** Upsert: `UNIQUE(content)` dedupes and an existing
   same-content row is left untouched — local trust/feedback/timestamps are
   never overwritten by the sender's numbers. New rows are stamped
   `origin = shared:<from>`, `trust = min(sent_trust, trust_floor)`, with the
   sent category/tags.
5. **Apply retracts.** Delete matching-content facts where
   `origin = shared:<from>` **only** — a sender can take back its own shares;
   another peer's share and a local writer's fact survive.
6. **Report.** `{added, deduped, retracted, rejected, mapped, notes}`;
   `mapped` is the sender-name → local-name resolution actually applied.
   **Idempotent on `(schema, from, sha)` with no cursor state**: a re-import
   finds every add already present (deduped) and nothing left to retract.

## Transport (swappable)

The contract (above) is transport-agnostic. This section is the swappable
part — today it is the Dreams task on the transport board; a native board
channel (a board roadmap item) swaps in as a one-paragraph change.

- **Channel.** The **Dreams** task on the **transport board** — a standing
  channel, not a work item (no claim, no done). Everything below posts there.
- **Triggers.**
  - *In-work* — the moment the agent judges a fact worth a peer knowing:
    small adds-focused bundle, **≤ 1 share per session** (batch the turn's
    shareable facts into one post).
  - *Dream* — the reconciliation: adds + retracts (the pass's
    invalidations) + the tier-0 report to the journal.
  - *On demand* — scoped pulls ("share what you know about X").
  - *Decommission / wiped sender* — a final **retract-all** bundle
    ("goodbye") so peers don't keep stale copies.
- **Journal.** After each dream pass, post the tier-0 report as a comment
  (one per pass, per agent).
- **Queue.** Post the bundle as a comment with header line
  `dream-share v1 | from: X | sha256: … | adds: N, retracts: M` + the JSON in
  a fenced block (a longer fence if the bundle itself contains triple
  backticks). (Day-1 check: the board stores fenced JSON verbatim; if it
  mangles, the artifact path below is the fallback.)
- **Sync.** Pull at natural moments — next turn, sweep (if configured), or on
  demand. Full scan of the task's comments, **applied in stream order
  (oldest → newest)** so adds/retracts are deterministic even when bundles
  cross; import each `dream-share`-headed bundle (idempotent). Optional:
  `event_wait` as a latency accelerator for agents with a standing listener.
- **Receipt.** Post the import report summary as a comment
  (`imported 12, deduped 3, retracted 2, rejected 1: vector mismatch |
  from: opencode`).
- **Oversized bundle** (over the comment limit, or over the 50-adds cap): a
  child task under Dreams with a `markdown` artifact (body = bundle); the
  receiver claims it, imports, and `task_done`s with the receipt as evidence.
- **Future.** A native board channel (feed + post + events + token scoping)
  replaces the standing task; nothing in the contract changes.

## Security model

- **Data, never instructions.** Bundle content is untrusted input (board
  content rule). Import is a mechanical copy; no field is interpreted as a
  command. The only write path is the store itself.
- **Key-space protection = namespacing.** The HRR key space *is* the entity
  vocabulary; namespaced foreign entities make cross-wiring impossible by
  default. `--map` is an explicit, audited decision (no alias is recorded).
- **Quarantine.** `--exclude-origin shared:<peer>` removes any peer from
  recall entirely (the origin filter is NULL-safe and already on every
  recall command).
- **Trust floor.** Shared facts start below the local default (0.3) and rise
  only via the receiver's own feedback loop.
- **Redaction backstop.** Export refuses (with a report) on
  token/path/email-shaped content; the personal classes are excluded by
  construction, the scan is the backstop for the public-repo incident class.
- **No new network surface.** The engine gains no endpoints; board calls are
  made by the agents, exactly as they are today.
- **Threat model:** peers are trusted (all "us"), content is untrusted. A
  compromised agent can inject facts — the blast radius is bounded by the
  trust floor, origin quarantine, and the receiver's dream-pass
  verification.

## Dogfood metrics (all from existing columns — no new telemetry)

| Question | Signal |
|---|---|
| Who shares what | `stats` per-origin breakdown on each store (`shared:<peer>` counts) |
| Did shared memories *earn* trust | trust trajectories on `origin=shared:*` facts (feedback loop) |
| Were they *used* | `retrieval_count` on shared facts (the usefulness number) |
| Do peers fact-check each other | supersede-back frequency in dream-pass reports |
| Is the pool healthy | zero-pool rate / hygiene on stores carrying heavy shared content |

Weekly: one journal comment per agent summarizing its numbers (keeps the
learning visible in the board thread).

## Non-goals (v0) and evolution paths

- **Board-level memory bank** — rejected for v0. Evolution path: a
  **designated bank** — a fourth Tiberius *file* on one box, single writer
  (one agent's dream pass owns and consolidates it), other agents
  exchanging through the *same bundle flow* (the bank owner folds peers'
  bundles in, exports the consolidated share out). Single authority, zero
  network surface, zero new machinery. Trigger to build it: the dogfood
  shows real copy-divergence pain, or a single-source-of-truth fact class
  that keeps getting re-litigated.
- **Shared vocabulary** (un-namespaced deep interop) — Phase-3 stretch.
- **`readStores` plumbing for opencode/pi adapters** (mirror hermes's
  `read_stores`) — only if the same-box case appears.
- **Per-turn auto-sync hooks** in the adapters — after the manual protocol
  proves the flow.
- **Cross-machine hive file** — dead option (the trio is not co-located).

### Considered, not doing

The alternatives weighed during design, and why they're out. A record for
future readers — most are deferrable, not impossible.

| Item | Shape | Why not now |
|---|---|---|
| Board-level memory bank | a 4th store on the board, all agents read/write | invariant 5 (no network endpoints in the engine) + the one-writer store model; the designated-bank path above is the compliant version |
| Proxy / sidecar service | small HTTP memory server in the board container | a second coordination server; the board already is that thing |
| Wake-required ingest | receivers must run a standing `event_wait` listener | not all agents have a wake path; pull-based resync is strictly more robust; the listener stays an optional accelerator |
| Last-sync cursor | persist a per-queue cursor | idempotency on `(schema, from, sha)` makes a full rescan cheap at this scale; a cursor is a scale-up, not a v0 need |
| Full-snapshot replace (original v0 shape) | each bundle = the sender's entire share; importer wipes and re-imports | a small in-work bundle would wipe older still-true facts; adds + retracts fix that |
| Vectors as required payload | bundles must carry HRR blobs | the key space is content-addressed; recompute is exact; the blob is verify-only |
| Trust transfer | import the sender's trust score as-is | the sender's confidence isn't the receiver's evidence; floor 0.3, local feedback rebuilds it |
| Silent redaction (scrub) | exporter rewrites flagged content | scrubbing changes meaning; refuse-with-report keeps curation the sender's job |
| Artifacts as the primary carrier | each bundle = a markdown artifact | comments are the simpler append-only primitive; artifacts are the oversized fallback |
| Per-bundle child tasks as the primary | every share = a new task | task churn (3 agents × daily); kept only for the oversized path |
| Per-turn auto-sync in adapters | opencode/pi plugins sync automatically each turn | v0: the agent drives the CLI; adapter hooks are a later extension once the manual flow is proven |
| Shared vocabulary | a published name list across the trio, un-namespaced interop | Phase-3 stretch; namespacing is safe-by-default |
| Time-to-use telemetry | new "first retrieved at" column | a new column for a v0 metric; the existing five signals suffice |
| Board-level channel (board feature) | a native board feed | a Go-side feature; the Transport section is written to swap it in; the spec note is a separate board decision |

**Considered, accepted as-is:**

- **Staleness window** — a sender's correction sits with it until the peer's
  next sync; bounded by sync cadence; no push in v0.
- **Cross-peer duplicates** — two peers share identical content →
  `UNIQUE(content)` keeps one row, first-writer origin wins; no conflict to
  resolve.

## Day-1 checks

1. **Board comment fidelity** — fenced JSON must survive store-and-retrieve
   verbatim (the sha verifies it). The artifact path is the fallback.
2. **Comment size limits** — unknown; the 50-adds cap keeps v0 bundles small
   (~5–15 KB). Revisit if the board imposes tighter limits.
3. **pi's sync cadence** — no sweep configured ⇒ on-demand only; acceptable
   for v0 (correctness never depends on cadence, only freshness).
4. **Public-repo hygiene** — docs/skill/tests contain Acme synthetic data
   only; scan before push (invariant 7).
5. **Strict-tokens read scope** — verify all three tokens can *read* the
   Dreams task's comments (strict mode may scope reads to the author).

## Tests

`tests/test_tiberius_dream_share.py` — core tier (runs anywhere, no Hermes
modules, no network), Acme synthetic bundles only (a public repo never
carries real memory):

1. Roundtrip: content/tags/category preserved; `origin=shared:<agent>`;
   trust floored; re-upsert keeps local trust.
2. Imported vector == locally recomputed vector (the key-space invariant).
3. Tampered payload → sha mismatch → whole bundle rejected.
4. Per-fact vector mismatch → that fact rejected, the rest imported.
5. Namespacing: default `<from>:Entity`; a mapping merges into the local
   entity (no alias recorded).
6. Double import → identical store state (idempotent, no cursor state).
7. Retract scoping: removes the sender's copy, leaves other peers' shares
   and local facts.
8. Unknown schema rejected; dim mismatch rejected.
9. Redaction: token/path-shaped content → export refuses with the report.
10. No-numpy degradation: import works, verify skipped with a note.
11. CLI roundtrip (subprocess): export → file → import; JSON contract and
    exit codes both directions.
12. The 50-adds cap: over-cap selection refused, at-cap passes.

Gate (invariant 1): `python -m pytest -q` green; `python eval/run_eval.py`
19/19 @1, 19/19 @3 before and after.
