# Staleness annotation (age + stale flag at recall)

Status: **proposed** — feature branch `feat/staleness` (LIA-939). One standalone
doc per branch (no roadmap index).

## Problem

Facts asserting present state ("X holds card1", "server is DOWN", "currently
vZ") go stale silently: recall surfaces them as current truth and a future
session can act on the stale half. Tiberius already had the blunt instrument —
temporal decay (`temporal_decay_half_life`, store-local `pi.json`, #105) — but
decay is *silent*: it re-ranks without saying why, and a blanket half-life
buries evergreen facts (the card-law is true at 60 days) alongside volatile
state. What was missing is the visible half: the agent seeing the age and
deciding per fact whether staleness matters.

## Design — annotation, never re-ranking

Every recall row carries two new fields:

| field | meaning |
|---|---|
| `age_days` | whole days between the row's newest timestamp (`updated_at`, falling back to `created_at`) and now, UTC. Always present when the timestamp parses. |
| `stale` | `true` only when `age_days >= stale_after_days` **and** the threshold is configured. Omitted when fresh or unconfigured. |

`stale_after_days` is a store-local `pi.json` key (the file next to the memory
DB — same place as `temporal_decay_half_life`). **0 or absent = flag off**;
`age_days` is still shown. The flag never re-orders results: decay (when
configured) discounts silently, the flag annotates loudly, and the two are
independent knobs. Evergreen facts keep their rank; the agent reads `stale`
and discounts volatile state facts itself.

Age keys on `updated_at` — the same column decay uses — so a fact fixed by
`memory_update` resets its age (the fix is the re-verification).

## Surface

- **CLI** `search` / `brief` / `probe` / `related` / `reason` / `list` /
  `checkpoint show` rows: `age_days` (+ `stale` past threshold). The threshold
  is read once per invocation from the store-local `pi.json`; an unparseable
  value falls back to off rather than failing the command (same discipline as
  `temporal_decay_half_life`).
- **Pi extension**: injected fact lines and `renderBrief` append `⚠stale Nd`
  when the row is stale (`ageMarker`) — the flag reaches the session prompt,
  not just the tool JSON.
- **OpenCode plugin**: same marker on the context-hook injection, the brief
  renderer, and tool results.
- **Hermes provider**: rows pass through `fact_store` actions; the fields ride
  the row dicts (no provider change needed for the data; rendering is the
  harness's business).

## What it does NOT do

- No re-ranking, no score change, no new recall floor — `eval` numbers are
  untouched by construction.
- No volatility detection: "is this fact state-asserting?" is judgment, and
  the annotation gives the agent exactly what it needs to exercise it. A
  heuristic flagger would mislabel evergreen facts and cry wolf.
- No fast-staleness catch: a fact created yesterday and contradicted today is
  young, and no age threshold flags it. That gap is what dreaming + the
  volatile-convention (`query /health — do not assume`) cover; age flags catch
  the *orphan-stale* class (stale but uncontradicted) that dreaming misses.

## Tests

1. `fact_age_days`: parses CURRENT_TIMESTAMP strings, falls back to
   `created_at`, returns None for absent/unparseable (callers omit, never guess).
2. CLI rows: `age_days` present with no threshold configured and no `stale`;
   threshold configured in the store-local `pi.json` → `stale: true` past it,
   fresh facts never flagged; `brief` rows carry the same fields.
3. `ageMarker` unit tests in both adapter suites (stale → marker; fresh,
   no-age, legacy, null → no marker).
4. Reextract regression pin (the annotation touched `store.py`).

## Config

```json
{ "temporal_decay_half_life": 30, "stale_after_days": 30 }
```

Both live in the store-local `pi.json` (`<db-dir>/pi.json`). They are
deliberately independent: decay answers "how much should old facts weigh",
the flag answers "how old is too old to trust as *current*".