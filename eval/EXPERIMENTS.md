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
