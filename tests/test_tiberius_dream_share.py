"""Tests for the dream-share bundle exchange (docs/dream-share.md).

Core tier: runs anywhere (no Hermes modules, no network). All content is the
Acme synthetic — a public repo must never carry real memory.

Covers the contract the three agents rely on:
 1. roundtrip — content/entities/tags/category preserved; origin stamped
    shared:<agent>; trust floored; re-upsert keeps local trust
 2. imported fact vector == locally recomputed vector
 3. tampered payload -> sha mismatch -> whole bundle rejected
 4. per-fact vector mismatch -> that fact rejected, the rest imported
 5. namespacing: default <from>:Entity; a mapping merges into the local entity
 6. applying the same bundle twice -> identical store state (idempotent)
 7. retract scoping: removes the shared:<from> fact, leaves other peers'
    shares and local facts
 8. unknown schema rejected; dim mismatch rejected
 9. redaction: token/path-shaped content -> export refuses with the report
10. no-numpy degradation: import works, verify skipped with a note
11. CLI roundtrip (subprocess, JSON contract, exit codes both directions)
"""

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_plugin_tiberius import dream
from hermes_plugin_tiberius import holographic as hrr
from hermes_plugin_tiberius.store import MemoryStore

REPO_ROOT = Path(__file__).resolve().parent.parent


def _linked_names(store, fact_id: int) -> set[str]:
    return {r["name"] for r in store._conn.execute(
        "SELECT e.name FROM entities e JOIN fact_entities fe ON fe.entity_id = e.entity_id "
        "WHERE fe.fact_id = ?", (fact_id,))}


def _count(store, content: str) -> int:
    return store._one("SELECT COUNT(*) AS n FROM facts WHERE content = ?", (content,))["n"]


@pytest.fixture
def acme(tmp_path):
    """The Acme synthetic: one store, three facts, deterministic ids 1-3."""
    a = MemoryStore(str(tmp_path / "acme.db"), hrr_dim=64)
    a.add_fact("Acme ships the dashboard on Fridays", category="work", tags="ops,friday",
               trust=0.9, origin="acme", entities=["Acme", "dashboard"])
    a.add_fact("The Acme cache tier uses Redis", trust=0.7, origin="acme", entities=["Redis", "Acme"])
    a.add_fact("Acme billing runs on the second Tuesday", trust=0.6, origin="acme", entities=["Acme", "billing"])
    yield a
    a.close()


@pytest.fixture
def blank(tmp_path):
    b = MemoryStore(str(tmp_path / "blank.db"), hrr_dim=64)
    yield b
    b.close()


def _export(acme, ids, **kw):
    return dream.export_bundle(acme, agent="acme", facts=ids, report="acme sync",
                               dim=acme.hrr_dim, **kw)


def test_roundtrip_preserves_content_and_floors_trust(acme, blank):
    """Case 1: the shared row keeps content/category/tags, gains origin=shared:<agent>,
    and its trust is floored; a re-upsert never overwrites the local trust."""
    bundle, _ = _export(acme, [1, 2])
    res = dream.import_bundle(blank, bundle)
    assert res["added"] == 2 and res["deduped"] == 0 and res["rejected"] == 0
    row = blank._one("SELECT category, tags, trust_score, origin FROM facts "
                     "WHERE content = 'Acme ships the dashboard on Fridays'")
    assert row["category"] == "work" and row["tags"] == "ops,friday"
    assert row["origin"] == "shared:acme"
    assert row["trust_score"] == pytest.approx(0.3)  # 0.9 floored at 0.3
    # re-upsert: local trust (simulated feedback) survives the sender's numbers
    blank._write("UPDATE facts SET trust_score = 0.25 WHERE content = ?",
                 ("Acme ships the dashboard on Fridays",))
    res2 = dream.import_bundle(blank, bundle)
    assert res2["added"] == 0 and res2["deduped"] == 2
    assert blank._one("SELECT trust_score FROM facts WHERE content = ?",
                      ("Acme ships the dashboard on Fridays",))["trust_score"] == pytest.approx(0.25)


def test_imported_vector_equals_local_recompute(acme, blank):
    """Case 2: the stored vector is the local recompute from the (namespaced) linked
    entities — the key-space invariant that makes cross-agent HRR ranking sound."""
    pytest.importorskip("numpy")
    bundle, _ = _export(acme, [1], with_vectors=True)
    dream.import_bundle(blank, bundle)
    fid = blank._one("SELECT fact_id FROM facts WHERE content = ?",
                     (bundle["adds"][0]["content"],))["fact_id"]
    stored = hrr.bytes_to_phases(blank._one("SELECT hrr_vector FROM facts WHERE fact_id = ?", (fid,))["hrr_vector"])
    recomputed = hrr.encode_fact(bundle["adds"][0]["content"], sorted(_linked_names(blank, fid)), blank.hrr_dim)
    assert hrr.np.allclose(stored, recomputed, rtol=0.0, atol=dream._VECTOR_ATOL)


def test_tampered_payload_rejects_whole_bundle(acme, blank):
    """Case 3: any payload change breaks the sha -> the whole bundle is refused,
    nothing is written."""
    bundle, _ = _export(acme, [1, 2])
    tampered = json.loads(json.dumps(bundle))
    tampered["adds"][0]["content"] = "Acme ships a different dashboard on Fridays"
    with pytest.raises(ValueError, match="sha256"):
        dream.import_bundle(blank, tampered)
    assert blank._one("SELECT COUNT(*) AS n FROM facts")["n"] == 0


def test_per_fact_vector_mismatch_rejects_only_that_fact(acme, blank):
    """Case 4: a corrupted shipped blob fails verify -> that fact is rejected and
    counted; the rest of the bundle imports."""
    pytest.importorskip("numpy")
    bundle, _ = _export(acme, [1, 2], with_vectors=True)
    bundle["adds"][0]["vector"] = base64.b64encode(b"HRR1" + b"\x00" * 64 * 4).decode()
    bundle["sha256"] = dream.bundle_sha(bundle["adds"], bundle["retracts"])  # integrity now passes; the blob is the lie
    res = dream.import_bundle(blank, bundle)
    assert res["rejected"] == 1 and res["added"] == 1
    assert blank._one("SELECT COUNT(*) AS n FROM facts")["n"] == 1


def test_namespacing_default_and_mapping(acme, blank):
    """Case 5: a peer's entities arrive namespaced <from>:Name by default (key-space
    protection); a mapping merges one into a local name without recording an alias."""
    bundle, _ = _export(acme, [1])
    res = dream.import_bundle(blank, bundle)
    assert res["mapped"] == {"Acme": "acme:Acme", "dashboard": "acme:dashboard"}
    fid = blank._one("SELECT fact_id FROM facts WHERE content = ?", (bundle["adds"][0]["content"],))["fact_id"]
    assert _linked_names(blank, fid) == {"acme:Acme", "acme:dashboard"}
    # mapped: the same peer name lands on the local entity
    bundle2, _ = _export(acme, [2])
    res2 = dream.import_bundle(blank, bundle2, mapping={"Acme": "ACME Corp"})
    fid2 = blank._one("SELECT fact_id FROM facts WHERE content = ?", (bundle2["adds"][0]["content"],))["fact_id"]
    assert _linked_names(blank, fid2) == {"ACME Corp", "acme:Redis"}
    assert blank._one("SELECT aliases FROM entities WHERE name = 'ACME Corp'")["aliases"] == ""


def test_double_import_is_idempotent(acme, blank):
    """Case 6: the same (schema, from, sha) applied twice leaves the store byte-identical
    (facts, trust, links) — no cursor state, no drift."""
    bundle, _ = _export(acme, [1, 2, 3])
    dream.import_bundle(blank, bundle)

    def state():
        facts = [dict(r) for r in blank._conn.execute(
            "SELECT content, category, tags, trust_score, origin, created_at, updated_at "
            "FROM facts ORDER BY content")]
        links = sorted((r["content"], r["name"]) for r in blank._conn.execute(
            "SELECT f.content, e.name FROM facts f "
            "JOIN fact_entities fe ON fe.fact_id = f.fact_id "
            "JOIN entities e ON e.entity_id = fe.entity_id"))
        return {"facts": facts, "links": links}

    first = state()
    res = dream.import_bundle(blank, bundle)
    assert res["added"] == 0 and res["deduped"] == 3
    assert state() == first


def test_retract_scoped_to_sender_origin(acme, blank):
    """Case 7: a retract deletes only the sender's own copies — another peer's share and
    a local writer's fact with the same content survive (UNIQUE(content): one row per
    content, so the scope is the origin column, not a second row)."""
    bundle, _ = _export(acme, [1])
    dream.import_bundle(blank, bundle)
    x = bundle["adds"][0]["content"]
    blank.add_fact("Otherpeer keeps the build green", origin="shared:otherpeer", entities=["Otherpeer", "build"])
    y = "Otherpeer keeps the build green"
    blank.add_fact("The local team owns the roadmap", origin=None, entities=["roadmap"])
    z = "The local team owns the roadmap"
    retract = {"schema": 1, "from": "acme", "dim": 64, "ts": "2026-12-03T00:00:00Z",
               "report": "reconcile", "adds": [], "retracts": [x, y, z]}
    retract["sha256"] = dream.bundle_sha(retract["adds"], retract["retracts"])
    res = dream.import_bundle(blank, retract)
    assert res["retracted"] == 1
    assert _count(blank, x) == 0
    assert _count(blank, y) == 1  # other peer's share untouched
    assert _count(blank, z) == 1  # local writer's fact untouched


def test_unknown_schema_and_dim_mismatch_rejected(acme, blank):
    """Case 8: version and dimension are negotiated up front — unknown schema and dim
    mismatch both refuse the whole bundle before any write."""
    bundle, _ = _export(acme, [1])
    bad_schema = json.loads(json.dumps(bundle))
    bad_schema["schema"] = 2
    with pytest.raises(ValueError, match="schema"):
        dream.import_bundle(blank, bad_schema)
    bad_dim = json.loads(json.dumps(bundle))
    bad_dim["dim"] = 128
    with pytest.raises(ValueError, match="dim"):
        dream.import_bundle(blank, bad_dim)
    assert blank._one("SELECT COUNT(*) AS n FROM facts")["n"] == 0


def test_redaction_refuses_with_report(acme, blank, tmp_path):
    """Case 9: token- and path-shaped content makes the export refuse wholesale —
    the offending items are reported, never silently scrubbed."""
    store = MemoryStore(str(tmp_path / "secret.db"), hrr_dim=64)
    try:
        fid = store.add_fact("deploy key is Bearer REDACTION-FIXTURE-not-a-real-secret at /root/secrets/key.pem",
                             origin="acme", entities=["deploy"])
        with pytest.raises(dream.RedactionError) as ei:
            dream.export_bundle(store, agent="acme", facts=[fid], report="x", dim=64)
        assert {"token", "path"} <= {kind for kind, _ in ei.value.offending}
    finally:
        store.close()


def test_no_numpy_degrades_with_note(tmp_path, monkeypatch):
    """Case 10: a bundle carrying vector blobs imports fine on a no-numpy host —
    verify is skipped with a note, the row lands in keyword mode (vector NULL)."""
    pytest.importorskip("numpy")
    sender = MemoryStore(str(tmp_path / "s.db"), hrr_dim=64)
    sender.add_fact("Acme ships the dashboard on Fridays", origin="acme", entities=["Acme"])
    bundle, _ = dream.export_bundle(sender, agent="acme", facts=[1], report="sync", dim=64, with_vectors=True)
    assert "vector" in bundle["adds"][0]  # blob shipped from the numpy host
    sender.close()
    monkeypatch.setattr(hrr, "_HAS_NUMPY", False)
    monkeypatch.setattr(hrr, "np", None)
    receiver = MemoryStore(str(tmp_path / "r.db"), hrr_dim=64)
    try:
        assert receiver._hrr_available is False
        res = dream.import_bundle(receiver, bundle, verify_vectors=True)
        assert res["added"] == 1
        assert any("numpy unavailable" in n for n in res["notes"])
        assert receiver._one("SELECT hrr_vector FROM facts WHERE fact_id = 1")["hrr_vector"] is None
    finally:
        receiver.close()


def _run(*args, env):
    return subprocess.run(list(args), capture_output=True, text=True, env=env, timeout=60)


def test_export_caps_bundle_size(tmp_path):
    """The 50-adds cap keeps a bundle inside one board comment: an over-cap
    selection is refused (chunk it); at the cap, it passes."""
    store = MemoryStore(str(tmp_path / "cap.db"), hrr_dim=64)
    try:
        for i in range(51):
            store.add_fact(f"Acme note number {i} about the dashboard", origin="acme")
        with pytest.raises(ValueError, match="cap is 50"):
            dream.export_bundle(store, agent="acme", facts=list(range(1, 52)), report="x", dim=64)
        bundle, _ = dream.export_bundle(store, agent="acme", facts=list(range(1, 51)), report="x", dim=64)
        assert len(bundle["adds"]) == 50
    finally:
        store.close()


def test_cli_roundtrip_subprocess(tmp_path):
    """Case 11: the subprocess surface — export to file, import into a second store,
    JSON on stdout both directions, exit 0 on success and exit 1 + {"error"} on the
    no-selection refusal."""
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT.parent))
    a_db, b_db = str(tmp_path / "a.db"), str(tmp_path / "b.db")
    r = _run(sys.executable, "-m", "tiberius.cli", "--db", a_db, "add",
             "Acme ships the dashboard on Fridays", "--category", "work", "--origin", "acme", env=env)
    assert r.returncode == 0 and json.loads(r.stdout)["fact_id"] == 1
    r = _run(sys.executable, "-m", "tiberius.cli", "--db", a_db, "add",
             "The Acme cache tier uses Redis", "--origin", "acme", env=env)
    assert r.returncode == 0 and json.loads(r.stdout)["fact_id"] == 2
    bundle_path = str(tmp_path / "bundle.json")
    r = _run(sys.executable, "-m", "tiberius.cli", "--db", a_db, "dream", "share", "export",
             "--agent", "acme", "--facts", "1,2", "--report", "cli roundtrip", "--out", bundle_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    receipt = json.loads(r.stdout)
    assert receipt["written"] == bundle_path and receipt["facts"] == 2 and receipt["excluded"] == 0
    r = _run(sys.executable, "-m", "tiberius.cli", "--db", b_db, "dream", "share", "import", bundle_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    report = json.loads(r.stdout)
    assert report["added"] == 2 and report["rejected"] == 0 and report["retracted"] == 0
    # error direction: a share without a selection is refused, exit 1, JSON error
    r = _run(sys.executable, "-m", "tiberius.cli", "--db", a_db, "dream", "share", "export",
             "--agent", "acme", "--report", "x", env=env)
    assert r.returncode == 1 and "error" in json.loads(r.stdout)
