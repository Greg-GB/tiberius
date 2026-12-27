# Embedder assessment: optional local semantic discovery

Status: **shipped** — v0.14.0 (2026-12-27). One standalone doc per branch (no roadmap index).
This is an assessment doc: no code ships with it, no model files, no new
dependency; the proceed/defer decision lands at PR review.

## Problem

The repo's #1 documented retrieval gap (ARCHITECTURE.md known gaps): a
paraphrased query with zero word-family overlap returns nothing, because FTS,
Jaccard, and HRR all score the same exact tokens. The scope line — "semantic
discovery (embeddings/LLM) is out of scope for a local, no-network engine" —
conflates two things: **network dependence** and **semantic capability**. A
LOCAL embedder with user-provided model files needs no network at runtime and
could follow the repo's established optional-dependency pattern (numpy:
optional import, documented degradation mode, never ImportError). This
assessment answers whether that fits the invariants, what the first PR would
look like, and whether to do it. The gap is measured, not hypothetical:
`eval/known_gaps.json` carries 3 paraphrase cases (non-gating baseline
@1 0/4, @3 1/4) — "how often are credentials refreshed" vs. "API keys are
rotated every ninety days", "where is the main SQL store hosted" (false-friend
twist), "how long before old snapshots are discarded" vs. "backups rotate".

## (a) Options that fit "stdlib-only core + optional extras"

**1. Pure-Python deterministic hashed n-gram projection.** Character/word
n-grams hashed into a fixed-dimension vector: stdlib-only, no model file, no
new dependency, fully deterministic. The honest ceiling: it is still a
bag-of-words — it would harden morphology and typos (beyond today's prefix
fallback) but cannot close the zero-overlap paraphrase class; the three
known-gaps cases share no n-gram family either and would stay MISS. Verdict:
cheap and safe, but it does not buy the documented gap — and per the
EXPERIMENTS.md discipline, a new signal the fixture cannot show to be better
is not worth adding.

**2. Optional ONNX / sentence-transformers backend behind a pluggable
interface.** The user installs the runtime and places a model file
out-of-band; the engine imports optionally and uses the backend only when
library and model are both present. This is the only option that can actually
close the paraphrase class. The binding constraint is the plugin install
story: `pyproject.toml` keeps upper bounds because *Hermes pins its own deps
exactly and refuses a plugin whose requirements cannot resolve against them*
— so the embedder library can never join `dependencies` (numpy is in there
because Hermes itself ships it). The embedder would be a **third dependency
pattern**: runtime-optional, user-installed into the venv by hand, degraded
to today's behavior when absent.

**3. Excluded: any API/cloud embedder.** Invariant #5 (no secrets, no
network) is a hard line; this is not a close call.

(Side note: vector *storage* extensions — the sqlite-vec family — solve
scoring, not generation. The embedder question is generation; the store's
BLOB columns already handle storage.)

## (b) How the model file arrives (invariant #5)

- **User-provided path in config** — the store-adjacent `pi.json` / provider
  config, the same shape as `db_path`/`hrr_weight` today. The engine never
  downloads: not at runtime, not on first use, not as a "check for updates"
  (invariant #5 covers telemetry and update checks too).
- **Installation is a human act outside the engine** — the same class as
  `hermes plugins install` or `pip install numpy`. The doc must name the
  provenance requirements: model card, license (several sentence-transformer
  models are non-commercial or attribution-bearing — the public-repo
  discipline of AGENTS.md #7 extends to which model files may be referenced),
  expected dimension, and the fingerprint the store pins against.
- **Absence degrades to today's exact behavior**, never ImportError
  (invariant #2's optional-import discipline — the numpy pattern verbatim).

## (c) Model-pinning discipline

- **The store names the model that produced its vectors**: a per-vector model
  tag (or store-level config + fingerprint), the same shape `hrr_dim` has
  today.
- **Foreign vectors are refused, not crash**: the existing precedent is exact
  — `_phases` treats a blob written under a different `hrr_dim` as
  unvectorized rather than failing (config-drift tolerance in retrieval.py);
  an embedder backend must likewise skip vectors whose fingerprint does not
  match the configured model. The read-store schema gate (StoreIncompatible)
  is the stronger variant for whole-store incompatibility.
- **The index is a disposable derived artifact**: raw content is the source
  of truth — the raw-retention posture (docs/raw-retention.md, merged) — so
  embeddings never replace content, and a model swap means *rebuild the index
  from content*, never migrate vectors. "What happens on model upgrade" has
  one answer: delete and re-embed.

## (d) Measuring the paraphrase class with the golden-eval gate

- `known_gaps.json` already measures the class (3 cases, non-gating). The
  promotion rule (run_eval.py docstring): a case joins `golden.json` only if
  it passes the @1-strict gate; the eval-hardening entry in EXPERIMENTS.md
  shows the method — add the case, verify against the printed top hits.
- With an embedder: a **new eval mode**, the same shape as the fusion knob —
  `TIBERIUS_EVAL_EMBEDDER=<model path>` (or a config key); default modes stay
  byte-identical (zero behavior change by default). The 3 paraphrase cases
  move known_gaps → golden only if the embedder mode passes them @1-strict
  AND the default modes keep 27/27 — the gate runs both; an embedder that
  helps opt-in without regressing the default passes. The EXPERIMENTS.md
  record applies (adopt/reject, all modes, before/after numbers).

## (e) The no-numpy degraded mode

The embedder is doubly optional (library + model file), and the ONNX/
sentence-transformers family runs on numpy-based tensor stacks — so the bare
no-numpy environment gets no embedder, and **degraded mode stays exactly as
today** (FTS + Jaccard, redistributed blend). The embedder exists only in
full mode; its absence is indistinguishable from today's behavior in every
environment. Fusion synergy: the LIA-1366 `rrf` knob is the natural landing
spot — a fourth signal that drops out structurally when absent (no
redistribution); the weighted blend would need its own redistribution story,
which is one more reason the embedder's home, if it lands, is rrf mode.

## Trust boundary (explicit)

Embeddings compute **locally**: the model file runs in-process, query text
never leaves the box, vectors stay in the store. The engine adds zero network
egress; invariant #5 is intact in every option above.

But recall does not end at the box boundary: **recalled passages enter the
calling harness's model context** — the harness sends the query (and, per the
adapter, recalled facts) to its own LLM provider. That boundary exists
identically for today's FTS results; an embedder changes *what* gets
recalled, not *where recalled content goes*. What the harness's model sees is
the harness's/user's trust decision, unchanged by this assessment — the same
posture as the raw-retention doc: the store is local; the harness is the
user's choice.

## Recommendation

**Defer — with concrete reopen triggers.** No invariant conflict exists
((a)–(e) all fit), so this is not a reject; the evidence bar is what is not
met:

- **The demand signal is weak-to-moderate.** A personal store is written by
  the user, so queries tend to reuse the user's own vocabulary; the measured
  gap is 3 fixture cases, and the live evidence source — the zero-pool query
  log (docs/query-misses.md, 30-day retention) — has not shown a sustained
  zero-overlap class.
- **The cost is the heaviest of any candidate direction**: a dependency that
  cannot enter `dependencies` (Hermes's pinning), model provenance/license
  management, the pinning + rebuild machinery, a new eval mode.
- **The cheap half of the gap is already covered** (morphology/inflection via
  the prefix fallback); the embedder buys the expensive half — true
  paraphrase — and only when the user's query phrasing diverges from their
  stored phrasing.

**Reopen triggers (any one):**

1. The query-miss log shows a sustained zero-pool paraphrase class that
   lexical retrieval demonstrably cannot close (the demand signal matures).
2. A model + ONNX backend that runs in the Hermes venv without a
   dependency-resolution conflict becomes available (the install story stops
   being hypothetical).
3. The user explicitly asks for semantic recall (the demand signal is the
   user).

**First-PR shape if reopened** (so the work is not re-litigated): a
pluggable `Embedder` interface in retrieval.py (`encode(text) → vector`,
fingerprint property); backend = optional onnxruntime import + user-provided
model path in config; vectors in a nullable blob column beside `hrr_vector`,
tagged with the model fingerprint; foreign vectors skipped, never crashing;
an rrf-only signal (LIA-1366's dropout semantics); eval mode
`TIBERIUS_EVAL_EMBEDDER` + promotion of the 3 known-gaps cases on an @1-strict
pass; docs: model provenance requirements + the rebuild discipline. No code
beyond that interface until a trigger fires.

## What this is NOT

- **Not a code change.** Assessment only: no model files, no new dependency,
  no interface code.
- **Not an adoption decision.** The defer verdict lands at PR review; the
  reopen triggers are the path back.
- **Not a network feature.** Invariant #5 is untouched in every option
  considered — a local embedder is feasible precisely because it never
  phones home.