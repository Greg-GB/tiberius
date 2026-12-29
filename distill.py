"""Board distiller — capture pipeline phase 1 (docs/distill.md).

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
- Ephemeral filter. Done-notes carry a recognizable non-fact class: board-internal
  routing, second-person directives, meta-commentary about the note itself,
  truncated fragments (the extraction cap's mid-word cut), and the close-note
  boilerplate corpus. A candidate matching the corpus DROPS (reason
  ephemeral:<name>) — the pipeline never stores noise it can recognize. Every
  pattern is evidence-tagged (a dated real harvest sample), never preference.
  False drops are the acceptable direction: the broad-extract failure mode —
  noise is never recalled and never promoted; a lost fact stays re-quotable
  on the board.
- Near-dup detection. UNIQUE(content) is exact-only; the evidence pairs slip
  past it (strict-prefix twins from the 2026-12-26 harvest; a re-harvest with
  a trailing fragment). A candidate that is a substring of an existing fact,
  or contains one as a substring — both sides at least NEAR_DUP_MIN_CHARS —
  is counted (near_dupes) and not written.
- Import discipline. Every harvested fact lands at the recall floor
  (BOARD_TRUST = 0.3) — recallable and rateable from day one (the broad-extract
  lesson: sub-floor harvests are never recalled, never rated, never
  promoted) — with provenance origin board:<board>:<task_key>, so every row
  is auditable and supersede-able back to its source row.
- Idempotent. UNIQUE(content) dedup in add_fact: re-runs never duplicate and
  never touch an existing row's trust or feedback.
"""
from __future__ import annotations

import json
import re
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
NEAR_DUP_MIN_CHARS = 40  # substring-dedup floor: both sides must be substantial

# Ephemeral filter — the recognizable non-fact corpus in done-notes. Every
# pattern is evidence-tagged (date + the real sample), never preference:
#   2026-12-26 board harvest: 10+ near-duplicate close-note fragments removed
#     by hand 2026-12-29 — the boilerplate corpus below.
#   2026-12-29 dry-run: 5/5 kept samples were ephemeral (routing cross-reference,
#     truncated directive, meta-commentary) — address/meta/routing/truncated.
_EPHEMERAL_PATTERNS = (
    # source-side truncation: a fragment is not a fact (the [:400] cap cut is
    # checked in code, before the pattern loop).
    ("truncated", re.compile(r'(?:…|\.\.\.)\s*$')),
    ("meta", re.compile(
        r'\bthis\s+(?:is|was)\s+(?:the|my)\s+(?:row|note|digest)\b'
        r'|\bevery\s+claim\s+below\b'
        r'|\bthis\s+(?:row|note)\s+is\b'
        r'|##\s*Judgment'
        r'|\breview\s+row\s+is\s+being\s+filed\b',
        re.IGNORECASE)),
    ("address", re.compile(
        r'\byour\b'
        r'|\byou\s+(?:are|will|can|should|must)\b'
        r'|\bi\s+will\s+\w+\b',
        re.IGNORECASE)),
    ("routing", re.compile(
        r'\b(?:is|are)\s+on\s+the\s+[\w-]+\s+board\b'
        r'|\bthe\s+real\s+task\b'
        r'|\bwrong\s+board\b',
        re.IGNORECASE)),
    ("boilerplate", re.compile(
        r'\brecord[,]?\s+not\s+a\s+gate\b'
        r'|\brecord\s*[—:,-]+\s*(?:the\s+)?merged\b'
        r'|\bverdict\s+pass\b'
        r'|\bmy\s+pass\s+is\b'
        r'|\bpass\s+verdict\s+is\b'
        r'|\bis\s+(?:already\s+)?on\s+(?:record|this\s+row)\b'
        r'|\bstanding\s+bar\s+is\s+green\b'
        r'|\bno-auto\s+on\s+both\s+faces\b'
        r'|\baccepted\s+verbatim\s+by\s+the\s+engine\b'
        r'|\bclosing\s+on\s+the\s+merged\s+fact'
        r'|\bonly\s+PR\s+artifact\b'
        r'|\bwork\s+is\s+complete\s+and\s+bar-green\b'
        r'|\bmerged\s+head\s+is\s+the\s+verdict\b',
        re.IGNORECASE)),
)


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
    set. Every candidate statement is then checked twice:
      1. the dream bundle's redaction backstop (a hit DROPS — never scrubbed);
      2. the ephemeral corpus (a hit DROPS, reason ephemeral:<name>), plus the
         extraction cap's hard cut: a statement at the 400-char cap was cut
         mid-word — a fragment, never a fact.
    Kept statements carry no trust here — harvest floors them all at
    BOARD_TRUST (import discipline, docs/distill.md).

    Returns {"task_key", "kept": [(statement, category)],
             "dropped": [(statement, reason)]} — reason is
    redaction:<kind> or ephemeral:<name>.
    """
    kept: list[tuple[str, str]] = []
    dropped: list[tuple[str, str]] = []
    for statement, category, _trust in extract_statements(note.get("body") or "", broad=True):
        hits = _redaction_hits(statement)
        if hits:
            dropped.append((statement, f"redaction:{hits[0][0]}"))
            continue
        if len(statement) >= 399:  # the [:400] cap cut mid-word. rstrip can shave
            # the slice's trailing space, so a cut lands at 399-400; a legitimate
            # statement that long is the accepted loss (precision first).
            dropped.append((statement, "ephemeral:truncated"))
            continue
        name = next((n for n, p in _EPHEMERAL_PATTERNS if p.search(statement)), None)
        if name:
            dropped.append((statement, f"ephemeral:{name}"))
        else:
            kept.append((statement, category))
    return {"task_key": note.get("task_key") or "?", "kept": kept, "dropped": dropped}


def _near_dupe(store: MemoryStore, statement: str) -> bool:
    """Substring dedup in both directions, both sides substantial.

    UNIQUE(content) is exact-only; the evidence pairs slip past it: the
    2026-12-26 harvest produced strict-prefix twins of existing facts
    (473/1881, 475/1890 — a pi-broad fragment vs the clean board fact) and a
    re-harvest with a trailing fragment (830/1917). A candidate that contains
    an existing fact as a substring, or is contained in one, adds no durable
    content — count it, do not write it. Short statements (< NEAR_DUP_MIN_CHARS)
    are exempt: substring matching on short strings is all false positives.
    A legitimate extension of an old fact is the accepted loss — precision
    first; the agent updates the existing row instead.
    """
    if len(statement) < NEAR_DUP_MIN_CHARS:
        return False
    rows = store._conn.execute(  # noqa: SLF001 — same-package read-only, board_report precedent
        "SELECT content FROM facts WHERE content IS NOT NULL").fetchall()
    for r in rows:
        content = r["content"]
        if len(content) < NEAR_DUP_MIN_CHARS:
            continue
        if statement in content or content in statement:
            return True
    return False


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
    would_add/dupes/near_dupes/added, and bounded samples. samples_kept
    carries the WRITE SET (post-dedup) — what the run would store — not every
    kept statement. since: ISO/relative via _parse_since. Dry-run previews the
    write set — including duplicate detection, read-only — without writing a byte.
    """
    since_sql = _parse_since(since) if since else None
    seen: set[str] = set()  # within-run dedup: the same statement in two notes counts once
    report: dict = {
        "board": board, "dry_run": dry_run, "since": since,
        "notes_seen": len(notes), "notes_in_window": 0,
        "statements_extracted": 0, "kept": 0, "dropped": 0,
        "drop_reasons": {}, "would_add": 0, "dupes": 0, "near_dupes": 0,
        "added": 0, "samples_kept": [], "samples_dropped": [],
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
            if statement in seen or store.fact_id_for_content(statement) is not None:
                report["dupes"] += 1
                continue
            if _near_dupe(store, statement):
                report["near_dupes"] += 1
                continue
            seen.add(statement)
            report["would_add"] += 1
            if len(report["samples_kept"]) < SAMPLE_LIMIT:
                report["samples_kept"].append({"task_key": result["task_key"],
                                               "statement": statement, "category": category})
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
    the broad-extract precedent: an unmeasured harvest is noise).

    promoted = feedback pushed trust ABOVE the floor; demoted = below;
    at_floor = untouched; dead = never recalled AND never rated (the broad-extract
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