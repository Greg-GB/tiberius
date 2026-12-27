"""Tests for the tiberius MemoryStore shared-connection registry.

MemoryStore instances pointing at the same database file must share one
process-wide SQLite connection and one re-entrant lock. Multiple providers
coexist in a single process (the main agent plus every delegate_task
subagent); when each instance owned a private connection they raced as
independent WAL writers and intermittently failed with "database is locked".

Covers: connection sharing/refcounting, close() semantics, cross-instance
visibility, concurrent multi-instance writers, and write-lock release after
a failed write.
"""

import sqlite3
import threading

import pytest

from hermes_plugin_tiberius import holographic
from hermes_plugin_tiberius.store import BROAD_PROMOTION_CAP, MemoryStore

@pytest.fixture(autouse=True)
def _clean_shared_registry():
    """Each test starts and ends with an empty shared-connection registry."""
    # Drop any leakage from earlier tests in the same process.
    for entry in list(MemoryStore._shared.values()):
        try:
            entry["conn"].close()
        except sqlite3.Error:
            pass
    MemoryStore._shared.clear()
    yield
    leaked = list(MemoryStore._shared)
    for entry in list(MemoryStore._shared.values()):
        try:
            entry["conn"].close()
        except sqlite3.Error:
            pass
    MemoryStore._shared.clear()
    assert not leaked, f"test leaked shared connections: {leaked}"

@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "tiberius_store.db"

class TestSharedConnection:
    def test_same_path_shares_one_connection(self, db_path):
        a = MemoryStore(db_path)
        b = MemoryStore(db_path)
        try:
            assert a._conn is b._conn
            assert a._lock is b._lock
            assert len(MemoryStore._shared) == 1
            assert MemoryStore._shared[str(a.db_path)]["refs"] == 2
        finally:
            a.close()
            b.close()

    def test_different_paths_get_distinct_connections(self, tmp_path):
        a = MemoryStore(tmp_path / "one.db")
        b = MemoryStore(tmp_path / "two.db")
        try:
            assert a._conn is not b._conn
            assert len(MemoryStore._shared) == 2
        finally:
            a.close()
            b.close()

    @pytest.mark.require_symlinks
    def test_symlinked_path_shares_connection(self, tmp_path):
        """A symlink to the same DB file must hit the same registry entry —
        otherwise two connections to one file silently reintroduce the
        multi-writer contention the registry exists to prevent."""
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        link_dir = tmp_path / "link"
        link_dir.symlink_to(real_dir)

        a = MemoryStore(real_dir / "tiberius_store.db")
        b = MemoryStore(link_dir / "tiberius_store.db")
        try:
            assert a._conn is b._conn
            assert len(MemoryStore._shared) == 1
        finally:
            a.close()
            b.close()

    def test_writes_visible_across_instances(self, db_path):
        a = MemoryStore(db_path)
        b = MemoryStore(db_path)
        try:
            fact_id = a.add_fact("Hermes likes shared connections", category="test")
            facts = b.list_facts(category="test")
            assert [f["fact_id"] for f in facts] == [fact_id]
        finally:
            a.close()
            b.close()

class TestCloseSemantics:
    def test_closing_one_instance_keeps_sibling_alive(self, db_path):
        a = MemoryStore(db_path)
        b = MemoryStore(db_path)
        a.close()
        try:
            # The shared connection must survive the sibling's close().
            fact_id = b.add_fact("survivor write")
            assert fact_id > 0
        finally:
            b.close()

    def test_last_close_releases_connection(self, db_path):
        a = MemoryStore(db_path)
        b = MemoryStore(db_path)
        conn = a._conn
        a.close()
        b.close()
        assert MemoryStore._shared == {}
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_close_is_idempotent(self, db_path):
        a = MemoryStore(db_path)
        b = MemoryStore(db_path)
        a.close()
        a.close()  # double close must not steal b's reference
        try:
            b.add_fact("still alive after double close")
            assert MemoryStore._shared[str(b.db_path)]["refs"] == 1
        finally:
            b.close()

    def test_context_manager_releases_reference(self, db_path):
        with MemoryStore(db_path) as store:
            store.add_fact("context managed")
        assert MemoryStore._shared == {}

    def test_reopen_after_full_close(self, db_path):
        with MemoryStore(db_path) as store:
            store.add_fact("first lifetime")
        with MemoryStore(db_path) as store:
            facts = store.list_facts()
        assert [f["content"] for f in facts] == ["first lifetime"]

class TestConcurrency:
    def test_concurrent_multi_instance_writers(self, db_path):
        """Many instances writing from many threads must never hit
        'database is locked' — the failure mode of per-instance connections."""
        n_threads, n_facts = 8, 15
        errors: list[BaseException] = []

        def writer(idx: int) -> None:
            store = MemoryStore(db_path)
            try:
                for i in range(n_facts):
                    store.add_fact(f"fact thread={idx} seq={i}", category="load")
            except BaseException as exc:  # noqa: BLE001 - recorded for assert
                errors.append(exc)
            finally:
                store.close()

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"concurrent writers failed: {errors[:3]}"
        with MemoryStore(db_path) as store:
            facts = store.list_facts(category="load", limit=500)
        assert len(facts) == n_threads * n_facts
        assert MemoryStore._shared == {}

    def test_failed_write_does_not_pin_write_lock(self, db_path, monkeypatch):
        """A write that raises mid-method must not leave an open transaction
        holding the SQLite write lock (autocommit isolation_level=None)."""
        broken = MemoryStore(db_path)
        sibling = MemoryStore(db_path)
        try:
            monkeypatch.setattr(
                MemoryStore,
                "_link_entities",
                lambda self, fact_id, content: (_ for _ in ()).throw(RuntimeError("boom")),
            )
            with pytest.raises(RuntimeError, match="boom"):
                broken.add_fact("write that fails after the INSERT")
            monkeypatch.undo()

            # No dangling transaction: the connection reports autocommit state
            # and the sibling can write immediately.
            assert broken._conn.in_transaction is False
            sibling.add_fact("sibling write right after the failure")
        finally:
            broken.close()
            sibling.close()


def test_fts_update_trigger_upgraded_to_when_clause(tmp_path):
    """Older databases have facts_au without the WHEN clause, so trust-only updates
    (record_feedback) reindex FTS pointlessly. Opening such a store recreates the
    trigger with the WHEN clause; a fresh database is already current."""
    old_path = str(tmp_path / "old.db")
    store = MemoryStore(old_path)
    try:
        store._conn.execute("DROP TRIGGER facts_au")
        store._conn.execute(
            "CREATE TRIGGER facts_au AFTER UPDATE ON facts BEGIN "
            "INSERT INTO facts_fts(facts_fts, rowid, content, tags) "
            "VALUES ('delete', old.fact_id, old.content, old.tags); "
            "INSERT INTO facts_fts(rowid, content, tags) "
            "VALUES (new.fact_id, new.content, new.tags); END")
    finally:
        store.close()

    upgraded = MemoryStore(old_path)
    try:
        sql = upgraded._one("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'facts_au'")["sql"]
        assert "WHEN old.content" in sql
    finally:
        upgraded.close()

    fresh = MemoryStore(str(tmp_path / "fresh.db"))
    try:
        sql = fresh._one("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'facts_au'")["sql"]
        assert "WHEN old.content" in sql  # _SCHEMA already creates it current
    finally:
        fresh.close()


def test_entity_extraction_covers_single_words_and_drops_sentence_start(tmp_path, db_path):
    """Single proper nouns (Alice, SQLite, Redis) are captured; sentence-initial junk is not."""
    store = MemoryStore(db_path, hrr_dim=64)
    store.add_fact("Alice uses SQLite for the tracker")
    store.add_fact("I Want to use Redis in a local instance")
    store.add_fact("In The old setup everything lived in one file")
    store.add_fact("Fact vectors are BUNDLES of content and entity parts")  # all-caps acronym: not an entity
    names = {r["name"].lower() for r in store._conn.execute("SELECT name FROM entities").fetchall()}
    assert {"alice", "sqlite", "redis"} <= names
    assert "want" not in names and "in the old setup" not in names
    assert "bundles" not in names
    store.close()


def test_entity_extraction_drops_label_junk_acronym_plurals_and_skill_titles(tmp_path, db_path):
    """Single-word junk from the live store's orphan audit: label words ("Status:"), skill-title
    imperatives ("Manage Apple Notes"), compound prefixes ("Cross-store"), acronym plurals
    (APIs, CSVs, GPUs). Genuine proper nouns and quoted terms ("Status") are unaffected."""
    store = MemoryStore(db_path, hrr_dim=64)
    store.add_fact("Status: shipped — v0.6.16 on the tiberius profile")
    store.add_fact("Manage Apple Notes from iPhone with reminders")
    store.add_fact("The APIs and CSVs endpoints need GPUs")
    store.add_fact("Cross-store recall spans two profiles")
    store.add_fact('Greg said "Status" loudly to Alice')
    names = {r["name"].lower() for r in store._conn.execute("SELECT name FROM entities").fetchall()}
    assert {"greg", "alice", "status"} <= names  # "status" only via the quoted term
    for junk in ("manage", "cross", "apis", "csvs", "gpus"):
        assert junk not in names
    store.close()


def test_entity_extraction_drops_apostrophe_contraction_run_on(tmp_path, db_path):
    """Apostrophes in contractions/possessives are not quote delimiters: the prose between
    two of them must not be captured as one giant 'quoted' entity (the old bare "'([^']+)'"
    swallowed whole clauses). Proper nouns around them are unaffected."""
    store = MemoryStore(db_path, hrr_dim=64)
    store.add_fact("Alice's decision locked in: it's per-board only, Robert agreed")
    names = {r["name"].lower() for r in store._conn.execute("SELECT name FROM entities").fetchall()}
    assert {"alice", "robert"} <= names
    assert not any(len(n) > 15 for n in names), f"apostrophe run-on leaked: {names}"
    store.close()


def test_entity_extraction_caps_overlong_quoted_spans(tmp_path, db_path):
    """A quoted span longer than the entity cap is prose, not a name: dropped, while a short
    quoted term and the surrounding proper noun are kept."""
    store = MemoryStore(db_path, hrr_dim=64)
    long_span = "prose clause " * 10  # 130 chars, past _ENTITY_MAX_CHARS
    store.add_fact(f'Alice quoted "{long_span}" and said "Redis" too')
    names = {r["name"].lower() for r in store._conn.execute("SELECT name FROM entities").fetchall()}
    assert "alice" in names and "redis" in names
    assert not any(len(n) > 80 for n in names), f"overlong entity leaked: {names}"
    store.close()


def test_entity_extraction_drops_function_word_initial_runs(tmp_path, db_path):
    """Bare function words are stopwords: a capitalized multi-word run starting with one
    ('The Graphite') is sentence-initial junk and dropped, while the bare proper noun
    ('Graphite') elsewhere in the fact survives."""
    store = MemoryStore(db_path, hrr_dim=64)
    store.add_fact("The Graphite build sits on the bench and Graphite serves the cluster")
    names = {r["name"].lower() for r in store._conn.execute("SELECT name FROM entities").fetchall()}
    assert "the graphite" not in names
    assert "graphite" in names
    store.close()


def test_entity_resolution_is_case_insensitive(tmp_path, db_path):
    """'alice johnson' resolves to the existing 'Alice Johnson' entity, never creates a duplicate
    (contract behind the COLLATE NOCASE lookup)."""
    store = MemoryStore(db_path, hrr_dim=64)
    store.add_fact("Alice Johnson reviews the reporting pipeline")
    assert store._resolve_entity("alice johnson") == store._resolve_entity("Alice Johnson")
    assert store._one("SELECT COUNT(*) AS c FROM entities WHERE lower(name) = 'alice johnson'")["c"] == 1
    store.close()


def test_explicit_entities_links_exactly_those(tmp_path, db_path):
    """entities=[...] links exactly the given names: no regex extraction (which would also
    capture 'alice' and 'bob'), so the sender's list is authoritative (docs/dream-share.md)."""
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("Alice and Bob run the cache server", entities=["server", "acme-pair"])
    linked = {r["name"].lower() for r in store._conn.execute(
        "SELECT e.name FROM entities e JOIN fact_entities fe ON fe.entity_id = e.entity_id "
        "WHERE fe.fact_id = ?", (fid,))}
    assert linked == {"server", "acme-pair"}
    all_names = {r["name"].lower() for r in store._conn.execute("SELECT name FROM entities")}
    assert all_names == {"server", "acme-pair"}  # no 'alice'/'bob' from extraction
    store.close()


def test_explicit_entities_case_variant_joins_canonical_without_alias(tmp_path, db_path):
    """A case variant in the explicit list resolves to the canonical entity (NOCASE) and records
    no alias: alias recording stays an extraction-path feature ('X aka Y')."""
    store = MemoryStore(db_path, hrr_dim=64)
    fid1 = store.add_fact("Acme ships the dashboard", entities=["Acme"])
    fid2 = store.add_fact("acme keeps the cache warm", entities=["acme"])
    row = store._one("SELECT name, aliases FROM entities WHERE lower(name) = 'acme'")
    assert row["name"] == "Acme" and row["aliases"] == ""
    linked = {r["entity_id"] for r in store._conn.execute(
        "SELECT entity_id FROM fact_entities WHERE fact_id IN (?, ?)", (fid1, fid2))}
    assert len(linked) == 1  # both facts on the one canonical entity
    store.close()


def test_explicit_entities_empty_list_links_nothing(tmp_path, db_path):
    """entities=[] is a real value (a bundle fact with no entities): it suppresses extraction
    entirely; only entities=None keeps the current extraction behavior."""
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("Alice and Bob run the cache server", entities=[])
    assert store._one("SELECT COUNT(*) AS c FROM fact_entities WHERE fact_id = ?", (fid,))["c"] == 0
    assert store._one("SELECT COUNT(*) AS c FROM entities")["c"] == 0
    store.close()


def test_backfill_computes_vectors_for_null_rows(tmp_path, db_path):
    """Facts stored while HRR was unavailable (or imported pre-HRR) get vectors
    on the next fresh open, and their category bank is rebuilt."""
    pytest.importorskip("numpy")
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("we decided to use PostgreSQL for the persistence layer")
    assert store._one("SELECT hrr_vector FROM facts WHERE fact_id = ?", (fid,))["hrr_vector"] is not None
    store._write("UPDATE facts SET hrr_vector = NULL WHERE fact_id = ?", (fid,))
    store.close()  # release the shared connection; the next open re-runs _init_db -> backfill
    reopened = MemoryStore(db_path, hrr_dim=64)
    assert reopened._one("SELECT hrr_vector FROM facts WHERE fact_id = ?", (fid,))["hrr_vector"] is not None
    reopened.close()


def test_update_fact_partial(tmp_path, db_path):
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("The deploy pipeline uses Docker on the build host")
    assert store.update_fact(fid, tags="infra", trust_delta=0.1) is True
    row = store._one("SELECT tags, trust_score, content FROM facts WHERE fact_id = ?", (fid,))
    assert row["tags"] == "infra" and row["trust_score"] > 0.5
    assert row["content"] == "The deploy pipeline uses Docker on the build host"  # untouched fields survive
    assert store.update_fact(999) is False  # unknown id, no error
    store.close()


def test_update_fact_rejects_empty_content(tmp_path, db_path):
    """Parity with add_fact: empty content would merge rows under UNIQUE(content)."""
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("The deploy pipeline uses Docker on the build host")
    with pytest.raises(ValueError):
        store.update_fact(fid, content="   ")
    row = store._one("SELECT content FROM facts WHERE fact_id = ?", (fid,))
    assert row["content"] == "The deploy pipeline uses Docker on the build host"  # failed update left the row intact
    store.close()


def test_list_facts_since(tmp_path, db_path):
    """since filters on created_at (UTC): relative and ISO forms, future excludes, garbage raises."""
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("The deploy pipeline uses Docker on the build host")
    assert [r["fact_id"] for r in store.list_facts(since="1h")] == [fid]      # fresh fact is within the last hour
    assert [r["fact_id"] for r in store.list_facts(since="2000-01-01")] == [fid]  # far-past ISO includes
    assert store.list_facts(since="2030-01-01") == []                          # future excludes
    assert store.list_facts(since="2030-01-01T00:00:00") == []                 # T-separator form
    with pytest.raises(ValueError):
        store.list_facts(since="banana")
    store.close()


def test_get_fact_returns_full_row_with_entities(tmp_path, db_path):
    """show's read path: the full row plus linked entities (name + aliases)."""
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("AcmeWidget aka AW ships to the docks on Tuesdays.")
    f = store.get_fact(fid)
    assert f["fact_id"] == fid
    assert f["content"] == "AcmeWidget aka AW ships to the docks on Tuesdays."
    assert f["category"] == "general" and f["tags"] == ""
    assert f["trust_score"] == 0.5
    assert f["retrieval_count"] == 0 and f["helpful_count"] == 0
    assert f["created_at"] and f["updated_at"]
    ents = {e["name"].lower(): e for e in f["entities"]}
    assert "acmewidget" in ents
    assert "aw" in [a.lower() for a in ents["acmewidget"]["aliases"]]
    store.close()


def test_get_fact_is_not_a_recall(tmp_path, db_path):
    """By-id lookup must not touch retrieval_count (the counter tracks recall only)."""
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("The AcmeWidget ships to the docks on Tuesdays.")
    for _ in range(3):
        store.get_fact(fid)
    row = store._one("SELECT retrieval_count FROM facts WHERE fact_id = ?", (fid,))
    assert row["retrieval_count"] == 0
    store.close()


def test_get_fact_unknown_id_returns_none(tmp_path, db_path):
    store = MemoryStore(db_path, hrr_dim=64)
    assert store.get_fact(99999) is None
    store.close()


def test_list_entities_orders_by_count_then_name(tmp_path, db_path):
    """entities discovery: sorted by fact_count desc, then name asc; aliases parsed from the column."""
    store = MemoryStore(db_path, hrr_dim=64)
    store.add_fact("AcmeWidget aka AW ships to the docks on Tuesdays.")
    store.add_fact("AcmeWidget crates are stamped with the batch number.")
    store.add_fact("BetaCo signs the dock manifests every Friday.")
    rows = store.list_entities()
    assert [r["name"] for r in rows] == ["AcmeWidget", "BetaCo", "Friday", "Tuesdays"]
    assert [r["fact_count"] for r in rows] == [2, 1, 1, 1]
    assert rows[0]["aliases"] == ["AW"]  # comma column parsed to a list
    assert rows[1]["aliases"] == []      # no aliases -> empty list, not None
    store.close()


def test_list_entities_reports_orphans_with_zero_count(tmp_path, db_path):
    """fact_count 0 is legal: an entity whose facts were all deleted still appears (LEFT JOIN)."""
    store = MemoryStore(db_path, hrr_dim=64)
    fid = store.add_fact("GammaCorp filed the quarterly report on Monday.")
    assert any(r["name"] == "GammaCorp" and r["fact_count"] == 1 for r in store.list_entities())
    assert store.remove_fact(fid)
    orphan = next(r for r in store.list_entities() if r["name"] == "GammaCorp")
    assert orphan["fact_count"] == 0
    store.close()


def test_list_entities_caps_at_top(tmp_path, db_path):
    store = MemoryStore(db_path, hrr_dim=64)
    store.add_fact("AcmeWidget aka AW ships to the docks on Tuesdays.")
    store.add_fact("BetaCo signs the dock manifests every Friday.")
    assert [r["name"] for r in store.list_entities(top=1)] == ["AcmeWidget"]  # tied counts: name asc
    assert len(store.list_entities(top=100)) == 4  # AcmeWidget, BetaCo, Friday, Tuesdays
    assert [r["name"] for r in store.list_entities(top=-5)] == \
           [r["name"] for r in store.list_entities(top=1)]  # clamped to 1, not an unlimited dump
    store.close()


def test_add_facts_batch_happy_path_duplicates_and_per_item_paths(tmp_path):
    """add_facts: strings + objects, dup content returns the existing id (docs/batch.md)."""
    store = MemoryStore(str(tmp_path / "m.db"))
    out = store.add_facts([
        "The AcmeWidget crate line ships on Fridays.",
        {"content": "The AcmeWidget crate line runs on SQLite.", "category": "project", "tags": "infra"},
        "The AcmeWidget crate line ships on Fridays.",  # duplicate of item 0
    ])
    assert out["added"] == 2 and out["duplicates"] == 1
    assert len(out["fact_ids"]) == 3
    assert out["fact_ids"][0] == out["fact_ids"][2]  # UNIQUE(content) -> existing id
    row = store.get_fact(out["fact_ids"][1])
    assert row["category"] == "project" and row["tags"] == "infra"  # per-item add_fact path ran
    assert [r["name"] for r in store.list_entities(top=1)] == ["AcmeWidget"]  # entity linking per item
    store.close()


def test_add_facts_bad_item_names_the_index_and_executes_nothing(tmp_path):
    store = MemoryStore(str(tmp_path / "m.db"))
    for items, frag in [([["nope"]], "facts[0]"), (["ok one", "   "], "facts[1]")]:
        try:
            store.add_facts(items)
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert frag in str(e)
    assert len(store.list_facts(limit=100)) == 0  # validated up front: nothing executed
    store.close()


def test_record_feedbacks_continue_on_error_per_item(tmp_path):
    store = MemoryStore(str(tmp_path / "m.db"))
    a = store.add_fact("The AcmeWidget crate line ships on Fridays.")
    b = store.add_fact("The AcmeWidget crate line runs on SQLite.")
    out = store.record_feedbacks([a, 99999, b], helpful=True)
    assert [r["ok"] for r in out] == [True, False, True]
    assert out[1]["fact_id"] == 99999 and "not found" in out[1]["error"]
    assert out[0]["new_trust"] > out[0]["old_trust"]
    store.close()

def test_stats_totals_categories_buckets_and_stale_window(tmp_path):
    """stats aggregates: totals, category mix, exact 0.3/0.5/0.7 bucket edges, 30-day stale window."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    low = store.add_fact("The zephyr engine cache is keyed on route id.", category="general")
    mid = store.add_fact("The zephyr engine queue drains nightly.", category="project")
    high1 = store.add_fact("The zephyr engine deploys via the release channel.", category="general")
    high2 = store.add_fact("The zephyr engine tests run on every push.", category="tool")
    for _ in range(2):
        store.record_feedback(mid, helpful=False)       # 0.5 -> 0.3 : exactly the [0.3, 0.5) edge (unhelpful delta is -0.10)
    store.record_feedback(high1, helpful=True)
    store.record_feedback(high1, helpful=True)          # 0.5 -> 0.6 : [0.5, 0.7)
    for _ in range(4):
        store.record_feedback(high2, helpful=True)      # 0.5 -> 0.7 : exactly the 0.7+ edge
    store._conn.execute("UPDATE facts SET updated_at = datetime('now', '-40 days') WHERE fact_id = ?", (mid,))
    store._conn.commit()
    s = store.stats()
    assert s["total"] == 4 and s["entities"] == 0
    assert s["by_category"] == {"general": 2, "project": 1, "tool": 1}
    assert s["trust_buckets"] == {"0.3-0.5": 1, "0.5-0.7": 2, "0.7+": 1}  # low (0.5) sits on the 0.5 edge up
    assert s["stale_count"] == 1  # only mid: trust < 0.5 AND older than 30 days
    assert s["broad"] == {"total": 0, "sub_floor": 0, "promoted": 0, "cap": BROAD_PROMOTION_CAP}  # always present, zero-shaped
    store.close()


def test_stats_broad_section(tmp_path):
    """stats reports the broad auto-extract population (docs/auto-extract.md):
    -broad origin rows split into sub-floor (below the 0.3 recall floor,
    search-invisible) and promoted (at/above floor, capped at
    BROAD_PROMOTION_CAP); non-broad rows never count."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    store.add_fact("The relay is the one that handles outbound webhooks.", category="project", origin="pi-broad", trust=0.2)
    store.add_fact("The webhook retries use exponential backoff.", category="project", origin="pi-broad", trust=0.3)
    store.add_fact("The webhook payloads are signed with HMAC.", category="project", origin="pi-broad", trust=0.6)
    store.add_fact("The relay deploys via the release channel.", category="general")  # non-broad: excluded
    assert store.stats()["broad"] == {"total": 3, "sub_floor": 1, "promoted": 2, "cap": BROAD_PROMOTION_CAP}
    store.close()


def test_list_facts_order_variants_and_bad_order(tmp_path):
    """order: trust (default, unchanged), retrieval, recent, stale; bad value raises ValueError."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    a = store.add_fact("Zephyr engine starts at dawn.")
    b = store.add_fact("Zephyr engine stops at dusk.")
    c = store.add_fact("Zephyr engine idles at noon.")
    store.record_feedback(b, helpful=True)                       # b 0.55
    store.record_feedback(c, helpful=True)
    store.record_feedback(c, helpful=True)                       # c 0.60
    store._conn.execute("UPDATE facts SET retrieval_count = 3 WHERE fact_id = ?", (a,))
    store._conn.execute("UPDATE facts SET retrieval_count = 1 WHERE fact_id = ?", (b,))
    store._conn.execute("UPDATE facts SET created_at = '2026-01-01 00:00:00' WHERE fact_id = ?", (a,))
    store._conn.execute("UPDATE facts SET created_at = '2026-01-03 00:00:00' WHERE fact_id = ?", (b,))
    store._conn.execute("UPDATE facts SET updated_at = '2026-03-01 00:00:00' WHERE fact_id = ?", (a,))
    store._conn.execute("UPDATE facts SET updated_at = '2026-02-15 00:00:00' WHERE fact_id = ?", (b,))
    store._conn.execute("UPDATE facts SET updated_at = '2026-02-01 00:00:00' WHERE fact_id = ?", (c,))
    store._conn.commit()
    assert [r["fact_id"] for r in store.list_facts()] == [c, b, a]          # default = trust desc (unchanged)
    assert [r["fact_id"] for r in store.list_facts(order="trust")] == [c, b, a]
    assert [r["fact_id"] for r in store.list_facts(order="retrieval")] == [a, b, c]  # 3, 1, 0
    assert [r["fact_id"] for r in store.list_facts(order="recent")] == [c, b, a]    # c newest, a oldest
    assert [r["fact_id"] for r in store.list_facts(order="stale")] == [c, b, a]     # c oldest-updated
    with pytest.raises(ValueError):
        store.list_facts(order="banana")
    store.close()


def test_checkpoint_set_show_clear_roundtrip_and_replace(tmp_path):
    """docs/checkpoint.md: one active checkpoint per session; set replaces the
    previous one (old fact ids gone), show reads, clear deletes."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    r1 = store.set_checkpoint("s1", ["task: ship the AcmeWidget", "next: write tests"])
    assert r1["session"] == "s1"
    assert r1["replaced"] == 0
    assert r1["added"] == 2
    rows = store.list_by_tag("checkpoint:s1")
    # Same-second created_at ties break by fact_id DESC — assert as a set.
    assert {r["content"] for r in rows} == {"task: ship the AcmeWidget", "next: write tests"}
    assert all(r["category"] == "checkpoint" and r["tags"] == "checkpoint:s1" for r in rows)
    old_ids = {r["fact_id"] for r in rows}
    r2 = store.set_checkpoint("s1", ["task: ship the AcmeWidget v2"])
    assert r2["replaced"] == 2
    rows2 = store.list_by_tag("checkpoint:s1")
    assert [r["content"] for r in rows2] == ["task: ship the AcmeWidget v2"]
    assert not (old_ids & {r["fact_id"] for r in rows2})
    assert store.delete_by_tag("checkpoint:s1") == 1
    assert store.list_by_tag("checkpoint:s1") == []
    store.close()


def test_checkpoint_sessions_distinct_and_tag_exactness(tmp_path):
    """Session ids do not cross: s1 and s1x are different checkpoints, and tag
    matching is exact at element boundaries (checkpoint:ab must not match
    checkpoint:abc or a comma list containing checkpoint:abx)."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    store.set_checkpoint("ab", ["task: alpha session"])
    store.set_checkpoint("abc", ["task: alpha-b session"])
    store.add_fact("An unrelated fact tagged for the x session.", tags="misc,checkpoint:abx,misc2")
    assert [r["content"] for r in store.list_by_tag("checkpoint:ab")] == ["task: alpha session"]
    assert [r["content"] for r in store.list_by_tag("checkpoint:abc")] == ["task: alpha-b session"]
    assert [r["content"] for r in store.list_by_tag("checkpoint:abx")] == ["An unrelated fact tagged for the x session."]
    store.close()


def test_checkpoint_set_bounds(tmp_path):
    """set_checkpoint takes 1-8 facts — a handoff, not a backup;
    session ids strip and may not contain a comma (tag format is
    comma-separated, a comma would cross sessions)."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    with pytest.raises(ValueError):
        store.set_checkpoint("s1", [])
    with pytest.raises(ValueError):
        store.set_checkpoint("s1", [f"line {i}" for i in range(9)])
    ok = store.set_checkpoint("s1", [f"line {i}" for i in range(8)])
    assert ok["added"] == 8
    with pytest.raises(ValueError):
        store.set_checkpoint("a,b", ["task: comma session"])
    store.close()


def test_handoff_set_show_clear_roundtrip_and_replace(tmp_path):
    """docs/handoff.md: one active handoff per scope; set replaces the previous
    one (old fact ids gone), show reads, clear deletes."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    scope = str(tmp_path / "project")
    r1 = store.set_handoff(scope, ["task: ship the AcmeWidget", "next: write tests"])
    assert r1["scope"] == scope
    assert r1["replaced"] == 0
    assert r1["added"] == 2
    rows = store.list_by_tag(f"handoff:{scope}")
    # Same-second created_at ties break by fact_id DESC — assert as a set.
    assert {r["content"] for r in rows} == {"task: ship the AcmeWidget", "next: write tests"}
    assert all(r["category"] == "handoff" and r["tags"] == f"handoff:{scope}" for r in rows)
    old_ids = {r["fact_id"] for r in rows}
    r2 = store.set_handoff(scope, ["task: ship the AcmeWidget v2"])
    assert r2["replaced"] == 2
    rows2 = store.list_by_tag(f"handoff:{scope}")
    assert [r["content"] for r in rows2] == ["task: ship the AcmeWidget v2"]
    assert not (old_ids & {r["fact_id"] for r in rows2})
    assert store.delete_by_tag(f"handoff:{scope}") == 1
    assert store.list_by_tag(f"handoff:{scope}") == []
    store.close()


def test_handoff_promote_moves_checkpoint_to_handoff(tmp_path):
    """docs/handoff.md: promote MOVES the session's checkpoint rows (retag) —
    same fact ids, content, and timestamps (the handoff's age is the
    checkpoint's age); the scope's previous handoff rows are replaced; a double
    promote and a checkpoint-less promote are no-ops that keep the handoff."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    scope = str(tmp_path / "project")
    store.set_checkpoint("s1", ["task: ship the AcmeWidget", "next: write tests"])
    cp_rows = store.list_by_tag("checkpoint:s1")
    cp_ids = {r["fact_id"] for r in cp_rows}
    cp_times = {r["fact_id"]: r["created_at"] for r in cp_rows}

    res = store.promote_checkpoint("s1", scope)
    assert res == {"session": "s1", "scope": scope, "promoted": 2, "replaced": 0}
    ho = store.list_by_tag(f"handoff:{scope}")
    assert {r["fact_id"] for r in ho} == cp_ids  # moved, not copied
    assert {r["content"] for r in ho} == {"task: ship the AcmeWidget", "next: write tests"}
    assert all(r["category"] == "handoff" and r["tags"] == f"handoff:{scope}" for r in ho)
    assert all(r["created_at"] == cp_times[r["fact_id"]] for r in ho)
    assert store.list_by_tag("checkpoint:s1") == []  # the checkpoint is gone with its session

    # Double shutdown: the second promote finds no checkpoint rows — a no-op
    # that keeps the handoff (the early return is what makes it safe).
    res2 = store.promote_checkpoint("s1", scope)
    assert res2 == {"session": "s1", "scope": scope, "promoted": 0, "replaced": 0}
    assert {r["fact_id"] for r in store.list_by_tag(f"handoff:{scope}")} == cp_ids

    # A checkpoint-less session promotes nothing and leaves the handoff alone.
    res3 = store.promote_checkpoint("s-never", scope)
    assert res3 == {"session": "s-never", "scope": scope, "promoted": 0, "replaced": 0}
    assert {r["fact_id"] for r in store.list_by_tag(f"handoff:{scope}")} == cp_ids

    # A new session's promote replaces the scope's handoff rows.
    store.set_checkpoint("s2", ["task: the AcmeWidget v2"])
    res4 = store.promote_checkpoint("s2", scope)
    assert res4["promoted"] == 1
    assert res4["replaced"] == 2
    ho2 = store.list_by_tag(f"handoff:{scope}")
    assert [r["content"] for r in ho2] == ["task: the AcmeWidget v2"]
    store.close()


def test_handoff_scopes_distinct_and_bounds(tmp_path):
    """Scopes do not cross (a path-prefix scope must not match another scope's
    handoff), scopes strip and may not contain a comma, and set takes 1-8
    facts — the same rules as checkpoints (docs/handoff.md)."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    store.set_handoff("/proj/ab", ["task: alpha scope"])
    store.set_handoff("/proj/abc", ["task: alpha-b scope"])
    store.add_fact("An unrelated fact tagged for the x scope.", tags="misc,handoff:/proj/abx,misc2")
    assert [r["content"] for r in store.list_by_tag("handoff:/proj/ab")] == ["task: alpha scope"]
    assert [r["content"] for r in store.list_by_tag("handoff:/proj/abc")] == ["task: alpha-b scope"]
    assert [r["content"] for r in store.list_by_tag("handoff:/proj/abx")] == ["An unrelated fact tagged for the x scope."]
    with pytest.raises(ValueError):
        store.set_handoff("/proj/a,b", ["task: comma scope"])
    with pytest.raises(ValueError):
        store.set_handoff("/proj/x", [])
    with pytest.raises(ValueError):
        store.set_handoff("/proj/x", [f"line {i}" for i in range(9)])
    with pytest.raises(ValueError):
        store.promote_checkpoint("a,b", "/proj/x")
    with pytest.raises(ValueError):
        store.promote_checkpoint("s1", "/proj/a,b")
    store.close()


def test_supersede_roundtrip_pointer_and_hiding(tmp_path):
    """docs/supersede.md: the old row keeps its row but is hidden from the
    default list, gets superseded_by/superseded_at, and stays readable via
    get_fact; the replacement is live."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    old_id = store.add_fact("The AcmeWidget service listens on port 7777.")
    res = store.supersede(old_id, "The AcmeWidget service now listens on port 8081.")
    assert res["superseded_fact_id"] == old_id
    assert res["new_fact_id"] != old_id
    assert res["superseded_at"]
    old = store.get_fact(old_id)
    assert old["superseded_by"] == res["new_fact_id"]
    assert old["superseded_at"] == res["superseded_at"]
    assert store.get_fact(res["new_fact_id"])["superseded_by"] is None
    default_ids = {r["fact_id"] for r in store.list_facts()}
    assert old_id not in default_ids
    assert res["new_fact_id"] in default_ids
    included = {r["fact_id"] for r in store.list_facts(include_superseded=True)}
    assert old_id in included
    store.close()


def test_supersede_chain_single_hop(tmp_path):
    """A superseded fact may be superseded again: it keeps pointing at its
    FIRST replacement (single-hop history — show follows one link)."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    a = store.add_fact("The AcmeWidget service listens on port 7777.")
    b = store.supersede(a, "The AcmeWidget service now listens on port 8081.")["new_fact_id"]
    c = store.supersede(b, "The AcmeWidget service now listens on port 9090.")["new_fact_id"]
    assert store.get_fact(a)["superseded_by"] == b
    assert store.get_fact(b)["superseded_by"] == c
    assert store.get_fact(c)["superseded_by"] is None
    assert {r["fact_id"] for r in store.list_facts()} == {c}
    store.close()


def test_supersede_errors(tmp_path):
    """Unknown id raises KeyError; empty content, content equal to the
    target's own content, and content equal to any other fact's content all
    raise ValueError (the UNIQUE path would otherwise hand back a foreign
    fact_id as the 'replacement')."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    a = store.add_fact("The AcmeWidget service listens on port 7777.")
    store.add_fact("The ZebraBelt service listens on port 5555.")
    with pytest.raises(KeyError):
        store.supersede(99999, "A brand new statement about nothing.")
    with pytest.raises(ValueError):
        store.supersede(a, "   ")
    with pytest.raises(ValueError):
        store.supersede(a, "The AcmeWidget service listens on port 7777.")
    with pytest.raises(ValueError, match="matches fact"):
        store.supersede(a, "The ZebraBelt service listens on port 5555.")
    # The failed attempts left no replacement rows behind.
    assert len(store.list_facts(include_superseded=True)) == 2
    store.close()


def test_supersede_migration_adds_columns(tmp_path):
    """A pre-supersede database (created with the older schema) gains both
    columns on open; fresh databases already have them."""
    import sqlite3
    from hermes_plugin_tiberius.store import _SCHEMA
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.executescript(_SCHEMA)
    conn.close()
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(facts)").fetchall()}
    assert "superseded_by" not in cols  # sanity: _SCHEMA predates the migration
    store = MemoryStore(db, hrr_dim=64)
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(facts)").fetchall()}
    assert {"superseded_by", "superseded_at"} <= cols
    store.close()


def test_supersede_replacement_carries_category_tags_old_row_untouched(tmp_path):
    """The replacement is a normal add (category/tags applied, entities
    extracted from the new content); the old row's content, entities, and
    trust are untouched by the pointer write."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    old_id = store.add_fact("The AcmeWidget service listens on port 7777.")
    old_before = store.get_fact(old_id)
    res = store.supersede(old_id, "The ZebraBelt service now listens on port 6666.",
                          category="tool", tags="ports,infra")
    new = store.get_fact(res["new_fact_id"])
    assert new["category"] == "tool"
    assert new["tags"] == "ports,infra"
    assert [e["name"] for e in new["entities"]], "entities extracted from the new content"
    old_after = store.get_fact(old_id)
    for key in ("content", "category", "tags", "trust_score", "entities"):
        assert old_after[key] == old_before[key]
    store.close()


def test_origin_migration_adds_column(tmp_path):
    """docs/provenance.md: a pre-provenance database (created with the older
    schema) gains the origin column on open; fresh databases already have it."""
    from hermes_plugin_tiberius.store import _SCHEMA
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.executescript(_SCHEMA)
    conn.close()
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(facts)").fetchall()}
    assert "origin" not in cols  # sanity: _SCHEMA predates the provenance migration
    store = MemoryStore(db, hrr_dim=64)
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(facts)").fetchall()}
    assert "origin" in cols
    store.close()


def test_add_fact_stamps_origin_and_legacy_stays_null(tmp_path):
    """Writers stamp origin on add; a row written without one stays in the
    legacy 'unknown' (NULL) bucket, visible via get_fact."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    legacy = store.add_fact("The relay service keeps the legacy route.")
    stamped = store.add_fact("The relay service keeps the stamped route.", origin="cli")
    assert store.get_fact(legacy)["origin"] is None
    assert store.get_fact(stamped)["origin"] == "cli"
    store.close()


def test_add_facts_threads_origin_to_every_row(tmp_path):
    """add_batch stamps the batch-level origin on every row it adds."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    res = store.add_facts(["First batched row.", "Second batched row."], origin="opencode")
    assert res["added"] == 2
    for fid in res["fact_ids"]:
        assert store.get_fact(fid)["origin"] == "opencode"
    store.close()


def test_list_facts_origin_include_exclude(tmp_path):
    """origin includes one writer's rows only; exclude_origin drops one writer
    but keeps legacy NULL-origin rows (NULL != 'x' is NULL, not true)."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    legacy = store.add_fact("Legacy row about the backup plan.")
    cli = store.add_fact("CLI row about the backup plan.", origin="cli")
    oc = store.add_fact("Opencode row about the backup plan.", origin="opencode")
    assert {r["fact_id"] for r in store.list_facts(origin="cli")} == {cli}
    assert store.list_facts(origin="cli")[0]["origin"] == "cli"
    assert {r["fact_id"] for r in store.list_facts(exclude_origin="cli")} == {legacy, oc}
    store.close()


def test_stats_by_origin_counts_with_null_bucket(tmp_path):
    """stats reports the per-origin breakdown; legacy rows count under 'null'."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    store.add_fact("Stats row with no writer recorded.")
    store.add_fact("Stats row written by cli one.")
    store.add_fact("Stats row written by cli two.", origin="cli")
    store.add_fact("Stats row written by cli three.", origin="cli")
    store.add_fact("Stats row written by opencode.", origin="opencode")
    assert store.stats()["by_origin"] == {"null": 2, "cli": 2, "opencode": 1}
    store.close()


def test_project_migration_adds_column(tmp_path):
    """docs/project-facet.md: a pre-facet database (created with the older
    schema) gains the project column on open; fresh databases already have it."""
    from hermes_plugin_tiberius.store import _SCHEMA
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.executescript(_SCHEMA)
    conn.close()
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(facts)").fetchall()}
    assert "project" not in cols  # sanity: _SCHEMA predates the project-facet migration
    store = MemoryStore(db, hrr_dim=64)
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(facts)").fetchall()}
    assert "project" in cols
    store.close()


def test_add_fact_stamps_project_and_legacy_stays_null(tmp_path):
    """Writers stamp the project facet on add; a row written without one stays
    NULL, and show/list rows carry the field (docs/project-facet.md)."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    legacy = store.add_fact("The relay service keeps the legacy route.")
    faceted = store.add_fact("The relay service keeps the faceted route.", project="acme/widgets")
    assert store.get_fact(legacy)["project"] is None
    assert store.get_fact(faceted)["project"] == "acme/widgets"
    listed = {r["fact_id"]: r for r in store.list_facts()}
    assert listed[legacy]["project"] is None
    assert listed[faceted]["project"] == "acme/widgets"
    store.close()


def test_add_facts_threads_project_to_every_row(tmp_path):
    """add_batch stamps the batch-level project on every row it adds."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    res = store.add_facts(["First batched faceted row.", "Second batched faceted row."],
                          origin="opencode", project="acme/widgets")
    assert res["added"] == 2
    for fid in res["fact_ids"]:
        row = store.get_fact(fid)
        assert row["origin"] == "opencode"
        assert row["project"] == "acme/widgets"
    store.close()


def test_stats_by_project_counts_with_null_bucket(tmp_path):
    """stats reports the per-project breakdown; legacy rows count under 'null'."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    store.add_fact("Stats row with no project recorded.")
    store.add_fact("Stats row in acme one.", project="acme/widgets")
    store.add_fact("Stats row in acme two.", project="acme/widgets")
    store.add_fact("Stats row in zeta.", project="zeta/dock")
    assert store.stats()["by_project"] == {"null": 1, "acme/widgets": 2, "zeta/dock": 1}
    store.close()


def test_merge_keeps_the_survivors_project(tmp_path):
    """merge folds content/entities/tags/trust but not the facet: the survivor
    keeps its own project (the from row is deleted, facet and all) — the same
    discipline as origin."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    into = store.add_fact("The AcmeWidget service listens on the faceted port.", project="acme/widgets")
    frm = store.add_fact("The ZetaCorp yard stores the relay spares.", project="zeta/dock")
    out = store.merge_fact(frm, into)
    assert out["fact_id"] == into
    assert out["project"] == "acme/widgets"
    store.close()


def _entities_of(store, fact_id):
    return {r[0] for r in store._conn.execute(
        "SELECT entity_id FROM fact_entities WHERE fact_id = ?", (fact_id,)).fetchall()}


def test_merge_unions_content_trust_tags_entities(tmp_path):
    """docs/merge.md: content is the survivor's plus the from's (newline
    joined), trust the max, entities and tags the union, the from row (and
    its links) gone, the survivor id unchanged."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    into = store.add_fact("The AcmeWidget service listens on port 7777.", tags="service,ports")
    frm = store.add_fact("The ZetaCorp yard stores RelayX spares.", tags="yard")
    e_into, e_from = _entities_of(store, into), _entities_of(store, frm)
    store._conn.execute("UPDATE facts SET trust_score = 0.9 WHERE fact_id = ?", (into,))
    store._conn.commit()
    store._conn.execute("UPDATE facts SET trust_score = 0.4 WHERE fact_id = ?", (frm,))
    store._conn.commit()
    out = store.merge_fact(frm, into)
    row = store.get_fact(into)
    assert out["fact_id"] == into
    assert row["content"] == ("The AcmeWidget service listens on port 7777.\n"
                              "The ZetaCorp yard stores RelayX spares.")
    assert row["trust_score"] == 0.9
    assert "service" in row["tags"] and "yard" in row["tags"]
    assert _entities_of(store, into) == e_into | e_from
    assert store.get_fact(frm) is None
    assert _entities_of(store, frm) == set()  # its links are gone, not dangling
    vec = store._conn.execute("SELECT hrr_vector FROM facts WHERE fact_id = ?", (into,)).fetchone()[0]
    if holographic._HAS_NUMPY:  # vector writes are numpy-only; the merge-behavior
        assert vec  # assertions above run bare (AGENTS.md invariant #4)
    store.close()


def test_merge_is_atomic_on_mid_transaction_failure(tmp_path):
    """A failure anywhere inside the merge transaction rolls the whole thing
    back: both rows, trust, tags, and every entity link are exactly as
    before (the hazard update+remove has: a dropped link)."""
    import sqlite3

    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    into = store.add_fact("The AcmeWidget service listens on port 7777.", tags="service")
    frm = store.add_fact("The ZetaCorp yard stores RelayX spares.", tags="yard")
    e_into, e_from = _entities_of(store, into), _entities_of(store, frm)

    class _Boom:
        """Proxy: intercept one statement mid-merge, else forward."""
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, params=()):
            if sql.startswith("DELETE FROM fact_entities"):
                raise sqlite3.OperationalError("simulated crash")
            return self._c.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._c, name)

    real = store._conn
    store._conn = _Boom(real)
    try:
        with pytest.raises(sqlite3.OperationalError, match="simulated crash"):
            store.merge_fact(frm, into)
    finally:
        store._conn = real
    # Everything is exactly as before the attempted merge.
    row_into, row_frm = store.get_fact(into), store.get_fact(frm)
    assert row_into["content"] == "The AcmeWidget service listens on port 7777."
    assert row_frm["content"] == "The ZetaCorp yard stores RelayX spares."
    _tags_into = set(row_into["tags"].split(","))
    assert "yard" not in _tags_into
    assert _entities_of(store, into) == e_into
    assert _entities_of(store, frm) == e_from
    store.close()


def test_merge_errors(tmp_path):
    """Identical ids, unknown ids, and a superseded participant (either side)
    all raise; the store is left untouched."""
    store = MemoryStore(str(tmp_path / "m.db"), hrr_dim=64)
    a = store.add_fact("The AcmeWidget dock holds two gantries.")
    b = store.add_fact("The ZetaCorp yard stores RelayX spares.")
    with pytest.raises(ValueError, match="distinct"):
        store.merge_fact(a, a)
    with pytest.raises(KeyError):
        store.merge_fact(99999, b)
    with pytest.raises(KeyError):
        store.merge_fact(a, 99999)
    store.supersede(a, "The AcmeWidget dock now holds three gantries.")
    with pytest.raises(ValueError, match="superseded"):
        store.merge_fact(a, b)
    c = store.add_fact("The NimbusGate relay handles inbound calls.")
    store.supersede(b, "The ZetaCorp yard stores RelayX spares and crates.")
    with pytest.raises(ValueError, match="superseded"):
        store.merge_fact(c, b)
    assert len(store.list_facts(include_superseded=True)) == 5
    store.close()


def test_prune_orphan_entities_only_zero_fact(tmp_path):
    """docs/hygiene.md: apply 'orphans' prunes entities with zero linked facts
    (true orphans from fact deletion); single-fact entities are young, not debt."""
    store = MemoryStore(str(tmp_path / "prune.db"))
    try:
        store.add_fact("The AcmeWidget dock holds two gantries.")
        solo = store.add_fact("The SoloMine runs one shift.")
        gone = store.add_fact("OnlyQuarry is a quarry.")
        store.remove_fact(gone)
        assert store.prune_orphan_entities() == 1
        names = {r["name"] for r in store.list_entities(top=50)}
        assert "OnlyQuarry" not in names, "zero-fact entity pruned"
        assert "SoloMine" in names and "AcmeWidget" in names, "single/fact-linked entities kept"
        # idempotent: nothing left to prune
        assert store.prune_orphan_entities() == 0
        # the solo fact and its link are untouched
        assert store.get_fact(solo) is not None
    finally:
        store.close()


class _FakeClock:
    """Fixed UTC clock for pool_stats day-boundary tests (docs/pool-counters.md)."""
    def __init__(self, day):
        self._day = day

    def now(self, tz=None):
        return self._day


def test_record_pool_upsert_and_day_roll(tmp_path, monkeypatch):
    """docs/pool-counters.md: one row per UTC day; searches/zero/sum/min/max
    aggregate in place; a new UTC day rolls a new row (bounded by construction)."""
    import datetime as dt
    store = MemoryStore(str(tmp_path / "pool.db"))
    try:
        monkeypatch.setattr("hermes_plugin_tiberius.store.datetime",
                            _FakeClock(dt.datetime(2026, 11, 1, 12, 0, tzinfo=dt.timezone.utc)))
        store.record_pool(3)
        store.record_pool(0)
        store.record_pool(7)
        store.record_pool(2, fallback=True)
        rows = store._conn.execute(
            "SELECT day, searches, zero_pools, sum_pool, min_pool, max_pool, fallback_searches FROM pool_stats").fetchall()
        assert len(rows) == 1, "same UTC day upserts one row"
        r = rows[0]
        assert (r["day"], r["searches"], r["zero_pools"], r["sum_pool"], r["min_pool"], r["max_pool"]) \
            == ("2026-11-01", 4, 1, 12, 0, 7)
        assert r["fallback_searches"] == 1, "fallback=True increments only the fallback counter"
        monkeypatch.setattr("hermes_plugin_tiberius.store.datetime",
                            _FakeClock(dt.datetime(2026, 11, 2, 1, 0, tzinfo=dt.timezone.utc)))
        store.record_pool(4)
        days = [r["day"] for r in store._conn.execute("SELECT day FROM pool_stats ORDER BY day")]
        assert days == ["2026-11-01", "2026-11-02"], "new UTC day rolls a new row"
    finally:
        store.close()


def test_stats_pools_section_shape(tmp_path, monkeypatch):
    """docs/pool-counters.md: stats['pools'] is stable-shaped — zeros/Nones with
    no traffic, trailing-7-day aggregates after some."""
    import datetime as dt
    store = MemoryStore(str(tmp_path / "pool2.db"))
    try:
        assert store.stats()["pools"] == {"days": 0, "searches": 0, "zero_pool_rate": None,
                                          "fallback_rate": None, "avg_pool": None, "max_pool": None}
        now = dt.datetime.now(dt.timezone.utc)
        for i in range(2):
            monkeypatch.setattr("hermes_plugin_tiberius.store.datetime",
                                _FakeClock(now - dt.timedelta(days=i)))
            store.record_pool(5)
            store.record_pool(0)
        store.record_pool(5, fallback=True)
        pools = store.stats()["pools"]
        assert pools["days"] == 2 and pools["searches"] == 5
        assert pools["zero_pool_rate"] == 0.4
        assert pools["fallback_rate"] == 0.2
        assert pools["avg_pool"] == 3.0
        assert pools["max_pool"] == 5
    finally:
        store.close()


def test_pool_stats_gains_fallback_column_on_upgrade(tmp_path):
    """docs/fallback-counter.md: a pre-fallback-counter pool_stats table (shipped
    v0.6.11) gets the column on next open; existing rows read 0."""
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE pool_stats (day TEXT PRIMARY KEY, searches INTEGER NOT NULL DEFAULT 0, "
        "zero_pools INTEGER NOT NULL DEFAULT 0, sum_pool INTEGER NOT NULL DEFAULT 0, "
        "min_pool INTEGER NOT NULL DEFAULT 0, max_pool INTEGER NOT NULL DEFAULT 0)")
    conn.execute("INSERT INTO pool_stats (day, searches) VALUES ('2026-10-30', 3)")
    conn.commit()
    conn.close()
    store = MemoryStore(db)
    try:
        cols = {row[1] for row in store._conn.execute("PRAGMA table_info(pool_stats)").fetchall()}
        assert "fallback_searches" in cols, "upgrade adds the column"
        row = store._conn.execute("SELECT searches, fallback_searches FROM pool_stats").fetchone()
        assert (row["searches"], row["fallback_searches"]) == (3, 0), "legacy row reads 0 fallbacks"
        store.record_pool(2, fallback=True)
        assert store._conn.execute("SELECT fallback_searches FROM pool_stats ORDER BY day DESC").fetchone()[0] == 1
    finally:
        store.close()


def test_query_miss_logged_on_zero_pool_only(tmp_path):
    """docs/query-misses.md: a zero-pool search logs a miss row (normalized);
    a hit search logs none."""
    store = MemoryStore(str(tmp_path / "miss.db"))
    try:
        store.record_pool(0, query="How do I Deploy   the gateway?")
        row = store._conn.execute("SELECT query, count FROM query_misses").fetchone()
        assert row is not None, "zero-pool search logs a miss row"
        assert (row["query"], row["count"]) == ("how do i deploy the gateway?", 1)
        store.record_pool(3, query="How do I Deploy the gateway?")
        assert store._conn.execute("SELECT COUNT(*) FROM query_misses").fetchone()[0] == 1, "hit search logs no miss row"
    finally:
        store.close()


def test_query_miss_same_day_repeats_increment(tmp_path):
    """docs/query-misses.md: same normalized query, same UTC day: count
    increments in place, no new row (bounded by construction)."""
    store = MemoryStore(str(tmp_path / "miss2.db"))
    try:
        store.record_pool(0, query="Deploy the  gateway")
        store.record_pool(0, query="deploy   THE gateway")
        rows = store._conn.execute("SELECT query, count FROM query_misses").fetchall()
        assert len(rows) == 1, "case/whitespace-normalized repeats group into one row"
        assert (rows[0]["query"], rows[0]["count"]) == ("deploy the gateway", 2)
    finally:
        store.close()


def test_stats_misses_shape(tmp_path):
    """docs/query-misses.md: stats['misses'] is top-N {query, count, last_day}
    over the trailing 7 days; empty list when the table is empty."""
    store = MemoryStore(str(tmp_path / "miss3.db"))
    try:
        assert store.stats()["misses"] == [], "empty store reports no misses"
        store.record_pool(0, query="alpha query")
        store.record_pool(0, query="alpha query")
        store.record_pool(0, query="beta query")
        misses = store.stats()["misses"]
        assert [m["query"] for m in misses] == ["alpha query", "beta query"], "ordered by count desc"
        assert misses[0]["count"] == 2 and misses[1]["count"] == 1
        for m in misses:
            assert set(m) == {"query", "count", "last_day"}
    finally:
        store.close()


def test_query_miss_truncates_at_200_chars(tmp_path):
    """docs/query-misses.md: query text is truncated at 200 chars before storage."""
    store = MemoryStore(str(tmp_path / "miss4.db"))
    try:
        store.record_pool(0, query="x" * 250)
        row = store._conn.execute("SELECT query FROM query_misses").fetchone()
        assert row["query"] == "x" * 200, "stored query capped at 200 chars"
    finally:
        store.close()


def test_query_miss_prune_30_days_on_write(tmp_path):
    """docs/query-misses.md: a miss write prunes rows older than 30 days."""
    import datetime as dt
    store = MemoryStore(str(tmp_path / "miss5.db"))
    try:
        old_day = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=31)).strftime("%Y-%m-%d")
        store._conn.execute("INSERT INTO query_misses (day, query) VALUES (?, 'old query')", (old_day,))
        store._conn.commit()
        store.record_pool(0, query="fresh query")
        rows = {r["query"] for r in store._conn.execute("SELECT query FROM query_misses")}
        assert rows == {"fresh query"}, "rows older than 30 days pruned by the write-path delete"
    finally:
        store.close()


def test_record_filler_skip_upsert_and_prune(tmp_path):
    """docs/filler-gate.md: one row per UTC day, skips aggregate in place;
    rows older than 30 days are pruned by the write path."""
    import datetime as dt
    store = MemoryStore(str(tmp_path / "filler.db"))
    try:
        day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        store.record_filler_skip()
        store.record_filler_skip()
        rows = store._conn.execute("SELECT day, skips FROM filler_stats").fetchall()
        assert len(rows) == 1 and (rows[0]["day"], rows[0]["skips"]) == (day, 2), \
            "same UTC day upserts one row"
        # prune: a row older than 30 days (inserted directly — the write-path delete
        # compares against the real date('now'), not the module clock) is removed
        # by the next skip write.
        old_day = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=31)).strftime("%Y-%m-%d")
        store._conn.execute("INSERT INTO filler_stats (day, skips) VALUES (?, 5)", (old_day,))
        store._conn.commit()
        store.record_filler_skip()
        days = [r["day"] for r in store._conn.execute("SELECT day FROM filler_stats ORDER BY day")]
        assert days == [day], "rows older than 30 days pruned by the write-path delete"
    finally:
        store.close()


def test_stats_filler_section_shape(tmp_path, monkeypatch):
    """docs/filler-gate.md: stats['filler'] is stable-shaped — 0-shaped with no
    gated traffic, trailing-7-day sum after some."""
    import datetime as dt
    store = MemoryStore(str(tmp_path / "filler2.db"))
    try:
        assert store.stats()["filler"] == {"skips_7d": 0}
        now = dt.datetime.now(dt.timezone.utc)
        monkeypatch.setattr("hermes_plugin_tiberius.store.datetime", _FakeClock(now))
        store.record_filler_skip()
        store.record_filler_skip()
        assert store.stats()["filler"] == {"skips_7d": 2}
    finally:
        store.close()


def _inject_junk_link(store, fact_id, junk_name):
    """Simulate a link written by the old over-extracting resolver."""
    eid = int(store._write("INSERT INTO entities (name) VALUES (?)", (junk_name,)).lastrowid)
    store._write("INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)", (fact_id, eid))
    return eid


def test_reextract_dry_run_writes_nothing(tmp_path):
    """docs/reextract.md: dry_run reports the diff without writing — links and
    entities are untouched."""
    store = MemoryStore(str(tmp_path / "rx-dry.db"))
    try:
        fid = store.add_fact("The AcmeWidget ships to the docks on Tuesdays.")
        junk = _inject_junk_link(store, fid, "(the project")
        out = store.reextract_entities(dry_run=True)
        assert out["mode"] == "dry_run"
        assert out["facts_would_change"] == 1 and out["links_dropped"] == 1
        assert out["top_dropped"] == [{"name": "(the project", "facts": 1}]
        # nothing written
        assert store._conn.execute("SELECT COUNT(*) AS n FROM fact_entities WHERE fact_id = ?",
                                   (fid,)).fetchone()["n"] == 3  # AcmeWidget + Tuesdays + junk still linked
        assert store._conn.execute("SELECT COUNT(*) AS n FROM entities WHERE name = ?",
                                   ("(the project",)).fetchone()["n"] == 1
        assert junk > 0
    finally:
        store.close()


def test_reextract_apply_cleans_junk_and_prunes(tmp_path):
    """docs/reextract.md: apply rebuilds links from content — junk links go,
    entities left with zero links are pruned, legit links survive."""
    store = MemoryStore(str(tmp_path / "rx-apply.db"))
    try:
        fid = store.add_fact("The AcmeWidget ships to the docks on Tuesdays.")
        junk = _inject_junk_link(store, fid, "(the project")
        out = store.reextract_entities(fact_id=fid)
        assert out == {"mode": "apply", "facts_scanned": 1, "skipped_namespaced": 0,
                       "facts_reextracted": 1, "orphans_pruned": 1}
        names = {r["name"] for r in store._conn.execute(
            "SELECT e.name FROM fact_entities fe JOIN entities e ON e.entity_id = fe.entity_id "
            "WHERE fe.fact_id = ?", (fid,))}
        assert names == {"AcmeWidget", "Tuesdays"}, "legit links rebuilt, junk link gone"
        assert store._conn.execute("SELECT COUNT(*) AS n FROM entities WHERE name = ?",
                                   ("(the project",)).fetchone()["n"] == 0, "orphan junk entity pruned"
        assert junk > 0
    finally:
        store.close()


def test_reextract_skips_namespaced_facts(tmp_path):
    """docs/reextract.md: facts linked to a namespaced entity (dream-share bundle
    imports) are never touched — regex re-extraction would drop the peer namespace."""
    store = MemoryStore(str(tmp_path / "rx-ns.db"))
    try:
        fid = store.add_fact("The AcmeWidget ships to the docks on Tuesdays.")
        store._link_explicit_entities(fid, ["opencode:Acme API"])
        out = store.reextract_entities()
        assert out["facts_scanned"] == 1 and out["skipped_namespaced"] == 1
        assert out["facts_reextracted"] == 0, "the namespaced fact is the only one — nothing rebuilt"
        assert store._conn.execute(
            "SELECT COUNT(*) AS n FROM fact_entities fe JOIN entities e ON e.entity_id = fe.entity_id "
            "WHERE fe.fact_id = ? AND e.name = 'opencode:Acme API'", (fid,)).fetchone()["n"] == 1
    finally:
        store.close()


def test_reextract_preserves_aka_aliases(tmp_path):
    """docs/reextract.md: an 'X aka Y' fact re-links X after rebuild and the alias
    stays recorded on the entity (aliases live on the entity row, not the link)."""
    store = MemoryStore(str(tmp_path / "rx-aka.db"))
    try:
        fid = store.add_fact("AcmeWidget aka AW ships to the docks on Tuesdays.")
        out = store.reextract_entities(fact_id=fid)
        assert out["facts_reextracted"] == 1
        names = {r["name"] for r in store._conn.execute(
            "SELECT e.name FROM fact_entities fe JOIN entities e ON e.entity_id = fe.entity_id "
            "WHERE fe.fact_id = ?", (fid,))}
        assert names == {"AcmeWidget", "Tuesdays"}
        aliases = store._conn.execute("SELECT aliases FROM entities WHERE name = 'AcmeWidget'").fetchone()["aliases"]
        assert "AW" in aliases
    finally:
        store.close()


def test_reextract_skips_superseded_facts(tmp_path):
    """docs/reextract.md: superseded rows are history — reextract targets live facts only."""
    store = MemoryStore(str(tmp_path / "rx-sup.db"))
    try:
        fid = store.add_fact("The AcmeWidget ships to the docks on Tuesdays.")
        store.supersede(fid, "The AcmeWidget ships to the docks on Wednesdays.")
        out = store.reextract_entities(dry_run=True)
        assert out["facts_scanned"] == 1, "only the live replacement is scanned; the superseded original is history"
        assert store.reextract_entities(fact_id=fid, dry_run=True)["facts_scanned"] == 0, \
            "a targeted reextract of a superseded fact scans nothing"
    finally:
        store.close()


def test_fact_age_days_parses_and_degrades():
    """docs/staleness.md: age is whole days from the newest timestamp; unparseable
    or absent timestamps return None (callers omit the fields, never guess)."""
    import datetime as dt
    from hermes_plugin_tiberius.store import fact_age_days
    now = dt.datetime.now(dt.timezone.utc)
    assert fact_age_days((now - dt.timedelta(days=3, hours=5)).strftime("%Y-%m-%d %H:%M:%S")) == 3
    assert fact_age_days(now.strftime("%Y-%m-%d %H:%M:%S")) == 0
    assert fact_age_days(None, None) is None
    assert fact_age_days("not a timestamp") is None
    assert fact_age_days(None, (now - dt.timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")) == 10


def test_reextract_still_works_after_staleness_changes(tmp_path):
    """Regression pin: the staleness annotation (store.fact_age_days) did not
    disturb the reextract path."""
    store = MemoryStore(str(tmp_path / "rx-pin.db"))
    try:
        fid = store.add_fact("The AcmeWidget ships to the docks on Tuesdays.")
        out = store.reextract_entities(fact_id=fid)
        assert out["mode"] == "apply" and out["facts_reextracted"] == 1
    finally:
        store.close()
