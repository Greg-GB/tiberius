# The board distiller — capture pipeline phase 1

`distill` mines a board's done-notes into the memory store: the corpus of
evidence notes (the liaisely board alone carries hundreds of done rows) becomes
recallable project facts instead of prose nobody re-reads. On review-gated
boards the approving reviewer's note IS the done note, so one feed carries both
the done-notes and the review decisions the pipeline was scoped for.

Design reference: the ecosystem value report §4 ("the capture pipeline").
Precedent to respect: LIA-945 retired broad-extract — 71 harvested facts,
0 promotions in 7 days. An unmeasured harvest is noise; this pipeline ships
its measurement surface on day one (below).

## The laws

Every law is shipped machinery — the distiller adds a source, not a new risk
class:

- **User-invoked only.** No hook, no schedule, no phone-home. The fetch is a
  read-only GET of the board's public notes face (`GET
  /api/v1/boards/{key}/notes` — a page of engine-authored notes; that face has
  no write routes at all). Transport-only, the same law as
  [dream-share](dream-share.md): it survives any Liaisely upgrade.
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
- **Import discipline.** Every harvested fact lands at the recall floor
  (`BOARD_TRUST = 0.3`): recallable and rateable from day one — the LIA-945
  lesson is that sub-floor harvests are never recalled, never rated, never
  promoted. The source can never inflate trust: feedback is the only promotion
  path. No promotion cap (unlike broad auto-extract's 0.6): done-notes are
  curated evidence written against a bar, not conversational declaratives.
- **Provenance.** Every row carries `origin = board:<board>:<task_key>` —
  auditable and supersede-able back to its source row
  ([docs/provenance.md](provenance.md)).
- **Idempotent.** `UNIQUE(content)` dedup in `add_fact`: re-runs never
  duplicate, and never touch an existing row's trust or feedback (the
  dream-share consistency law). `--dry-run` previews the write set —
  including duplicate detection, read-only — without writing a byte.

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
- `--dry-run` — preview: the report's samples show kept vs dropped statements
  with drop reasons; nothing is written.
- `--report [--board KEY]` — print the measurement surface; no fetch.
- `--board-url URL` / `--token-file FILE` — the fetch credentials; the flags
  override the env `TIBERIUS_BOARD_URL` / `TIBERIUS_BOARD_TOKEN_FILE`. The
  token file is read at runtime and never stored, logged, or committed. No
  host path or token is baked into the code or the docs.

Example (placeholders — point at your own board):

```bash
export TIBERIUS_BOARD_URL='http://<board-host>:<port>'
export TIBERIUS_BOARD_TOKEN_FILE='<path-to-read-only-token>'
python3 -m tiberius.cli distill --board liaisely --since 30d --dry-run   # preview
python3 -m tiberius.cli distill --board liaisely                          # harvest
python3 -m tiberius.cli distill --report                                  # measure
```

## The measurement surface

- `stats` carries a `board` key from day one: `{total, sub_floor, promoted}`
  over `origin LIKE 'board:%'` rows (zero-shaped when the store has none) —
  the same shape the broad auto-extract population reports.
- `distill --report` is the keep/retire surface: per board — harvest counts by
  week, plus recalled / rated / promoted / demoted / at_floor / dead counts.
  `dead` = never recalled AND never rated: the LIA-945 failure mode, counted.

## The keep/retire protocol

First harvest: 2026-12-26 (liaisely board). First measurement week closes
2027-01-02. Decision rule (measurement-driven, the LIA-945 precedent):

- promoted > 0 OR dead < total after the week → KEEP; re-measure weekly.
- promoted == 0 AND dead == total after the week → RETIRE: record the numbers
  on the board row. The harvested rows stay recallable and rateable (they are
  at the floor, not below it), so they can still earn their place by feedback
  alone — retirement stops the harvest, not the rows.

## Tests

`tests/test_tiberius_distill.py` — extraction precision, the hygiene backstop,
floor trust + provenance, idempotent re-runs, the window filter, the report
surface, the fetcher's wire shape (stubbed opener — no network calls in
tests), and CLI dispatch. Fixture law: the hygiene fixture carries redaction
shapes the GENERIC leak set does not match (the dream-share `REDACTION-FIXTURE`
token shape), so the test file never trips leak-scan.