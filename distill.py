"""Board distiller — capture pipeline phase 1 (docs/distill.md, LIA-1343).

Mines a board's done-notes into the memory store. On review-gated boards the
approving reviewer's note IS the done note (the board's notes face carries
both), so one read-only feed covers the "done-notes + review decisions" scope.

The laws — every one shipped machinery, no new risk class (docs/distill.md):

- User-invoked only. No hook, no schedule, no phone-home: the fetch is a
  read-only GET of the board's public notes face (a page of engine-authored
  notes; that face has no write routes at all), the same law as dream-share
  (transport-only, survives any Liaisely upgrade).
- Precision-first. Extraction reuses store.extract_statements — the shipped
  pattern set (narrow decision patterns anywhere in a line; broad
  sentence-anchored declaratives). A candidate that matches no pattern is
  simply not extracted — the pipeline does not invent facts.
- Hygiene backstop. Every candidate statement is checked against the dream
  bundle's redaction patterns before it can be written: a statement carrying
  a path, token, or email shape is DROPPED, never scrubbed (scrubbing is how
  secrets leak in fragments).
- Import discipline. Every harvested fact lands at the recall floor
  (BOARD_TRUST = 0.3) — recallable and rateable from day one (the LIA-945
  lesson: sub-floor harvests are never recalled, never rated, never
  promoted) — with provenance origin board:<board>:<task_key>, so every row
  is auditable and supersede-able back to its source row.
- Idempotent. UNIQUE(content) dedup in add_fact: re-runs never duplicate and
  never touch an existing row's trust or feedback.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .dream import _redaction_hits
from .store import MemoryStore, _parse_since, extract_statements

BOARD_TRUST = 0.3  # the recall floor: harvested facts are recallable + rateable from day one
NOTES_PAGE_LIMIT = 200  # notes per page on the board's notes face
NOTES_MAX_PAGES = 50  # backstop: 10k notes per run — window with --since for less
SAMPLE_LIMIT = 5  # kept/dropped samples carried in the run report (bounded output)


def harvest_origin(board: str, task_key: str) -> str:
    """Provenance origin for a harvested fact: board:<board>:<task_key>
    (docs/provenance.md) — the audit trail back to the source row."""
    return f"board:{board}:{task_key}"


def fetch_board_notes(board: str, *, base_url: str, token: str,
                      limit: int = NOTES_PAGE_LIMIT, max_pages: int = NOTES_MAX_PAGES) -> list[dict]:
    """The board's notes face, page by page in creation order (oldest first).

    The ONLY network function in this module — user-invoked (a distill verb
    run), never automatic, never called with a live socket from tests (the
    test suite exercises the pipeline over fixture note dicts and proves the
    wire shape with a stubbed opener). Read-only: GET /api/v1/boards/{key}/
    notes is a page of engine-authored done-notes; the face has no write
    routes. Raises ValueError (the CLI's JSON-error contract) on any
    transport or HTTP failure — a broken feed never half-harvests silently.
    """
    notes: list[dict] = []
    base = base_url.rstrip("/")
    cursor: str | None = None
    for _ in range(max_pages):
        url = f"{base}/api/v1/boards/{urllib.parse.quote(board, safe='')}/notes?limit={limit}"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor, safe="")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                page = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise ValueError(f"board notes fetch failed: HTTP {exc.code} for board {board!r} at {base!r}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ValueError(f"board notes fetch failed for board {board!r} at {base!r}: {exc}") from exc
        notes.extend(page.get("items") or [])
        cursor = page.get("next_cursor")
        if not cursor:
            break
    return notes


def distill_note(note: dict) -> dict:
    """Pure: one note dict -> harvest preview, no store involved.

    Extraction is extract_statements(body, broad=True) — the shipped pattern
    set. Every candidate statement is then hygiene-checked against the dream
    bundle's redaction backstop: a hit DROPS the statement (never scrubbed).
    Kept statements carry no trust here — harvest floors them all at
    BOARD_TRUST (import discipline, docs/distill.md).

    Returns {"task_key", "kept": [(statement, category)],
             "dropped": [(statement, reason)]} — reason is redaction:<kind>.
    """
    kept: list[tuple[str, str]] = []
    dropped: list[tuple[str, str]] = []
    for statement, category, _trust in extract_statements(note.get("body") or "", broad=True):
        hits = _redaction_hits(statement)
        if hits:
            dropped.append((statement, f"redaction:{hits[0][0]}"))
        else:
            kept.append((statement, category))
    return {"task_key": note.get("task_key") or "?", "kept": kept, "dropped": dropped}


def _note_in_window(note: dict, since_sql: str | None) -> bool:
    """created_at within the --since window. Compared in the same
    'YYYY-MM-DD HH:MM:SS' UTC string format _parse_since produces
    (lexicographic = chronological). An unparseable timestamp is treated as
    OUTSIDE the window — precision-first."""
    if not since_sql:
        return True
    try:
        dt = datetime.fromisoformat((note.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") >= since_sql


def harvest(notes: list[dict], store: MemoryStore, board: str, *,
            since: str | None = None, dry_run: bool = False) -> dict:
    """Run the pipeline over note dicts (fetch_board_notes output or fixtures).

    Pure w.r.t. the network. Writes only through store.add_fact — UNIQUE
    dedup means re-runs never duplicate and never touch an existing row's
    trust/feedback (the dream-share consistency law). since: ISO/relative via
    _parse_since. Dry-run previews the write set — including duplicate
    detection, read-only — without writing a byte.

    The report is the measurement surface (docs/distill.md): notes_seen,
    notes_in_window, statements_extracted (kept + dropped), drop_reasons,
    would_add/dupes (the re-run no-op proof), added, and bounded samples.
    """
    since_sql = _parse_since(since) if since else None
    seen: set[str] = set()  # within-run dedup: the same statement in two notes counts once
    report: dict = {
        "board": board, "dry_run": dry_run, "since": since,
        "notes_seen": len(notes), "notes_in_window": 0,
        "statements_extracted": 0, "kept": 0, "dropped": 0,
        "drop_reasons": {}, "would_add": 0, "dupes": 0, "added": 0,
        "samples_kept": [], "samples_dropped": [],
    }
    for note in notes:
        if not _note_in_window(note, since_sql):
            continue
        report["notes_in_window"] += 1
        result = distill_note(note)
        origin = harvest_origin(board, result["task_key"])
        for statement, category in result["kept"]:
            report["statements_extracted"] += 1
            report["kept"] += 1
            if len(report["samples_kept"]) < SAMPLE_LIMIT:
                report["samples_kept"].append({"task_key": result["task_key"],
                                               "statement": statement, "category": category})
            if statement in seen or store.fact_id_for_content(statement) is not None:
                report["dupes"] += 1
                continue
            seen.add(statement)
            report["would_add"] += 1
            if not dry_run:
                store.add_fact(statement, category=category, origin=origin, trust=BOARD_TRUST)
                report["added"] += 1
        for statement, reason in result["dropped"]:
            report["statements_extracted"] += 1
            report["dropped"] += 1
            report["drop_reasons"][reason] = report["drop_reasons"].get(reason, 0) + 1
            if len(report["samples_dropped"]) < SAMPLE_LIMIT:
                report["samples_dropped"].append({"task_key": result["task_key"],
                                                  "statement": statement, "reason": reason})
    return report


def board_report(store: MemoryStore) -> dict:
    """The keep/retire measurement surface over harvested facts (origin
    board:<board>:<task_key>): harvest counts by week + recall/feedback
    status — the numbers the keep/retire decision is made on (docs/distill.md,
    LIA-945 precedent: an unmeasured harvest is noise).

    promoted = feedback pushed trust ABOVE the floor; demoted = below;
    at_floor = untouched; dead = never recalled AND never rated (the LIA-945
    failure mode, counted). Rated counts helpful ratings and any trust move
    (unhelpful feedback moves trust down without a counter column).

    Read-only SQL over the documented origin convention — the same convention
    stats() reads for the broad/auto-extract population.
    """
    rows = store._conn.execute(  # noqa: SLF001 — same-package read-only over the documented convention
        "SELECT origin, trust_score, retrieval_count, helpful_count, created_at "
        "FROM facts WHERE origin LIKE 'board:%'").fetchall()
    boards: dict[str, dict] = {}
    for r in rows:
        parts = (r["origin"] or "").split(":")
        board = parts[1] if len(parts) >= 3 and parts[0] == "board" else "?"
        b = boards.setdefault(board, {
            "total": 0, "by_week_harvest": {}, "recalled": 0, "rated": 0,
            "promoted": 0, "demoted": 0, "at_floor": 0, "dead": 0})
        b["total"] += 1
        try:
            iso = datetime.strptime(r["created_at"], "%Y-%m-%d %H:%M:%S").isocalendar()
            week = f"{iso[0]}-W{iso[1]:02d}"
        except (ValueError, TypeError):
            week = "?"
        b["by_week_harvest"][week] = b["by_week_harvest"].get(week, 0) + 1
        recalled = (r["retrieval_count"] or 0) > 0
        rated = (r["helpful_count"] or 0) > 0 or abs((r["trust_score"] or 0.0) - BOARD_TRUST) > 1e-9
        if recalled:
            b["recalled"] += 1
        if rated:
            b["rated"] += 1
        if (r["trust_score"] or 0.0) > BOARD_TRUST:
            b["promoted"] += 1
        elif (r["trust_score"] or 0.0) < BOARD_TRUST:
            b["demoted"] += 1
        else:
            b["at_floor"] += 1
        if not recalled and not rated:
            b["dead"] += 1
    return {"boards": boards, "trust_floor": BOARD_TRUST,
            "total": sum(b["total"] for b in boards.values())}