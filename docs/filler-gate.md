# Filler gate (zero-signal recall short-circuit)

Status: **shipped** — v0.11.0 (2026-12-12, PR #108). One standalone
doc per branch (no roadmap index).

## Problem

The per-turn recall paths — pi's `before_agent_start` section injection, the
OpenCode `context` hook, the Hermes provider's `prefetch` — run on EVERY new
user message. One-word acknowledgements ("sure", "yes", "ok") are a large share
of real conversation traffic and can never produce meaningful recall: the
zero-pool rate ran 33.9% over a trailing week (710 searches), and the top
`query_misses` rows were filler — "sure" ×22, "yes" ×12. Every such search
costs an FTS pass, inflates the zero-pool rate that pool telemetry exists to
measure, and lands the query text in `query_misses` where it masquerades as
unmet demand ("agent searched this, found nothing — fact candidate") when the
real answer is that there was nothing to search for.

## Design

A narrow, closed-set predicate in the core (`retrieval.is_filler_message`),
gating the one chokepoint every recall path already flows through
(`FactRetriever.search`):

- A message is filler ONLY when, normalized (lowercase, whitespace collapsed):
  - it is empty / None, or
  - it has no word characters at all (punctuation/emoji-only), or
  - the whole string is one of a small set of known phrases ("thank you",
    "sounds good", "got it", "no worries", …), or
  - EVERY token is in the closed filler word set ("sure", "yes", "ok", "k",
    "thanks", "done", "roger", "lol", …).
- Word-boundary exact matching only: a filler word inside a longer message
  ("yes, but use card1") is never filler. Ambiguous short words ("revert",
  "block", "deploy", "no", "stop") are deliberately absent from the set, so
  anything carrying possible signal passes through to the real search. The
  failure mode that matters — burying a real instruction — is structurally
  impossible while the set stays closed and small; growing it is a deliberate
  code change, never a heuristic.
- `is_filler_message(text, extra_words)` accepts an extension set for callers
  with a local vocabulary; the default stays narrow.

The gate lives in `search()` itself (default `filler_gate=True`), so every
caller benefits with no adapter change: pi, OpenCode, and the Hermes prefetch
all inject nothing and move on. A gated search:

- returns `[]` without running FTS — no `pool_stats` row, no `query_misses`
  row (the query never happened as far as recall telemetry is concerned);
- counts one skip in the new `filler_stats` table — the skip is a measured
  surface, not silence.

`brief()` composes `search()`, so it inherits the gate; its probe lane is
unaffected (entity names are not filler).

## Schema

`filler_stats` — same bounded-by-construction discipline as `pool_stats`:

| column | meaning |
|---|---|
| `day` | UTC day, `PRIMARY KEY` — one row per day |
| `skips` | gated searches that day |

Retention: 30 days, one `DELETE` per write (same pattern as `query_misses`).
Telemetry only: the retriever's `_record_filler_skip` rides the `telemetry`
flag (read-only shared stores never write) and swallows failures — telemetry
never fails recall.

## Surface

- `search(filler_gate=False)` bypasses the gate (the honest-empty contract:
  the search runs, returns what it returns).
- CLI `search` gains `--no-filler-gate`. When the gate fires, the response
  carries the supplemental trio (omitted-when-empty pattern): `filler_gated:
  true` + a one-line `note` naming the bypass and the retry path (rephrase
  with the content words). `results`/`count`/`total` stay
  shaped as always (empty), so callers need no special-casing.
- `stats()` gains `filler: {"skips_7d": N}` — always present, 0-shaped when no
  gated search has run.

No new tool action; the Hermes provider passes `stats` through unchanged.

## Privacy

Nothing new: no query text is stored by the gate (only a daily counter). The
filler set is code, in the open.

## Tests

1. `is_filler_message` true cases: empty/None, punctuation/emoji-only, single
   filler words, known phrases.
2. False cases: ambiguous shorts ("revert", "block", "no"), filler word inside
   a longer message, digits.
3. `extra_words` extension.
4. Gated `search` returns `[]`, counts the skip, writes no `pool_stats` or
   `query_misses` row; `filler_gate=False` bypasses.
5. Read-only retriever records nothing on a gated search.
6. `filler_stats` upserts per UTC day; >30-day rows pruned on write.
7. `stats()["filler"]` shape (0-shaped and counted).
8. CLI: `filler_gated` marker + note; `--no-filler-gate` bypass; skip visible
   in `stats`.

## Ceiling / upgrade path

The set is English ack vocabulary only. A paraphrase greeting outside the set
("alrighty then, let's roll") passes through to a real search — correct, just
not gated. If misses telemetry later shows a recurring non-filler junk class
(e.g. pasted log lines), that is a distinct feature (query shaping), not a
wider filler set.