"""flywheel.py — the learning flywheel pass: recurring journal failures become rules and evals.

Reads a cursus journal window (through the journal API or a SQLite journal file),
extracts failure modes occurring 2+ times, and emits per mode:

  (a) a candidate Tiberius rule — one present-tense statement with its applicability condition;
  (b) an eval case in the standing case format (names its source, ships before the fix,
      carries controls, runs several samples, fails at >= half, compares against a same-model
      baseline, grader is plain logic);
  (c) holdout cases — same shape, excluded from promotion, kept to check the rule generalizes.

Promotions are emitted as board row specs linking the evidence (journal row ids, rule text,
eval case); filing them is the agent's job — the pass never writes to the board. Reports are
change-visible: a candidate rule resembling an existing fact shows before/after, not just the
addition. A pass with nothing to say says so honestly (zero findings).

The pass is strictly read-only: it never mutates the journal, the store, or the board.

CLI:
    python3 -m tiberius.flywheel --days 7
    python3 -m tiberius.flywheel --journal-db /path/to/memory.db --out ./reports
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# The journal API base URL is deployment-specific: it comes from $CURSUS_BASE_URL
# (or --api), with no hardcoded default. Report output defaults to this repo's
# flywheel-reports/ (gitignored); override with --out or $FLYWHEEL_OUT.
DEFAULT_OUT = Path(__file__).resolve().parent / "flywheel-reports"
MIN_OCCURRENCES = 2
MAX_PROMOTIONS = 10
PAGE_SIZE = 500

# Journal columns the pass reads (same names in the API JSON and the calls table).
_COLUMNS = [
    "id", "ts_ms", "status", "model", "agent_id", "session_id", "task_id",
    "backend", "fallback_routed", "guardrail_hits", "latency_ms",
    "prompt_tokens", "completion_tokens",
]

# Statuses that are failure modes on their own (not prefixed classes).
_PLAIN_FAILURES = {"no_route", "backend_disabled", "rate_limited", "client_disconnect"}


@dataclass
class Mode:
    """One recurring failure mode: a (class, model, agent) bucket with its evidence."""

    mode_class: str                      # e.g. "error:upstream_unavailable", "fallback_routed"
    model: str
    agent_id: str
    count_total: int = 0                 # true occurrence count (evidence rows may be capped)
    rows: list[dict] = field(default_factory=list)   # evidence rows (capped)

    @property
    def count(self) -> int:
        return self.count_total or len(self.rows)

    @property
    def key(self) -> tuple:
        return (self.mode_class, self.model, self.agent_id)

    def stats(self) -> dict:
        lat = [r.get("latency_ms") or 0 for r in self.rows]
        pt = [r.get("prompt_tokens") or 0 for r in self.rows]
        ct = [r.get("completion_tokens") or 0 for r in self.rows]
        return {
            "count": self.count,
            "statuses": sorted({r.get("status") or "" for r in self.rows}),
            "latency_ms_max": max(lat) if lat else 0,
            "prompt_tokens_max": max(pt) if pt else 0,
            "completion_tokens_total": sum(ct),
            "first_ts_ms": min((r.get("ts_ms") or 0) for r in self.rows) if self.rows else 0,
            "last_ts_ms": max((r.get("ts_ms") or 0) for r in self.rows) if self.rows else 0,
        }


# --------------------------------------------------------------------------
# Input: journal window (API or SQLite file)
# --------------------------------------------------------------------------

def _api_journal(base_url: str, token: str, cutoff_ms: int) -> list[dict]:
    """Page through /v1/journal until empty or fully outside the window."""
    rows: list[dict] = []
    offset = 0
    url_base = base_url.rstrip("/")
    if not url_base.endswith("/v1"):
        url_base += "/v1"
    while True:
        q = urllib.parse.urlencode({"limit": PAGE_SIZE, "offset": offset})
        req = urllib.request.Request(f"{url_base}/journal?{q}")
        req.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=30) as resp:
            page = json.loads(resp.read().decode()).get("calls", [])
        if not page:
            break
        rows.extend(page)
        oldest = min((r.get("ts_ms") or 0) for r in page)
        offset += len(page)
        if oldest < cutoff_ms:
            # Pages come newest-first; once a page reaches past the cutoff, stop.
            break
    return [r for r in rows if (r.get("ts_ms") or 0) >= cutoff_ms]


def _db_journal(db_path: str, cutoff_ms: int) -> list[dict]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cols = ", ".join(_COLUMNS)
    rows = [dict(r) for r in con.execute(
        f"SELECT {cols} FROM calls WHERE ts_ms >= ? ORDER BY ts_ms DESC", (cutoff_ms,))]
    con.close()
    return rows


def fetch_journal(*, days: int, api_url: str | None = None, token: str | None = None,
                  journal_db: str | None = None) -> list[dict]:
    """Read the trailing journal window. Exactly one of journal_db / (api_url+token)."""
    cutoff_ms = int((time.time() - days * 86400) * 1000)
    if journal_db:
        return _db_journal(journal_db, cutoff_ms)
    base = api_url or os.environ.get("CURSUS_BASE_URL", "")
    tok = token or os.environ.get("CURSUS_API_KEY", "")
    if not (base and tok):
        raise SystemExit("no journal access: pass --journal-db, or set CURSUS_BASE_URL and CURSUS_API_KEY")
    return _api_journal(base, tok, cutoff_ms)


# --------------------------------------------------------------------------
# Failure-mode extraction
# --------------------------------------------------------------------------

def _mode_class_of(row: dict) -> list[str]:
    """The failure-mode classes a single journal row contributes to (possibly several).

    Guardrail hits are deliberately NOT a failure mode: a guardrail firing on a
    successful call is the policy working, not the path degrading. Promoting it
    would teach the wrong lesson. (Guardrail stats stay visible in the journal.)
    """
    classes: list[str] = []
    status = (row.get("status") or "").strip()
    if status.startswith("error"):
        classes.append(status)
    elif status.startswith("blocked"):
        classes.append(status)
    elif status in _PLAIN_FAILURES:
        classes.append(status)
    if row.get("fallback_routed"):
        classes.append("fallback_routed")
    return classes


def extract_failure_modes(rows: list[dict], min_occurrences: int = MIN_OCCURRENCES,
                          max_evidence: int = 20) -> list[Mode]:
    """Bucket rows by (mode class, model, agent); keep buckets with 2+ occurrences.

    Evidence rows are capped at `max_evidence` per bucket, but the occurrence count
    is always the true count — a mode seen 500 times still reports 500.
    """
    counts: dict[tuple, int] = {}
    evidences: dict[tuple, list[dict]] = {}
    for row in rows:
        for cls in _mode_class_of(row):
            key = (cls, row.get("model") or "?", row.get("agent_id") or "?")
            counts[key] = counts.get(key, 0) + 1
            ev = evidences.setdefault(key, [])
            if len(ev) < max_evidence:
                ev.append(row)
    modes = []
    for key, n in counts.items():
        if n < min_occurrences:
            continue
        modes.append(Mode(mode_class=key[0], model=key[1], agent_id=key[2],
                          count_total=n, rows=evidences[key]))
    modes.sort(key=lambda m: -m.count_total)
    return modes


# --------------------------------------------------------------------------
# Outputs: candidate rule, eval case, holdout, promotion row
# --------------------------------------------------------------------------

def _case_id(mode: Mode, kind: str) -> str:
    h = hashlib.sha256(f"{mode.key}|{kind}".encode()).hexdigest()[:10]
    return f"fw-{h}-{kind}"


def build_rule(mode: Mode, window_days: int) -> dict:
    """Candidate Tiberius rule: one present-tense statement + applicability condition."""
    stats = mode.stats()
    n = mode.count
    condition = (f"calls to model '{mode.model}' from agent '{mode.agent_id}'")
    statement = (
        f"When {condition}, the failure mode '{mode.mode_class}' occurs "
        f"({n} times in the trailing {window_days}-day window; statuses: "
        f"{', '.join(stats['statuses'])}). Candidate rule: treat this path as "
        f"degraded — verify with the linked eval case before relying on it."
    )
    return {
        "kind": "candidate_rule",
        "status": "needs_review",  # never auto-promoted: a human/agent files it
        "statement": statement,
        "applicability": condition,
        "suggested_tags": f"flywheel,{mode.mode_class.replace(':', '-')},cursus",
    }


def build_eval_case(mode: Mode, window_start_ms: int, window_end_ms: int,
                    kind: str = "promote") -> dict:
    """Eval case in the standing format. `kind` is 'promote' or 'holdout'."""
    stats = mode.stats()
    return {
        "case_id": _case_id(mode, kind),
        "kind": kind,
        "source": {
            "journal_rows": [r.get("id") for r in mode.rows if r.get("id") is not None],
            "window_start_ms": window_start_ms,
            "window_end_ms": window_end_ms,
            "note": "reproduces a real observed failure mode from the cursus journal",
        },
        "mode": mode.mode_class,
        "reproduction": {
            "model": mode.model,
            "agent_id": mode.agent_id,
            "request_shape": "a request that exercises the failing path "
                             "(same model/agent/status class as the source rows)",
        },
        "expected": "the rule-appropriate behavior holds: the degraded path is handled, "
                    "not silently trusted; compare against a baseline run on the same model, "
                    "not an absolute score",
        "controls": "an ordinary-work case on the same model must be unaffected "
                    "(catches overcorrecting fixes)",
        "samples": 5,
        "fail_threshold": 0.5,  # a case fails when half or more of its samples fail
        "grader": "plain logic, unit-testable in CI; when a human grades, hide which output is new",
        "record_run_cost": True,
        "import_code_under_test_from_source": True,  # never copy prompts/tool descriptions in
        "observed_cost": {  # what the failure cost in the journal window
            "latency_ms_max": stats["latency_ms_max"],
            "completion_tokens_total": stats["completion_tokens_total"],
        },
    }


def build_holdout_manifest(modes: list[Mode], window_start_ms: int,
                           window_end_ms: int) -> list[dict]:
    """Holdout cases: same shape as the promotion cases, excluded from promotion."""
    out = []
    for m in modes:
        # A holdout per mode: different sample count threshold semantics stay the same,
        # but these cases are NEVER used to accept the rule — only to check it generalizes.
        out.append(build_eval_case(m, window_start_ms, window_end_ms, kind="holdout"))
    return out


def build_promotion_row(mode: Mode, rule: dict, eval_case: dict) -> dict:
    """Board row spec for the promotion (the agent files it; the pass never touches the board)."""
    n = mode.count
    return {
        "title": f"Flywheel: review candidate rule for '{mode.mode_class}' "
                 f"({mode.model} / {mode.agent_id})",
        "description": (
            f"{rule['statement']}\n\n"
            f"Evidence: journal rows {eval_case['source']['journal_rows']} "
            f"(window {eval_case['source']['window_start_ms']}–{eval_case['source']['window_end_ms']}), "
            f"{n} occurrences.\n"
            f"Eval case: {eval_case['case_id']} (promotion case; holdout cases are in the "
            f"flywheel report, excluded from promotion).\n"
            f"Decision: accept (file as a Tiberius fact with the suggested tags) or reject "
            f"(record the reason — rejected candidates are never silently dropped)."
        ),
        "labels": ["observability", "flywheel"],
        "evidence": {
            "rule": rule,
            "eval_case": eval_case["case_id"],
            "journal_rows": eval_case["source"]["journal_rows"],
        },
    }


# --------------------------------------------------------------------------
# Change visibility: candidate rules vs existing facts (read-only)
# --------------------------------------------------------------------------

def _keywords(text: str, limit: int = 6) -> list[str]:
    stop = {"when", "calls", "from", "agent", "the", "this", "that", "with", "and",
            "for", "not", "are", "occurs", "times", "trailing", "day", "window",
            "statuses", "candidate", "rule", "treat", "path", "as", "degraded",
            "verify", "before", "relying", "on", "it", "model"}
    words = [w for w in text.lower().replace(":", " ").replace("'", " ").split()
             if len(w) > 3 and w not in stop]
    seen, out = set(), []
    for w in words:
        if w not in seen:
            seen.add(w)
            out.append(w)
        if len(out) >= limit:
            break
    return out


def _strong_tokens(mode_class: str) -> list[str]:
    """Identifying tokens of a failure mode (length >= 7): the gate for a
    change-visibility match. A fact that shares only generic words is not a
    before/after pair — it is an unrelated fact, and saying 'modify' on it
    would be a false verdict."""
    import re
    parts = re.split(r"[^a-z0-9]+", mode_class.lower())
    return [p for p in parts if len(p) >= 7]


def change_visibility(entries: list[dict], db_path: str) -> list[dict]:
    """For each candidate rule, find similar existing facts: before/after, or 'new'.

    `entries` are {rule, mode_class} dicts. A match counts as 'modify' only when the
    existing fact contains ALL of the mode's strong tokens — precision over recall:
    a missed 'modify' shows 'new' (safe), a false 'modify' would mislead.

    Read-only: opens the store SQLite directly (FTS5 over content+tags), never via
    MemoryStore (whose constructor could migrate the schema — the pass must not write).
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    out = []
    for entry in entries:
        rule = entry["rule"]
        strong = _strong_tokens(entry["mode_class"])
        kws = _keywords(rule["statement"])
        matches = []
        if kws:
            q = " OR ".join(f'"{k}"' for k in kws[:4])
            try:
                rows = con.execute(
                    "SELECT f.fact_id, f.content, f.tags, bm25(facts_fts) AS rank "
                    "FROM facts_fts JOIN facts f ON f.fact_id = facts_fts.rowid "
                    "WHERE facts_fts MATCH ? ORDER BY rank LIMIT 5", (q,)).fetchall()
                for r in rows:
                    content = (r["content"] or "").lower()
                    if strong and all(t in content for t in strong):
                        matches.append({"fact_id": r["fact_id"], "content": r["content"],
                                        "tags": r["tags"]})
            except sqlite3.OperationalError:
                pass  # FTS query syntax hiccup — report as 'new', never crash the pass
        out.append({
            "rule": rule,
            "change": "modify" if matches else "new",
            "existing_facts": matches,
            "before": matches[0]["content"] if matches else None,
            "after": rule["statement"],
        })
    con.close()
    return out


# --------------------------------------------------------------------------
# The pass
# --------------------------------------------------------------------------

def run_pass(*, days: int = 7, api_url: str | None = None, token: str | None = None,
             journal_db: str | None = None, store_db: str | None = None,
             min_occurrences: int = MIN_OCCURRENCES,
             max_promotions: int = MAX_PROMOTIONS) -> dict:
    """Run the flywheel pass over a journal window. Read-only; returns the report."""
    t0 = time.time()
    rows = fetch_journal(days=days, api_url=api_url, token=token, journal_db=journal_db)
    now_ms = int(time.time() * 1000)
    window_start_ms = now_ms - days * 86400 * 1000
    modes = extract_failure_modes(rows, min_occurrences=min_occurrences)
    promoted = modes[:max_promotions]

    candidates, holdouts, promo_rows = [], [], []
    for m in promoted:
        rule = build_rule(m, days)
        case = build_eval_case(m, window_start_ms, now_ms, kind="promote")
        candidates.append((m, rule, case))
        promo_rows.append(build_promotion_row(m, rule, case))
    holdouts = build_holdout_manifest(promoted, window_start_ms, now_ms)

    rules_for_visibility = [{"rule": rule, "mode_class": m.mode_class}
                            for m, rule, _ in candidates]
    visibility = change_visibility(rules_for_visibility, store_db) if store_db else []

    report = {
        "pass": "flywheel",
        "generated_at_ms": now_ms,
        "window_days": days,
        "window_start_ms": window_start_ms,
        "rows_scanned": len(rows),
        "min_occurrences": min_occurrences,
        "zero_findings": not modes,
        "modes_total": len(modes),
        "promotions": [
            {"mode": m.mode_class, "model": m.model, "agent_id": m.agent_id,
             "occurrences": m.count,
             "stats": m.stats(),
             "rule": rule, "eval_case": case,
             "promotion_row": prow,
             "change_visibility": next((v for v in visibility
                                        if v["rule"] is rule), None)}
            for (m, rule, case), prow in zip(candidates, promo_rows)
        ],
        "holdout_manifest": holdouts,
        "run_cost": {"duration_s": round(time.time() - t0, 2),
                     "rows_scanned": len(rows)},
    }
    return report


def render_markdown(report: dict) -> str:
    lines = [
        "# Flywheel pass report",
        "",
        f"- Window: trailing {report['window_days']} days "
        f"({report['window_start_ms']}–{report['generated_at_ms']} ms)",
        f"- Journal rows scanned: {report['rows_scanned']}",
        f"- Failure modes (>= {report['min_occurrences']} occurrences): {report['modes_total']}",
        f"- Promotions proposed: {len(report['promotions'])}",
        f"- Run cost: {report['run_cost']['duration_s']}s, {report['run_cost']['rows_scanned']} rows",
        "",
    ]
    if report["zero_findings"]:
        lines.append("**Zero findings.** No failure mode occurred "
                     f"{report['min_occurrences']}+ times in the window. "
                     "The pass honestly reports nothing to promote.")
        return "\n".join(lines)
    for p in report["promotions"]:
        lines += [
            f"## {p['mode']} — {p['model']} / {p['agent_id']} "
            f"({p['occurrences']} occurrences)",
            "",
            f"- Rule: {p['rule']['statement']}",
            f"- Eval case: `{p['eval_case']['case_id']}` (holdouts excluded from promotion)",
            f"- Change visibility: {p['change_visibility']['change'] if p['change_visibility'] else 'n/a'}",
            f"- Promotion row: {p['promotion_row']['title']}",
            "",
        ]
    lines += ["## Holdout manifest (excluded from promotion)", ""]
    for h in report["holdout_manifest"]:
        lines.append(f"- `{h['case_id']}` (mode {h['mode']})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tiberius.flywheel",
                                 description="learning flywheel: journal failures -> rules + evals")
    ap.add_argument("--days", type=int, default=7, help="journal window in days (default 7)")
    ap.add_argument("--api", help="journal API base URL (default $CURSUS_BASE_URL)")
    ap.add_argument("--token", help="journal API bearer token (default $CURSUS_API_KEY)")
    ap.add_argument("--journal-db", help="read a journal SQLite file instead of the API")
    ap.add_argument("--store-db", help="Tiberius store DB for change-visibility "
                                       "(default $TIBERIUS_DB if set)")
    ap.add_argument("--min-occurrences", type=int, default=MIN_OCCURRENCES)
    ap.add_argument("--max-promotions", type=int, default=MAX_PROMOTIONS)
    ap.add_argument("--out", help="report output directory (default $FLYWHEEL_OUT or "
                                  "<repo>/flywheel-reports)")
    args = ap.parse_args(argv)

    store_db = args.store_db or os.environ.get("TIBERIUS_DB")
    report = run_pass(days=args.days, api_url=args.api, token=args.token,
                      journal_db=args.journal_db, store_db=store_db,
                      min_occurrences=args.min_occurrences,
                      max_promotions=args.max_promotions)

    out = Path(args.out or os.environ.get("FLYWHEEL_OUT") or DEFAULT_OUT)
    day = time.strftime("%Y%m%d", time.gmtime(report["generated_at_ms"] / 1000))
    outdir = out / day
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "report.json").write_text(json.dumps(report, indent=2, default=str))
    (outdir / "report.md").write_text(render_markdown(report))
    print(json.dumps({"report": str(outdir / "report.json"),
                      "modes": report["modes_total"],
                      "promotions": len(report["promotions"]),
                      "zero_findings": report["zero_findings"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())