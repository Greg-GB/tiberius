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

**search** — recall@1/@3 over `golden.json` (19 cases: search, probe, related,
reason). `expect[0]` is the fact you want at #1; other acceptable IDs follow.
The script reports whichever modes are runnable on the current python; all three
score 19/19 on the committed fixture:

| mode | condition | baseline |
|---|---|---|
| full | numpy present, `hrr_weight=0.3` | 19/19 |
| hrr-off | numpy present, `hrr_weight=0.0` | 19/19 |
| degraded | numpy absent — weights auto-redistribute to 0.6/0.4/0.0 (FTS + Jaccard) | 19/19 |

The `alice` probe is a near-tie between facts 6 and 14: SQLite 3.46 breaks it
cleanly (0.34 vs 0.29). An earlier SQLite version broke it the other way — that
is where the historical "18/19 without numpy" warning (from #66) came from; the
current degraded mode is FTS + Jaccard, not raw bm25. A `FAIL` line is either a
regression or a bad expectation — check the printed top hit before changing the
query set.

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
  bad case.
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
public and must never contain a real user's memory content. On a 16-fact store the
facts are lexically distinctive, so full and hrr-off modes agree (19/19 both): the
search section validates the *combined* pipeline (FTS + Jaccard + HRR) as a
regression gate rather than proving HRR's discriminative power in isolation. That
question is empirical and belongs on a real, clustered store —
`python eval/run_eval.py /path/to/live.db` runs the same golden set against any
existing store (backed up first, never mutated).
