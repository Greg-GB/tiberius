# What's changed vs upstream

Tiberius is a fork of [hermes-plugin-holographic](https://github.com/NousResearch/hermes-plugin-holographic)
(Nous Research, MIT). The HRR core is kept, but decoupled from a single harness.
The original repo is archived; the upstream project continues at
[itpartypattaya/hermes-plugin-holographic](https://github.com/itpartypattaya/hermes-plugin-holographic).

- **HRR algebra fix**: fact vectors are lossy bundles of content + entity parts, so unbinding a
  phase key from a bundle is meaningless. Composition (probe/related/reason) now happens in the
  SQL entity graph; HRR only ranks within the composed set.
- **Compositional `reason()`**: facts connecting multiple named entities, ranked by shared-entity
  count — the query class the upstream could not answer at all.
- **Standalone core**: `store.py`/`retrieval.py`/`holographic.py` have no hard dependency on any
  harness (stdlib-only fallbacks; numpy optional).
- **Harness adapters**: `provider.py` (Hermes, in-process), `cli.py` (generic JSON CLI),
  `opencode/` (native OpenCode V2 plugin with per-turn context injection — on by default —
  and session-end extraction), `pi/` (native Pi extension: the same surface, plus
  per-run system-prompt section injection and native skill indexing).

- **Operation parity**: every adapter exposes the same recall surface
  (search / probe / show / entities / drift / related / reason) and the
  same write surface (`add`, `add_batch`, `update`, `remove`, `supersede`,
  `merge`, `list`, `stats`, `feedback`) plus session handoff (`checkpoint`,
  `docs/checkpoint.md`) and directory handoff (`handoff`, `docs/handoff.md`).
  The store-maintenance scans (`hygiene`,
  `contradict`) and the entity-link repair (`reextract`,
  `docs/reextract.md`) are CLI + Hermes-provider surfaces — OpenCode deliberately
  has no per-session maintenance tools. Recall rows carry the staleness
  annotation (`age_days`, and `stale` past the store's `stale_after_days`
  threshold — `docs/staleness.md`); the search chokepoint short-circuits
  pure-filler queries ("sure", "ok thanks") into a counted skip
  (`docs/filler-gate.md`). `list`,
  `search`, and `brief` take `--since` time filtering (`created_at` at or
  after; `docs/since.md`) and `--categories` / `--exclude-category` pool
  filtering (`docs/search-categories.md`). Every adapter also has
  `brief` (the token-budgeted task context pack) — a CLI subcommand, the
  OpenCode `memory_brief` tool, and the Hermes provider's
  `fact_store(action='brief')` — one shared implementation (`docs/brief.md`).
  The dream queue (`dream mark/list/done/prune/target`, `docs/dreaming.md`)
  is a CLI-only surface on its own dedicated 0600 file — never the memory
  store, never loose files. The agent-to-agent bundle exchange
  (`dream share export/import`, `docs/dream-share.md`) is CLI-only too:
  versioned JSON bundles (adds + retracts), namespaced peer entities, a 0.3
  trust floor on import, redaction backstop on export.
- **Skill catalog**: the harness's skills as a second memory corpus — `skill-sync`
  upserts each `SKILL.md` as a `skill`-category fact, both adapters inject a ranked
  skill block (trust floor at session start + per-turn search), and session-end usage
  feedback trains the ranking. Opt-in per harness (`skillDirs` / `skill_dirs`); unset
  is zero behavior change. Design: `docs/skill-retrieval.md`.
- **Discovery passes**: alias expansion and prefix fallback in retrieval, so near-miss
  and partial queries still land the right fact.
- **Near-duplicate detection**: `add` reports `possible_duplicates` (token-overlap over
  the FTS candidate pool) — report-only, the caller removes if it agrees; the store
  never blocks a write.
- **Provenance**: every write records who wrote it (`origin` on `facts` — the
  profile:session runtime tag for the provider, `cli` for CLI writes,
  `skill-sync`, `opencode`). Recall actions take `origin` / `exclude_origin`
  (NULL-safe: legacy rows survive exclusion), `stats` reports the per-origin
  breakdown, and `show`/`list` rows carry the field for audit
  (`docs/provenance.md`).
- **Merge**: `merge` folds one fact into another — the from row is deleted,
  its content concatenated onto the survivor, trust = max, entities and tags
  = the union. One transaction: a failure anywhere rolls back, so no entity
  link is ever silently dropped (the hazard of `update` + `remove`). The
  survivor's fact_id is returned with the merged row; superseded facts
  can't participate. CLI `merge <from> <into>`, OpenCode `memory_merge`,
  provider `fact_store(action='merge')` (`docs/merge.md`).
- **Hygiene**: `hygiene` is the store health report — orphan entities
  (≤1 linked fact), near-duplicate clusters (the same detector `add` runs),
  oversized facts (over 200 words by default), low-trust facts (below 0.45
  by default, no helpful feedback), and the superseded count. Read-only,
  sections capped at 20 items with their total counts — the mess, and how
  big it is. The only auto-fix is `hygiene --apply orphans` (CLI), which
  prunes entities with zero linked facts; single-fact entities are just
  young. Every fact-level fix is made with the report in hand (`docs/hygiene.md`).
- **Pool telemetry**: every FTS `search` counts its final candidate pool into a
  daily row (`pool_stats` — one row per UTC day: searches, zero-pools,
  pool-size aggregates, fallback searches). `stats` reports the trailing-7-day
  section (`zero_pool_rate`, `fallback_rate`, `avg_pool`, `max_pool`) — the
  production input for the gated semantic-recall decision. `fallback_rate`
  marks degraded keyword-only searches (missing numpy, or
  `probe`/`related`/`reason` with nothing structurally linked), so a silent
  numpy loss shows up in telemetry instead of hiding inside the pool numbers.
  No query text stored; add-time duplicate detection and the hygiene scan
  don't count (`docs/pool-counters.md`, `docs/fallback-counter.md`).
- **Miss log**: zero-pool searches also record the query text itself
  (`query_misses` — one row per UTC day + query, 30-day retention pruned at
  write time). The store's cheapest "what should I remember next" demand
  signal; `stats` reports it under `misses` (`docs/query-misses.md`). Local
  like everything else — nothing ever leaves the machine.
- **Episodic decisions**: a convention, not an engine. Decisions and dated
  events are stored with category `episodic` and the content shape
  `YYYY-MM-DD: <decision> — <alternatives> — <reason>` (one line; the date
  prefix is the first token, which is what makes date or topic search work).
  Recall uses the existing surfaces: `list --category episodic --since
  <date>` is the decision timeline, `search` and `probe` work as usual. No
  code — the guard test pins the shape (`docs/episodic-convention.md`).
- **Cross-store recall**: read-only shared stores — `read_stores` opens other
  stores (say, a shared ops store other profiles run under) as `mode=ro`
  sources for `search` and `probe`; per-store top-N results are pooled,
  re-ranked by score, and truncated to the global limit. Rows are tagged
  `store` only when 2+ stores contribute, so single-store output is
  byte-identical. A schema gate excludes missing or incompatible stores with
  a logged warning; read stores are never written and never receive telemetry
  — one writer, many readers. Opt-in per profile; unset is zero behavior
  change (`docs/cross-store.md`).
- **Dreaming** (opt-in): offline memory consolidation — an offline LLM pass
  verifies stored facts against session transcripts and repairs the store
  through the existing action surface. Salient failures (user corrections,
  repeated tool errors, loop guardrails, board version conflicts) are marked
  in-session into a dedicated SQLite queue (`$HERMES_HOME/dream.db`, 0600 —
  never the memory store, never loose files) via the CLI's `dream` verbs
  (`mark` / `list` / `done` / `prune` / `target`); an opt-in nightly sweep
  drains the queue and runs the targeting pass. No new tables in the memory
  store, no new engine actions — the dreamer is the agent's own
  `fact_store` surface (`docs/dreaming.md`).
- **Search next-step notes**: every `search` response carries a one-line
  actionable follow-up — on hits, `show <id>` for the full row / `probe
  "<entity>"` for structural recall; on misses, retry advice (full vocabulary
  on empty results, the `--no-filler-gate` bypass + rephrase hint on
  filler-gated ones); `--compact` prints one triage line per hit.
- **Project facet**: `facts.project` records which project the caller was
  working on — write-time stamping only (CLI `--project`; adapters resolve the
  session directory's git `owner/name`, basename fallback), never inferred at
  read time; `search`/`brief` filter by `project`/`exclude_project`, `stats`
  breaks down by project (`docs/project-facet.md`).
- **Reciprocal-rank fusion**: opt-in `fusion` knob — `rrf` ranks each signal
  (FTS, entity composition, HRR) over the candidate pool and fuses by
  Σ 1/(60+rank) before the trust × decay pass; a dropped signal redistributes
  nothing (the weighted blend stays the default; the verdict is recorded in
  `eval/EXPERIMENTS.md`).
- **Backup + scheduled sweep**: `backup` — a consistent, integrity-verified
  snapshot of the store + dream queue (SQLite backup API, never mutates the
  live store); `backup-sweep` — the scheduled regime (engine-owned dest, 24 h
  interval, keep-14 retention), triggered by the Pi extension on session start
  and every settled turn (`docs/backup.md`).
- **Board distill**: `distill` mines a board's done-notes into the store — the
  evidence corpus becomes recallable project facts; user-invoked only,
  transport-only (`docs/distill.md`).
- **Quality gates**: the core test suite (runs anywhere — `python -m pytest -q`),
  the plugin unit tests, Hermes-provider tests (need a Hermes environment), and
  a 27-query golden recall eval (`eval/`) that any retrieval change must not
  regress (fixture baseline recall@1 27/27, recall@3 27/27).

