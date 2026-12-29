---
name: tiberius-dreaming
description: "Use when the user asks for memory consolidation, a dream pass, or to 'dream' — or to review what the dream queue holds. On pi, salient failures are already marked automatically at settle (dreamDb option); this skill is the dream pass that drains the queue and repairs the store."
---

# Dreaming on pi: the offline consolidation pass

Design and policy: `docs/dreaming.md` in the tiberius repo. Facts are
predictions; the recorded evidence is the ground truth that verifies them.

## Division of labor (pi)

- **Marking is automatic.** The extension's settle handler records salient
  failures (two or more tool errors in a session delta, or a new user message
  starting with a correction cue) as `dream mark` calls in the dream queue,
  when the `dreamDb` option (or `TIBERIUS_DREAM_DB`) is set. You never mark
  in-session on pi — you drain.
- **The dream pass is you.** When asked to "dream" / "consolidate memory",
  run the pass below. The opt-in nightly sweep runs this same pass
  non-interactively (`dreams/sweep-prompt-pi.md`).

## The dream pass

1. **Drain the queue**: `tiberius dream list --status pending`
   (add `--dream-db <path>` when `TIBERIUS_DREAM_DB` is not in your
   environment). Each mark has `id`, `source` (`pi`), `session_id`, `event`,
   `summary`, `evidence`, `fact_ids`. For `source=pi` marks the `evidence`
   field IS the transcript — the settle handler recorded the decisive tool
   errors or the correction message. Trust it; if it references a commit,
   branch, or file, verify via git/filesystem.
2. **Verify, then repair.** Read the referenced facts (`memory_show`), then
   repair through the normal surface: `memory_update` / `memory_supersede`
   to correct, `memory_merge` to dedup, `memory_feedback` to rate (a mark
   that vindicates a fact is `helpful`; one that refutes it is `unhelpful`).
   Record a lasting lesson as an episodic fact (`memory_add`, shape
   `YYYY-MM-DD: <what was learned>`).
3. **Close each mark**: `tiberius dream done <id>` — including report-only
   ones, so nothing is re-attempted.
4. **Targeting** (same pass): `tiberius dream target` — one bundle (`drift`
   unbacked claims, `hygiene` low-trust/near-dupes, `contradict` pairs,
   `stats`). Fix only what has hard evidence; the rest is report-only.
   "No plan facts" for a project is a valid N/A.
5. **Retention**: `tiberius dream prune --days 14` (dream marks). Same
   pass, fact retirement (owner-approved 2026-12-29): retire facts with
   category checkpoint/handoff, retrieval_count 0, and created more than
   14 days ago. Checkpoints with retrieval history stay — a stricter
   rule needs owner approval. Report retire counts in the report.

## Policy (from the spike of record)

- Apply repairs only with transcript/hard evidence; when unsure, report-only.
- Keep writes minimal — the size template is three small evidence-backed
  writes (doc, "Spike" section).
- Never duplicate a fact that already lives in a skill or another fact.
- Never write self-logging (logs of the dream itself) into the store.

## Output

A short report: events processed, each fact changed (id + what + why),
findings — or one line "nothing to dream" if the queue is empty and the
targeting pass found nothing worth fixing.
