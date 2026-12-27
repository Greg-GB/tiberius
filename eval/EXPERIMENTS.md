# Retrieval experiments record

Every retrieval experiment lands here, whether it moved the numbers or not.
The point is institutional memory: a change that was tried and rejected (or
that simply did nothing) is as valuable to record as one that was adopted —
otherwise every session re-litigates the same dead ends.

**How to use this record.** One entry per experiment, newest first. Each
entry states: the date, what was tried, the before/after numbers (all three
eval modes — full / hrr-off / degraded — per `docs/eval.md`), the verdict
(adopted / rejected / inconclusive), and one line of why. The golden-eval
gate (`python eval/run_eval.py`, invariant #1 in AGENTS.md) is the evidence
source; paste the summary lines, not the full output. An experiment that did
not move recall is a valid completion — record it and move on.

The non-gating `eval/known_gaps.json` report measures the documented gap
classes (paraphrase discovery, ranking imperfection). Its per-run numbers
below are the baselines; when a change moves a known-gaps number, record it
here too — that is how a gap gets closed.

---

## 2026-12-27 — reciprocal-rank fusion vs. the weighted score blend (`fusion` knob)

**What was tried.** `search` scores candidates with a hand-tuned weighted
blend (`0.4·fts + 0.3·jaccard + 0.3·hrr`) whose three terms sit on
incommensurable scales — and degraded mode must redistribute the weights
(0.6/0.4/0.0) when the HRR signal cannot run. The experiment (LIA-1366): a
`fusion` knob on `FactRetriever`. `"blend"` (default) keeps today's behavior;
`"rrf"` ranks each signal over the candidate pool, fuses by `Σ 1/(60+rank)`,
then applies the same `× trust` × temporal decay. RRF is unweighted and
scale-free: a signal that drops out (no numpy, `hrr_weight=0`) simply
contributes no term — no redistribution. Config surface: `fusion` in the
store-adjacent `pi.json` (CLI) and the provider config; `TIBERIUS_EVAL_FUSION=rrf`
runs this eval under rrf. Implementation: `retrieval.py::_rrf_rerank` (the
blend path is untouched); tests `tests/test_tiberius_fusion.py` (env-agnostic,
run in both suites).

**Numbers** (committed fixture; golden gate + non-gating known gaps, after):

| mode | blend (before = default) | rrf (after) |
|---|---|---|
| full (numpy, hrr 0.3) | 27/27 @1/@3 · gaps @1 0/4 @3 1/4 | 27/27 @1/@3 · gaps **@1 1/4** @3 1/4 |
| hrr-off (hrr 0.0) | 27/27 @1/@3 · gaps @1 0/4 @3 1/4 | 27/27 @1/@3 · gaps @1 0/4 @3 1/4 |
| degraded (no numpy) | 27/27 @1/@3 · gaps @1 0/4 @3 1/4 | 27/27 @1/@3 · gaps @1 0/4 @3 1/4 |

Broad harvest 17/17 in every cell. The one known-gaps movement: the full-mode
ranking imperfection (`how slow are queries on the search engine` — fact 13
vs fact 6) ranks #2 under blend and #1 under rrf: the HRR signal's *rank*
carries weight that its diluted cosine could not. The hrr-off/degraded rrf
runs show the mode-agnostic property in the numbers — with HRR absent the
fusion is structurally the same two-signal computation, and the gap stays
where blend left it. `known_gaps.json` keeps the blend baseline (the knob
defaults to blend).

**Verdict: shipped as an opt-in knob; blend stays the default — rrf not
adopted as the default.** Zero golden-gate regression in every cell and one
known gap closed in full mode, but the fixture is small (27 cases), rank
fusion discards score magnitude (rank 1 vs rank 2 differs by exactly one
`1/(k+rank)` term), and the weights' tuning surface disappears with it. The
knob earns its place as an experiment surface; flipping the default needs
live-store evidence the committed fixture cannot produce.

---

## 2026-12-27 — eval hardening: gap-mapped golden cases + known-gaps report

**What was tried.** No retrieval change. The committed golden set (19 cases)
covered only what retrieval already handles: all search cases were lexically
close to their expected facts, there was one `reason` case, and no alias
coverage. Added:

- 8 gap-mapped gating cases to `eval/golden.json` (now 27): multi-entity
  `reason` intersection (`Bob` ∩ `Docker`), alias-resolved `reason`
  (`Session Cache` / `Redis`), alias canonicalization on the probe path
  (`Redis`), alias-mention search (`what runs on redis`), and four
  multi-match disambiguation cases with strong lexical competition (metrics
  engine, staging database, nightly worker, backup rotation) — verified
  against the printed top hits: in each, the expected fact is the #1 lexical
  match under both FTS5 and Jaccard, with real competition in the top-3.
  The pure not-top-hit class in this fixture is known_gaps case 4 (fact 13
  ranked #2 behind fact 6 in the combined search), non-gating under the
  @1-strict gate.
- 2 synthetic fixture facts (`Session Cache aka Redis...`, `The session store...`)
  to exercise the AKA/alias path end-to-end.
- `eval/known_gaps.json`: 4 non-gating cases measuring the documented gaps —
  3 paraphrase queries (2 zero-pool, 1 false-friend) and 1 ranking
  imperfection (expected fact found but at #2). The golden gate is @1-strict
  (`baseline_fail = f1 < n` in `run_eval.py`), so cases that pass @3 but not
  @1 cannot join it; they live here as measured baselines instead.
- A known-gaps report section in `run_eval.py` (never affects the exit code)
  and this record.

**Numbers.** Before: 19/19 @1, 19/19 @3 (all three modes). After: 27/27 @1,
27/27 @3 (all three modes). Known gaps baseline: @1 0/4, @3 1/4 — the
paraphrase discovery gap is real and now measured, not just documented.

**Verdict.** Baseline recorded. No retrieval behavior changed; the gate is
now honest about where retrieval hurts.

**Dropped during design.** An `alice bob` empty-intersection `reason` case
was considered and dropped: its ranking outcome rides a three-way Jaccard
tie-break of exactly the kind `docs/eval.md` documents as
SQLite-version-sensitive (the `alice` probe near-tie) — a second instance of
that fragility in the CI gate would be a "case that only passes by luck".
The fallback path itself stays pinned by the existing `reason` golden case
and the fallback-counter unit test.
