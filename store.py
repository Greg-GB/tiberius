"""SQLite-backed fact store with entity resolution and trust scoring (single-user Hermes memory plugin)."""

import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import holographic as hrr

_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    fact_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    content         TEXT NOT NULL UNIQUE,
    category        TEXT DEFAULT 'general',
    tags            TEXT DEFAULT '',
    trust_score     REAL DEFAULT 0.5,
    retrieval_count INTEGER DEFAULT 0,
    helpful_count   INTEGER DEFAULT 0,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    hrr_vector      BLOB
);

CREATE TABLE IF NOT EXISTS entities (
    entity_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    entity_type TEXT DEFAULT 'unknown',
    aliases     TEXT DEFAULT '',
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS fact_entities (
    fact_id   INTEGER REFERENCES facts(fact_id),
    entity_id INTEGER REFERENCES entities(entity_id),
    PRIMARY KEY (fact_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_facts_trust    ON facts(trust_score DESC);
CREATE INDEX IF NOT EXISTS idx_facts_category ON facts(category);
CREATE INDEX IF NOT EXISTS idx_entities_name  ON entities(name);

CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts
    USING fts5(content, tags, content=facts, content_rowid=fact_id);

CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
    INSERT INTO facts_fts(rowid, content, tags)
        VALUES (new.fact_id, new.content, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
    INSERT INTO facts_fts(facts_fts, rowid, content, tags)
        VALUES ('delete', old.fact_id, old.content, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts
    WHEN old.content IS NOT new.content OR old.tags IS NOT new.tags BEGIN
    INSERT INTO facts_fts(facts_fts, rowid, content, tags)
        VALUES ('delete', old.fact_id, old.content, old.tags);
    INSERT INTO facts_fts(rowid, content, tags)
        VALUES (new.fact_id, new.content, new.tags);
END;

-- Legacy from upstream: no longer read or written (composition happens in the
-- fact_entities SQL graph; probe/related/reason bundle context on the fly).
-- Kept so existing databases stay untouched.
CREATE TABLE IF NOT EXISTS memory_banks (
    bank_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_name  TEXT NOT NULL UNIQUE,
    vector     BLOB NOT NULL,
    dim        INTEGER NOT NULL,
    fact_count INTEGER DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pool_stats (
    day               TEXT PRIMARY KEY,
    searches          INTEGER NOT NULL DEFAULT 0,
    zero_pools        INTEGER NOT NULL DEFAULT 0,
    sum_pool          INTEGER NOT NULL DEFAULT 0,
    min_pool          INTEGER NOT NULL DEFAULT 0,
    max_pool          INTEGER NOT NULL DEFAULT 0,
    fallback_searches INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS query_misses (
    day   TEXT NOT NULL,
    query TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    ts    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (day, query)
);

CREATE TABLE IF NOT EXISTS filler_stats (
    day   TEXT PRIMARY KEY,
    skips INTEGER NOT NULL DEFAULT 0
);
"""

_HELPFUL_DELTA, _UNHELPFUL_DELTA = 0.05, -0.10

# Entity extraction patterns, applied in order: capitalized multi-word phrases ("John Doe"), single capitalized
# words (proper nouns: Alice, SQLite, PostgreSQL), double-quoted terms, single-quoted terms.
# "X aka Y" is handled separately by _link_entities as primary + alias.
_RE_MULTI_WORD_ENTITY = re.compile(r'\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b')
_RE_SINGLE_WORD_ENTITY = re.compile(r'\b([A-Z][a-zA-Z0-9]{3,})\b')
# A single-quote span must not be letter-adjacent: the apostrophe in a contraction or
# possessive ("it's ... the board's gate") is not a quote delimiter. The old bare
# "'([^']+)'" matched the prose between two apostrophes as one giant "quoted term".
_RE_QUOTED = (re.compile(r'"([^"]+)"'), re.compile(r"(?<![A-Za-z])'([^']+)'(?![A-Za-z])"))
# An entity is a short name; a candidate past these caps is a prose/quote span, not a thing.
_ENTITY_MAX_CHARS = 80
_ENTITY_MAX_WORDS = 10
# Common English words that get capitalized (sentence starts, label words, pronouns, auxiliaries, frequent
# verbs): a single-word candidate in this set is not a proper noun, and a multi-word candidate STARTING with
# one of these is sentence-initial junk ("In The", "We Decided"). Quoted terms skip the filter (explicit
# intent). The verb/adjective/noun tail (status, installed, manage, ...) was extended from the live store's
# orphan-entity audit — skill-sync titles and doc labels ("Status: shipped", "Monitor blogs", "Manage
# remotes") are the dominant single-word junk source.
# static list — an LLM entity pass is the upgrade path if junk entities become measurable (backlog).
_ENTITY_STOPWORDS = frozenset("""
    i you he she it we they me him her us them my your his its our their this that these those then there
    here now also just only very really still already because before after while when where which who what
    how why and or but not for with from into onto about above below between through during under over again
    if else can will should must shall may might could would do does did done having have has had be been
    being am is are was were want wanted need needed use used using prefer like love always never usually
    going gonna wanna sure yes no ok okay yeah yep hmm well right look looking think thought know knew see
    saw say said tell told ask asked give gave take took come came get got make made work worked build
    built start started stop stopped end ended plan planned try tried keep kept find found show showed
    run ran project task issue problem solution idea question answer note example case point time way
    thing things stuff corp inc ltd llc
    audio authorization bearer browse carry cause code conduct configure control covers cross debug docs
    edit enforce exploratory geocode graph humanize import infographics inspect installed live manage
    monitor neutral nightly optimize orchestrate parallel protocol read records restart review reviewer
    rule send spec standing status stock terse throwaway token track triage turn validate watch weekly
    workers
    the a an of in on at to per via local swapping
""".split())
# AKA: 'X aka Y' — X is a capitalized proper-noun run (greedy \w+ swallowed whole clauses: "Alice told the team
# that TestCorp"); Y is one word (multi-word aliases miss — regex ceiling). Lowercase 'aka' only.
_RE_AKA = re.compile(r'([A-Z]\w*(?:\s+[A-Z]\w*)*)\s+(?:aka|also known as)\s+(\w+)')
_ENTITY_NAMES_SQL = "SELECT e.name FROM entities e JOIN fact_entities fe ON fe.entity_id = e.entity_id WHERE fe.fact_id = ?"
# Entity lookup order: exact name (case-insensitive), then aliases (comma-separated; wrapped in commas for whole-alias matching).
_ENTITY_LOOKUPS = ("SELECT entity_id FROM entities WHERE name = ? COLLATE NOCASE",
                   "SELECT entity_id FROM entities WHERE ',' || aliases || ',' LIKE '%,' || ? || ',%'")


class StoreIncompatible(RuntimeError):
    """A read-only store (docs/cross-store.md) lacks schema this build's recall needs.

    The caller excludes the store with a warning; the session itself stays up.
    """


def _clamp_trust(value: float) -> float:
    return max(0.0, min(1.0, value))


def fact_age_days(updated_at: str | None, created_at: str | None = None) -> int | None:
    """Whole days between a row's newest timestamp (updated_at, falling back to
    created_at) and now, in UTC — the staleness annotation source (docs/staleness.md).
    Timestamps are SQLite CURRENT_TIMESTAMP strings ('YYYY-MM-DD HH:MM:SS', UTC).
    Returns None when neither timestamp parses (legacy rows) — callers omit the
    fields rather than guessing."""
    from datetime import datetime, timezone
    raw = updated_at or created_at
    if not raw:
        return None
    try:
        ts = datetime.strptime(str(raw).strip()[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return max(0, (datetime.now(timezone.utc) - ts).days)


# Broad auto-extraction (docs/auto-extract.md): the narrow set above stays
# at the store default; broad declaratives are written below the recall
# floor and promoted by feedback, capped so they never outrank stated facts.
NARROW_TRUST = 0.5
BROAD_TRUST = 0.2
BROAD_PROMOTION_CAP = 0.6


def _parse_since(raw: str) -> str:
    """--since value -> 'YYYY-MM-DD HH:MM:SS' UTC, the format created_at is stored in
    (CURRENT_TIMESTAMP), so the SQL filter is a plain string comparison — same-format
    ISO strings compare lexicographically in chronological order.
    Accepts ISO (date or datetime, space or T separator, taken as UTC) or relative
    30m / 2h / 7d / 2w from now. Raises ValueError on anything else (CLI contract:
    JSON error, not a traceback)."""
    m = re.fullmatch(r"(\d+)([mhdw])", raw.strip())
    if m:
        secs = int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]
        dt = datetime.now(timezone.utc) - timedelta(seconds=secs)
    else:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(raw.strip(), fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                continue
        else:
            raise ValueError(f"bad since {raw!r}: use ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w)")
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _tag_match(tag: str) -> tuple[str, list]:
    """Exact tag membership in the comma-separated tags column: the tag equals the
    whole column or is one of the comma-split elements (four boundary-anchored
    cases). All bound — no LIKE wildcards leak from tag content; session ids
    are plain strings."""
    t = tag.strip()
    return (f"(tags = ? OR tags LIKE ? || ',%' OR tags LIKE '%,' || ? || ',%' "
            f"OR tags LIKE '%,' || ?)", [t, t, t, t])


class MemoryStore:
    """SQLite-backed fact store with entity resolution and trust scoring.

    Process-wide shared connection registry: SQLite allows one writer at a time and several providers
    coexist per process (main agent + every delegate_task subagent), so all instances for the same database
    share ONE connection and ONE re-entrant lock — writes are fully serialized and "database is locked" is
    impossible. Refcounted: closing one instance never tears the connection out from under a sibling."""

    _shared: dict = {}
    _shared_guard = threading.Lock()

    def __init__(self, db_path: "str | Path | None" = None, default_trust: float = 0.5, hrr_dim: int = 1024,
                 read_only: bool = False) -> None:
        if db_path is None:
            if read_only:
                raise ValueError("a read-only store needs an explicit db_path")
            from hermes_constants import get_hermes_home
            db_path = str(get_hermes_home() / "tiberius_store.db")
        self.db_path = Path(db_path).expanduser()
        self.default_trust, self.hrr_dim, self._hrr_available = _clamp_trust(default_trust), hrr_dim, hrr._HAS_NUMPY
        self.read_only = read_only
        if read_only:
            # Read-only shared store (docs/cross-store.md): same shared-connection registry,
            # but a mode-suffixed key so read-only instances never share a connection with
            # read-write instances of the same file. No schema init, no WAL switch, no
            # writes — recall reads the file as the primary store last left it.
            if not self.db_path.is_file():
                raise FileNotFoundError(f"read store not found: {self.db_path}")
            try:  # resolve() so symlinked/relative paths to the same file share one connection
                self._key = str(self.db_path.resolve()) + "|ro"
            except OSError:
                self._key = str(self.db_path) + "|ro"
            with MemoryStore._shared_guard:
                entry = MemoryStore._shared.get(self._key)
                if entry is None:
                    conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True,
                                           check_same_thread=False, timeout=10.0)
                    conn.row_factory = sqlite3.Row
                    entry = MemoryStore._shared[self._key] = {
                        "conn": conn, "lock": threading.RLock(), "refs": 0, "ready": False}
                entry["refs"] += 1
                self._entry, self._conn, self._lock = entry, entry["conn"], entry["lock"]
            with self._lock:
                if not entry["ready"]:
                    self._validate_read_schema()
                    entry["ready"] = True
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:  # resolve() so symlinked/relative paths to the same file share one connection
            self._key = str(self.db_path.resolve())
        except OSError:
            self._key = str(self.db_path)
        with MemoryStore._shared_guard:
            entry = MemoryStore._shared.get(self._key)
            if entry is None:
                # Autocommit: a write that raises mid-method can't leave a dangling transaction (and its
                # write lock) open; the explicit commit() calls in _write are then harmless no-ops.
                conn = sqlite3.connect(self._key, check_same_thread=False, timeout=10.0, isolation_level=None)
                conn.row_factory = sqlite3.Row
                entry = MemoryStore._shared[self._key] = {"conn": conn, "lock": threading.RLock(), "refs": 0, "ready": False}
            entry["refs"] += 1
            self._entry, self._conn, self._lock = entry, entry["conn"], entry["lock"]
        with self._lock:  # schema initialised once per shared connection
            if not entry["ready"]:
                self._init_db()
                entry["ready"] = True

    def _init_db(self) -> None:
        """Create schema, enable WAL (with graceful fallback on filesystems that can't do it),
        add hrr_vector to pre-HRR DBs. Uses Hermes's WAL helper when importable (in-Hermes),
        plain stdlib otherwise (bare containers)."""
        try:
            from hermes_state_wal import apply_wal_with_fallback
            apply_wal_with_fallback(self._conn, db_label="tiberius_store.db (tiberius)")
        except ImportError:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass  # journal mode unsupported on this filesystem — default journal still works
        self._conn.executescript(_SCHEMA)
        self._upgrade_fts_update_trigger()
        if "hrr_vector" not in {row[1] for row in self._conn.execute("PRAGMA table_info(facts)").fetchall()}:
            try:
                from hermes_cli.sqlite_util import add_column_if_missing
                add_column_if_missing(self._conn, "facts", "hrr_vector", "hrr_vector BLOB")
            except ImportError:
                self._conn.execute("ALTER TABLE facts ADD COLUMN hrr_vector BLOB")
        # v0.6.7: supersede pointers (docs/supersede.md). Same double-check shape as
        # hrr_vector: the helper re-checks the pragma inside; the bare ALTER is the
        # fallback for the race.
        fact_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(facts)").fetchall()}
        for col, col_def in (("superseded_by", "superseded_by INTEGER"), ("superseded_at", "superseded_at TEXT")):
            if col not in fact_cols:
                try:
                    from hermes_cli.sqlite_util import add_column_if_missing
                    add_column_if_missing(self._conn, "facts", col, col_def)
                except ImportError:
                    self._conn.execute(f"ALTER TABLE facts ADD COLUMN {col_def}")
        # v0.6.8: provenance (docs/provenance.md): which writer wrote the fact. Legacy
        # rows stay NULL = unknown. Same double-check shape as hrr_vector.
        if "origin" not in fact_cols:
            try:
                from hermes_cli.sqlite_util import add_column_if_missing
                add_column_if_missing(self._conn, "facts", "origin", "origin TEXT")
            except ImportError:
                self._conn.execute("ALTER TABLE facts ADD COLUMN origin TEXT")
        # Project facet (docs/project-facet.md): which project the caller was working on
        # when it wrote the fact. Set at write time by the caller, never inferred at read
        # time; legacy rows stay NULL. Same double-check shape as origin.
        if "project" not in fact_cols:
            try:
                from hermes_cli.sqlite_util import add_column_if_missing
                add_column_if_missing(self._conn, "facts", "project", "project TEXT")
            except ImportError:
                self._conn.execute("ALTER TABLE facts ADD COLUMN project TEXT")
        # fallback-counter: how many of the day's FTS searches ran in degraded
        # keyword-only mode (probe/related/reason FTS fallback, or search with the
        # HRR term disabled). Same double-check shape as origin.
        pool_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(pool_stats)").fetchall()}
        if "fallback_searches" not in pool_cols:
            try:
                from hermes_cli.sqlite_util import add_column_if_missing
                add_column_if_missing(self._conn, "pool_stats", "fallback_searches", "fallback_searches INTEGER NOT NULL DEFAULT 0")
            except ImportError:
                self._conn.execute("ALTER TABLE pool_stats ADD COLUMN fallback_searches INTEGER NOT NULL DEFAULT 0")
        self._conn.commit()
        self._backfill_vectors()

    def _upgrade_fts_update_trigger(self) -> None:
        """One-time upgrade for older databases: their facts_au trigger (created before the
        WHEN clause existed) reindexes FTS on every UPDATE — including the trust-only writes
        from record_feedback. New databases already get the WHEN clause from _SCHEMA."""
        row = self._one("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'facts_au'")
        if row is not None and "WHEN old.content" in (row["sql"] or ""):
            return
        self._conn.execute("DROP TRIGGER IF EXISTS facts_au")
        self._conn.execute(
            "CREATE TRIGGER facts_au AFTER UPDATE ON facts "
            "WHEN old.content IS NOT new.content OR old.tags IS NOT new.tags BEGIN "
            "INSERT INTO facts_fts(facts_fts, rowid, content, tags) "
            "VALUES ('delete', old.fact_id, old.content, old.tags); "
            "INSERT INTO facts_fts(rowid, content, tags) "
            "VALUES (new.fact_id, new.content, new.tags); END")
        self._conn.commit()

    def _validate_read_schema(self) -> None:
        """Schema-compatibility gate for read-only stores (docs/cross-store.md).

        The store carries no version number — it evolves by additive column
        upgrades — so the gate checks what recall actually reads: the four
        tables plus the fact columns every query path SELECTs. A store too
        old for this build is excluded by the caller, not a crash for the
        session.
        """
        tables = {row[0] for row in self._conn.execute("SELECT name FROM sqlite_master")}
        missing = {"facts", "entities", "fact_entities", "facts_fts"} - tables
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(facts)")}
        missing |= {"fact_id", "content", "category", "tags", "trust_score", "retrieval_count",
                    "helpful_count", "created_at", "updated_at", "hrr_vector", "superseded_by",
                    "origin", "project"} - cols
        if missing:
            raise StoreIncompatible(f"read store {self.db_path} is missing: {', '.join(sorted(missing))}")

    def _one(self, sql: str, params=()):
        return self._conn.execute(sql, params).fetchone()

    def _write(self, sql: str, params=()) -> sqlite3.Cursor:
        if self.read_only:
            raise RuntimeError("read-only store: writes are primary-store only (docs/cross-store.md)")
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur

    def add_fact(self, content: str, category: str = "general", tags: str = "", origin: str | None = None,
                 trust: float | None = None, entities: list[str] | None = None, project: str | None = None) -> int:
        """Insert a fact and return its fact_id; on duplicate content (UNIQUE) return the existing fact_id untouched.
        Links extracted entities and rebuilds the category bank. origin (docs/provenance.md) records the writer;
        None keeps the row in the legacy 'unknown' bucket. trust overrides the store default (broad
        auto-extraction writes at BROAD_TRUST, docs/auto-extract.md). entities: a list of names links exactly
        those — no regex extraction, no alias recording (the cross-agent bundle import path, where the
        sender's entity names are authoritative, docs/dream-share.md); None (default) keeps the extraction
        behavior exactly. project (docs/project-facet.md) records the caller's project facet — set at write
        time by the caller, never inferred at read time; None keeps the row in the legacy NULL bucket."""
        with self._lock:
            content = content.strip()
            if not content:
                raise ValueError("content must not be empty")
            try:
                fact_id: int = self._write(
                    "INSERT INTO facts (content, category, tags, trust_score, origin, project) VALUES (?, ?, ?, ?, ?, ?)",
                    (content, category, tags, _clamp_trust(trust) if trust is not None else self.default_trust,
                     origin, project)).lastrowid  # type: ignore[assignment]
            except sqlite3.IntegrityError:
                return int(self._one("SELECT fact_id FROM facts WHERE content = ?", (content,))["fact_id"])
            if entities is None:
                self._link_entities(fact_id, content)
            else:
                self._link_explicit_entities(fact_id, entities)
            self._compute_hrr_vector(fact_id, content)
            return fact_id

    def add_facts(self, items: list, origin: str | None = None, project: str | None = None) -> dict:
        """Batch add: a list of content strings or {content, category?, tags?} objects.
        Validates every item first, then reuses add_fact per item (entity linking + HRR
        rebuild included), committing per item in order. A bad item (wrong type, empty
        content) raises ValueError naming the index and nothing executes. Duplicate
        content — already in the store or repeated within the batch (UNIQUE) — returns
        the existing fact_id, counted in 'duplicates' and still listed in 'fact_ids'.
        origin is stamped on every row the batch adds (docs/provenance.md); project on
        every row too (docs/project-facet.md).
        Returns {"added", "duplicates", "fact_ids"}."""
        prepared: list[tuple[str, str, str]] = []
        for i, item in enumerate(items):
            if isinstance(item, str):
                prepared.append((item, "general", ""))
            elif isinstance(item, dict):
                prepared.append((item.get("content") or "", item.get("category", "general"), item.get("tags", "")))
            else:
                raise ValueError(f"bad facts[{i}]: expected a string or an object with content")
        for i, (content, _category, _tags) in enumerate(prepared):
            if not content.strip():
                raise ValueError(f"bad facts[{i}]: content must not be empty")
        existing: set[int] = set()
        for content in {c for c, _c, _t in prepared}:
            row = self._one("SELECT fact_id FROM facts WHERE content = ?", (content,))
            if row is not None:
                existing.add(row["fact_id"])
        fact_ids: list[int] = []
        dup = 0
        for content, category, tags in prepared:
            fid = self.add_fact(content, category=category, tags=tags, origin=origin, project=project)
            if fid in fact_ids or fid in existing:
                dup += 1
            fact_ids.append(fid)
        return {"added": len(fact_ids) - dup, "duplicates": dup, "fact_ids": fact_ids}

    def update_fact(self, fact_id: int, content: str | None = None, trust_delta: float | None = None,
                    tags: str | None = None, category: str | None = None) -> bool:
        """Partially update a fact (trust clamped to [0, 1]). Returns True if the row existed."""
        with self._lock:
            if content is not None:
                # Same empty guard as add_fact: an empty row would merge into any other empty row
                # under UNIQUE(content), and the second such update would raise IntegrityError.
                content = content.strip()
                if not content:
                    raise ValueError("content must not be empty")
            row = self._one("SELECT fact_id, trust_score FROM facts WHERE fact_id = ?", (fact_id,))
            if row is None:
                return False
            changes = {col: val for col, val in {
                "content": content, "tags": tags, "category": category,
                "trust_score": _clamp_trust(row["trust_score"] + trust_delta) if trust_delta is not None else None,
            }.items() if val is not None}
            assignments = ", ".join(["updated_at = CURRENT_TIMESTAMP"] + [f"{col} = ?" for col in changes])
            self._write(f"UPDATE facts SET {assignments} WHERE fact_id = ?", [*changes.values(), fact_id])
            if content is not None:  # re-extract entities and recompute the HRR vector
                self._write("DELETE FROM fact_entities WHERE fact_id = ?", (fact_id,))
                self._link_entities(fact_id, content)
                self._compute_hrr_vector(fact_id, content)
            return True

    def remove_fact(self, fact_id: int) -> bool:
        """Delete a fact and its entity links. Returns True if the row existed."""
        with self._lock:
            row = self._one("SELECT fact_id FROM facts WHERE fact_id = ?", (fact_id,))
            if row is None:
                return False
            self._conn.execute("DELETE FROM fact_entities WHERE fact_id = ?", (fact_id,))
            self._write("DELETE FROM facts WHERE fact_id = ?", (fact_id,))
            return True

    # --- Session checkpoints (docs/checkpoint.md) ------------------------------
    # One active checkpoint per session: set replaces, show reads, clear deletes.
    # Checkpoint facts are category "checkpoint", tagged "checkpoint:<session>".

    def list_by_tag(self, tag: str, limit: int = 100) -> list[dict]:
        """Facts carrying the exact tag (tags is comma-separated), newest first.
        Tag lookup, not token recall — the checkpoint show surface. Read-only by
        tag is not a recall, so no retrieval recording (same convention as
        get_fact)."""
        clause, params = _tag_match(tag)
        with self._lock:
            rows = self._conn.execute(
                "SELECT fact_id, content, category, tags, trust_score, retrieval_count, helpful_count, "
                "created_at, updated_at FROM facts WHERE " + clause +
                " ORDER BY created_at DESC, fact_id DESC LIMIT ?", [*params, max(1, limit)]).fetchall()
            return [dict(r) for r in rows]

    def delete_by_tag(self, tag: str) -> int:
        """Delete every fact carrying the exact tag (and their entity links).
        ponytail: one statement at a time under the shared lock — checkpoint
        sets are <=8 rows; batch if it ever matters."""
        clause, params = _tag_match(tag)
        with self._lock:
            ids = [r["fact_id"] for r in self._conn.execute(
                f"SELECT fact_id FROM facts WHERE {clause}", params).fetchall()]
            for fid in ids:
                self._conn.execute("DELETE FROM fact_entities WHERE fact_id = ?", (fid,))
            if ids:
                self._write("DELETE FROM facts WHERE fact_id IN (" + ",".join("?" * len(ids)) + ")", ids)
            return len(ids)

    def set_checkpoint(self, session: str, facts: list[str], origin: str | None = None) -> dict:
        """Replace the session's active checkpoint: delete that session's existing
        checkpoint facts, then batch-add the new ones as category "checkpoint"
        tagged "checkpoint:<session>". One active checkpoint per session — the
        latest set is the whole story (docs/checkpoint.md). origin stamps the new
        rows (the calling writer; docs/provenance.md). Returns the add_facts
        result plus {session, replaced}."""
        if not 1 <= len(facts) <= 8:
            raise ValueError("checkpoint set takes 1-8 facts — a handoff, not a backup")
        if "," in session:
            # A comma in the session id would make the tag "checkpoint:a,b"
            # indistinguishable from two tags — the exact-match lookup then
            # crosses sessions.
            raise ValueError("checkpoint session ids must not contain a comma (tags are comma-separated)")
        session = session.strip()
        tag = f"checkpoint:{session}"
        replaced = self.delete_by_tag(tag)
        res = self.add_facts([{"content": f, "category": "checkpoint", "tags": tag} for f in facts], origin=origin)
        res["session"] = session
        res["replaced"] = replaced
        return res

    # --- Directory-scoped handoffs (docs/handoff.md) ---------------------------
    # The cross-session sibling of the checkpoint above: one active handoff per
    # SCOPE (the working directory, resolved by the caller — the CLI defaults to
    # realpath(cwd)), tagged "handoff:<scope>". A new session finds the previous
    # session's handoff by directory, without knowing the old session id.

    def set_handoff(self, scope: str, facts: list[str], origin: str | None = None) -> dict:
        """Replace the scope's active handoff: delete that scope's existing
        handoff facts, then batch-add the new ones as category "handoff" tagged
        "handoff:<scope>". One active handoff per scope — the latest set is the
        whole story (docs/handoff.md). Same 1-8 line bound and comma rule as
        set_checkpoint. origin stamps the new rows (docs/provenance.md).
        Returns the add_facts result plus {scope, replaced}."""
        if not 1 <= len(facts) <= 8:
            raise ValueError("handoff set takes 1-8 facts — a handoff, not a backup")
        if "," in scope:
            # Same rule as set_checkpoint: a comma in the scope would make the
            # tag "handoff:a,b" indistinguishable from two tags — the exact-match
            # lookup then crosses scopes.
            raise ValueError("handoff scopes must not contain a comma (tags are comma-separated)")
        scope = scope.strip()
        tag = f"handoff:{scope}"
        replaced = self.delete_by_tag(tag)
        res = self.add_facts([{"content": f, "category": "handoff", "tags": tag} for f in facts], origin=origin)
        res["scope"] = scope
        res["replaced"] = replaced
        return res

    def promote_checkpoint(self, session: str, scope: str) -> dict:
        """Promote a session's checkpoint to the scope's handoff: MOVE (retag)
        the session's checkpoint rows to category "handoff" tagged
        "handoff:<scope>", then delete the scope's other handoff rows.

        Move, not copy: add_facts dedupes on UNIQUE(content) and returns the
        existing row untouched — a copied line identical to its checkpoint row
        would come back as a 'duplicate' and never carry the handoff tag, so
        the handoff would silently miss it. Moving keeps content, entities,
        vectors, origin, and timestamps: the handoff's age IS the checkpoint's
        age (docs/handoff.md).

        Order is the safety: retag FIRST, then delete the scope's other handoff
        rows excluding the moved ones — a double promote (shutdown firing twice)
        finds no checkpoint rows on the second call and is a no-op that keeps
        the handoff. A session with no checkpoint is likewise a no-op (the
        previous handoff survives). Returns {session, scope, promoted, replaced}."""
        if "," in session:
            raise ValueError("checkpoint session ids must not contain a comma (tags are comma-separated)")
        if "," in scope:
            raise ValueError("handoff scopes must not contain a comma (tags are comma-separated)")
        session = session.strip()
        scope = scope.strip()
        with self._lock:
            clause, params = _tag_match(f"checkpoint:{session}")
            ids = [r["fact_id"] for r in self._conn.execute(
                f"SELECT fact_id FROM facts WHERE {clause}", params).fetchall()]
            if not ids:
                # Nothing to promote: a pure no-op — the scope's existing handoff
                # (an earlier promote's moved rows or an explicit handoff set)
                # is untouched. This is what makes a double shutdown safe.
                return {"session": session, "scope": scope, "promoted": 0, "replaced": 0}
            holders = ",".join("?" * len(ids))
            self._write(f"UPDATE facts SET category = 'handoff', tags = ? WHERE fact_id IN ({holders})",
                        [f"handoff:{scope}", *ids])
            promoted = len(ids)
            # The scope's previous handoff rows (an earlier promote's moved rows
            # or an explicit handoff set) — everything except the rows just
            # retagged. Entity links go with them, same as delete_by_tag.
            hclause, hparams = _tag_match(f"handoff:{scope}")
            holders = ",".join("?" * len(ids))
            old = [r["fact_id"] for r in self._conn.execute(
                f"SELECT fact_id FROM facts WHERE {hclause} AND fact_id NOT IN ({holders})",
                [*hparams, *ids]).fetchall()]
            for fid in old:
                self._conn.execute("DELETE FROM fact_entities WHERE fact_id = ?", (fid,))
            replaced = len(old)
            if old:
                holders = ",".join("?" * len(old))
                self._write(f"DELETE FROM facts WHERE fact_id IN ({holders})", old)
        return {"session": session, "scope": scope, "promoted": promoted, "replaced": replaced}

    def supersede(self, fact_id: int, content: str, category: str | None = None,
                  tags: str | None = None, origin: str | None = None) -> dict:
        """Replace a fact: insert a replacement (normal add semantics — entities
        are extracted from the new content) and point the old row at it.
        Superseded rows are hidden from recall (search/probe/related/brief/list)
        but stay readable via get_fact, which now returns superseded_by /
        superseded_at (docs/supersede.md). Superseding an already-superseded
        fact re-points it (single-hop history). Two committed steps (add, then
        mark): a crash between them leaves a resolvable duplicate, never an
        orphaned replacement. Raises KeyError for an unknown id, ValueError if
        the content is empty or matches the target's or any other fact's
        content exactly (the UNIQUE path would otherwise hand back a foreign
        fact_id as the 'replacement')."""
        content = (content or "").strip()
        if not content:
            raise ValueError("supersede content must not be empty")
        with self._lock:
            row = self._one("SELECT fact_id FROM facts WHERE fact_id = ?", (fact_id,))
            if row is None:
                raise KeyError(f"fact {fact_id} not found")
            dup = self._one("SELECT fact_id FROM facts WHERE content = ? AND fact_id != ?",
                            (content, fact_id))
        if dup is not None:
            raise ValueError(f"supersede content matches fact {dup['fact_id']} exactly — "
                             f"remove that fact or use 'update' instead")
        new_id = self.add_fact(content, category=category or "general", tags=tags or "", origin=origin)
        if new_id == fact_id:
            # Race: the target's own content changed to ours between the dup check
            # and the insert (the UNIQUE path returned the target itself).
            raise ValueError("supersede content matches the fact's current content — nothing to change")
        with self._lock:
            self._write("UPDATE facts SET superseded_by = ?, superseded_at = CURRENT_TIMESTAMP "
                        "WHERE fact_id = ?", (new_id, fact_id))
            ts = self._one("SELECT superseded_at FROM facts WHERE fact_id = ?", (fact_id,))["superseded_at"]
        return {"superseded_fact_id": fact_id, "new_fact_id": new_id, "superseded_at": ts}

    def merge_fact(self, from_fact_id: int, into_fact_id: int) -> dict:
        """Fold `from` into `into` atomically (docs/merge.md): content is the
        survivor's plus the from's (newline-joined concat — no rewrite; 'update'
        rewrites afterwards if wanted), trust is the max, entities and tags are
        the union, and the from row (and its links) is deleted. `into`'s
        fact_id survives; the merged row is returned. One transaction: a
        failure anywhere leaves the store unchanged — no entity link the from
        fact owned is ever silently dropped (the hazard update+remove has).
        Raises KeyError for an unknown id, ValueError for identical ids, for a
        superseded participant (superseded rows are history — 'show' them
        first) or when the merged content already is another fact."""
        if from_fact_id == into_fact_id:
            raise ValueError("from and into must be distinct facts")
        with self._lock:
            a = self._one("SELECT fact_id, content, tags, trust_score, superseded_by "
                          "FROM facts WHERE fact_id = ?", (from_fact_id,))
            b = self._one("SELECT fact_id, content, tags, trust_score, superseded_by "
                          "FROM facts WHERE fact_id = ?", (into_fact_id,))
            if a is None:
                raise KeyError(f"fact {from_fact_id} not found")
            if b is None:
                raise KeyError(f"fact {into_fact_id} not found")
            if a["superseded_by"] is not None:
                raise ValueError(f"fact {from_fact_id} is superseded (history) — "
                                 f"'show' it first; merge acts on live facts")
            if b["superseded_by"] is not None:
                raise ValueError(f"fact {into_fact_id} is superseded (history) — "
                                 f"'show' it first; merge acts on live facts")
            merged = b["content"] + "\n" + a["content"]
            dup = self._one("SELECT fact_id FROM facts WHERE content = ? AND fact_id != ?",
                            (merged, into_fact_id))
            if dup is not None:
                raise ValueError(f"merged content matches fact {dup['fact_id']} exactly — "
                                 f"remove that fact first")

            def taglist(t: str | None) -> list[str]:
                return [x.strip() for x in (t or "").split(",") if x.strip()]
            tags = ",".join(dict.fromkeys(taglist(b["tags"]) + taglist(a["tags"])))
            trust = max(a["trust_score"], b["trust_score"])
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    "UPDATE facts SET content = ?, trust_score = ?, tags = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE fact_id = ?",
                    (merged, trust, tags, into_fact_id))
                for (entity_id,) in self._conn.execute(
                        "SELECT entity_id FROM fact_entities WHERE fact_id = ?",
                        (from_fact_id,)).fetchall():
                    self._conn.execute(
                        "INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)",
                        (into_fact_id, entity_id))
                self._conn.execute("DELETE FROM fact_entities WHERE fact_id = ?", (from_fact_id,))
                self._conn.execute("DELETE FROM facts WHERE fact_id = ?", (from_fact_id,))
                self._conn.commit()
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise
            self._compute_hrr_vector(into_fact_id, merged)
        row = self.get_fact(into_fact_id)
        if row is None:
            raise KeyError(f"fact {into_fact_id} not found")  # unreachable: we just committed it
        return row

    def list_facts(self, category: str | None = None, min_trust: float = 0.0, limit: int = 50,
                   since: str | None = None, order: str = "trust", include_superseded: bool = False,
                   origin: str | None = None, exclude_origin: str | None = None) -> list[dict]:
        """Browse facts, optionally filtered by category / min trust / since
        (ISO date/datetime UTC or relative 30m/2h/7d/2w — facts created at or
        after it). Since filters on created_at, which only the write path
        sets — updates don't move it. Order: trust (default, trust_score DESC),
        retrieval (retrieval_count DESC), recent (created_at DESC), stale
        (updated_at ASC). Superseded rows are hidden by default;
        include_superseded shows them (docs/supersede.md). origin includes only
        one writer's rows; exclude_origin drops one writer but keeps legacy
        NULL-origin rows (docs/provenance.md)."""
        order_map = {"trust": "trust_score DESC", "retrieval": "retrieval_count DESC",
                     "recent": "created_at DESC", "stale": "updated_at ASC"}
        if order not in order_map:
            raise ValueError(f"order must be one of {sorted(order_map)}")
        with self._lock:
            category_clause = "AND category = ? " if category is not None else ""
            since_clause = "AND created_at >= ? " if since is not None else ""
            superseded_clause = "" if include_superseded else "AND superseded_by IS NULL "
            origin_clause = "AND origin = ? " if origin is not None else ""
            exclude_origin_clause = "AND (origin IS NULL OR origin != ?) " if exclude_origin else ""
            params = [min_trust] + ([category] if category is not None else []) \
                     + ([_parse_since(since)] if since is not None else []) \
                     + ([origin] if origin is not None else []) \
                     + ([exclude_origin] if exclude_origin else []) + [limit]
            sql = (f"SELECT fact_id, content, category, tags, trust_score, retrieval_count, helpful_count, "
                   f"created_at, updated_at, superseded_by, superseded_at, origin, project "
                   f"FROM facts WHERE trust_score >= ? {superseded_clause}{category_clause}{since_clause}"
                   f"{origin_clause}{exclude_origin_clause}"
                   f"ORDER BY {order_map[order]} LIMIT ?")
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def record_pool(self, size: int, fallback: bool = False, query: str | None = None) -> None:
        """Upsert today's (UTC) pool-size row — retrieval telemetry for the #8
        semantic-recall decision gate (docs/pool-counters.md). `fallback` marks
        degraded keyword-only searches (docs/fallback-counter.md). pool_stats
        stays bounded by construction: one row per UTC day, no query text.
        A zero-pool search additionally logs its normalized query to
        query_misses (miss telemetry — docs/query-misses.md): one row per UTC
        day + query, 30-day retention pruned in the same write.
        Telemetry only — callers wrap this so a failure never fails the search."""
        with self._lock:
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            self._write(
                "INSERT INTO pool_stats (day, searches, zero_pools, sum_pool, min_pool, max_pool, fallback_searches) "
                "VALUES (?, 1, ?, ?, ?, ?, ?) "
                "ON CONFLICT(day) DO UPDATE SET searches = searches + 1, "
                "zero_pools = zero_pools + excluded.zero_pools, "
                "sum_pool = sum_pool + excluded.sum_pool, "
                "min_pool = MIN(min_pool, excluded.min_pool), "
                "max_pool = MAX(max_pool, excluded.max_pool), "
                "fallback_searches = fallback_searches + excluded.fallback_searches",
                (day, 1 if size == 0 else 0, size, size, size, 1 if fallback else 0))
            if size == 0 and query is not None:
                q = " ".join(query.lower().split())[:200]  # normalize: case, whitespace, 200-char cap (query-misses.md)
                if q:  # ponytail: whitespace-only query normalizes to '' — skip the empty miss row
                    self._write(
                        "INSERT INTO query_misses (day, query) VALUES (?, ?) "
                        "ON CONFLICT(day, query) DO UPDATE SET count = count + 1, ts = CURRENT_TIMESTAMP",
                        (day, q))
                    self._write("DELETE FROM query_misses WHERE day < date('now', '-30 days')")

    def record_filler_skip(self) -> None:
        """Count one filler-gated search (docs/filler-gate.md): the query never
        reached _search, so pool_stats/query_misses never saw it — this is its
        only trace. One row per UTC day, 30-day retention pruned in the same
        write (same bounded-by-construction discipline as pool_stats). Telemetry
        only — callers wrap this so a failure never fails the search."""
        with self._lock:
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            self._write(
                "INSERT INTO filler_stats (day, skips) VALUES (?, 1) "
                "ON CONFLICT(day) DO UPDATE SET skips = skips + 1",
                (day,))
            self._write("DELETE FROM filler_stats WHERE day < date('now', '-30 days')")

    def stats(self) -> dict:
        """Orientation aggregates: total facts, entity count, category mix,
        trust buckets (0.3/0.5/0.7 cuts), and the stale hygiene count
        (trust < 0.5 and updated_at older than 30 days). Read-only, no params.
        pools: trailing-7-day retrieval telemetry — zero-pool rate, weighted
        avg pool, max pool (docs/pool-counters.md).
        misses: top-10 zero-pool queries over the trailing 7 days
        (docs/query-misses.md); empty list when the table is empty.
        filler: trailing-7-day filler-gate skip count (docs/filler-gate.md) —
        always present (0-shaped when no gated search has run).
        by_project: the per-project facet breakdown (docs/project-facet.md),
        same shape as by_origin — legacy rows count under 'null'."""
        with self._lock:
            total = self._one("SELECT COUNT(*) AS n FROM facts")["n"]
            entities = self._one("SELECT COUNT(*) AS n FROM entities")["n"]
            by_category = {r["category"]: r["n"] for r in self._conn.execute(
                "SELECT category, COUNT(*) AS n FROM facts GROUP BY category")}
            by_origin = {"null" if r["origin"] is None else r["origin"]: r["n"] for r in self._conn.execute(
                "SELECT origin, COUNT(*) AS n FROM facts GROUP BY origin")}
            by_project = {"null" if r["project"] is None else r["project"]: r["n"] for r in self._conn.execute(
                "SELECT project, COUNT(*) AS n FROM facts GROUP BY project")}
            trust_buckets = {}
            for label, lo, hi in (("0.0-0.3", 0.0, 0.3), ("0.3-0.5", 0.3, 0.5),
                                  ("0.5-0.7", 0.5, 0.7), ("0.7+", 0.7, 1.01)):
                n = self._one("SELECT COUNT(*) AS n FROM facts WHERE trust_score >= ? AND trust_score < ?",
                              (lo, hi))["n"]
                if n:
                    trust_buckets[label] = n
            stale = self._one(
                "SELECT COUNT(*) AS n FROM facts WHERE trust_score < 0.5 AND updated_at <= datetime('now', '-30 days')")["n"]
            pools_row = self._conn.execute(
                "SELECT COUNT(*) AS days, COALESCE(SUM(searches), 0) AS searches, "
                "COALESCE(SUM(zero_pools), 0) AS zero_pools, COALESCE(SUM(sum_pool), 0) AS sum_pool, "
                "COALESCE(MAX(max_pool), 0) AS max_pool, "
                "COALESCE(SUM(fallback_searches), 0) AS fallback_searches "
                "FROM pool_stats WHERE day >= date('now', '-6 days')").fetchone()
            if pools_row["searches"]:
                pools = {"days": pools_row["days"], "searches": pools_row["searches"],
                         "zero_pool_rate": round(pools_row["zero_pools"] / pools_row["searches"], 4),
                         "fallback_rate": round(pools_row["fallback_searches"] / pools_row["searches"], 4),
                         "avg_pool": round(pools_row["sum_pool"] / pools_row["searches"], 2),
                         "max_pool": pools_row["max_pool"]}
            else:
                pools = {"days": 0, "searches": 0, "zero_pool_rate": None,
                         "fallback_rate": None, "avg_pool": None, "max_pool": None}
            misses = [
                {"query": r["query"], "count": r["count"], "last_day": r["last_day"]}
                for r in self._conn.execute(
                    "SELECT query, SUM(count) AS count, MAX(day) AS last_day FROM query_misses "
                    "WHERE day >= date('now', '-6 days') "
                    "GROUP BY query ORDER BY count DESC, query LIMIT 10")]
            # Broad auto-extract population (docs/auto-extract.md): rows written by
            # the broad patterns carry a -broad origin suffix. sub_floor sits below
            # the 0.3 recall floor (search-invisible until feedback promotes them);
            # promoted is at/above floor, capped at BROAD_PROMOTION_CAP so broad
            # facts never outrank stated facts. Always present (zero-shaped when
            # the store has no broad rows) so the key is stable for consumers.
            broad_total = self._one("SELECT COUNT(*) AS n FROM facts WHERE origin LIKE '%-broad'")["n"]
            broad_sub = self._one(
                "SELECT COUNT(*) AS n FROM facts WHERE origin LIKE '%-broad' AND trust_score < 0.3")["n"]
            broad = {"total": broad_total, "sub_floor": broad_sub,
                     "promoted": broad_total - broad_sub, "cap": BROAD_PROMOTION_CAP}
            # Board-harvest population (docs/distill.md): rows written by the
            # capture pipeline carry a board: origin prefix. Harvested facts land
            # AT the 0.3 recall floor (recallable + rateable from day one — the
            # broad-extract lesson); promoted = feedback pushed them above the floor,
            # sub_floor = unhelpful feedback pushed them below. Always present
            # (zero-shaped when the store has no board rows) so the key is stable.
            board_total = self._one("SELECT COUNT(*) AS n FROM facts WHERE origin LIKE 'board:%'")["n"]
            board_sub = self._one(
                "SELECT COUNT(*) AS n FROM facts WHERE origin LIKE 'board:%' AND trust_score < 0.3")["n"]
            board_prom = self._one(
                "SELECT COUNT(*) AS n FROM facts WHERE origin LIKE 'board:%' AND trust_score > 0.3")["n"]
            board = {"total": board_total, "sub_floor": board_sub, "promoted": board_prom}
            filler_skips_7d = self._one(
                "SELECT COALESCE(SUM(skips), 0) AS n FROM filler_stats "
                "WHERE day >= date('now', '-6 days')")["n"]
            return {"total": total, "entities": entities, "by_category": by_category,
                    "by_origin": by_origin, "by_project": by_project,
                    "trust_buckets": trust_buckets, "stale_count": stale, "pools": pools,
                    "misses": misses, "broad": broad, "board": board, "filler": {"skips_7d": filler_skips_7d}}

    def fact_id_for_content(self, content: str) -> int | None:
        """The fact_id of the row whose content is exactly this string, else None.
        Read-only lookup on the UNIQUE(content) dedup key — lets callers preview
        duplicates without writing (the board distiller's dry-run, docs/distill.md)."""
        with self._lock:
            row = self._one("SELECT fact_id FROM facts WHERE content = ?", (content.strip(),))
            return int(row["fact_id"]) if row is not None else None

    def get_fact(self, fact_id: int) -> dict | None:
        """Read one fact by id: the full row plus its linked entities (name + aliases).
        None if the id is unknown — callers surface the shared 'not found' contract
        (same as remove/update/feedback). Read-only by id is not a recall, so no
        retrieval recording (retrieval_count tracks recall, not lookups)."""
        with self._lock:
            row = self._one(
                "SELECT fact_id, content, category, tags, trust_score, retrieval_count, "
                "helpful_count, created_at, updated_at, superseded_by, superseded_at, origin, project "
                "FROM facts WHERE fact_id = ?", (fact_id,))
            if row is None:
                return None
            out = dict(row)
            ents = self._conn.execute(
                "SELECT e.name, e.aliases FROM entities e "
                "JOIN fact_entities fe ON fe.entity_id = e.entity_id "
                "WHERE fe.fact_id = ? ORDER BY e.entity_id", (fact_id,)).fetchall()
            out["entities"] = [
                {"name": r["name"],
                 "aliases": [a.strip() for a in (r["aliases"] or "").split(",") if a.strip()]}
                for r in ents]
            return out

    def list_entities(self, top: int = 20) -> list[dict]:
        """List entities with their linked-fact count and aliases — entity discovery for
        probe/related/reason/brief/drift, which take an entity name but have no name-listing
        surface. One dict per entity ({name, aliases, fact_count}), sorted by fact_count desc,
        then name asc; capped at ``top``. LEFT JOIN: fact_count 0 is legal — orphaned entity
        rows (after fact deletion) must not be dropped. Read-only, not a recall, so no
        retrieval recording (the same convention as get_fact)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT e.name, e.aliases, COUNT(fe.fact_id) AS fact_count "
                "FROM entities e LEFT JOIN fact_entities fe ON fe.entity_id = e.entity_id "
                "GROUP BY e.entity_id "
                "ORDER BY fact_count DESC, e.name ASC LIMIT ?", (max(1, top),)).fetchall()
            return [
                {"name": r["name"],
                 "aliases": [a.strip() for a in (r["aliases"] or "").split(",") if a.strip()],
                 "fact_count": r["fact_count"]}
                for r in rows]

    def prune_orphan_entities(self) -> int:
        """Delete entity rows with zero linked facts — the true orphans a fact deletion
        leaves behind. Single-fact entities are NOT pruned: they are just young, and
        pruning them loses probe fanout (docs/hygiene.md). Returns the number deleted;
        the only write the hygiene action performs."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM entities WHERE entity_id NOT IN (SELECT entity_id FROM fact_entities)")
            return cur.rowcount or 0

    def reextract_entities(self, fact_id: int | None = None, dry_run: bool = False) -> dict:
        """Rebuild entity links from fact content — the cleanup path for links written
        by the old over-extracting resolver (docs/reextract.md). For each target fact:
        delete its fact_entities links, re-run extraction on the content, re-link;
        entities left with zero links are then pruned. fact_id=None targets every LIVE
        (non-superseded) fact.

        Skip rule: facts linked to any NAMESPACED entity (a name containing ':') are
        left untouched — those links were written explicitly (dream-share bundle import,
        docs/dream-share.md) and regex re-extraction would drop the peer namespace and
        cross-wire the shared key space.

        dry_run computes the diff WITHOUT writing: names resolve against existing
        entities only (nothing is created), and the report carries the number of facts
        whose link set would change plus the top entity names that would be dropped.
        Returns {"mode", "facts_scanned", ...} — apply adds "facts_reextracted" and
        "orphans_pruned"; dry_run adds "facts_would_change", "links_dropped",
        "links_would_add" (incl. names that would be created), "top_dropped"."""
        with self._lock:
            if fact_id is not None:
                rows = self._conn.execute(
                    "SELECT fact_id, content FROM facts WHERE fact_id = ? AND superseded_at IS NULL",
                    (fact_id,)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT fact_id, content FROM facts WHERE superseded_at IS NULL").fetchall()
            current = {r["fact_id"]: {fe["entity_id"] for fe in self._conn.execute(
                "SELECT entity_id FROM fact_entities WHERE fact_id = ?", (r["fact_id"],))}
                for r in rows}
            # namespaced links mark dream-share (or otherwise explicit) facts — never touch
            named = {r["entity_id"]: r["name"] for r in
                     self._conn.execute("SELECT entity_id, name FROM entities").fetchall()}
            targets = [r for r in rows
                       if not any(":" in named.get(eid, "") for eid in current[r["fact_id"]])]
            skipped = len(rows) - len(targets)

            dropped_counts: dict[str, int] = {}
            changed = dropped = would_add = 0
            for r in targets:
                content = r["content"]
                aka_spans = tuple(m.span() for m in _RE_AKA.finditer(content))
                names = [m.group(1).strip() for m in _RE_AKA.finditer(content)
                         if m.group(1).strip() and m.group(2).strip()
                         and m.group(1).strip().lower() != m.group(2).strip()]
                names += self._extract_entities(content, aka_spans)
                new_ids, unresolved = set(), []
                for name in names:
                    row = None
                    for sql in _ENTITY_LOOKUPS:
                        row = self._one(sql, (name,))
                        if row is not None:
                            break
                    if row is None:
                        unresolved.append(name)
                    else:
                        new_ids.add(int(row["entity_id"]))
                cur_ids = current[r["fact_id"]]
                if new_ids != cur_ids or unresolved:
                    changed += 1
                for eid in cur_ids - new_ids:
                    n = named.get(eid, "?")
                    dropped_counts[n] = dropped_counts.get(n, 0) + 1
                dropped += len(cur_ids - new_ids)
                would_add += len(new_ids - cur_ids) + len(unresolved)

            if dry_run:
                top = [{"name": n, "facts": c} for n, c in
                       sorted(dropped_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]]
                return {"mode": "dry_run", "facts_scanned": len(rows), "skipped_namespaced": skipped,
                        "facts_would_change": changed, "links_dropped": dropped,
                        "links_would_add": would_add, "top_dropped": top}

            reextracted = 0
            for r in targets:
                self._write("DELETE FROM fact_entities WHERE fact_id = ?", (r["fact_id"],))
                self._link_entities(r["fact_id"], r["content"])
                reextracted += 1
            pruned = self.prune_orphan_entities()
            return {"mode": "apply", "facts_scanned": len(rows), "skipped_namespaced": skipped,
                    "facts_reextracted": reextracted, "orphans_pruned": pruned}

    def record_feedback(self, fact_id: int, helpful: bool) -> dict:
        """Adjust trust asymmetrically: helpful -> +0.05 and helpful_count += 1; unhelpful -> -0.10.
        Returns {fact_id, old_trust, new_trust, helpful_count}. Raises KeyError if fact_id is unknown."""
        with self._lock:
            row = self._one("SELECT fact_id, trust_score, helpful_count, origin FROM facts WHERE fact_id = ?", (fact_id,))
            if row is None:
                raise KeyError(f"fact_id {fact_id} not found")
            old_trust: float = row["trust_score"]
            new_trust = _clamp_trust(old_trust + (_HELPFUL_DELTA if helpful else _UNHELPFUL_DELTA))
            # Broad auto-extracted facts are promotion-capped (docs/auto-extract.md):
            # they join recall at the floor but never outrank a stated fact until a
            # stated re-confirmation supersedes them.
            if helpful and isinstance(row["origin"], str) and row["origin"].endswith("-broad"):
                new_trust = min(new_trust, BROAD_PROMOTION_CAP)
            increment = 1 if helpful else 0
            self._write("UPDATE facts SET trust_score = ?, helpful_count = helpful_count + ?, "
                        "updated_at = CURRENT_TIMESTAMP WHERE fact_id = ?", (new_trust, increment, fact_id))
            return {"fact_id": fact_id, "old_trust": old_trust, "new_trust": new_trust, "helpful_count": row["helpful_count"] + increment}

    def record_feedbacks(self, fact_ids: list, helpful: bool) -> list:
        """Apply the same feedback to each fact_id; per-item continue-on-error (an unknown id
        is reported, not raised). Returns the per-item record_feedback outputs with "ok"
        added, bad ids as {"fact_id", "ok": False, "error"} (docs/batch.md)."""
        results: list[dict] = []
        for fid in fact_ids:
            fid = int(fid)
            try:
                out = self.record_feedback(fid, helpful=helpful)
                out["ok"] = True
                results.append(out)
            except KeyError as e:
                results.append({"fact_id": fid, "ok": False, "error": str(e.args[0]) if e.args else f"fact_id {fid} not found"})
        return results

    def _extract_entities(self, text: str, aka_spans: tuple = ()) -> list[str]:
        """Regex entity candidates, deduplicated case-insensitively in first-seen order.
        Single-word captures are stoplist-filtered; multi-word captures are dropped when they start with a
        stopword (sentence-initial junk); quoted terms are kept verbatim. Matches inside AKA spans are
        excluded — _link_entities handles those as primary + alias."""
        def outside(m: re.Match) -> bool:
            return not any(a <= m.start() and m.end() <= b for a, b in aka_spans)
        raw = []
        for m in _RE_MULTI_WORD_ENTITY.finditer(text):
            if outside(m) and m.group(1).lower().split()[0] not in _ENTITY_STOPWORDS:
                raw.append(m.group(1))
        for m in _RE_SINGLE_WORD_ENTITY.finditer(text):
            name = m.group(1)
            # all-caps words (BUNDLES, LLM, SQL) — and acronym plurals (APIs, CSVs, PWAs) — are
            # acronyms/screaming, not proper nouns; a trailing 's' on an all-caps stem is a plural
            stem = name[:-1] if name.endswith("s") else name
            if outside(m) and name.lower() not in _ENTITY_STOPWORDS and any(c.islower() for c in stem[1:]):
                raw.append(name)
        for pattern in _RE_QUOTED:
            raw += [m.group(1) for m in pattern.finditer(text) if outside(m)]
        uniq: dict[str, str] = {}  # lower-cased key -> first-seen spelling, insertion-ordered
        for name in filter(None, (n.strip() for n in raw)):
            if len(name) > _ENTITY_MAX_CHARS or len(name.split()) > _ENTITY_MAX_WORDS:
                continue  # run-on prose span swallowed by a quote/contraction, not an entity name
            uniq.setdefault(name.lower(), name)
        return list(uniq.values())

    def _link_entities(self, fact_id: int, content: str) -> None:
        """Extract entities from content, resolve/create them, and link each to the fact.
        'X aka Y' links ONE entity (X) and records Y as its alias, so either name resolves to the same entity."""
        aka_spans = tuple(m.span() for m in _RE_AKA.finditer(content))
        for m in _RE_AKA.finditer(content):
            primary, alias = m.group(1).strip(), m.group(2).strip()
            if primary and alias and primary.lower() != alias.lower():
                entity_id = self._resolve_entity(primary)
                self._add_alias(entity_id, alias)
                self._write("INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)", (fact_id, entity_id))
        for name in self._extract_entities(content, aka_spans):
            self._write("INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)",
                        (fact_id, self._resolve_entity(name)))

    def _link_explicit_entities(self, fact_id: int, names: list[str]) -> None:
        """Link the given entity names verbatim: no regex extraction, no AKA clauses, no alias
        recording. Each name resolves via _resolve_entity (exact NOCASE → alias → create), so a
        case variant joins the canonical entity. The cross-agent bundle import path uses this —
        the sender's (namespaced) entity list is authoritative, and re-extracting from the content
        would recreate un-namespaced entities and cross-wire the shared key space
        (docs/dream-share.md)."""
        for name in names:
            name = name.strip()
            if name:
                self._write("INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)",
                            (fact_id, self._resolve_entity(name)))

    def _resolve_entity(self, name: str) -> int:
        """Return the entity_id for a case-insensitive name or alias match, creating the entity if absent."""
        for sql in _ENTITY_LOOKUPS:
            row = self._one(sql, (name,))
            if row is not None:
                return int(row["entity_id"])
        return int(self._write("INSERT INTO entities (name) VALUES (?)", (name,)).lastrowid)  # type: ignore[arg-type]

    def _add_alias(self, entity_id: int, alias: str) -> None:
        """Append a comma-separated alias if not already present (case-insensitive)."""
        row = self._one("SELECT aliases FROM entities WHERE entity_id = ?", (entity_id,))
        existing = {a.strip().lower() for a in (row["aliases"] or "").split(",") if a.strip()}
        if alias.strip().lower() in existing:
            return
        self._write("UPDATE entities SET aliases = ? WHERE entity_id = ?",
                    (f"{row['aliases']},{alias}".lstrip(",") if row["aliases"] else alias, entity_id))

    def _compute_hrr_vector(self, fact_id: int, content: str) -> None:
        """Compute and store the HRR vector for a fact (linked entities as roles). No-op without numpy."""
        if not self._hrr_available:
            return
        entities = [row["name"] for row in self._conn.execute(_ENTITY_NAMES_SQL, (fact_id,)).fetchall()]
        blob = hrr.phases_to_bytes(hrr.encode_fact(content, entities, self.hrr_dim))
        self._write("UPDATE facts SET hrr_vector = ? WHERE fact_id = ?", (blob, fact_id))

    def _backfill_vectors(self) -> None:
        """Compute HRR vectors for facts that lack one (pre-HRR imports, or rows written while numpy was
        unavailable). No-op when nothing is missing."""
        if not self._hrr_available:
            return
        rows = self._conn.execute("SELECT fact_id, content FROM facts WHERE hrr_vector IS NULL").fetchall()
        if not rows:
            return
        for row in rows:
            self._compute_hrr_vector(row["fact_id"], row["content"])

    @classmethod
    def release_all_under(cls, directory: "str | Path") -> int:
        """Force-close every shared connection whose database lives under ``directory``; returns the count.
        close() is refcount-driven, so a live holder (e.g. an agent's provider) keeps a profile's SQLite handle
        open, which on Windows makes rmtree of the profile fail. The directory is going away, so later use by a
        stale holder is expected to fail.

        That is exactly what a profile delete must break on Windows: the desktop's main ``serve`` process
        opens ``tiberius_store.db`` for every known profile, and ``rmtree`` of the profile directory fails
        with ``WinError 32`` while any of those handles is open (#88347). In a process that holds none (e.g.
        the CLI deleting from outside serve) this is a harmless no-op returning 0.
        """
        root = os.path.normcase(str(Path(directory).expanduser().resolve())) + os.sep
        with cls._shared_guard:
            doomed = [cls._shared.pop(key) for key in list(cls._shared) if os.path.normcase(key).startswith(root)]
            for entry in doomed:
                try:
                    with entry["lock"]:
                        entry["conn"].close()
                except Exception:
                    pass  # an already-closed/broken connection must not abort releasing siblings
        return len(doomed)

    def close(self) -> None:
        """Release this instance's reference; the connection closes with the last holder. Idempotent."""
        with MemoryStore._shared_guard:
            entry = getattr(self, "_entry", None)
            if entry is None:
                return
            entry["refs"] -= 1
            if entry["refs"] <= 0:
                try:
                    entry["conn"].close()
                finally:
                    # Pop only OUR entry: after release_all_under() a same-path store may have
                    # registered a FRESH entry under this key; a stale late close() must not evict it.
                    # See #88347.
                    if MemoryStore._shared.get(self._key) is entry:
                        MemoryStore._shared.pop(self._key, None)
            self._entry = None

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# Regex fact extraction: (patterns, category) — user preferences -> user_pref, decisions -> project.
# Shared by the Hermes plugin (session-end auto-extract) and the CLI (`extract` command), so every
# harness extracts with the same heuristics.
_EXTRACT_PATTERNS = (
    ([re.compile(r'\bI\s+(?:prefer|like|love|use|want)\s+(.+)', re.IGNORECASE),
      re.compile(r'\bmy\s+(?:favorite|preferred|default)\s+\w+\s+is\s+(.+)', re.IGNORECASE),
      re.compile(r'\bI\s+(?:always|never|usually)\s+(.+)', re.IGNORECASE)], "user_pref"),
    ([re.compile(r'\bwe\s+(?:decided|agreed|chose)\s+(?:to\s+)?(.+)', re.IGNORECASE),
      re.compile(r'\bthe\s+project\s+(?:uses|needs|requires)\s+(.+)', re.IGNORECASE)], "project"),
)

# Broad declaratives (docs/auto-extract.md): sentence-anchored (the caller splits into
# sentences and matches at the start of each), so a mid-message "x is y" never fires.
# Written at BROAD_TRUST — below the 0.3 recall floor — until feedback promotes them.
_BROAD_EXTRACT_PATTERNS = (
    ([re.compile(r'^the\s+[\w-]{1,30}(?:\s+[\w-]{1,30}){0,2}\s+(?:is|are)\s+\S[^\n?]{0,197}', re.IGNORECASE)], "project"),
    ([re.compile(r'^we\s+use\s+[\w.-]+\s+(?:for|as)\s+\S[^\n?]{0,97}', re.IGNORECASE)], "project"),
    ([re.compile(r'^\w[\w -]{1,39}\s+(?:runs on|lives at|is)\s+\S[^\n?]{0,117}', re.IGNORECASE)], "project"),
    ([re.compile(r'^i\s+work\s+(?:on|with)\s+\S[^\n?]{0,77}', re.IGNORECASE)], "user_pref"),
)

# Ephemeral states are not durable facts ("I'm tired", "we're going to…", "I think…").
_EPHEMERAL_HEADS = re.compile(
    r'^(?:i\s+)?(?:feel|feels|feeling|am|is|are)\s+(?:tired|busy|going|trying|thinking|hoping|worried|excited|sick|late)\b'
    r'|^(?:just|about to|maybe|probably|i\s+think|i\s+guess)\b',
    re.IGNORECASE,
)

_SENTENCE_SPLIT = re.compile(r'(?<=[.!?])\s+')


def extract_statements(text: str, broad: bool = False) -> list[tuple[str, str, float]]:
    """(statement, category, trust) pairs in one message, ready for add_fact.

    Stores the matched statement, not the whole message: conversational preambles
    ("sure, but I don't think...") are not a fact. (.+) is greedy, so the span runs to
    end-of-line. A fact is not a question: keep the statement before the question sentence.

    Narrow patterns are always on and keep the store default trust. Broad declaratives
    (broad=True, docs/auto-extract.md) are sentence-anchored, ephemeral-filtered, and
    written at BROAD_TRUST — below the recall floor until feedback promotes them.
    """
    out: list[tuple[str, str, float]] = []
    if not isinstance(text, str) or len(text) < 10:
        return out
    for patterns, category in _EXTRACT_PATTERNS:
        match = next((p.search(text) for p in patterns if p.search(text)), None)
        if not match:
            continue
        statement = match.group(0).strip()[:400]
        if "?" in statement:
            stem = statement.split("?", 1)[0]
            boundary = stem.rfind(". ")
            statement = stem[:boundary + 1] if boundary >= 0 else stem
        statement = statement.rstrip()
        if len(statement) >= 20:
            out.append((statement, category, NARROW_TRUST))
    if broad:
        for sentence in _SENTENCE_SPLIT.split(text):
            sentence = sentence.strip()
            if not sentence or _EPHEMERAL_HEADS.match(sentence):
                continue
            if sentence.rstrip().endswith("?"):  # a fact is not a question
                continue
            for patterns, category in _BROAD_EXTRACT_PATTERNS:
                match = next((p.match(sentence) for p in patterns if p.match(sentence)), None)
                if match:
                    statement = match.group(0).strip()[:400]
                    if len(statement) >= 20:
                        out.append((statement, category, BROAD_TRUST))
                    break  # one statement per sentence: first matching pattern wins
    return out
