# Project facet: which project a fact belongs to

Status: **shipped** — v0.14.0 (2026-12-27). One standalone doc per branch (no roadmap index).

## Problem

One store holds facts about many projects: the relay service, the dock
schedules, the backup discipline — each written from a different working
directory, often by different adapters. Nothing records which project a
write belonged to. Consequences hit in practice:

- Recall cannot be scoped: an agent working in one checkout gets facts from
  every project mixed together, and "what do we know about *this* project?"
  has no filter to hang on — only entity guessing.
- Per-project accounting is impossible: `stats` breaks down by category,
  origin, and trust, but not by project.
- The obvious substitute — a `project`-ish tag or entity — is a convention,
  not a field: nothing enforces it, `list` cannot filter on it, and a typo
  silently splits the bucket.

## Design

One additive column, the same shape as `origin` (docs/provenance.md):

- `project TEXT NULL` on `facts` (`ALTER TABLE … ADD COLUMN` in `_init_db`,
  double-checked through `add_column_if_missing` with a bare-`ALTER`
  fallback; legacy rows stay `NULL` = no project recorded).

Set at **write time** by the caller — never inferred at read time:

| writer | project value |
|---|---|
| CLI | `--project` on `add` / `add-batch` / `extract`; no default (a bare CLI write stays `NULL` unless asked) |
| OpenCode plugin | resolved from the session record's directory: the git `origin` remote's `owner/name` when the directory is a checkout with one, else the directory's basename; stamped on `add` / `add-batch` / `extract`; a session with no directory record writes unfaceted |
| pi extension | same resolution from the session cwd; stamped on the same three write verbs |
| Hermes provider | `add` / `add_batch` record the caller's `project` argument when provided; auto-extraction deliberately stamps nothing (a settle has no reliable project source) |

Resolution is per-directory and cached for the session's life — the git
probe runs once per directory, not once per write.

Read paths — same one-clause pattern as the origin filters:

- `search` / `brief` (CLI flags `--project` / `--exclude-project`; provider
  `project` / `exclude_project` parameters on the recall actions): include
  keeps only that project's rows in the candidate pool; exclude is
  NULL-safe (`project IS NULL OR project != ?`) so a project exclusion
  never drops legacy rows whose project is unknown. The FTS pool clause
  lives in `_fts_candidates`; the entity paths (`probe`) apply the same
  clause in the shared `_rows_by_ids` fetch. `match_count` takes the same
  parameters so `brief`'s `total` marker always describes the filtered pool.
- Cross-store pooling (docs/cross-store.md) honors both parameters: the
  identical filtered query runs against the primary store and each read
  store, so a facet filter scopes the pooled result.
- `stats`: per-project breakdown (`by_project`, `null` bucket for legacy).
- `show`/`get_fact` and `list` rows carry the `project` field.

`merge` keeps the **survivor's** project — the from row is deleted facet
and all, the same discipline as `origin` (no union, no inheritance): the
merged fact belongs to wherever the survivor lived.

`project` is free-form text — no enum, same reason as categories and
origin: projects appear over time and an enum would forbid filtering on the
newest one.

### Not the same `project` as `drift`

The CLI `drift` command and the provider's `drift` action take a `project`
argument that names an **entity** (the profile whose `plan`-tagged facts are
the plan side). That is a recall target, not the facet column; the two
concepts share a word and nothing else. The facet never feeds drift and
drift never reads the facet.

### Cross-store coordination consequence

The read-store schema gate (`_validate_read_schema`, docs/cross-store.md)
requires the `project` column like every column recall SELECTs. A read store
whose writer has not yet opened it with this build raises `StoreIncompatible`
and is excluded with a logged warning until upgraded — the established
additive-column coordination model: writers first, readers tolerate the gap.

## Non-goals

- No read-time inference: recall never sniffs git remotes or cwds to guess a
  project. The facet is caller-provided at write time; a fact written without
  one stays `NULL` forever (until a human or a future migration says otherwise).
- No automatic stamping in the provider's auto-extraction — a session settle
  has no reliable project source, and a wrong facet is worse than none.
- No per-project trust adjustment, scoring, or decay.
- Adapter **read** tools get no project-filter parameters this round: the
  CLI flags are the read surface, and auto-injecting a facet filter into
  every adapter recall would be a read-time scoping decision this design
  deliberately does not make. A follow-up can add explicit opt-in filtering.

## Tests

- store: migration adds the column to a pre-facet DB; `add_fact` stamps the
  project (legacy rows stay `null`); `add_facts` threads it to every row;
  `stats` `by_project` with the `null` bucket; `merge` keeps the survivor's.
- retrieval: `search` project include / NULL-safe exclude; `match_count`
  agrees on the filtered pool; the `probe` entity path applies the clause.
- brief: the pool and the `total` marker follow the project filter.
- CLI: `add --project` recorded at write time (absent = `NULL`);
  `add-batch --project` stamps every row; `search` include / exclude;
  `list` rows carry the field; `stats` breakdown.
- readonly gate (docs/cross-store.md): a pre-facet read store is
  `StoreIncompatible`; a current-build store reads through with the facet.
- provider (Hermes-only suite): add / add_batch record the caller's project;
  search's project filters span the pooled read stores.
- OpenCode / pi adapters: `--project` argv pins on `add` / `add-batch` /
  `extract` — git-remote `owner/name` for a checkout (SSH form in the
  opencode suite, https form in the pi suite), basename fallback for a
  plain directory, and no facet when the session has no directory/cwd.