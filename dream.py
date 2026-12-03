"""Dream queue: the mark store for the offline consolidation pass (docs/dreaming.md).

A mark is a work item, not a memory: "something salient failed in this
session/turn — verify it against the transcript, then repair the store."
The queue lives in a dedicated SQLite file (default ``$HERMES_HOME/dream.db``)
managed by the CLI's ``dream`` verbs (``tiberius.cli dream mark/list/done/
prune/target``).

Where the marks live is a security decision, not an implementation detail:

- Not the memory store: the store DB is the ``read_stores`` federation
  surface (one writer, many readers, shared across profiles), and a mark's
  ``evidence`` field is a raw transcript excerpt — the most personal content
  in the system. It does not belong in a file whose contract is to be shared.
- Not loose files on disk: a directory of memory-bearing JSON is an
  unvalidated input channel to a write-capable LLM agent (a planted mark
  file is a prompt-injection vector into the dreamer), a disclosure surface
  (default-umask readable), and a retention/permissions mess (a growing set
  of files to get right). One 0600 file with a schema-validated write path
  replaces all three.

The CLI verbs are the only write surface: the queue has no second writer.
The dreamer itself is still an LLM agent with the existing ``fact_store``
tools — this module mechanizes the queue plumbing and the target
composition; the verify-and-repair judgment stays with the model.

Stdlib only; no agent-framework imports (core stays harness-free).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Closed set of mark event types (docs/dreaming.md). A new source runtime adds
# triggers, not event types; the enum is what makes the queue a validated
# surface.
EVENTS = ("user_correction", "repeated_tool_error", "loop_guard", "version_conflict")

# Field caps: the queue is data an LLM agent reads, so the write path bounds
# what one mark can carry (the plugin's own caps — 200/1000 — are well inside).
SUMMARY_MAX = 500
EVIDENCE_MAX = 4000
ID_MAX = 128  # session_id / turn_id
SOURCE_MAX = 64

RETENTION_DAYS = 14

_SCHEMA = """
CREATE TABLE IF NOT EXISTS marks (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  source TEXT NOT NULL,
  session_id TEXT NOT NULL,
  event TEXT NOT NULL CHECK (event IN ('user_correction', 'repeated_tool_error', 'loop_guard', 'version_conflict')),
  turn_id TEXT NOT NULL,
  summary TEXT NOT NULL,
  evidence TEXT NOT NULL,
  fact_ids TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done')),
  done_at TEXT,
  UNIQUE (source, session_id, event, turn_id)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_dream_db_path(explicit: str | None = None) -> str:
    """``--dream-db`` > ``$TIBERIUS_DREAM_DB`` > ``$HERMES_HOME/dream.db``.

    A ``$HERMES_HOME`` placeholder in an explicit path is expanded from the
    environment (the provider's own path convention)."""
    raw = explicit or os.environ.get("TIBERIUS_DREAM_DB")
    home = os.environ.get("HERMES_HOME")
    if not raw:
        if not home:
            raise ValueError(
                "dream store path not resolvable: pass a path explicitly, or set "
                "TIBERIUS_DREAM_DB or HERMES_HOME (default: $HERMES_HOME/dream.db)"
            )
        raw = os.path.join(home, "dream.db")
    if home:
        raw = raw.replace("$HERMES_HOME", home).replace("${HERMES_HOME}", home)
    return str(Path(raw).expanduser())


class DreamQueue:
    """One profile's dream mark queue (a single SQLite file, 0600).

    Idempotency is a constraint, not a convention: the same
    (source, session_id, event, turn_id) is one row; re-marking upserts it
    and re-opens a done mark (a re-fired event is a new work item)."""

    def __init__(self, path: str | None = None):
        self.path = resolve_dream_db_path(path)
        parent = Path(self.path).parent
        parent.mkdir(parents=True, exist_ok=True)
        if not Path(self.path).exists():
            # 0600 at creation (umask can only weaken, never tighten, the
            # mode O_CREAT passes) — then re-asserted on every open.
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
        else:
            os.chmod(self.path, 0o600)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- write path (the only one) -----------------------------------------

    def mark(
        self,
        source: str,
        session_id: str,
        event: str,
        turn_id: str,
        summary: str,
        evidence: str,
        fact_ids: list[int] | None = None,
    ) -> dict:
        _bounded(source, "source", SOURCE_MAX)
        _bounded(session_id, "session_id", ID_MAX)
        _bounded(turn_id, "turn_id", ID_MAX)
        if event not in EVENTS:
            raise ValueError(f"unknown event {event!r}; expected one of: {', '.join(EVENTS)}")
        if len(summary) > SUMMARY_MAX:
            raise ValueError(f"summary exceeds {SUMMARY_MAX} chars")
        if len(evidence) > EVIDENCE_MAX:
            raise ValueError(f"evidence exceeds {EVIDENCE_MAX} chars")
        ids = [int(i) for i in (fact_ids or [])]
        ts = _now()
        key = (source, session_id, event, turn_id)
        old = self._conn.execute(
            'SELECT status FROM marks WHERE source = ? AND session_id = ? AND event = ? AND turn_id = ?',
            key,
        ).fetchone()
        self._conn.execute(
            """
            INSERT INTO marks (ts, source, session_id, event, turn_id, summary, evidence, fact_ids, status, done_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL)
            ON CONFLICT (source, session_id, event, turn_id) DO UPDATE SET
              ts = excluded.ts, summary = excluded.summary, evidence = excluded.evidence,
              fact_ids = excluded.fact_ids, status = 'pending', done_at = NULL
            """,
            (ts, *key, summary, evidence, json.dumps(ids)),
        )
        self._conn.commit()
        row = self._row(
            self._conn.execute(
                "SELECT * FROM marks WHERE source = ? AND session_id = ? AND event = ? AND turn_id = ?", key
            ).fetchone()
        )
        row["reopened"] = old is not None and old["status"] == "done"
        return row

    def done(self, mark_id: int) -> dict:
        """Flip one pending mark to done — atomic (only a pending row matches)."""
        cur = self._conn.execute(
            "UPDATE marks SET status = 'done', done_at = ? WHERE id = ? AND status = 'pending'",
            (_now(), mark_id),
        )
        self._conn.commit()
        if cur.rowcount == 0:
            raise ValueError(f"mark {mark_id} not found or not pending")
        return self._row(self._conn.execute("SELECT * FROM marks WHERE id = ?", (mark_id,)).fetchone())

    # -- read path -----------------------------------------------------------

    def list(self, status: str | None = "pending", limit: int = 100) -> list[dict]:
        """Queue contents, oldest first (``status=None``: everything)."""
        if status is not None and status not in ("pending", "done"):
            raise ValueError(f"unknown status {status!r}")
        sql = "SELECT * FROM marks"
        params: list = []
        if status is not None:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY ts, id LIMIT ?"
        params.append(max(1, limit))
        return [self._row(r) for r in self._conn.execute(sql, params).fetchall()]

    def count(self, status: str | None = "pending") -> int:
        if status is not None and status not in ("pending", "done"):
            raise ValueError(f"unknown status {status!r}")
        if status is None:
            return self._conn.execute("SELECT COUNT(*) AS n FROM marks").fetchone()["n"]
        return self._conn.execute("SELECT COUNT(*) AS n FROM marks WHERE status = ?", (status,)).fetchone()["n"]

    def prune(self, days: int = RETENTION_DAYS) -> int:
        """Delete processed marks older than ``days`` (retention is SQL, not an
        LLM's file-reading discipline). Pending marks are never pruned."""
        if days < 0:
            raise ValueError("days must be >= 0")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = self._conn.execute(
            "DELETE FROM marks WHERE status = 'done' AND done_at < ?", (cutoff,)
        )
        self._conn.commit()
        return cur.rowcount

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d["fact_ids"] = json.loads(d.get("fact_ids") or "[]")
        return d


def _bounded(value: str, name: str, limit: int) -> None:
    if not value or not isinstance(value, str):
        raise ValueError(f"{name} must be a non-empty string")
    if len(value) > limit:
        raise ValueError(f"{name} exceeds {limit} chars")


def compose_target(ret, store, project: str | None = None) -> dict:
    """The pass's focus set as one bundle: what the dreamer should concentrate
    on (Phase 2 targeting — composed from existing actions, no new retrieval
    primitives):

    - ``drift`` (needs a project name: pass the profile name; ``None`` when omitted) —
      plan claims with no state echo (``unbacked``)
    - ``hygiene`` — low-trust facts and near-duplicates
    - ``contradictions`` — entity-sharing pairs in tension
    - ``stats`` — store orientation (incl. ``zero_pool_rate``)

    The bundle is data: the agent reads it and judges. Defaults mirror the
    CLI's own action defaults."""
    from .drift import drift  # local: keeps module import cheap for queue-only callers

    return {
        "drift": drift(project, ret, store) if project else None,
        "hygiene": ret.hygiene(),
        "contradictions": ret.contradict(),
        "stats": store.stats(),
    }


# -- dream-share: the bundle exchange (docs/dream-share.md) -------------------
#
# The board is the transport; the bundle is the payload. A bundle is
# text-only memory: the receiver RECOMPUTES every fact vector from content +
# entity names (atoms are content-addressed SHA-256, so all stores share one
# key space); a shipped vector blob is verify-only integrity, never stored.
#
# The security rules the mechanics below implement:
# - no relay: export drops facts whose origin starts with 'shared:' (a peer's
#   fact re-shared as ours arrives downstream with the wrong provenance and a
#   re-floored trust);
# - redaction: export REFUSES (raises) when a fact carries path/token/email
#   shapes — content is never silently scrubbed;
# - trust floor: imported trust = min(sent, trust_floor) — a peer cannot
#   inflate trust;
# - namespacing: a peer's entities arrive as '<from>:Name' unless the
#   importer maps them to local names;
# - scoped retracts: a retract deletes only facts the same peer added.

BUNDLE_SCHEMA = 1
TRUST_FLOOR_DEFAULT = 0.3
BUNDLE_MAX_ADDS = 50  # comfortably inside one board comment; bigger shares chunk into multiple bundles
_SHARED_ORIGIN_PREFIX = "shared:"
_VECTOR_ATOL = 1e-4  # float32 round-trip is ~4e-7; a real mismatch moves phases by orders of magnitude

_REDACTION_PATTERNS = (
    ("path", re.compile(
        r"(/home/[^/\s]+/[\w./-]+|/root/[\w./-]+|/Users/[^/\s]+/[\w./-]+"
        r"|/(?:usr|var|etc|opt|tmp|sys|dev|bin|lib|boot|mnt|srv|run|proc)(?:/[\w.-]+)+)")),
    ("token", re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{16,})\b")),
    ("email", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
)


class RedactionError(ValueError):
    """A fact to be shared carries personal material (a path, token, or email
    shape). The export is refused WHOLESALE: the offending items are reported
    and the content is never silently scrubbed (scrubbing is how secrets leak
    in fragments)."""

    def __init__(self, offending: list[tuple[str, str]]):
        self.offending = offending  # (kind, matched text)
        super().__init__("refusing to export; offending: " + "; ".join(f"{kind}: {text!r}" for kind, text in offending))


def canonical_json(obj) -> str:
    """Canonical form for hashing: sorted keys, tight separators, ASCII
    escapes — byte-identical across processes, platforms, and Python versions."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def bundle_sha(adds: list, retracts: list) -> str:
    """sha256 of the canonical JSON of the memory payload — adds + retracts
    ONLY (metadata fields never affect the bundle's identity)."""
    return hashlib.sha256(canonical_json({"adds": adds, "retracts": retracts}).encode("utf-8")).hexdigest()


def _redaction_hits(text: str) -> list[tuple[str, str]]:
    """(kind, match) pairs for every redaction pattern hit, line by line."""
    hits = []
    for line in text.splitlines():
        for kind, pat in _REDACTION_PATTERNS:
            m = pat.search(line)
            if m:
                hits.append((kind, m.group(0)))
    return hits


def export_bundle(store, *, agent: str, facts: list, report: str, dim: int,
                  with_vectors: bool = False, retracts: list[str] | None = None) -> tuple[dict, dict]:
    """Curate an outgoing bundle (v1) from a caller-curated selection.

    ``facts`` is a list of fact_ids to share (the CLI requires at least one —
    there is no whole-store default). Each fact's linked entity names travel
    verbatim; the receiver namespaces them. ``retracts`` are full content
    strings the sender retracted (the dream-pass reconciliation).

    Refusals raise, never scrub:
    - ``RedactionError`` when any add or retract carries a path/token/email
      shape (the offending items are on the exception);
    - ``ValueError`` on an empty agent/facts.

    No relay: facts whose origin starts with ``shared:`` are EXCLUDED — they
    are reported in ``stats["excluded"]``, not dropped silently.

    Returns ``(bundle, stats)``; the bundle is the JSON-ready v1 dict, stats
    is ``{"excluded": [...], "missing": [...]}`` for the caller's report."""
    if not isinstance(agent, str) or not agent:
        raise ValueError("agent must be a non-empty string")
    if not isinstance(report, str):
        raise ValueError("report must be a string")
    ids = [int(f) for f in facts]
    if not ids:
        raise ValueError("facts must be a non-empty selection (no whole-store default)")
    if not isinstance(dim, int) or dim <= 0:
        raise ValueError("dim must be a positive int")
    retracts = [r for r in (retracts or []) if isinstance(r, str) and r.strip()]

    adds: list[dict] = []
    stats: dict = {"excluded": [], "missing": []}
    for fid in ids:
        row = store._conn.execute(  # same-package core access (queue and store are one engine)
            "SELECT fact_id, content, category, tags, trust_score, origin, created_at, updated_at, hrr_vector "
            "FROM facts WHERE fact_id = ?", (fid,))
        row = row.fetchone()
        if row is None:
            stats["missing"].append(fid)
            continue
        if row["origin"] is not None and row["origin"].startswith(_SHARED_ORIGIN_PREFIX):
            stats["excluded"].append({"fact_id": fid, "origin": row["origin"],
                                      "content": row["content"][:80]})
            continue
        add = {
            "content": row["content"],
            "entities": [r["name"] for r in store._conn.execute(
                "SELECT e.name FROM entities e JOIN fact_entities fe ON fe.entity_id = e.entity_id "
                "WHERE fe.fact_id = ? ORDER BY e.name", (fid,))],
            "tags": row["tags"] or "",
            "category": row["category"] or "general",
            "trust": row["trust_score"],
            "origin": row["origin"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if with_vectors and row["hrr_vector"] is not None:
            add["vector"] = base64.b64encode(row["hrr_vector"]).decode("ascii")
        adds.append(add)

    if len(adds) > BUNDLE_MAX_ADDS:
        raise ValueError(f"bundle has {len(adds)} adds; the cap is {BUNDLE_MAX_ADDS} per bundle — "
                         "chunk the share into multiple bundles")
    offending: list[tuple[str, str]] = []
    for add in adds:
        offending += _redaction_hits(add["content"])
    for content in retracts:
        offending += _redaction_hits(content)
    if offending:
        raise RedactionError(offending)

    bundle = {
        "schema": BUNDLE_SCHEMA,
        "from": agent,
        "dim": dim,
        "ts": _now(),
        "sha256": bundle_sha(adds, retracts),
        "report": report,
        "adds": adds,
        "retracts": retracts,
    }
    return bundle, stats


def import_bundle(store, bundle: dict, *, mapping: dict | None = None,
                  trust_floor: float = TRUST_FLOOR_DEFAULT, verify_vectors: bool = True) -> dict:
    """Apply an incoming bundle (v1) to the local store.

    Whole-bundle rejections (``ValueError``): unknown schema, dim mismatch,
    sha256 mismatch (payload altered in transit). Per-add rejections (counted,
    not raised): empty content, or a shipped vector blob that fails verify
    against a fresh ``encode_fact`` of the SENDER'S names (integrity check —
    the local vector is always recomputed from the local, namespaced entity
    names by the store itself).

    Per add: upsert via the explicit-entity ``add_fact`` — an existing row is
    untouched, so local trust/feedback are never overwritten by the sender's
    numbers; entities namespaced ``<from>:Name`` unless ``mapping`` gives a
    local name; trust = min(sent, trust_floor); origin stamped
    ``shared:<from>``.

    Per retract: delete matching-content facts where ``origin =
    'shared:<from>'`` ONLY — a peer can retract what it added, nothing else.

    Idempotent on (schema, from, sha) with no cursor state: a re-import finds
    every add already present (deduped) and nothing left to retract.

    Returns ``{added, deduped, retracted, rejected, mapped, notes}``;
    ``mapped`` is the sender-name -> local-name resolution actually applied."""
    if bundle.get("schema") != BUNDLE_SCHEMA:
        raise ValueError(f"unknown bundle schema {bundle.get('schema')!r} (this importer speaks v{BUNDLE_SCHEMA})")
    from_ = bundle.get("from")
    if not isinstance(from_, str) or not from_:
        raise ValueError("bundle is missing a valid 'from'")
    if bundle.get("dim") != store.hrr_dim:
        raise ValueError(f"bundle dim {bundle.get('dim')!r} != store dim {store.hrr_dim}")
    adds = bundle.get("adds") or []
    retracts = bundle.get("retracts") or []
    if bundle.get("sha256") != bundle_sha(adds, retracts):
        raise ValueError("bundle sha256 mismatch (payload altered in transit)")

    from . import holographic as hrr  # local: numpy degrades to a skip-note, not an ImportError
    mapping = mapping or {}
    origin = f"{_SHARED_ORIGIN_PREFIX}{from_}"
    result: dict = {"added": 0, "deduped": 0, "retracted": 0, "rejected": 0, "mapped": {}, "notes": []}
    notes: set[str] = set()

    for add in adds:
        if not isinstance(add, dict):
            result["rejected"] += 1
            continue
        content = (add.get("content") or "").strip()
        if not content:
            result["rejected"] += 1
            continue
        if verify_vectors:
            ok = True
            blob_b64 = add.get("vector")
            if blob_b64:
                if not hrr._HAS_NUMPY:
                    notes.add("numpy unavailable: shipped vector verification skipped")
                else:
                    try:
                        shipped = hrr.bytes_to_phases(base64.b64decode(blob_b64))
                        recomputed = hrr.encode_fact(content,
                                                     [e for e in (add.get("entities") or []) if isinstance(e, str)],
                                                     store.hrr_dim)
                        ok = shipped.shape == recomputed.shape and bool(
                            hrr.np.allclose(shipped, recomputed, rtol=0.0, atol=_VECTOR_ATOL))
                    except (ValueError, TypeError):
                        ok = False
            if not ok:
                result["rejected"] += 1
                continue
        sent_entities = [e.strip() for e in (add.get("entities") or []) if isinstance(e, str) and e.strip()]
        local_entities = []
        for name in sent_entities:
            local = mapping.get(name, f"{from_}:{name}")
            result["mapped"][name] = local
            local_entities.append(local)
        sent_trust = add.get("trust")
        trust = min(sent_trust, trust_floor) if isinstance(sent_trust, (int, float)) else trust_floor
        if store._one("SELECT fact_id FROM facts WHERE content = ?", (content,)) is not None:
            result["deduped"] += 1  # upsert: the local row (trust, feedback, timestamps) is untouched
            continue
        store.add_fact(content, category=add.get("category") or "general", tags=add.get("tags") or "",
                       origin=origin, trust=trust, entities=local_entities)
        result["added"] += 1

    for content in retracts:
        content = (content or "").strip()
        if not content:
            continue
        cur = store._write("DELETE FROM facts WHERE content = ? AND origin = ?", (content, origin))
        result["retracted"] += cur.rowcount

    result["notes"] = sorted(notes)
    return result
