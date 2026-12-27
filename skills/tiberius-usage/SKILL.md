---
name: tiberius-usage
description: "Use when local memory tools are available (search / brief / drift / probe / show / entities / related / reason / add / add_batch / feedback / update / remove / supersede / merge / hygiene / reextract / list / stats / checkpoint / handoff). Recall before answering questions that may already be known; store only durable facts; rate recall quality after use; checkpoint session state at compaction; a directory handoff orients the next session in the same directory without the old session id."
---

# Using Tiberius memory effectively

Tiberius is local long-term memory: one SQLite file of facts about the user,
projects, and tools. Nothing leaves the machine.

## Recall — before answering

- **Probe first** when the question names an entity (a person, project,
  service): `probe` returns every stored fact about it. Several entity names
  = union (facts about any of them, the `entities` param / repeated CLI
  names); `reason` is the opposite shape (facts about ALL of them).
- **Search** for topic queries. Short noun phrases — `deploy workflow`,
  `db path` — not full sentences.
- **Brief** when starting a task or briefing a fresh context (e.g. a
  subagent prompt): `brief` composes search + entity probe into one
  token-budgeted block, whole facts only, with the window marker (how many
  more matches exist) — one call instead of several.
- **Drift** when the question is "is this project still doing what it set
  out to do?": `drift <project>` returns the project's plan facts (the
  `plan`-tagged claims: purpose, invariants) against the state facts since
  the anchor (default: the oldest plan fact), with per-claim echo markers.
  Read both sides and judge — the markers are hints, not verdicts. The
  `unbacked` field (when present) lists plan claims with no state echo in
  the window: stale, unbuilt, or code-level and never recorded — verify
  before treating them as drift, and widen the window (`top`) if a claim
  matters.
- **Reason** across multiple entities only when the question genuinely spans
  two or more (`what touches X and Y`).
- **Environment questions are prime recall targets** — "how do I do X here?".
  Tool and permission constraints live only in the store, not in a fresh
  session's context.
- **When in doubt, search**: one local call (~200ms). A miss is cheaper than
  an answer that contradicts a stored decision.
- **Search answers come with a next step** — every `search` response carries a
  one-line `note` (supplemental output, ARCHITECTURE.md): on hits, a
  ready-to-run follow-up (`show <id>` for the full row with entity links,
  `probe "<entity>"` for structural recall beyond the lexical match); on
  empty results, the full retry advice — rephrase in the store's words
  (`entities` lists names), drop `--since` to widen the window, or
  `probe`/`reason` when the query names a known entity; on filler-gated
  results, the bypass (`--no-filler-gate`) plus the rephrase hint only (a
  gated query is pure filler — it names no entity, and `--since` is not why
  it missed). The CLI's `search --compact` prints one triage line per hit
  instead of full rows.
- **A marked memory block is a window, not the whole.** When prefetched facts
  carry a `(5 of N match — …)` header, more stored facts match the same query —
  search it before answering definitively.
- **What was just recorded?** `list` with `since` (`24h`, `7d`, or an ISO
  date) — recent facts by time, not by keyword. `search` and `brief` take the
  same `since` window (facts created at or after), plus `categories` (IN list)
  and `exclude_category` to filter the candidate pool — e.g. drop `skill`
  facts that dilute generic queries (`docs/search-categories.md`). The same
  actions — plus `probe` / `related` / `reason` / `list` — take `origin` /
  `exclude_origin` to filter by writer (the provider's profile:session tag,
  `cli`, `skill-sync`, `opencode`, `pi`); `stats` shows the per-origin
  breakdown
  and rows carry the field for audit (`docs/provenance.md`).
- **Conflicting recall:** if recalled facts disagree about the same thing,
  don't silently pick the higher-ranked one — ask which is current, then
  `update` or `remove` the stale one. A surfaced contradiction is cheaper
  than a confident wrong answer.
- **Show** — read one fact by id before `update` or `remove`: full content,
  entities (with aliases), trust, and counts. A by-id lookup is not a
  recall — it does not touch the trust signal.
- **Entities** — list the entity names with their linked-fact counts and
  aliases before `probe` / `related` / `reason`: those actions take a name,
  and nothing else lists the names. A listing is not a recall.
- **Stats** — orientation before hygiene: total facts, category mix, trust
  buckets, and the stale count (low trust, old). It also reports trailing-7-day
  pool telemetry (`zero_pool_rate`, `fallback_rate`, `avg_pool`, `max_pool`)
  — whether real queries hit zero or thin FTS candidate pools, and how many
  ran degraded keyword-only (missing numpy, or unlinked
  `probe`/`related`/`reason`); a high `fallback_rate` means recall quality
  data for the day came from the fallback path. `filler.skips_7d` counts the
  pure-filler queries ("sure", "ok thanks") the search gate short-circuited —
  they never reach the pool counters. Call it once at session
  start or before `contradict` / bulk `remove` to size the sweep; browse the
  actual rows with `list` (`--order retrieval|recent|stale` for
  most-recalled / newest / oldest-updated).
- **Recall rows carry age** — every recalled fact has `age_days` (since its
  last update) and, past the store's `stale_after_days` threshold, `stale: true`
  (docs/staleness.md). Annotation only, never re-ranked: discount volatile
  state-asserting facts ("X holds card1", "server is DOWN") by age, but evergreen
  decisions keep their standing. Fast staleness (created yesterday, contradicted
  today) is not age's job — verify live state before acting on it.
- **Entity graph repair** — `reextract [fact_id] [--apply]` rebuilds entity links
  from fact content (dry-run by default: read `top_dropped` before applying).
  For cleaning up links written by an old over-extracting resolver; facts linked
  to namespaced (dream-share) entities are never touched (docs/reextract.md).
- If recall returns nothing relevant, answer normally. Do not loop on
  rephrasings — one retry at most.

## Skills — when a ranked skill block appears

- A ranked skill block (a trust floor at session start, plus skills for the
  current turn) is a curated shortlist: load a skill's body before following
  it — the description is a teaser, the body is authoritative.
- With `memory_skill_search` / `memory_skill_load` (OpenCode / Pi, `skillDirs`
  set): search the catalog with a short query when the block has no match,
  then load the skill by id before acting on it.
- **The catalog is populated by `skill-sync`, not by dropping files.** A
  `<skill>/SKILL.md` on disk is invisible to `memory_skill_search` until you
  run `python3 -m tiberius.cli --db <store> skill-sync --dir <dir-of-skills>`
  — idempotent, one fact per skill keyed on the frontmatter name/description/
  triggers, and bodies are read from disk at load (so editing a skill's *body*
  needs no re-sync; only add/move/rename do). Re-run it after adding a skill.
  Use `--prune` only when passing the COMPLETE list of skill dirs, or it
  removes skill facts for dirs you did not pass.
- Without those tools (e.g. Hermes): the same block is loaded with the
  harness's native skill loader (`skill_view`). In Pi with `skillDirs` set the
  catalog dirs are also indexed by the native skill system — the built-in
  skill discovery finds them alongside these tools.
- Loading a skill records usage automatically (session-end feedback) —
  often-loaded skills rise in the ranking; no manual rating needed.

## Store — durable facts only

- **Save:** who the user is, stable project facts, tool quirks, decisions,
  standing preferences — things the user would expect you to remember next
  session.
- **Skip:** session state and task progress (that is the `checkpoint`
  lane, not a fact), anything easily re-discovered (file contents,
  versions, current time), one-off instructions.
- One fact per call, present-tense declarative: `User prefers X`, never
  `I should always X` (imperatives get re-read as directives later).
- **Keep facts small and specific**: one statement per fact. A fact that
  keeps growing (project state, a running log) has outlived its shape —
  split it into several small facts and update them independently.
- **Store the claim, not the story.** Strip narrative framing ("the user
  said", "after we discussed"), meta-commentary ("this matters because",
  "so future sessions know"), and anything the fact's own words restate.
  What remains is the durable statement — and for decisions, the
  one-sentence reason that would settle a future re-litigation. Identifiers
  (names, paths, versions, values) are never summarized: verbatim, or not
  at all (see Never).
- **Search before adding.** Update a stale fact in place instead of storing
  a duplicate — `update` keeps the id, entity links, and retrieval history.
  `remove` only for facts that are wrong or obsolete. `add` reports
  `possible_duplicates` (near-identical prior facts) — if you agree one is a
  duplicate, `remove` the older. For several facts at once (a session summary,
  a set of findings) use `add_batch` (one statement per item; no per-item dup
  report — use `add` when the dup check matters). `feedback` takes `fact_ids`
  (list) to rate several in one call.
- **Checkpoint session state at compaction.** Before a long task ends or the
  context compacts, `checkpoint set` 3-8 short lines for the session (task /
  decisions / state / next). The next session `checkpoint show`s them instead
  of re-deriving state from prose. One active checkpoint per session: `set`
  replaces, `clear` deletes. Checkpoint facts are session state — `brief`
  never injects them into a pack.
- **Directory handoff — orient the next session in this directory.** A
  checkpoint is keyed on a session id that dies with the session; a `handoff`
  is keyed on the **working directory**, so the next session here finds the
  previous one's state without the old id. On OpenCode / Pi a tool-set
  checkpoint is promoted to the directory's handoff automatically at session
  end, and the handoff is **surfaced unprompted** at the top of the memory
  block — verify it still applies (it carries an age marker, no TTL) before
  acting. Set one directly with `handoff set` when there is no checkpoint;
  `handoff show` / `clear` read / delete it. Like checkpoints, handoff facts
  are session state — `brief` never injects them.
- **Episodic decisions — store the decision log.** When a decision is made
  (chose X over Y, with a reason), `add` it with category `episodic` and the
  content shape `YYYY-MM-DD: <decision> — <alternatives> — <reason>` — one
  line, tag `episodic` plus the entities involved. The date prefix is the
  first token, so date and topic search work. The timeline is
  `list --category episodic --since <date>`; `search` and `probe` reach it
  through the usual paths (docs/episodic-convention.md).
- **Supersede stale facts instead of remove+add.** When a fact is still true
  in shape but stale in value (a version, a port, a 'current' pointer),
  `supersede` the fact_id with the replacement statement: the old row is
  hidden from recall but stays readable via `show` with
  `superseded_by`/`superseded_at`, and `list --include-superseded` shows the
  history. `remove`+`add` loses the old text entirely; `update` keeps the id
  but also erases it. The replacement statement must differ from every
  existing fact.
- **Merge near-duplicate facts instead of update+remove.** When two live
  facts say overlapping things and both should stay, `merge` the from fact
  into the survivor: its content is concatenated on, trust is the max,
  entities and tags are the union, and the from row is deleted — all in one
  transaction, so no entity link is ever silently dropped (the hazard of
  `update`+`remove`). The survivor's fact_id is what comes back; `update`
  it afterwards if you want a rewritten single statement. Superseded facts
  can't participate — they are history, not live facts.
- **Run `hygiene` before cleaning up.** The health report shows the debt
  with sizes: orphan entities, near-duplicate clusters, oversized facts
  (default >200 words), low-trust facts with no feedback (default <0.45),
  and the superseded count. It is read-only — act on it with `merge` /
  `update` / `remove`; the only auto-fix is the CLI `hygiene --apply
  orphans` (entities with zero linked facts). Single-fact entities are
  young, not debt.
- **Distill a board on request.** When the user asks for a board's
  done-notes to become memory, `distill` mines them — the evidence corpus
  becomes recallable project facts. User-invoked only (no hook, no schedule);
  the user supplies the board URL + token file; `--report` prints the harvest
  metrics (`docs/distill.md`).

## Feedback — train the store

After acting on a recalled fact, rate it: `feedback helpful` if it was
accurate, `unhelpful` if it was outdated. Rate it right after acting,
before moving on — a rating deferred to "later" doesn't happen. Trust
scores are how the store self-corrects — skipping feedback is how stale
facts stay on top.

## Never

- Store secrets, tokens, or credentials as facts.
- Paraphrase exact identifiers (paths, hostnames, versions, values) —
  preserve them verbatim or the memory is worse than none.
