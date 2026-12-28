"""Harness-agnostic CLI: the same core the Hermes plugin uses, callable from any harness.

Usage (repo dir importable as package ``tiberius``, i.e. its PARENT on PYTHONPATH):
  python3 -m tiberius.cli --version           # tiberius X.Y.Z (python A.B.C, numpy V)
  python3 -m tiberius.cli [--db PATH] search "query" [--top N] [--category C] [--categories C ...] [--exclude-category C] [--min-trust T]
  python3 -m tiberius.cli [--db PATH] brief "query" [--budget N] [--floor T] [--top N] [--categories C ...] [--exclude-category C]
  python3 -m tiberius.cli [--db PATH] drift "project" [--since S] [--budget N] [--top N] [--support T]
  python3 -m tiberius.cli [--db PATH] probe "entity" [entity ...] [--top N]
  python3 -m tiberius.cli [--db PATH] related "entity" [--top N]
  python3 -m tiberius.cli [--db PATH] reason "entity" "entity" [...]
  python3 -m tiberius.cli [--db PATH] contradict [--category C] [--threshold T] [--top N]
  python3 -m tiberius.cli [--db PATH] add "fact content" [--category C] [--tags a,b]
  echo '["fact one", {"content": "fact two", "category": "project"}]' | python3 -m tiberius.cli [--db PATH] add-batch
  python3 -m tiberius.cli [--db PATH] feedback <fact_id|id,id,...> helpful|unhelpful
  python3 -m tiberius.cli [--db PATH] remove <fact_id>
  python3 -m tiberius.cli [--db PATH] update <fact_id> [--content TEXT] [--tags a,b] [--category C] [--trust-delta T]
  python3 -m tiberius.cli [--db PATH] supersede <fact_id> <content> [--category C] [--tags a,b]   # replace a fact; old row stays readable via show
  python3 -m tiberius.cli [--db PATH] list [--category C] [--min-trust T] [--since S] [--top N] [--order trust|retrieval|recent|stale]
  python3 -m tiberius.cli [--db PATH] stats
  python3 -m tiberius.cli [--db PATH] backup [--dest DIR] [--no-dream]   # consistent backup of the store + dream queue (docs/backup.md)
  python3 -m tiberius.cli [--db PATH] backup-sweep [--dest DIR] [--interval-hours H] [--keep N] [--no-dream]   # scheduled backup: snapshot when stale + rotate (docs/backup.md)
  python3 -m tiberius.cli [--db PATH] hygiene [--limit N] [--max-words N] [--min-trust T] [--apply orphans]
  python3 -m tiberius.cli [--db PATH] checkpoint set <session> "task: …" ["decision: …" ...]   # replace (one active per session)
  python3 -m tiberius.cli [--db PATH] checkpoint show <session>
  python3 -m tiberius.cli [--db PATH] checkpoint clear <session>
  python3 -m tiberius.cli [--db PATH] handoff set [--scope DIR] "task: …" ["next: …" ...]   # replace (one active per directory; default scope = cwd)
  python3 -m tiberius.cli [--db PATH] handoff show [--scope DIR]
  python3 -m tiberius.cli [--db PATH] handoff clear [--scope DIR]
  python3 -m tiberius.cli [--db PATH] handoff promote <session> [--scope DIR]   # move a session's checkpoint to the directory's handoff
  python3 -m tiberius.cli [--db PATH] skill-sync --dir DIR [--dir DIR ...] [--prune]
  echo '[{"role":"user","content":"..."}]' | python3 -m tiberius.cli [--db PATH] extract
  python3 -m tiberius.cli [--db PATH] distill --board KEY [--since W] [--dry-run] --board-url URL --token-file FILE   # capture pipeline: mine board done-notes into the store (docs/distill.md)
  python3 -m tiberius.cli [--db PATH] distill --report [--board KEY]   # board-harvest metrics: weekly harvest + promotion counts
  python3 -m tiberius.cli dream mark --source hermes --session ID --event TYPE --turn TID --summary "..." --evidence "..." [--fact-ids 1,2]
  python3 -m tiberius.cli dream list [--status pending|done] [--limit N]
  python3 -m tiberius.cli dream done <mark_id>
  python3 -m tiberius.cli dream prune [--days 14]
  python3 -m tiberius.cli dream target [--project PROFILE]   (docs/dreaming.md)
  python3 -m tiberius.cli dream share export --agent NAME --facts ID[,ID] [--retract ID[,ID]] [--since W] [--category C] [--tags T] [--report TEXT | --report-file F] [--with-vectors] [--out FILE | -]
  python3 -m tiberius.cli dream share import FILE [--map FOREIGN=LOCAL ...] [--trust-floor 0.3]   (docs/dream-share.md)

DB path: --db > $TIBERIUS_DB > ~/.tiberius/memory.db. All output is JSON on stdout.
Dream queue path: --dream-db > $TIBERIUS_DREAM_DB > $HERMES_HOME/dream.db
(a dedicated file — never the memory store; docs/dreaming.md).
numpy is optional: without it the engine degrades to keyword mode (FTS5 + Jaccard,
entity composition still via SQL; HRR reranking off).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl  # POSIX flock — the sweep's one-at-a-time lock
except ImportError:  # Windows has no flock: the sweep then runs unlocked
    fcntl = None  # type: ignore[assignment]

from .brief import brief
from .distill import board_report, fetch_board_notes, harvest
from .drift import drift
from .dream import EVENTS, DreamQueue, compose_target, export_bundle, import_bundle, resolve_dream_db_path
from .retrieval import FactRetriever, is_filler_message
from .store import MemoryStore, extract_statements, BROAD_TRUST, fact_age_days


def _db_path(args: argparse.Namespace) -> str:
    return args.db or os.environ.get("TIBERIUS_DB") or str(Path.home() / ".tiberius" / "memory.db")


def _store_config(db_path: str) -> dict:
    """Read the JSON config file (``pi.json``) kept next to the SQLite store.

    The pi integration names its config ``pi.json``; reading the copy that sits
    beside the store lets retrieval tuning apply to every recall with no agent
    restart, since the engine is spawned fresh per call. Returns ``{}`` when the
    file is absent or malformed, so a bad config can never break a command."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(db_path)), "pi.json")) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _retriever(store: MemoryStore, db_path: str) -> FactRetriever:
    """Build a FactRetriever with the store-local retrieval config applied.

    Keys read: ``temporal_decay_half_life`` (days; 0 or absent = decay disabled,
    the historical default) and ``fusion`` ("blend" | "rrf" — LIA-1366 score-fusion
    experiment). Anything unparseable falls back to the default rather than failing
    the command."""
    cfg = _store_config(db_path)
    raw = cfg.get("temporal_decay_half_life", 0)
    try:
        half_life = max(0, int(raw))
    except (TypeError, ValueError):
        half_life = 0
    fusion = cfg.get("fusion", "blend")
    if fusion not in ("blend", "rrf"):
        fusion = "blend"
    return FactRetriever(store, temporal_decay_half_life=half_life, fusion=fusion)


def _dream(args: argparse.Namespace) -> int:
    """The dream queue verbs (docs/dreaming.md). mark/list/done/prune touch only
    the dedicated queue file; ``target`` additionally opens the memory store
    (read-only composition from existing actions). Same JSON contract as the
    rest of the CLI: JSON on stdout, exit 1 with {"error": ...} on failure."""
    try:
        q = DreamQueue(resolve_dream_db_path(args.dream_db))
        try:
            if args.dream_op == "mark":
                fact_ids = [int(x) for x in args.fact_ids.split(",") if x.strip()]
                print(json.dumps(q.mark(source=args.source, session_id=args.session, event=args.event,
                                        turn_id=args.turn, summary=args.summary, evidence=args.evidence,
                                        fact_ids=fact_ids)))
                return 0
            if args.dream_op == "list":
                rows = q.list(status=args.status, limit=max(1, args.limit))
                print(json.dumps({"results": rows, "count": len(rows)}))
                return 0
            if args.dream_op == "done":
                print(json.dumps(q.done(args.mark_id)))
                return 0
            if args.dream_op == "prune":
                print(json.dumps({"deleted": q.prune(days=max(0, args.days))}))
                return 0
            # target: store-side composition — the memory store joins in here
            # (and only here) of the queue verbs.
            store = MemoryStore(db_path=_db_path(args))
            ret = _retriever(store, _db_path(args))
            try:
                print(json.dumps(compose_target(ret, store, project=args.project)))
            finally:
                store.close()
            return 0
        finally:
            q.close()
    except (ValueError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1


def _dream_share(args: argparse.Namespace) -> int:
    """The dream-share exchange verbs (docs/dream-share.md). ``export`` curates a
    bundle from the memory store; ``import`` applies one (adds + retracts, one
    behavior). Same JSON contract as the rest of the CLI: JSON on stdout, exit 1
    with {"error": ...} on failure. Dispatched before the dream queue opens: a
    share touches the memory store, never the queue file."""
    store = MemoryStore(db_path=_db_path(args))
    try:
        if args.share_op == "export":
            # A share is always curated: at least one selection is required —
            # explicit ids and/or a --since/--category/--tags window. There is
            # no whole-store default on purpose.
            ids: set[int] = set()
            if args.facts:
                ids |= {int(x) for x in args.facts.split(",") if x.strip()}
            if args.since or args.category or args.tags:
                want_tags = {t.strip() for t in (args.tags or "").split(",") if t.strip()}
                for r in store.list_facts(category=args.category, since=args.since,
                                          limit=10**6, order="recent"):
                    have = {t.strip() for t in (r["tags"] or "").split(",") if t.strip()}
                    if want_tags and not (want_tags & have):
                        continue
                    ids.add(r["fact_id"])
            if not ids:
                raise ValueError("no selection: pass --facts and/or --since/--category/--tags "
                                 "(a share is always curated — no whole-store default)")
            if args.report is not None and args.report_file is not None:
                raise ValueError("pass exactly one of --report / --report-file")
            if args.report_file is not None:
                report = Path(args.report_file).read_text(encoding="utf-8").strip()
            elif args.report is not None:
                report = args.report.strip()
            else:
                raise ValueError("a share needs a report: pass --report TEXT or --report-file F")
            if not report:
                raise ValueError("report must not be empty")
            retracts = []
            if args.retract:
                for rid in (int(x) for x in args.retract.split(",") if x.strip()):
                    row = store._one("SELECT content FROM facts WHERE fact_id = ?", (rid,))
                    if row is None:
                        raise ValueError(f"retract fact_id {rid} not found")
                    retracts.append(row["content"])
            bundle, stats = export_bundle(store, agent=args.agent, facts=sorted(ids), report=report,
                                          dim=store.hrr_dim, with_vectors=args.with_vectors,
                                          retracts=retracts)
            if args.out and args.out != "-":
                Path(args.out).write_text(json.dumps(bundle) + "\n", encoding="utf-8")
                print(json.dumps({"written": args.out, "facts": len(bundle["adds"]),
                                  "retracts": len(bundle["retracts"]),
                                  "excluded": len(stats["excluded"]), "missing": stats["missing"]}))
            else:
                print(json.dumps(bundle))
            return 0
        bundle = json.loads(Path(args.file).read_text(encoding="utf-8"))
        mapping = {}
        for pair in args.map:
            if "=" not in pair:
                raise ValueError(f"--map expects FOREIGN=LOCAL, got {pair!r}")
            foreign, local = pair.split("=", 1)
            if not foreign.strip() or not local.strip():
                raise ValueError(f"--map expects non-empty FOREIGN=LOCAL, got {pair!r}")
            mapping[foreign.strip()] = local.strip()
        print(json.dumps(import_bundle(store, bundle, mapping=mapping, trust_floor=args.trust_floor)))
        return 0
    except (ValueError, sqlite3.Error, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    finally:
        store.close()


def _row(r, stale_after_days: int = 0) -> dict:
    d = dict(r) if not isinstance(r, dict) else dict(r)
    d.pop("hrr_vector", None)
    # Staleness annotation (docs/staleness.md): age is always shown; the stale flag
    # appears only when the store configures a threshold. Annotation only — rows are
    # never re-ranked, so evergreen facts keep their position and the caller decides.
    age = fact_age_days(d.get("updated_at"), d.get("created_at"))
    if age is not None:
        d["age_days"] = age
        if stale_after_days > 0 and age >= stale_after_days:
            d["stale"] = True
    return d


def _row_entities(store, fact_ids: list) -> list:
    """Entity names linked to the given fact ids, ordered by the ids' order (search rank) and
    deduped. Package-internal _conn read — the same convention retrieval.py's graph reads use;
    the store keeps no public per-fact batch accessor and one JOIN beats N get_fact calls."""
    if not fact_ids:
        return []
    sql = ("SELECT fe.fact_id, e.name FROM fact_entities fe "
           "JOIN entities e ON e.entity_id = fe.entity_id "
           "WHERE fe.fact_id IN ({})".format(",".join("?" * len(fact_ids))))
    by_fact: dict = {}
    for row in store._conn.execute(sql, list(fact_ids)):
        by_fact.setdefault(row["fact_id"], []).append(row["name"])
    seen: set = set()
    out: list = []
    for fid in fact_ids:
        for name in by_fact.get(fid, []):
            if name not in seen:
                seen.add(name)
                out.append(name)
    return out


def _query_entities(store, query: str) -> list:
    """Canonical entity names the query mentions — case-insensitive, word-boundary, names and
    aliases alike (the same matching _expand_aliases applies in retrieval.py)."""
    q = query.lower()
    named: list = []
    for row in store._conn.execute("SELECT name, aliases FROM entities").fetchall():
        names = [row["name"]] + [a.strip() for a in (row["aliases"] or "").split(",") if a.strip()]
        if any(re.search(rf"(?<![a-z0-9]){re.escape(n.lower())}(?![a-z0-9])", q) for n in names if n):
            named.append(row["name"])
    return named


def _search_note(store, query: str, rows: list, since_set: bool) -> str:
    """The caller-facing next-step affordance for search (supplemental-output pattern,
    ARCHITECTURE.md): one ready-to-run line per response. A hit list is lexical only — the
    structural follow-ups (show/probe/reason) are what the caller can act on at the moment
    of the response; an empty list gets the retry suggestions (rephrase in the store's
    vocabulary, entity discovery, a resolvable entity via probe/reason, a --since window
    dropped). Search-only by design: probe/related/reason ARE the follow-ups and carry no
    note of their own."""
    if rows:
        top = rows[0]["fact_id"]
        ents = _row_entities(store, [r["fact_id"] for r in rows])
        if ents:
            return (f"follow-up: show {top} for the full row with entity links "
                    f"· probe \"{ents[0]}\" for structural recall beyond this lexical match")
        return f"follow-up: show {top} for the full row with entity links"
    named = _query_entities(store, query)
    tips: list = []
    if len(named) >= 2:
        quoted = " ".join(f"\"{n}\"" for n in named[:2])
        tips.append(f"reason {quoted} (the query names known entities)")
    elif named:
        tips.append(f"probe \"{named[0]}\" (the query names a known entity)")
    tips.append("rephrase with the store's words (entities lists names)")
    if since_set:
        tips.append("drop --since to widen the window")
    return "no matches — try: " + " · ".join(tips)


def _compact_line(r: dict, width: int = 80) -> str:
    """One triage line per hit for search --compact: id | category | trust | first `width`
    chars of content. Snippet only — the full row is one `show <id>` away, and the note
    (when present) still carries the follow-up."""
    content = (r.get("content") or "").strip()
    if len(content) > width:
        content = content[:width].rstrip() + "…"
    return f"{r['fact_id']} | {r.get('category') or '-'} | {r.get('trust_score', 0.0):.2f} | {content}"


def _unquote(value: str) -> str:
    """Strip one pair of matching surrounding quotes (frontmatter values)."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_skill_frontmatter(text: str) -> dict[str, str]:
    """SKILL.md frontmatter (the ``---``-fenced head) as the YAML subset skills actually
    use: single-line ``key: value`` with optional surrounding quotes, and ``>``/``|`` block
    scalars (folded/literal, optional chomping indicator) for multi-line descriptions.
    Returns {} when there is no (properly closed) frontmatter — callers skip the skill."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields: dict[str, str] = {}
    closed = False
    i = 1
    while i < len(lines):
        line = lines[i]
        if line.strip() in ("---", "..."):  # closing fence
            closed = True
            break
        i += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[0] in " \t":
            continue  # blank, comment, or a line this subset does not model
        key, sep, value = line.partition(":")
        if not sep or not key.strip():
            continue
        key, value = key.strip(), value.strip()
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            block = []
            while i < len(lines) and (not lines[i].strip() or lines[i][0] in " \t"):
                block.append(lines[i].strip())
                i += 1
            joiner = " " if value.startswith(">") else "\n"  # folded vs literal
            fields[key] = joiner.join(b for b in block if b).strip()
            continue
        fields[key] = _unquote(value)
    return fields if closed else {}


def _parse_triggers(raw: str) -> list[str]:
    """Optional ``triggers:`` frontmatter value -> tag list. Comma-separated or a YAML flow
    list [a, b, c]; items are stripped of whitespace and quotes. Empty value -> []."""
    raw = _unquote(raw.strip())
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    return [t.strip() for t in raw.split(",") if t.strip()]


# "all" for skill-fact listing: far beyond any realistic personal skill catalog.
_SYNC_ALL_LIMIT = 100_000

# Walk pruning mirrors the Hermes core's skill index (agent/skill_utils.py): hidden/excluded
# dirs are never skill roots, and a skill root's support dirs hold files, not skills.
_EXCLUDED_SKILL_DIRS = frozenset((
    ".git", ".github", ".hub", ".archive", ".curator_backups", ".locks",
    ".venv", "venv", "node_modules", "site-packages", "__pycache__",
    ".tox", ".nox", ".pytest_cache", ".mypy_cache", ".ruff_cache",
))
_SKILL_SUPPORT_DIRS = frozenset(("references", "templates", "assets", "scripts"))


def _iter_skill_dirs(base: Path) -> list[Path]:
    """Skill dirs (dirs holding a SKILL.md) under *base*, sorted walk order. Recursive:
    flat layouts (<base>/<skill>/SKILL.md) and category-nested ones
    (<base>/<category>/<skill>/SKILL.md — the Hermes profile layout) both work. The base
    itself is never a skill (a --dir is a dir OF skills, as before)."""
    found: list[Path] = []
    # followlinks=True: skills deploy as symlinks from pi-extensions (the house zero-drift
    # pattern), so a symlinked skill dir must be walked like a real one — otherwise a NEW
    # skill placed only inside a symlinked dir is never indexed.
    for root, subdirs, files in os.walk(base, followlinks=True):
        if "SKILL.md" in files:
            subdirs[:] = [d for d in subdirs if d not in _SKILL_SUPPORT_DIRS]
        subdirs[:] = sorted(d for d in subdirs
                            if not d.startswith(".") and d not in _EXCLUDED_SKILL_DIRS)
        if root != str(base) and "SKILL.md" in files:
            found.append(Path(root))
    return found


def _skill_sync(args: argparse.Namespace, store: MemoryStore) -> dict:
    """Upsert one fact per skill (category 'skill') from --dir directories containing
    <skill-name>/SKILL.md subdirectories (scanned recursively, including category-nested
    layouts; a base dir itself is never treated as a skill). Content is '<name>:
    <description>' (name from frontmatter, falling back to the directory name), tags are
    'skill-id:<name>', 'skill-dir:<abs path>' plus any optional 'triggers:' frontmatter
    entries. Idempotent: a fact whose content and tags are unchanged is left alone. With
    --prune, skill facts carrying a skill-id tag whose id no longer appears in the given
    dirs are removed — pass the COMPLETE dir list; unmanaged facts (no skill-id tag) are
    never touched."""
    dirs = []
    skipped = []
    for d in args.dir:
        p = Path(d).expanduser().resolve()
        if not p.is_dir():
            # A partially-bad dir list syncs the good dirs and reports the bad ones; only an
            # entirely missing list is a hard error (CLI contract: JSON error, exit 1).
            skipped.append({"skill": str(p), "reason": "dir not found"})
            continue
        dirs.append(p)
    if not dirs:
        raise ValueError(f"skill dir not found: {args.dir[0]}")  # nothing to sync

    skills: list[dict] = []
    for base in dirs:
        for entry in _iter_skill_dirs(base):
            skill_md = entry / "SKILL.md"
            try:
                fm = _parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as exc:
                skipped.append({"skill": entry.name, "reason": f"unreadable SKILL.md: {exc}"})
                continue
            name = (fm.get("name") or entry.name).strip()
            description = (fm.get("description") or "").strip()
            if not description:
                skipped.append({"skill": name, "dir": str(entry),
                                "reason": "missing or empty description (frontmatter 'description:' key)"})
                continue
            skills.append({"name": name, "description": description,
                           "triggers": _parse_triggers(fm.get("triggers", "")),
                           "dir": str(entry)})

    # Existing skill facts keyed by their skill-id tag (the upsert key).
    by_id: dict[str, dict] = {}
    for row in store.list_facts(category="skill", limit=_SYNC_ALL_LIMIT):
        for tag in row["tags"].split(","):
            if tag.strip().startswith("skill-id:"):
                by_id[tag.strip()[len("skill-id:"):]] = row
                break

    added: list[dict] = []
    updated: list[dict] = []
    unchanged = 0
    synced_ids: set[str] = set()
    for sk in skills:
        synced_ids.add(sk["name"])
        content = f"{sk['name']}: {sk['description']}"
        tags = ", ".join([f"skill-id:{sk['name']}", f"skill-dir:{sk['dir']}"] + sk["triggers"])
        existing = by_id.get(sk["name"])
        if existing is None:
            fact_id = store.add_fact(content, category="skill", tags=tags, origin="skill-sync")
            by_id[sk["name"]] = {"fact_id": fact_id, "content": content, "tags": tags}
            added.append({"skill": sk["name"], "fact_id": fact_id})
        elif existing["content"] == content and existing["tags"] == tags:
            unchanged += 1
        else:
            # Same content keeps entities/vector; a changed content re-extracts and re-embeds
            # inside update_fact. Tags-only changes (triggers) touch only the FTS-indexed column.
            store.update_fact(existing["fact_id"], content=content, tags=tags)
            by_id[sk["name"]] = {"fact_id": existing["fact_id"], "content": content, "tags": tags}
            updated.append({"skill": sk["name"], "fact_id": existing["fact_id"]})

    pruned: list[dict] = []
    if args.prune:
        for name, row in by_id.items():
            if name not in synced_ids and store.remove_fact(row["fact_id"]):
                pruned.append({"skill": name, "fact_id": row["fact_id"]})

    return {"dirs": [str(d) for d in dirs], "skills": len(skills),
            "added": added, "updated": updated, "unchanged": unchanged,
            "pruned": pruned, "skipped": skipped}


def _sqlite_backup(src: Path, dst: Path) -> None:
    """Copy one SQLite file to dst with the online backup API.

    The backup API — never a plain file copy: a ``cp`` of a live WAL-mode database
    can miss the last un-checkpointed transactions (and the -wal/-shm state that
    accompanies them), so the copy restores to a torn or stale store. The API
    takes a transactionally-consistent snapshot even while another connection
    holds the database. Same mechanism eval/run_eval.py uses to back a live store
    up before reading it."""
    if dst.exists():
        dst.unlink()
    src_conn = sqlite3.connect(src)
    try:
        dst_conn = sqlite3.connect(dst)
        try:
            src_conn.backup(dst_conn)
            # Finalize the copy as a single self-contained file: the backup API
            # preserves the source's WAL header, which would leave -wal/-shm
            # companions behind — and a backup that is copied or restored on its
            # own must not depend on them. Fold any WAL frames in, then leave
            # DELETE journal mode so the .db file stands alone.
            dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            dst_conn.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _perform_backup(mem_src: Path, dest_dir: Path, no_dream: bool, dream_db: str | None) -> tuple[str, list[dict]]:
    """Take one verified snapshot of the store (+ dream queue) into dest_dir.

    The shared core behind the ``backup`` verb and the ``backup-sweep``
    schedule: online backup API per source, each copy finalized to a single
    self-contained file and verified (PRAGMA integrity_check + content count)
    before it is reported. Returns ``(stamp, backups)``; raises on failure —
    the callers own the error contract."""
    sources: list[tuple[str, Path]] = [("memory", mem_src)]
    if not no_dream:
        try:
            dream_path = Path(resolve_dream_db_path(dream_db)).expanduser()
            if dream_path.is_file():
                sources.append(("dream", dream_path))
        except ValueError:
            pass  # dream queue not configured — a memory-store-only backup is still valid

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_dir.mkdir(parents=True, exist_ok=True)

    backups = []
    for kind, src in sources:
        dst = dest_dir / f"{src.stem}.backup-{stamp}.db"
        _sqlite_backup(src, dst)
        entry: dict = {"kind": kind, "source": str(src), "backup": str(dst),
                       "bytes": dst.stat().st_size}
        check = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
        try:
            verdict = check.execute("PRAGMA integrity_check").fetchone()[0]
            entry["integrity"] = "ok" if verdict == "ok" else str(verdict)
            table = "facts" if kind == "memory" else "marks"
            entry["table"] = table
            entry["rows"] = check.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            check.close()
        backups.append(entry)
    return stamp, backups


def _backup(args: argparse.Namespace) -> int:
    """Consistent backup of the memory store + dream queue (docs/backup.md).

    First-class replacement for the ad-hoc ``cp`` habit: copies each Tiberius
    SQLite file with the online backup API (safe against concurrent writers),
    verifies every copy with PRAGMA integrity_check + a content count, and reports
    the result as JSON. The dream queue is optional — copied only when its path
    resolves and the file exists — so a store with no dream history backs up
    cleanly instead of failing. Same JSON contract as the rest of the CLI."""
    try:
        mem_src = Path(_db_path(args)).expanduser()
        if not mem_src.is_file():
            print(json.dumps({"error": f"memory store not found: {mem_src}"}))
            return 1

        dest_dir = Path(args.dest).expanduser() if args.dest else mem_src.parent
        stamp, backups = _perform_backup(mem_src, dest_dir, args.no_dream, args.dream_db)

        print(json.dumps({"timestamp": stamp, "dest": str(dest_dir), "backups": backups}))
        return 0
    except (ValueError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1


# --- backup-sweep: the scheduled half of the backup story (LIA-1342) ---------
# The `backup` verb is the manual surface; the sweep is the automatic one. The
# pi extension calls it on session start and every settle (pi/index.ts); the
# engine owns the whole regime — dest, interval, retention — so the policy is
# testable in this suite and travels with the code (the cursus in-gateway
# precedent, LIA-1305: no host machinery, never fatal, the next tick retries).

BACKUP_DEFAULT_INTERVAL_HOURS = 24.0
BACKUP_DEFAULT_KEEP = 14
_BACKUP_STAMP_FMT = "%Y%m%dT%H%M%SZ"


def _first_present(*values):
    for v in values:
        if v is not None and v != "":
            return v
    return None


def _backup_regime(args: argparse.Namespace, mem_src: Path) -> tuple[Path, float, int]:
    """Resolve the backup regime: flags > env > store-adjacent pi.json > defaults.

    Defaults (docs/backup.md §Scheduled regime): dest = ``<store dir>/backups``
    — the store's own volume, which survives container rebuilds and store
    corruption but NOT box loss (the off-box copy is the restic follow-up,
    LIA-973); interval 24 h; keep the newest 14 snapshots per kind."""
    cfg = _store_config(str(mem_src))
    dest_s = _first_present(getattr(args, "dest", None),
                            os.environ.get("TIBERIUS_BACKUP_DEST"),
                            cfg.get("backup_dest"))
    dest = Path(dest_s).expanduser() if dest_s else mem_src.parent / "backups"

    interval_s = _first_present(getattr(args, "interval_hours", None),
                                os.environ.get("TIBERIUS_BACKUP_INTERVAL_HOURS"),
                                cfg.get("backup_interval_hours"))
    try:
        interval = max(0.0, float(interval_s))
    except (TypeError, ValueError):
        interval = BACKUP_DEFAULT_INTERVAL_HOURS

    keep_s = _first_present(getattr(args, "keep", None),
                            os.environ.get("TIBERIUS_BACKUP_KEEP"),
                            cfg.get("backup_keep"))
    try:
        keep = max(1, int(keep_s))
    except (TypeError, ValueError):
        keep = BACKUP_DEFAULT_KEEP
    return dest, interval, keep


def _backup_files(dest: Path, stem: str) -> list[tuple[datetime, Path]]:
    """``(snapshot time, path)`` for every ``<stem>.backup-<stamp>.db`` in dest,
    oldest first. The filename's UTC stamp is the authority (mtime drifts with
    copies); an unparseable name falls back to mtime rather than being ignored."""
    out: list[tuple[datetime, Path]] = []
    prefix = f"{stem}.backup-"
    for p in dest.glob(f"{prefix}*.db"):
        when: datetime | None = None
        tail = p.name[len(prefix):-len(".db")] if p.name.endswith(".db") else ""
        try:
            when = datetime.strptime(tail, _BACKUP_STAMP_FMT).replace(tzinfo=timezone.utc)
        except ValueError:
            try:
                when = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
        out.append((when, p))
    out.sort(key=lambda item: item[0])
    return out


def _rotate_backups(dest: Path, keep: int, protect: set[Path] | None = None) -> list[str]:
    """Keep the newest ``keep`` snapshots per kind; delete the rest (oldest
    first). Kinds are the filename stems present in dest (``memory``, ``dream``
    — whatever the store's own name yields), so a store named differently from
    the convention rotates too. The snapshots just written (``protect``) are
    never deleted, whatever the sort says. Returns the deleted file names."""
    removed: list[str] = []
    groups: dict[str, list[Path]] = {}
    for p in dest.glob("*.backup-*.db"):
        stem = p.name.split(".backup-")[0]
        groups.setdefault(stem, []).append(p)
    for stem, files in sorted(groups.items()):
        if len(files) <= keep:
            continue
        ordered = _backup_files(dest, stem)
        for _, p in ordered[:len(files) - keep]:
            if protect is not None and p in protect:
                continue
            try:
                p.unlink()
                removed.append(p.name)
            except OSError:
                pass  # an undeletable stale snapshot is noise, not a failure
    return removed


def _sweep_log(dest: Path, line: str) -> None:
    """Append one event line to ``<dest>/sweep.log`` — the regime's paper trail
    and the sentinel a stale regime is diagnosed from (the snapshot files
    themselves carry the age; the log says what the sweep did about it).
    Best-effort: a log failure never fails the sweep."""
    try:
        stamp = datetime.now(timezone.utc).strftime(_BACKUP_STAMP_FMT)
        with open(dest / "sweep.log", "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {line}\n")
    except OSError:
        pass


def _backup_sweep(args: argparse.Namespace) -> int:
    """Scheduled backup: snapshot when stale, rotate to keep-N (docs/backup.md).

    Backs up only when the newest snapshot in dest is at least ``interval``
    hours old (or dest holds none), then rotates dest to the newest ``keep``
    snapshots per kind. Every outcome is reported as JSON — ``swept`` true or
    false with the reason — and the events the sweep causes are logged to
    ``<dest>/sweep.log``. Never fatal by contract: the pi hook fire-and-forgets
    and catches, and a failed sweep simply retries on the next tick."""
    dest: Path | None = None
    try:
        mem_src = Path(_db_path(args)).expanduser()
        if not mem_src.is_file():
            print(json.dumps({"error": f"memory store not found: {mem_src}", "swept": False}))
            return 1
        dest, interval, keep = _backup_regime(args, mem_src)
        report: dict = {"dest": str(dest), "interval_hours": interval, "keep": keep, "swept": False}

        # One sweep at a time per dest: two pi instances share one store (the
        # elected poller and its followers all load the extension). A sweep
        # that finds the lock held reports and returns — the holder's snapshot
        # makes the next tick see fresh. flock dies with the process, so a
        # crashed sweep can never wedge the regime.
        dest.mkdir(parents=True, exist_ok=True)
        lock_fh = None
        if fcntl is not None:
            lock_fh = open(dest / ".sweep.lock", "a+")
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                lock_fh.close()
                report["reason"] = "another sweep holds the lock"
                print(json.dumps(report))
                return 0
        try:
            existing = _backup_files(dest, mem_src.stem) if dest.is_dir() else []
            age_hours: float | None = None
            if existing:
                age_hours = (datetime.now(timezone.utc) - existing[-1][0]).total_seconds() / 3600.0
                report["age_hours"] = round(age_hours, 2)

            if age_hours is not None and age_hours < interval:
                report["reason"] = (f"fresh: newest snapshot is {age_hours:.1f} h old "
                                    f"(interval {interval:g} h)")
                print(json.dumps(report))
                return 0

            stamp, backups = _perform_backup(mem_src, dest, args.no_dream, args.dream_db)
            written = {Path(b["backup"]) for b in backups}
            rotated = _rotate_backups(dest, keep, protect=written)
            detail = ", ".join(
                f"{Path(b['backup']).name} ({b['bytes']} bytes, {b['rows']} rows, "
                f"integrity {b['integrity']})"
                for b in backups
            ) or f"stamp {stamp}"
            if rotated:
                detail += f"; rotated={rotated}"
            _sweep_log(dest, "swept " + detail)

            report["swept"] = True
            report["reason"] = ("no snapshot yet" if age_hours is None
                                else f"stale: newest snapshot was {age_hours:.1f} h old")
            report["timestamp"] = stamp
            report["backups"] = backups
            report["rotated"] = rotated
            print(json.dumps(report))
            return 0
        finally:
            if lock_fh is not None:
                lock_fh.close()
    except (ValueError, sqlite3.Error, OSError) as exc:
        if dest is not None and dest.is_dir():
            _sweep_log(dest, f"failed: {exc}")
        print(json.dumps({"error": str(exc), "swept": False}))
        return 1


# brief: the token-budgeted context pack (design: docs/brief.md) lives in
# brief.py — the shared implementation the CLI subcommand, the OpenCode
# plugin tool, and the Hermes provider action all wrap.


def _distill(a: argparse.Namespace, store: MemoryStore) -> dict:
    """capture pipeline verb (docs/distill.md): --report prints the
    board-harvest metrics surface (no fetch); otherwise fetch the board's
    notes face and harvest into the store (or preview with --dry-run).
    Fetch credentials come from flags or env (TIBERIUS_BOARD_URL /
    TIBERIUS_BOARD_TOKEN_FILE) — no host path or token is baked in. Any
    failure raises ValueError — the shared JSON-error contract, never a
    traceback, and a broken feed never half-harvests silently."""
    if a.report:
        rep = board_report(store)
        if a.board:
            rep = dict(rep, boards={a.board: rep["boards"].get(a.board, {})})
        return rep
    if not a.board:
        raise ValueError("distill needs --board KEY (or --report for the metrics surface)")
    base_url = a.board_url or os.environ.get("TIBERIUS_BOARD_URL", "")
    token_file = a.token_file or os.environ.get("TIBERIUS_BOARD_TOKEN_FILE", "")
    if not base_url or not token_file:
        raise ValueError("distill fetch needs --board-url URL and --token-file FILE "
                         "(or env TIBERIUS_BOARD_URL / TIBERIUS_BOARD_TOKEN_FILE)")
    try:
        token = Path(token_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"token file {token_file!r} is not readable: {exc}") from exc
    if not token:
        raise ValueError(f"token file {token_file!r} is empty")
    notes = fetch_board_notes(a.board, base_url=base_url, token=token)
    return harvest(notes, store, a.board, since=a.since, dry_run=a.dry_run)


class _VersionAction(argparse.Action):
    """Lazy --version: the payload (incl. the numpy import) is computed only
    when the flag is used, never on ordinary CLI invocations."""

    def __call__(self, parser, namespace, values, option_string=None):
        print(_version_string())
        parser.exit(0)


def _version_string() -> str:
    """`--version` payload: tiberius version + the environment bug reports ask for.

    Resolution chain: installed dist metadata -> plugin.yaml next to this
    file (the zero-install clone path; plugin.yaml is not wheel package-data,
    so a pip-installed copy lacks it — metadata covers that case) ->
    "unknown". numpy is optional: reported, never required.
    """
    v = None
    try:
        from importlib.metadata import PackageNotFoundError, version as _dist_version
        try:
            v = _dist_version("hermes-plugin-tiberius")
        except PackageNotFoundError:
            pass
    except ImportError:  # pragma: no cover — importlib.metadata ships with 3.8+
        pass
    if v is None:
        try:
            m = re.search(r"^version:\s*(\S+)",
                          (Path(__file__).resolve().parent / "plugin.yaml").read_text(encoding="utf-8"),
                          re.MULTILINE)
            v = m.group(1) if m else "unknown"
        except OSError:
            v = "unknown"
    try:
        import numpy
        np = numpy.__version__
    except ImportError:
        np = "not installed"
    return f"tiberius {v} (python {sys.version.split()[0]}, numpy {np})"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiberius")
    p.add_argument("--db", help="SQLite path (default: $TIBERIUS_DB or ~/.tiberius/memory.db)")
    p.add_argument("--dream-db", help="dream mark store path (default: $TIBERIUS_DREAM_DB or $HERMES_HOME/dream.db)")
    p.add_argument("--version", action=_VersionAction, nargs=0,
                   help="print the tiberius version + python/numpy and exit")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="FTS5 + rerank keyword search")
    s.add_argument("query")
    s.add_argument("--top", type=int, default=5)
    s.add_argument("--category")
    s.add_argument("--categories", nargs="+", help="category IN list (takes precedence over --category)")
    s.add_argument("--exclude-category", help="drop one category from the candidate pool")
    s.add_argument("--origin", help="only facts written by this origin (writer tag)")
    s.add_argument("--exclude-origin", help="drop facts written by this origin (legacy NULL-origin rows kept)")
    s.add_argument("--project", help="only facts of this project (docs/project-facet.md)")
    s.add_argument("--exclude-project", help="drop facts of this project (legacy NULL-project rows kept)")
    s.add_argument("--min-trust", type=float, default=0.3)
    s.add_argument("--since", help="only facts created at or after: ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w)")
    s.add_argument("--no-filler-gate", action="store_true",
                   help="run the search even on pure-filler queries (\"sure\", \"ok thanks\") that the gate would otherwise short-circuit (docs/filler-gate.md)")
    s.add_argument("--compact", action="store_true",
                   help="one line per hit (id | category | trust | first 80 chars of content) for cheap triage; the full row stays one show away")
    s = sub.add_parser("brief", help="token-budgeted context pack: search ∪ probe, floored, budget-filled")
    s.add_argument("query")
    s.add_argument("--budget", type=int, default=300, help="token budget, char/4 estimate (default 300)")
    s.add_argument("--floor", type=float, default=0.10, help="min search-pool score; entity-only facts bypass (default 0.10)")
    s.add_argument("--top", type=int, default=20, help="candidate pool size per search/probe (default 20)")
    s.add_argument("--category", help="restrict to one fact category")
    s.add_argument("--categories", nargs="+", help="category IN list (takes precedence over --category)")
    s.add_argument("--exclude-category", help="drop one category from the search pool")
    s.add_argument("--origin", help="only facts written by this origin (writer tag)")
    s.add_argument("--exclude-origin", help="drop facts written by this origin (legacy NULL-origin rows kept)")
    s.add_argument("--project", help="only facts of this project (docs/project-facet.md)")
    s.add_argument("--exclude-project", help="drop facts of this project (legacy NULL-project rows kept)")
    s.add_argument("--min-trust", type=float, default=0.3, help="min trust for the search pool (default 0.3)")
    s.add_argument("--since", help="window the search pool to facts created at or after: ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w)")
    s.add_argument("--skills", type=int, default=2, help="max skill-lane entries (default 2)")
    s = sub.add_parser("drift", help="two-sided plan/state pack: plan claims vs state since the anchor, echo markers")
    s.add_argument("project")
    s.add_argument("--since", help="state window start: ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w); default = oldest plan fact")
    s.add_argument("--budget", type=int, default=300, help="token budget, char/4 estimate (default 300)")
    s.add_argument("--top", type=int, default=20, help="candidate pool size per state-side recall (default 20)")
    s.add_argument("--support", type=float, default=0.15, help="min overlap coefficient for a state echo to count (default 0.15)")
    s = sub.add_parser("probe", help="facts linked to one entity, up to --top (several names: union, any of them)")
    s.add_argument("entity", nargs="+", help="one or more entity names (several = union: facts linked to any of them; the OR counterpart of 'reason')")
    s.add_argument("--top", type=int, default=10, help="max facts to return (default 10)")
    s.add_argument("--origin", help="only facts written by this origin (writer tag)")
    s.add_argument("--exclude-origin", help="drop facts written by this origin (legacy NULL-origin rows kept)")
    s = sub.add_parser("show", help="read one fact by id (content, entities, trust, counts)")
    s.add_argument("fact_id", type=int)
    s = sub.add_parser("entities", help="list entities with linked-fact counts and aliases (entity discovery)")
    s.add_argument("--top", type=int, default=20)
    s = sub.add_parser("related", help="one hop: facts sharing any of the entity's entities, up to --top")
    s.add_argument("entity")
    s.add_argument("--top", type=int, default=10, help="max facts to return (default 10)")
    s.add_argument("--origin", help="only facts written by this origin (writer tag)")
    s.add_argument("--exclude-origin", help="drop facts written by this origin (legacy NULL-origin rows kept)")
    s = sub.add_parser("reason", help="compositional: facts linked to ALL entities")
    s.add_argument("entities", nargs="+")
    s.add_argument("--top", type=int, default=5)
    s.add_argument("--origin", help="only facts written by this origin (writer tag)")
    s.add_argument("--exclude-origin", help="drop facts written by this origin (legacy NULL-origin rows kept)")
    s = sub.add_parser("contradict", help="pairs of entity-sharing facts in tension (store hygiene scan)")
    s.add_argument("--category")
    s.add_argument("--threshold", type=float, default=0.3)
    s.add_argument("--top", type=int, default=10)
    s = sub.add_parser("add", help="store one fact (entities extracted automatically)")
    s.add_argument("content")
    s.add_argument("--category", default="general")
    s.add_argument("--tags", default="")
    s.add_argument("--origin", default="cli", help="writer tag recorded on the row (default: cli)")
    s.add_argument("--project", help="project facet recorded on the row (docs/project-facet.md); set at write time, never inferred at read time")
    s = sub.add_parser("add-batch", help="store many facts from a JSON array on stdin (strings or {content, category?, tags?} objects)")
    s.add_argument("--origin", default="cli", help="writer tag stamped on every row the batch adds (default: cli)")
    s.add_argument("--project", help="project facet stamped on every row the batch adds (docs/project-facet.md)")
    s = sub.add_parser("feedback", help="train trust: fact_id + helpful|unhelpful (fact_id may be a comma list: 5,6,7)")
    s.add_argument("fact_id", help="fact id, or comma-separated ids for a batch (5 or 5,6,7)")
    s.add_argument("action", choices=["helpful", "unhelpful"])
    s = sub.add_parser("remove", help="delete a fact by id (entity links + FTS cleaned)")
    s.add_argument("fact_id", type=int)
    s = sub.add_parser("update", help="partially update a fact: --content / --tags / --category / --trust-delta")
    s.add_argument("fact_id", type=int)
    s.add_argument("--content", help="replace the content (entities re-extracted, HRR vector rebuilt)")
    s.add_argument("--tags", help="replace the comma-separated tags")
    s.add_argument("--category", help="replace the category")
    s.add_argument("--trust-delta", type=float, help="nudge trust_score by this amount (clamped to 0..1)")
    s = sub.add_parser("skill-sync", help="upsert skill facts (category 'skill') from <skill>/SKILL.md dirs")
    s.add_argument("--dir", action="append", required=True, metavar="DIR",
                   help="a directory of <skill-name>/SKILL.md subdirs (repeatable; pass the full list)")
    s.add_argument("--prune", action="store_true",
                   help="remove skill facts (those with a skill-id tag) whose id no longer appears in the given dirs")
    s = sub.add_parser("list", help="browse facts (find fact_ids to remove/update)")
    s.add_argument("--category")
    s.add_argument("--min-trust", type=float, default=0.0)
    s.add_argument("--since", help="only facts created at or after: ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w)")
    s.add_argument("--top", type=int, default=50)
    s.add_argument("--order", choices=["trust", "retrieval", "recent", "stale"], default="trust",
                   help="ordering: trust (default), retrieval (most-recalled first), recent (newest first), stale (oldest-updated first)")
    s.add_argument("--include-superseded", action="store_true",
                   help="include superseded (hidden from recall) rows")
    s.add_argument("--origin", help="only facts written by this origin (writer tag)")
    s.add_argument("--exclude-origin", help="drop facts written by this origin (legacy NULL-origin rows kept)")
    s = sub.add_parser("supersede", help="replace a fact; the old row stays readable via show (docs/supersede.md)")
    s.add_argument("fact_id", type=int)
    s.add_argument("content", help="the replacement statement (one fact, present tense)")
    s.add_argument("--category")
    s.add_argument("--tags", help="comma-separated tags for the replacement")
    s.add_argument("--origin", default="cli", help="writer tag recorded on the replacement row (default: cli)")
    s = sub.add_parser("merge", help="fold one fact into another atomically: content/trust/entities/tags union, from row deleted (docs/merge.md)")
    s.add_argument("from_fact_id", type=int, help="the fact to fold away (deleted)")
    s.add_argument("into_fact_id", type=int, help="the surviving fact")
    sub.add_parser("stats", help="store orientation: totals, category mix, trust buckets, stale count")
    s = sub.add_parser("backup", help="consistent backup of the memory store + dream queue (SQLite online backup API; docs/backup.md)")
    s.add_argument("--dest", help="destination directory (default: the memory store's own directory)")
    s.add_argument("--no-dream", action="store_true", help="back up the memory store only (skip the dream queue)")
    s = sub.add_parser("backup-sweep", help="scheduled backup: snapshot when the newest one is older than the interval, rotate to keep-N (docs/backup.md)")
    s.add_argument("--dest", help="destination directory (default: $TIBERIUS_BACKUP_DEST, store pi.json backup_dest, or <store dir>/backups)")
    s.add_argument("--interval-hours", type=float, help="snapshot when the newest one is at least this old (default: $TIBERIUS_BACKUP_INTERVAL_HOURS, store pi.json backup_interval_hours, or 24)")
    s.add_argument("--keep", type=int, help="rotate to the newest N snapshots per kind (default: $TIBERIUS_BACKUP_KEEP, store pi.json backup_keep, or 14)")
    s.add_argument("--no-dream", action="store_true", help="back up the memory store only (skip the dream queue)")
    s = sub.add_parser("hygiene", help="store health report: orphans, near-duplicates, oversized, low-trust (docs/hygiene.md)")
    s.add_argument("--apply", choices=["orphans"], help="the only auto-fix: prune entities with zero linked facts (not single-fact)")
    s.add_argument("--limit", type=int, default=20, help="max items per section (default: 20)")
    s.add_argument("--max-words", type=int, default=200, help="oversized threshold in words (default: 200)")
    s.add_argument("--min-trust", type=float, default=0.45, help="low-trust threshold (default: 0.45)")
    s = sub.add_parser("reextract", help="rebuild entity links from fact content — cleanup path for links written by the old over-extracting resolver (docs/reextract.md)")
    s.add_argument("fact_id", nargs="?", type=int, help="one fact (default: every live fact)")
    s.add_argument("--apply", action="store_true", help="write the rebuild (default: dry-run report, nothing written)")
    s = sub.add_parser("checkpoint", help="session handoff: one active checkpoint per session (docs/checkpoint.md)")
    csub = s.add_subparsers(dest="cp_op", required=True)
    cs = csub.add_parser("set", help="replace the session's checkpoint with 1-8 handoff lines")
    cs.add_argument("session")
    cs.add_argument("facts", nargs="+", metavar="FACT")
    csub.add_parser("show", help="read the session's active checkpoint").add_argument("session")
    csub.add_parser("clear", help="delete the session's checkpoint").add_argument("session")
    s = sub.add_parser("handoff", help="directory handoff: one active handoff per scope, found by directory without the old session id (docs/handoff.md)")
    hsub = s.add_subparsers(dest="ho_op", required=True)
    SCOPE_HELP = "the handoff scope (default: the current working directory, resolved)"
    hs = hsub.add_parser("set", help="replace the scope's handoff with 1-8 handoff lines")
    hs.add_argument("facts", nargs="+", metavar="FACT")
    hs.add_argument("--scope", help=SCOPE_HELP)
    hsub.add_parser("show", help="read the scope's active handoff").add_argument("--scope", help=SCOPE_HELP)
    hsub.add_parser("clear", help="delete the scope's handoff").add_argument("--scope", help=SCOPE_HELP)
    hp = hsub.add_parser("promote", help="move the session's checkpoint to the scope's handoff (a no-op without one)")
    hp.add_argument("session")
    hp.add_argument("--scope", help=SCOPE_HELP)
    s = sub.add_parser("extract", help="regex-extract facts from a JSON message list on stdin")
    s.add_argument("--origin", default="cli", help="writer tag recorded on extracted rows (default: cli)")
    s.add_argument("--project", help="project facet stamped on extracted rows (docs/project-facet.md)")
    s.add_argument("--broad", action="store_true",
                   help="also extract broad sentence-initial declaratives; written below the recall "
                        "floor (docs/auto-extract.md) and promoted by feedback")

    s = sub.add_parser("distill", help="capture pipeline: mine board done-notes into the store (docs/distill.md)")
    s.add_argument("--board", help="board key to mine (required unless --report)")
    s.add_argument("--since", help="only notes created at or after: ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w)")
    s.add_argument("--dry-run", action="store_true", help="preview: report the write set + samples, write nothing")
    s.add_argument("--report", action="store_true", help="print the board-harvest metrics surface and exit (no fetch)")
    s.add_argument("--board-url", help="board base URL (or env TIBERIUS_BOARD_URL)")
    s.add_argument("--token-file", help="file holding the board token (or env TIBERIUS_BOARD_TOKEN_FILE)")

    # dream: the offline consolidation pass's mark queue (docs/dreaming.md).
    # A dedicated file, never the memory store — see dream.py's header for why.
    d = sub.add_parser("dream", help="dream: mark queue (mark/list/done/prune/target) + share exchange (docs/dreaming.md, docs/dream-share.md)")
    dsub = d.add_subparsers(dest="dream_op", required=True)
    dm = dsub.add_parser("mark", help="record one mark (idempotent per source+session+event+turn)")
    dm.add_argument("--source", required=True, help="writer (hermes | opencode)")
    dm.add_argument("--session", required=True, help="session id the mark belongs to")
    dm.add_argument("--event", required=True, help=f"event type: {' | '.join(EVENTS)}")
    dm.add_argument("--turn", required=True, help="turn id (last transcript message id at mark time)")
    dm.add_argument("--summary", required=True, help="one line: what failed and why")
    dm.add_argument("--evidence", required=True, help="short transcript excerpt or tool-error text")
    dm.add_argument("--fact-ids", default="", help="comma-separated fact ids involved (may be empty)")
    dl = dsub.add_parser("list", help="list marks (default: pending only)")
    dl.add_argument("--status", choices=["pending", "done"], default="pending")
    dl.add_argument("--limit", type=int, default=100)
    dsub.add_parser("done", help="mark one processed (atomic: only a pending mark can be done)").add_argument("mark_id", type=int)
    dp = dsub.add_parser("prune", help="delete processed marks older than --days (default 14)")
    dp.add_argument("--days", type=int, default=14)
    dt = dsub.add_parser("target", help="focus set for the pass: drift + hygiene + contradict + stats, one bundle")
    dt.add_argument("--project", help="project name for the drift side (the profile name; omit = no drift section)")
    ds = dsub.add_parser("share", help="agent-to-agent bundle exchange: export/import (docs/dream-share.md)")
    ssub = ds.add_subparsers(dest="share_op", required=True)
    se = ssub.add_parser("export", help="curate an outgoing bundle (JSON on stdout, or --out FILE)")
    se.add_argument("--agent", required=True, help="the sender's name (the receiver stamps rows shared:<agent>)")
    se.add_argument("--facts", help="selection: comma-separated fact ids to share (e.g. 12,17)")
    se.add_argument("--since", help="selection: facts created at or after (ISO YYYY-MM-DD[ HH:MM:SS] UTC or relative 30m/2h/7d/2w)")
    se.add_argument("--category", help="selection: only this fact category")
    se.add_argument("--tags", help="selection: facts tagged with any of the comma-separated tags")
    se.add_argument("--retract", help="comma-separated fact ids to retract (resolved to content strings; the receiver deletes only its shared:<agent> copies)")
    se.add_argument("--report", help="one-paragraph human context for the receiver (exactly one of --report/--report-file)")
    se.add_argument("--report-file", help="read the report text from this file (exactly one of --report/--report-file)")
    se.add_argument("--with-vectors", action="store_true", help="include base64 HRR vector blobs (verify-only on import)")
    se.add_argument("--out", default="-", help="write the bundle to FILE instead of stdout ('-')")
    si = ssub.add_parser("import", help="apply an incoming bundle: adds + retracts, one behavior")
    si.add_argument("file", help="path to the bundle JSON")
    si.add_argument("--map", action="append", default=[], metavar="FOREIGN=LOCAL",
                    help="map a peer entity name to a local name (repeatable; unmapped names arrive as <from>:Name)")
    si.add_argument("--trust-floor", type=float, default=0.3, help="imported trust = min(sent, floor) (default 0.3)")

    a = p.parse_args(argv)
    if a.cmd == "dream" and a.dream_op == "share":
        return _dream_share(a)  # memory store only — before the dream queue opens
    if a.cmd == "dream":
        return _dream(a)
    if a.cmd == "backup":
        return _backup(a)  # raw-file operation — runs before the MemoryStore opens
    if a.cmd == "backup-sweep":
        return _backup_sweep(a)  # raw-file operation — runs before the MemoryStore opens
    if a.cmd in ("search", "brief", "reason", "contradict", "list"):
        a.top = max(1, a.top)  # SQLite LIMIT -1 means unlimited — a negative --top must not dump the store
    store = MemoryStore(db_path=_db_path(a))
    # Staleness threshold (docs/staleness.md): store-local pi.json key
    # 'stale_after_days' (int; 0 or absent = flag off — age_days is still shown).
    # Annotation only: rows are never re-ranked.
    try:
        _stale_after = max(0, int(_store_config(_db_path(a)).get("stale_after_days", 0) or 0))
    except (TypeError, ValueError):
        _stale_after = 0
    try:
        if a.cmd == "skill-sync":
            # Store-only operation (no retrieval) — runs before the FactRetriever is built.
            # A missing dir raises ValueError, surfaced by the shared JSON-error contract below.
            print(json.dumps(_skill_sync(a, store)))
            return 0
        if a.cmd == "distill":
            # Capture pipeline (docs/distill.md): store-only + a user-invoked read-only
            # board fetch. Same contract: missing credentials or an unreachable board raise
            # ValueError -> JSON error, never a traceback.
            print(json.dumps(_distill(a, store)))
            return 0
        ret = _retriever(store, _db_path(a))
        if a.cmd == "brief":
            a.budget, a.floor, a.skills = max(1, a.budget), max(0.0, a.floor), max(0, a.skills)
            print(json.dumps(brief(a.query, ret, store, budget=a.budget, floor=a.floor,
                                   top=a.top, category=a.category, min_trust=a.min_trust,
                                   since=a.since, categories=a.categories,
                                   exclude_category=a.exclude_category, origin=a.origin,
                                   exclude_origin=a.exclude_origin,
                                   project=a.project, exclude_project=a.exclude_project,
                                   skills=a.skills,
                                   stale_after_days=_stale_after)))
            return 0
        if a.cmd == "drift":
            a.budget, a.top, a.support = max(1, a.budget), max(1, a.top), max(0.0, a.support)
            print(json.dumps(drift(a.project, ret, store, since=a.since, budget=a.budget,
                                   top=a.top, support=a.support)))
            return 0
        total = None
        if a.cmd == "search":
            gate = not a.no_filler_gate
            gated = gate and is_filler_message(a.query)
            rows = ret.search(a.query, category=a.category, min_trust=a.min_trust, limit=a.top, since=a.since,
                              categories=a.categories, exclude_category=a.exclude_category,
                              origin=a.origin, exclude_origin=a.exclude_origin,
                              project=a.project, exclude_project=a.exclude_project, filler_gate=gate)
            total = 0 if gated else ret.match_count(a.query, category=a.category, min_trust=a.min_trust, since=a.since,
                                                    categories=a.categories, exclude_category=a.exclude_category,
                                                    origin=a.origin, exclude_origin=a.exclude_origin,
                                                    project=a.project, exclude_project=a.exclude_project)
            if gated:  # supplemental field: omitted when not gated, note when present (see ARCHITECTURE.md)
                a._filler_gated = True
            else:
                # supplemental field: one ready-to-run follow-up line per search response
                # (hits → show/probe; empty → retry suggestions). See ARCHITECTURE.md.
                a._search_note = _search_note(store, a.query, rows, since_set=bool(a.since))
        elif a.cmd == "probe":
            rows = ret.probe(a.entity, limit=a.top, origin=a.origin, exclude_origin=a.exclude_origin)
        elif a.cmd == "show":
            fact = store.get_fact(a.fact_id)
            if fact is None:
                print(json.dumps({"error": f"fact_id {a.fact_id} not found"}))  # same contract as remove/feedback
                return 1
            print(json.dumps({"fact": fact}))
            return 0
        elif a.cmd == "related":
            rows = ret.related(a.entity, limit=a.top, origin=a.origin, exclude_origin=a.exclude_origin)
        elif a.cmd == "reason":
            rows = ret.reason(a.entities, limit=a.top, origin=a.origin, exclude_origin=a.exclude_origin)
        elif a.cmd == "contradict":
            rows = ret.contradict(category=a.category, threshold=a.threshold, limit=a.top)
        elif a.cmd == "add":
            new_id = store.add_fact(a.content, category=a.category, tags=a.tags, origin=a.origin, project=a.project)
            out: dict = {"fact_id": new_id}
            dups = ret.find_duplicates(a.content, new_id)
            if dups:  # supplemental field: omitted when empty, note when present (see ARCHITECTURE.md)
                out["possible_duplicates"] = dups
                out["note"] = (f"{len(dups)} near-identical existing fact(s) — if one is a true duplicate, "
                               "remove the older fact_id and keep this one.")
            print(json.dumps(out))
            return 0
        elif a.cmd == "add-batch":
            items = json.loads(sys.stdin.read())
            if not isinstance(items, list) or not items:
                raise ValueError("add-batch expects a non-empty JSON array on stdin")
            print(json.dumps(store.add_facts(items, origin=a.origin, project=a.project)))
            return 0
        elif a.cmd == "feedback":
            ids = [int(x) for x in str(a.fact_id).split(",") if x.strip()]
            if len(ids) == 1:
                print(json.dumps(store.record_feedback(ids[0], helpful=a.action == "helpful")))
            else:
                results = store.record_feedbacks(ids, helpful=a.action == "helpful")
                print(json.dumps({"applied": sum(1 for r in results if r.get("ok")), "results": results}))
            return 0
        elif a.cmd == "remove":
            if not store.remove_fact(a.fact_id):
                # Same JSON-error contract as feedback: unknown id is an error, not a traceback.
                print(json.dumps({"error": f"fact_id {a.fact_id} not found"}))
                return 1
            print(json.dumps({"removed": a.fact_id}))
            return 0
        elif a.cmd == "update":
            if a.content is None and a.tags is None and a.category is None and a.trust_delta is None:
                # A bare update would only touch updated_at — an invisible write the caller almost
                # certainly did not mean. (The store method stays permissive for the provider path.)
                print(json.dumps({"error": "nothing to update: pass --content, --tags, --category, or --trust-delta"}))
                return 1
            if not store.update_fact(a.fact_id, content=a.content, trust_delta=a.trust_delta, tags=a.tags, category=a.category):
                print(json.dumps({"error": f"fact_id {a.fact_id} not found"}))  # same contract as remove/feedback
                return 1
            print(json.dumps({"updated": a.fact_id}))
            return 0
        elif a.cmd == "checkpoint":
            tag = f"checkpoint:{a.session}"
            if a.cp_op == "set":
                print(json.dumps(store.set_checkpoint(a.session, a.facts, origin="cli")))
                return 0
            if a.cp_op == "show":
                rows = store.list_by_tag(tag)
                print(json.dumps({"session": a.session, "results": [_row(r, _stale_after) for r in rows],
                                  "count": len(rows)}))
                return 0
            print(json.dumps({"session": a.session, "cleared": store.delete_by_tag(tag)}))
            return 0
        elif a.cmd == "handoff":
            # Scope defaults to the resolved working directory — the harness
            # adapters pass their own explicitly; a bare CLI call means "here".
            scope = os.path.realpath(a.scope) if a.scope else os.path.realpath(os.getcwd())
            tag = f"handoff:{scope}"
            if a.ho_op == "set":
                print(json.dumps(store.set_handoff(scope, a.facts, origin="cli")))
                return 0
            if a.ho_op == "show":
                rows = store.list_by_tag(tag)
                print(json.dumps({"scope": scope, "results": [_row(r, _stale_after) for r in rows],
                                  "count": len(rows)}))
                return 0
            if a.ho_op == "promote":
                print(json.dumps(store.promote_checkpoint(a.session, scope)))
                return 0
            print(json.dumps({"scope": scope, "cleared": store.delete_by_tag(tag)}))
            return 0
        elif a.cmd == "supersede":
            try:
                print(json.dumps(store.supersede(a.fact_id, a.content,
                                                 category=a.category, tags=a.tags, origin=a.origin)))
                return 0
            except KeyError as exc:
                print(json.dumps({"error": f"fact_id {a.fact_id} not found"}))  # same contract as remove/update
                return 1
            except ValueError as exc:
                print(json.dumps({"error": str(exc)}))
                return 1
        elif a.cmd == "merge":
            try:
                print(json.dumps(store.merge_fact(a.from_fact_id, a.into_fact_id)))
                return 0
            except KeyError as exc:
                print(json.dumps({"error": f"error: {exc}"}))
                return 1
            except ValueError as exc:
                print(json.dumps({"error": str(exc)}))
                return 1
        elif a.cmd == "stats":
            print(json.dumps(store.stats()))
            return 0
        elif a.cmd == "hygiene":
            if a.apply:  # the only write hygiene performs
                print(json.dumps({"pruned_orphan_entities": store.prune_orphan_entities()}))
                return 0
            print(json.dumps(ret.hygiene(limit=a.limit, max_words=a.max_words, min_trust=a.min_trust)))
            return 0
        elif a.cmd == "reextract":
            print(json.dumps(store.reextract_entities(fact_id=a.fact_id, dry_run=not a.apply)))
            return 0
        elif a.cmd == "list":
            rows = store.list_facts(category=a.category, min_trust=a.min_trust, limit=a.top, since=a.since,
                                    order=a.order, include_superseded=a.include_superseded,
                                    origin=a.origin, exclude_origin=a.exclude_origin)
        elif a.cmd == "entities":
            # Output contract (docs/entities.md): a bare JSON array — one object per entity,
            # not the {"results": ...} wrapper the fact-browsing commands use.
            print(json.dumps(store.list_entities(top=a.top)))
            return 0
        else:  # extract
            raw = sys.stdin.read()
            try:
                msgs = json.loads(raw)
            except json.JSONDecodeError:
                msgs = [line for line in raw.splitlines() if line.strip()]
            if not isinstance(msgs, list):
                msgs = [msgs]
            added = 0
            for m in msgs:
                if isinstance(m, str):
                    text = m
                elif isinstance(m, dict) and m.get("role") == "user":
                    text = m.get("content") or ""
                else:
                    continue
                for statement, category, trust in extract_statements(text, broad=a.broad):
                    try:
                        # Broad rows carry their own provenance suffix so stats can report
                        # how much of the store is unvalidated auto-extraction (docs/auto-extract.md).
                        origin = f"{a.origin}-broad" if trust == BROAD_TRUST else a.origin
                        store.add_fact(statement, category=category, origin=origin, trust=trust, project=a.project)
                        added += 1
                    except Exception:
                        pass  # UNIQUE content collision or similar — extraction is best-effort
            print(json.dumps({"added": added}))
            return 0
        compact = a.cmd == "search" and getattr(a, "compact", False)
        results = [_compact_line(r) for r in rows] if compact else [_row(r, _stale_after) for r in rows]
        out: dict = {"results": results, "count": len(rows)}
        if total is not None:  # search only: full pool size, so callers can tell a window from the whole
            out["total"] = total
        if getattr(a, "_filler_gated", False):
            out["filler_gated"] = True
            out["note"] = ("query is pure filler (e.g. \"sure\", \"ok\") — the recall gate short-circuited "
                           "the search; the skip is counted in stats' filler.skips_7d. Pass --no-filler-gate "
                           "to force it, or rephrase with the content words you need recalled.")
        elif getattr(a, "_search_note", None):
            out["note"] = a._search_note  # supplemental: one actionable line, present for every search response
        print(json.dumps(out))
        return 0
    except (KeyError, ValueError, sqlite3.Error) as exc:
        # Unknown fact_id (feedback), empty add content, and sqlite-level
        # failures (locked/corrupt DB) surface as a JSON error, not a
        # traceback — the CLI contract is JSON on stdout, exit 1 on error.
        print(json.dumps({"error": str(exc)}))
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
