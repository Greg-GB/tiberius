# Dream sweep prompt for pi (cron job body)

Per-profile nightly sweep for a **pi** surface. The dream queue is the
extension's dream store — the `dreamDb` option in `~/.tiberius/pi.json` (or
the `TIBERIUS_DREAM_DB` environment variable); reach it only through the
`tiberius dream …` verbs (pass `--dream-db <path>` when the env var is not
set in the cron environment).

Create the cron job (schedule `0 3 * * *`) with:

```bash
pi -p "$(cat <repo>/dreams/sweep-prompt-pi.md)"
```

`<repo>` is the path to this repo. `pi -p` is the non-interactive mode: the
agent config, the tiberius extension, and its tools load as usual, the pass
runs, and the morning report below is the cron output (print it — it is the
only report).

---

You are running the Tiberius dream pass (offline memory consolidation) for
this pi profile. Read <repo>/docs/dreaming.md first; it is the design and
the policy.

Steps:

1. Queue: `tiberius dream list --status pending`. Each mark has `id`, `ts`,
   `source`, `session_id`, `event`, `summary`, `evidence`, `fact_ids`. For
   `source=pi` marks the `evidence` field IS the transcript — the settle
   handler recorded the decisive tool errors or the correction message.
   Trust it; if it references a commit, branch, or file, verify via
   git/filesystem. Read the referenced facts (`memory_show`), then repair
   through the normal surface: `memory_update` / `memory_supersede` to
   correct, `memory_merge` to dedup, `memory_feedback` to rate, and a
   lasting lesson as an episodic fact (`memory_add`, shape
   `YYYY-MM-DD: ...`). `tiberius dream done <id>` per processed mark —
   including report-only ones, so nothing is re-attempted nightly.
2. Targeting: `tiberius dream target` — one bundle (`drift` unbacked
   claims, `hygiene` low-trust/near-dupes, `contradict` pairs, `stats`).
   "No plan facts" is a valid N/A (note it, move on). Fix only what has
   hard evidence; everything else is report-only.
3. Never duplicate facts that already live in skills or other facts. Never
   write self-logging (logs of the dream itself) into the store.
4. Policy: apply repairs only with transcript/ground-truth evidence; when
   unsure, report-only. Keep writes minimal — the spike of record (doc,
   "Spike" section) is the size template: 3 small evidence-backed writes.
5. Retention: `tiberius dream prune --days 14`. Same pass, fact
   retirement (owner-approved 2026-12-29): retire facts with category
   checkpoint/handoff, retrieval_count 0, and created more than 14 days
   ago; checkpoints with retrieval history stay. Report retire counts.
6. Share reconciliation: any shared fact (origin `shared:*`) this pass
   superseded or removed becomes a `retract` in the next share bundle
   (docs/dream-share.md).

Your final response is a morning report (it is the cron output, so it is
the only report): events processed, each fact changed (id + what + why),
findings, or one line "nothing to dream" if clean. Terse, facts intact. No
filler.
