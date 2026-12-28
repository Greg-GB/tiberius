# Security policy

Tiberius is a local memory engine: it stores, retrieves, and ranks your own
memory content in a local SQLite file. The engine and the recall path make
no network calls — by design. The only network surfaces tiberius ships are
the two user-invoked capture commands, and both are caller-directed:

- `distill` — a read-only GET of a board's notes at a URL you pass, with a
  token you supply ([docs/distill.md](docs/distill.md)).
- `flywheel` — a read-only GET of the Cursus journal at the base URL you
  configure (`$CURSUS_BASE_URL`); the `--journal-db` local path uses no
  network ([docs/flywheel.md](docs/flywheel.md)).

No telemetry, no update checks, no other egress paths.

## Scope

Reportable issues, in priority order:

1. **Data leaving the machine** — any code path that sends fact content,
   entities, or DB paths to an external endpoint. (The `distill`/`flywheel`
   fetches themselves are by design — caller-supplied URLs, read-only, no
   telemetry; vulnerabilities *in* those paths, e.g. response handling that
   writes unsafe content into the store, are in scope.)
2. **Extraction injection** — fact or transcript content that, via the
   regex-based `extract_statements()` / entity extraction, causes writes
   beyond what the content says (e.g. crafted strings creating runaway
   entities).
3. **Path handling** — CLI `--db` or config paths that write outside the
   intended location.

## How to report

Use GitHub's private vulnerability reporting — open
<https://github.com/Greg-GB/tiberius/security/advisories/new> (or the
Security tab → "Report a vulnerability"). Do not file a public issue for a
vulnerability. The project is small and solo-maintained: expect a fast
triage, not a 90-day SLA.

## Out of scope

- The agent frameworks that use Tiberius (Hermes, OpenCode) — report to
  their projects.
- Local file permissions on the DB file — it holds whatever memory the
  agent stored; treat the containing directory like any other
  sensitive-data store.
