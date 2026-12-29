# The board distiller — capture pipeline phase 1

`distill` mines a board's done-notes into the memory store: the corpus of
evidence notes (a single busy board alone carries hundreds of done rows) becomes
recallable project facts instead of prose nobody re-reads. On review-gated
boards the approving reviewer's note IS the done note, so one feed carries both
the done-notes and the review decisions the pipeline was scoped for.

Design reference: the ecosystem value report §4 ("the capture pipeline").
Precedent to respect: broad-extract was retired — 71 harvested facts,
0 promotions in 7 days. An unmeasured harvest is noise; this pipeline ships
its measurement surface on day one (below).

## The laws

Every law is shipped machinery — the distiller adds a source, not a new risk
class:

- **User-invoked only.** No hook, no schedule, no phone-home. The fetch is a
  read-only GET of the board's public notes face (`GET
  /api/v1/boards/{key}/notes` — a page of engine-authored notes; that face has
  no write routes at all). Transport-only, the same law as
  [dream-share](dream-share.md): it survives any board upgrade.
- **Precision-first.** Extraction reuses `store.extract_statements` — the
  v0.8.0 pattern set (narrow decision patterns anywhere in a line; broad
  sentence-anchored declaratives, [docs/auto-extract.md](auto-extract.md)). A
  candidate that matches no pattern is simply not extracted — the pipeline
  does not invent facts.
- **Hygiene backstop.** Every candidate statement is checked against the dream
  bundle's redaction patterns (`dream._redaction_hits`: home/root/Users paths,
  system-directory paths, token shapes, email shapes) before it can be
  written. A hit DROPS the statement — never scrubs it (scrubbing is how
  secrets leak in fragments). Infrastructure paths (the project's own work
  directories) deliberately pass; personal paths, tokens, and emails do not.
- **Ephemeral filter.** Done-notes carry a recognizable non-fact class:
  board-internal routing ("the real task is on the X board"), second-person
  directives ("your action is unchanged"), meta-commentary about the note
  itself ("this is the row the owner asked for"), truncated fragments (the
  extraction cap's mid-word cut and the note's own ellipsis), and the
  close-note boilerplate corpus ("the row is a record, not a gate" and
  friends). A candidate matching the corpus DROPS (reason
  `ephemeral:<name>`) — the pipeline never stores noise it can recognize.
  Every pattern is evidence-tagged (a dated real harvest sample), never
  preference. False drops are the acceptable direction: the broad-extract
  failure mode — noise is never recalled and never promoted; a lost fact stays
  re-quotable on the board.
- **Near-dup detection.** `UNIQUE(content)` is exact-only; the evidence pairs
  slip past it (the 2026-12-26 harvest's strict-prefix twins; a re-harvest
  with a trailing fragment). A candidate that is a substring of an existing
  fact, or contains one as a substring — both sides at least
  `NEAR_DUP_MIN_CHARS` — is counted (`near_dupes`) and not written. A
  legitimate extension of an old fact is the accepted loss: precision first;
  the agent updates the existing row instead.
- **Import discipline.** Every harvested fact lands at the recall floor
  (`BOARD_TRUST = 0.3`): recallable and rateable from day one — the broad-extract
  lesson is that sub-floor harvests are never recalled, never rated, never
  promoted. The source can never inflate trust: feedback is the only promotion
  path. No promotion cap (unlike broad auto-extract's 0.6): done-notes are
  curated evidence written against a bar, not conversational declaratives.
- **Provenance.** Every row carries `origin = board:<board>:<task_key>` —
  auditable and supersede-able back to its source row
  ([docs/provenance.md](provenance.md)).
- **Idempotent.** `UNIQUE(content)` dedup in `add_fact` plus the near-dup
  substring check: re-runs never duplicate, and never touch an existing
  row's trust or feedback (the dream-share consistency law). `--dry-run`
  previews the write set — including duplicate detection, read-only —
  without writing a byte.

## Usage

```bash
python3 -m tiberius.cli --db PATH distill --board KEY [--since W] [--dry-run] \
    --board-url URL --token-file FILE
python3 -m tiberius.cli --db PATH distill --report [--board KEY]
```

- `--board KEY` — the board key to mine (required unless `--report`).
- `--since W` — only notes created at or after W: ISO
  (`YYYY-MM-DD[ HH:MM:SS] UTC`) or relative (`30m/2h/7d/2w`). Default: all
  notes (dedup makes re-runs safe).
- `--dry-run` — preview: the report's `samples_kept` show the WRITE SET
  (post-dedup — what the run would store), `samples_dropped` show drops with
  reasons (`redaction:<kind>` / `ephemeral:<name>`); nothing is written.
  The report also carries `dupes` and `near_dupes` counts.
- `--report [--board KEY]` — print the measurement surface; no fetch.
- `--board-url URL` / `--token-file FILE` — the fetch credentials; the flags
  override the env `TIBERIUS_BOARD_URL` / `TIBERIUS_BOARD_TOKEN_FILE`. The
  token file is read at runtime and never stored, logged, or committed. No
  host path or token is baked into the code or the docs.

Example (placeholders — point at your own board):

```bash
export TIBERIUS_BOARD_URL='http://<board-host>:<port>'
export TIBERIUS_BOARD_TOKEN_FILE='<path-to-read-only-token>'
python3 -m tiberius.cli distill --board myboard --since 30d --dry-run   # preview
python3 -m tiberius.cli distill --board myboard                          # harvest
python3 -m tiberius.cli distill --report                                  # measure
```

## The measurement surface

- `stats` carries a `board` key from day one: `{total, sub_floor, promoted}`
  over `origin LIKE 'board:%'` rows (zero-shaped when the store has none) —
  the same shape the broad auto-extract population reports.
- `distill --report` is the keep/retire surface: per board — harvest counts by
  week, plus recalled / rated / promoted / demoted / at_floor / dead counts.
  `dead` = never recalled AND never rated: the broad-extract failure mode, counted.

## The keep/retire protocol

First harvest: 2026-12-26. First measurement week closes
2027-01-02. Decision rule (measurement-driven, the broad-extract precedent):

- promoted > 0 OR dead < total after the week → KEEP; re-measure weekly.
- promoted == 0 AND dead == total after the week → RETIRE: record the numbers
  on the board row. The harvested rows stay recallable and rateable (they are
  at the floor, not below it), so they can still earn their place by feedback
  alone — retirement stops the harvest, not the rows.

## Tests

`tests/test_tiberius_distill.py` — extraction precision, the ephemeral corpus
filter, the near-dup check (both directions + the short-statement exemption),
the hygiene backstop, floor trust + provenance, idempotent re-runs, the window
filter, the report surface (samples = write set), the fetcher's wire shape
(stubbed opener — no network calls in tests), and CLI dispatch. Fixture law:
the hygiene fixture carries redaction shapes the GENERIC leak set does not
match (the dream-share `REDACTION-FIXTURE` token shape), and the synthetic
board keys use the `TST-` prefix, which the internal-reference scan's
ticket-key pattern does not match, so the test file never trips leak-scan.