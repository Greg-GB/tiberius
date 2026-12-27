# Auto-extract: broad declaratives

Status: **shipped (v0.8.0)** — 2026-12-02. The narrow pattern set has
shipped since the first release (`store.py::_EXTRACT_PATTERNS`, shared by the
CLI `extract` command, the Hermes provider's session-end extraction, and the
pi extension's `agent_settled` handler). This doc designs the broad
declarative extension — **opt-in, off by default** (the repo's
zero-behavior-change contract).

## What exists

`extract_statements()` applies a closed, precision-first pattern set:

| Category | Patterns |
|---|---|
| `user_pref` | `I (prefer|like|love|use|want) …` · `my (favorite|preferred|default) <n> is …` · `I (always|never|usually) …` |
| `project` | `we (decided|agreed|chose) (to) …` · `the project (uses|needs|requires) …` |

The guarantees that make the narrow set safe to run automatically:

- **The matched statement is stored, not the whole message** — conversational
  preambles ("sure, but I don't think…") are not facts.
- `(.+)` runs greedily to end of line; **a fact is not a question** (the
  statement before the `?` is kept).
- 20–400 character bounds.
- **Idempotent**: `add` dedupes on exact content, so re-extracting the same
  message per settle is a no-op.

## Problem

Precision-first is correct for an auto-write path — it must never pollute the
store. The cost is recall: the most common durable-fact shapes in real
conversation are bare declaratives that no pattern matches:

- "the repo is at /opt/tiberius"
- "we use nginx for the reverse proxy"
- "the API runs on port 8443"
- "I work on the inference server"

In live use the settled handler's extraction rarely fires; stores grow mainly
through explicit `memory_add`. That is safe but under-accumulative: facts the
user *told* the agent in passing never become recallable.

## Design: broad declaratives, trust-penalized

### Principle

Don't make the broad patterns precise enough to trust — let the **store's
ranking** discriminate. A broad candidate is written at a trust score below
the recall floor, invisible to normal recall until evidence promotes it:

- the search floor is `min_trust = 0.3`, applied inclusively
  (`trust_score >= ?`); feedback is asymmetric: helpful **+0.05**, unhelpful
  **−0.10**
- a broad fact written at **0.2** needs **two** helpful ratings to reach the
  floor (0.2 → 0.25 → 0.30); narrow extractions keep the 0.5 default
- below the floor, the fact is absent from `search`/`match_count`/`brief`
  pools but visible in `list` (a browse surface, not a recall surface) —
  where a model (or a human-directed use) can find and rate it
- a false positive nobody uses **never surfaces**; one that is used against
  the user's interest gets rated down (−0.10) and the existing hygiene
  sweep (low trust + old) reaps it

This keeps the invariant that the store never blocks a write while making
junk self-limiting.

### Pattern inventory (proposed additions)

**Sentence-initial declaratives only** — a broad match must start at a
sentence boundary (message start, or after `. ` / `! ` / `? ` + capital):

| Pattern (shape) | Category | Example |
|---|---|---|
| `the <noun-phrase> is/are <value>` | `project` | "the deploy target is staging" |
| `we use <thing> for/as <purpose>` | `project` | "we use nginx for the proxy" |
| `<subject> runs on / lives at / is <value>` | `project` | "the API runs on port 8443" |
| `I work on/with <thing>` | `user_pref` | "I work on the inference server" |

The table is the shape, not the final regexes — tune against the fixture
corpus in the test plan. Noun-phrase heads stay short (≤ 30 chars) to keep
the match anchored.

### Guardrails

- **Ephemeral stoplist**: reject candidates whose state is transient —
  `feel/feeling`, `am/is/are (tired|busy|going|trying|thinking)`, `just`,
  `about to`. "I'm tired" is not a durable fact.
- **Length**: the existing 20–400 bounds.
- **Dedupe**: content-unique (existing).
- **Origin**: `extract-broad` (distinct from the narrow set's provenance), so
  `stats` reports how much of the store is unvalidated auto-extraction.
- **Category**: per the table; `project` when unclear.

### Gating

Off by default, per surface:

- CLI: `extract --broad` (the settled call sites pass it only when configured)
- pi: `broadExtract: false` in `~/.tiberius/pi.json`
- Hermes provider: `broad_extract: false` in the provider config

### What this is not

- **Not an LLM extractor.** The settle path must stay cheap, local, and
  deterministic (it runs inside the session's idle window). If regex
  precision proves insufficient in practice, the escalation path is the
  dream queue: route broad candidates as a new `dream mark` event
  (`extract_candidate`, extending `dream.py`'s closed `EVENTS` set) for the
  offline dream pass to judge with a model before any write. Phase 2 — only
  if the trust-penalized write proves noisy. Where a future LLM pass finds
  its raw source to re-run over (and why the store deliberately keeps none)
  is decided in [docs/raw-retention.md](raw-retention.md).
- **Not a replacement for explicit writes.** `memory_add` remains the
  primary path; extraction is the opportunistic complement.

## Test plan

Extend `tests/test_tiberius_auto_extract.py` with a fixture table:

- **positive**: declarative lines → `(statement, category, trust 0.2)`
- **negative** (must NOT extract): questions, ephemeral states
  ("I'm tired"), mid-sentence declaratives, conversational preambles
- **unchanged**: the existing narrow fixtures (trust 0.5)

One integration test: a broad fact written at 0.2 is absent from `search`
(floor 0.3) and present in `list`, and appears in `search` after two
`feedback helpful` nudges (0.30, inclusive floor).

## Open questions

- **`brief`'s lane**: does the budgeted pack honor the floor (likely — it is
  a recall surface) or show penalized facts in a separate "unvalidated" lane?
  Default: honor the floor; no new lane until there is evidence.
- **Promotion ceiling**: should a broad fact's trust be capped (e.g. ≤ 0.6)
  until a human-rated or explicit-write re-statement confirms it, so an
  auto-extracted fact never outranks a stated one on ranking alone?

## Telemetry (post-shipping follow-up)

A shipped feature must be observable. Two instruments, both read-only and
off by default (zero noise in production):

1. **`stats` → `broad` section** — always present (zero-shaped when the store
   has no broad rows): `total` (all `-broad` origin rows), `sub_floor`
   (trust < 0.3 — search-invisible until feedback promotes them), `promoted`
   (at/above the 0.3 recall floor), `cap` (`BROAD_PROMOTION_CAP`, 0.6).
   This is the at-a-glance answer to "what has broad extract accumulated, and
   how much of it has validated?" — no SQL required.
2. **pi settle line under `TIBERIUS_PI_DEBUG`** — one line per settle to
   stderr: `settle extract: N user msg(s) -> M added (broad=on|off)` when the
   extraction ran, `settle: no fresh user messages to extract` when the
   delta had nothing to harvest. This separates "settle ran, nothing matched"
   from "settle never ran" — the ambiguity a bare 0-row count cannot resolve.

Use: set `TIBERIUS_PI_DEBUG=1` in the extension environment for a session,
then read `stats.broad` at the end. Re-evaluate the pattern inventory and
the promotion cap once a meaningful population has accumulated.
