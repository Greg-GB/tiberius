# Tool reference

One engine, one operation surface, three adapters. This is the canonical
reference for what each agent tool does and which surfaces exist per harness.
Harness-specific setup lives in
[hermes.md](hermes.md), [opencode.md](opencode.md), [pi.md](pi.md); raw CLI
syntax in [cli.md](cli.md).

## The agent tools

OpenCode and Pi each expose the same nineteen `memory_*` tools; the Hermes
provider exposes the same operations as `fact_store` actions (the names in
parentheses) plus a `fact_feedback` tool:

| Tool | Action | What it does |
|------|--------|--------------|
| `memory_search` | `search` | FTS5 + rerank keyword lookup. Takes `--since` windows and category / origin / project pool filters. Pure-filler queries ("sure", "ok thanks") are short-circuited into a counted skip ([filler gate](filler-gate.md)). Every response carries a one-line `note` — a ready-to-run follow-up on hits (`show` / `probe`), retry advice on empty or gated results; `--compact` prints one triage line per hit (id \| category \| trust \| snippet). |
| `memory_brief` | `brief` | The one-call context pack for a task: search ∪ entity probe, relevance-floored, whole facts only, budget-filled, with the window marker ([design](brief.md)). |
| `memory_probe` | `probe` | Every fact linked to one entity (several names: union — any of them). |
| `memory_show` | `show` | One fact by id — full content, entities with aliases, trust, counts. Read it before `update` or `remove` ([design](show.md)). |
| `memory_entities` | `entities` | The entity list — canonical names with linked-fact counts and aliases, so the entity actions' name inputs are known rather than guessed ([design](entities.md)). |
| `memory_related` | `related` | One hop out: facts that share entities with the given entity. |
| `memory_reason` | `reason` | Compositional recall: facts linked to ALL of the given entities, ranked by shared-entity count — the query class upstream could not answer at all. |
| `memory_drift` | `drift` | The two-sided plan/state pack: a project's `plan`-tagged claims against its state since the anchor, with per-claim echo markers — the agent reads both sides and judges drift; the core never scores it ([design](drift.md)). |
| `memory_add` | `add` | Store one durable fact. Near-duplicates come back as `possible_duplicates` (report-only; the caller removes if it agrees). |
| `memory_add_batch` | `add_batch` | Store several facts in one call. |
| `memory_update` | `update` | Partially update a fact (content / tags / category / trust delta). |
| `memory_remove` | `remove` | Delete a fact (entity links + FTS cleaned). |
| `memory_supersede` | `supersede` | Replace a fact: the old row stays readable via `show` with `superseded_by` ([design](supersede.md)). |
| `memory_merge` | `merge` | Fold one fact into another atomically — content concatenated, trust = max, entities/tags unioned; a failure anywhere rolls back, so no entity link is silently dropped ([design](merge.md)). |
| `memory_feedback` | `feedback` | Rate recalled facts helpful/unhelpful — this trains the trust scores that rank everything. |
| `memory_list` | `list` | Browse facts by trust / retrieval / recency / staleness, with `--since` and category / origin filters. |
| `memory_stats` | `stats` | Store orientation: totals, category mix, trust buckets, stale count, pool telemetry ([design](stats.md)). |
| `memory_checkpoint` | `checkpoint` | Session handoff: one active checkpoint per session (set / show / clear) ([design](checkpoint.md)). |
| `memory_handoff` | `handoff` | Directory handoff: one active handoff per working directory, found without the old session id (set / show / clear / promote) ([design](handoff.md)). |
| — | `skill_sync` | `skill-sync` — upserts the skill catalog; run at session start when skill dirs are configured (not an agent tool). |

Recall rows carry the **staleness annotation** (`age_days`, and `stale` past
the store's threshold — [design](staleness.md)) regardless of harness.

## Skill catalog

Opt-in per harness (`skillDirs` / `skill_dirs`); unset is zero behavior
change. When set: `skill-sync` upserts each `<skill>/SKILL.md` as a
`skill`-category fact at session start, a trust-floor skill block is injected
at session start, a per-turn ranked skill search runs, and session-end usage
feedback trains the ranking. OpenCode and Pi add two tools
(`memory_skill_search` / `memory_skill_load`); Pi also hands the dirs to its
native skill discovery. Full design: [skill-retrieval.md](skill-retrieval.md).

## Context injection and extraction

Both are on by default and configurable per harness (options tables in the
harness docs):

- **Injection**: each new user message is searched and newly relevant facts
  are surfaced to the model — up to 3 per turn, deduped per session. Hermes
  prefetches per turn; OpenCode appends to the system prompt; Pi maintains a
  cumulative system-prompt *section* and patches only the delta, so the cached
  prompt prefix survives. `injectPerTurn: false` switches all three to a
  one-shot session-start push of the top `injectTop` facts.
- **Extraction**: at session end (OpenCode) / settle (Pi), statements like
  "I prefer X" / "the project uses Y" are regex-extracted from the new user
  messages, idempotently. `broadExtract` / `broad_extract` additionally
  harvests broad declaratives below the recall floor
  ([design](auto-extract.md)). The same pass records skill-usage feedback.

## Maintenance and dreaming surfaces

| Surface | Hermes | OpenCode | Pi | CLI |
|---------|:------:|:--------:|:--:|:--:|
| `hygiene` (store health report) | ✓ | — | — | ✓ |
| `contradict` (tension scan) | ✓ | — | — | ✓ |
| `reextract` (entity-link repair) | — | — | — | ✓ |
| dream marks | via CLI | ✓ auto (`dreamDb`) | ✓ auto (`dreamDb`) | ✓ `dream mark` |
| dream sweep / target / prune | — | — | skill-driven | ✓ |
| dream share export/import | — | — | — | ✓ CLI-only |
| cross-store recall (`read_stores`) | ✓ opt-in | — | — | — |

OpenCode deliberately has no per-session maintenance tools — store hygiene is
a deliberate act, not something an agent does mid-session. Dreaming is
opt-in everywhere; design and recipes: [dreaming.md](dreaming.md),
[dream-share.md](dream-share.md).

## Writes carry provenance

Every write records who wrote it (`origin`: the provider's `profile:session`
tag, `cli`, `opencode`, `pi`, `skill-sync`). Recall actions accept
`origin` / `exclude_origin` filters, `stats` reports the per-origin
breakdown, and `show`/`list` rows carry the field for audit
([design](provenance.md)). Writes also record which project they belong to
(`project`, set at write time and never inferred at read time — the adapters
resolve it from the session directory's git remote or basename); `search` /
`brief` accept `project` / `exclude_project` filters, `stats` reports
`by_project`, and the field rides `show`/`list` rows
([design](project-facet.md)).

Back to the [README](../README.md).