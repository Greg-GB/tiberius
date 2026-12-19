# Learning flywheel (Cursus journal -> rules and evals)

Status: **new** — `flywheel.py`, a standalone, strictly read-only pass over the
**Cursus** call journal. It turns failure modes that keep recurring into durable
Tiberius rules and golden-eval candidates, each emitted with its evidence and a
suggested decision.

## Why this is the Cursus integration

This is the one tiberius surface that talks to **Cursus**, the LLM gateway. Cursus
records every model call it serves in its call journal — model, agent, session,
status, latency, token usage, guardrail hits, route decisions. That journal is the
flywheel's raw material, and the gateway is its only data source.

The loop: a failure mode that recurs in the journal (a `no_route` refusal, a
`client_disconnect` timeout, a repeated tool-error class) is a gap — a missing rule,
a stale route, or a bad threshold. The flywheel reads the trailing journal window,
clusters the recurring failures, checks each against the store (has this already been
captured as a fact?), and emits the ones worth keeping as **promotion candidates**: a
rule (a Tiberius fact) or an eval case, each with its journal-row evidence and a
suggested accept/reject decision. The pass never applies a promotion and never touches
the board — it emits row specs; a human, or an agent holding a decision, files them.

Nothing else in this repo touches Cursus. Recall, write, dream, and the maintenance
verbs are harness-side and need no gateway; the flywheel is the journal-consuming
exception. If "journal" caught your eye: it is the **gateway call journal**, not the
memory store.

## What it reads — and what it never writes

- **Journal** (read-only): the live gateway API — `$CURSUS_BASE_URL` +
  `$CURSUS_API_KEY` — or an exported journal SQLite file (`--journal-db`).
- **Store** (read-only): the Tiberius store (`$TIBERIUS_DB` or `--store-db`), opened
  read-only, only for change-visibility (is this failure mode already a fact?).
- **Output**: `flywheel-reports/<YYYYMMDD>/` (gitignored) with `report.md` +
  `report.json`. The journal, the store, and the board are never mutated.

## Running it

```bash
# against the live gateway journal
export CURSUS_BASE_URL="http://<cursus-host>:<port>/v1"
export CURSUS_API_KEY="<journal bearer token>"
python3 flywheel.py --days 7

# or against an exported journal DB (no gateway needed)
python3 flywheel.py --days 7 --journal-db /path/to/journal.db
```

| Flag | Default | Meaning |
|------|---------|---------|
| `--days` | 7 | trailing journal window |
| `--min-occurrences` | 2 | how often a mode must recur to be considered |
| `--max-promotions` | 10 | cap on promotion candidates per report |
| `--out` | `$FLYWHEEL_OUT` or `<repo>/flywheel-reports` | report directory |

`--api` / `--token` override the environment; `--journal-db` reads a SQLite file
instead of the API.

## Promotion discipline

- **Evidence first.** Every candidate carries its occurrence count, sample journal-row
  ids, and a suggested rule or eval. The decision is explicit: *accept* (file as a
  Tiberius fact with the suggested tags) or *reject* (record the reason — rejected
  candidates are never silently dropped).
- **Holdouts.** Each promoted mode also gets a holdout eval case — same shape, excluded
  from promotion and never used to accept the rule; it exists only to check the rule
  generalizes.
- **Change-visibility.** A candidate is marked `modify`/`new` against an existing fact
  only when the fact shares the mode's *strong* (identifying) tokens — precision over
  recall, so a weak lexical overlap is not called a collision.
- **Guardrails are not failures.** A guardrail hit on an otherwise-`ok` call is
  deliberately excluded: the guardrail did its job, and clustering it would teach the
  wrong lesson. (Guardrail stats stay visible in the journal.)

## See also

- [eval](eval.md) — the golden-query harness; promoted eval cases feed it.
- [provenance](provenance.md) — origin stamps; a promotion is filed under the
  model/harness that learned it.