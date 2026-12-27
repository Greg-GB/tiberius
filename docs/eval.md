# Eval harness

The golden eval is the regression gate for retrieval and extraction quality. It runs
in CI on every push (the "Golden eval (fixture)" job) and can be pointed at any store
locally.

```bash
python eval/run_eval.py                            # committed fixture + committed golden set (CI-safe, deterministic)
python eval/run_eval.py [db_path]                  # any existing store (e.g. your live DB)
python eval/run_eval.py [db_path] [golden_json]    # any store + your own golden set
```

Live-store runs back the DB with the SQLite backup API first — the original is never
mutated, and a WAL-mode copy that skipped un-checkpointed transactions is impossible.

## Sections

**search** — recall@1/@3 over `golden.json` (27 cases: search, probe, related,
reason; includes the gap-mapped classes — multi-entity `reason` intersection,
alias-resolved `reason`/probe/search via the AKA path, and multi-match
disambiguation with strong lexical competition: in all four cases the expected
fact is the #1 lexical match under both FTS5 and Jaccard — the pure not-top-hit
class is `known_gaps.json` case 4, non-gating under the @1-strict gate).
`expect[0]` is the fact you want at #1; other acceptable IDs follow.
The script reports whichever modes are runnable on the current python; all three
score 27/27 on the committed fixture:

| mode | condition | baseline |
|---|---|---|
| full | numpy present, `hrr_weight=0.3` | 27/27 |
| hrr-off | numpy present, `hrr_weight=0.0` | 27/27 |
| degraded | numpy absent — weights auto-redistribute to 0.6/0.4/0.0 (FTS + Jaccard) | 27/27 |

The `alice` probe is a near-tie between facts 6 and 14: SQLite 3.46 breaks it
cleanly (0.34 vs 0.29). An earlier SQLite version broke it the other way — that
is where the historical "18/19 without numpy" warning (from #66) came from; the
current degraded mode is FTS + Jaccard, not raw bm25. A `FAIL` line is either a
regression or a bad expectation — check the printed top hit before changing the
query set.

**known gaps** — `eval/known_gaps.json` holds non-gating cases for the
documented gap classes: paraphrase discovery (zero token overlap → zero pool,
and the false-friend variant) and ranking imperfection (expected fact found but
at #2). The golden gate is @1-strict (`baseline_fail = f1 < n` in
`run_eval.py`), so a case that passes @3 but not @1 cannot join `golden.json` —
it lives in `known_gaps.json` as a measured baseline instead. `run_eval.py`
prints the known-gaps report in every mode (committed-fixture runs only) and
never fails on it. Baseline: @1 0/4, @3 1/4. When a change moves a known-gaps
number, record it in `eval/EXPERIMENTS.md` — that is how a gap gets closed.

**experiments record** — `eval/EXPERIMENTS.md` is the institutional memory for
retrieval experiments: one entry per experiment (what was tried, before/after
numbers in all three modes, verdict, why), adopted *and* rejected alike. A dead
end that is recorded saves the next session from re-litigating it.

**broad extract** — exact-harvest check over `broad_golden.json` (17 cases: 8
positives with expected `(statement, category)` pairs, 9 negatives expecting
nothing). Each message must yield *exactly* the listed pairs — this pins the current
boundary of the broad patterns, including deliberate edge cases (e.g. "We use the
staging box for load tests." does **not** fire the broad pattern, while "We use
Redis for the session store." does). Baseline: 17/17.

The eval exits non-zero on any FAIL, which is what makes it a CI gate.

## Extending

- **New search case**: add to `golden.json` as it comes up in real use. Verify the
  expectation against the printed top hit — a case that only passes by luck is a
  bad case. The gate is @1-strict: every case must rank its expected fact #1 in
  all three modes, so a case whose honest outcome is "#2" belongs in
  `known_gaps.json`, not in the gate.
- **New known-gaps case**: same shape as `golden.json` plus a `note` field
  stating what the case measures. Committed-fixture runs only (the fact ids are
  fixture ids). Record the measured baseline in `eval/EXPERIMENTS.md`.
- **Every retrieval experiment**: record it in `eval/EXPERIMENTS.md` — adopted,
  rejected, or inconclusive — with before/after numbers. See the record's header
  for the entry format.
- **New broad case**: run the message through the live extractor first
  (`extract_statements(msg, broad=True)`), and commit only verified expectations.
  Negatives are as valuable as positives: they pin what the patterns must *not*
  harvest (questions, ephemeral state, hedges, preambles).

**Live-store quality measurement** — the committed golden set is tied to the
Acme fixture, so its expectations do not apply to a real store (running it
against one is a pipeline smoke test, not a quality score). For real numbers,
bring your own golden file:

```bash
python eval/run_eval.py /path/to/your.db /path/to/your_golden.json
```

Same shape as `eval/golden.json` — `{"q": ..., "via": "search"|"probe"|"related"|"reason",
"entities": [...] (reason only), "expect": [fact_id, ...]}` — with fact IDs from
your store. The per-mode baselines then become "every case in your file".
Build it the same way as the committed set: add a query as it comes up in real
use and verify the expectation against the printed top hit.
- **Baseline changes**: if a code change legitimately shifts a baseline (e.g. a
  new HRR weight), update the table above and the exit-code thresholds in
  `run_eval.py` in the same PR.

## Scope note

The fixture is deliberately synthetic (fictional Acme stack) and small: this repo is
public and must never contain a real user's memory content. On an 18-fact store the
facts are lexically distinctive, so full and hrr-off modes agree (27/27 both): the
search section validates the *combined* pipeline (FTS + Jaccard + HRR) as a
regression gate rather than proving HRR's discriminative power in isolation. That
question is empirical and belongs on a real, clustered store —
`python eval/run_eval.py /path/to/live.db` runs the same golden set against any
existing store (backed up first, never mutated).
