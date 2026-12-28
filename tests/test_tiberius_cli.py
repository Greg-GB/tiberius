"""CLI smoke: add → search → probe → extract roundtrip through cli.main() on a temp DB."""

import json

import pytest

from hermes_plugin_tiberius import cli
from hermes_plugin_tiberius import holographic as hrr


def _run(capsys, *argv: str):
    cli.main(list(argv))
    return json.loads(capsys.readouterr().out.strip())


def test_cli_roundtrip(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    out = _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")
    fid = out["fact_id"]

    out = _run(capsys, "--db", db, "search", "docker deploy host", "--top", "3")
    assert out["results"][0]["fact_id"] == fid
    assert "hrr_vector" not in out["results"][0]  # BLOBs never leak into CLI output


def test_cli_search_reports_total_pool(tmp_path, capsys):
    """search output carries 'total' (full matching pool) so callers can tell a window
    from the whole; 'count' stays the number returned. Non-search commands are untouched."""
    db = str(tmp_path / "c.db")
    for i in range(7):
        _run(capsys, "--db", db, "add", f"The widget factory shipped batch {i} to the docks.")
    out = _run(capsys, "--db", db, "search", "widget factory", "--top", "3")
    assert out["count"] == 3 and out["total"] == 7
    out = _run(capsys, "--db", db, "probe", "widget factory")
    assert "total" not in out


def test_cli_search_fusion_config_from_store_adjacent_pi_json(tmp_path, capsys):
    """The fusion knob (LIA-1366) is a store-adjacent pi.json key: "rrf" opts
    in, anything unrecognized falls back to blend rather than failing the
    command. The two modes score with different formulas, so the score gap
    proves the config reached the retriever — and the fallback scores exactly
    as blend does."""
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The database is PostgreSQL 16 with streaming replication.")
    _run(capsys, "--db", db, "add", "The deploy pipeline uses GitHub Actions for CI.")
    (tmp_path / "pi.json").write_text(json.dumps({"fusion": "blend"}))
    blend = _run(capsys, "--db", db, "search", "replication")["results"][0]
    (tmp_path / "pi.json").write_text(json.dumps({"fusion": "rrf"}))
    rrf = _run(capsys, "--db", db, "search", "replication")["results"][0]
    assert blend["content"].startswith("The database") and rrf["content"] == blend["content"]
    assert blend["score"] != rrf["score"]  # different fusion, different score formula
    (tmp_path / "pi.json").write_text(json.dumps({"fusion": "bogus"}))
    fallback = _run(capsys, "--db", db, "search", "replication")["results"][0]
    assert fallback["score"] == blend["score"]  # unrecognized → blend; the command never fails


def test_cli_show_roundtrip(tmp_path, capsys):
    """show: one fact by id — full row plus entities; BLOBs never leak into CLI output."""
    db = str(tmp_path / "s.db")
    out = _run(capsys, "--db", db, "add", "AcmeWidget aka AW ships to the docks on Tuesdays.")
    fid = out["fact_id"]
    out = _run(capsys, "--db", db, "show", str(fid))
    f = out["fact"]
    assert f["fact_id"] == fid
    assert f["content"] == "AcmeWidget aka AW ships to the docks on Tuesdays."
    assert {"category", "tags", "trust_score", "retrieval_count", "created_at", "updated_at", "entities"} <= set(f)
    ents = {e["name"].lower(): e for e in f["entities"]}
    assert "aw" in [a.lower() for a in ents["acmewidget"]["aliases"]]
    assert "hrr_vector" not in f  # same rule as search output


def test_cli_show_unknown_id_is_error(tmp_path, capsys):
    """Unknown id: {"error": ...} + exit 1 — the same contract as remove/feedback."""
    db = str(tmp_path / "s2.db")
    _run(capsys, "--db", db, "add", "The AcmeWidget ships to the docks on Tuesdays.")
    rc = cli.main(["--db", db, "show", "99999"])
    out = json.loads(capsys.readouterr().out.strip())
    assert rc == 1 and "not found" in out["error"]


def test_cli_entities_lists_bare_array(tmp_path, capsys):
    """entities: the contract is a bare JSON array (no {"results": ...} wrapper),
    fact_count desc then name asc, aliases parsed to a list."""
    db = str(tmp_path / "e.db")
    _run(capsys, "--db", db, "add", "AcmeWidget aka AW ships to the docks on Tuesdays.")
    _run(capsys, "--db", db, "add", "AcmeWidget crates are stamped with the batch number.")
    _run(capsys, "--db", db, "add", "BetaCo signs the dock manifests every Friday.")
    out = _run(capsys, "--db", db, "entities")
    assert isinstance(out, list)
    assert [r["name"] for r in out] == ["AcmeWidget", "BetaCo", "Friday", "Tuesdays"]
    assert [r["fact_count"] for r in out] == [2, 1, 1, 1]
    assert out[0]["aliases"] == ["AW"]


def test_cli_entities_top_caps_the_list(tmp_path, capsys):
    db = str(tmp_path / "e.db")
    _run(capsys, "--db", db, "add", "AcmeWidget aka AW ships to the docks on Tuesdays.")
    _run(capsys, "--db", db, "add", "BetaCo signs the dock manifests every Friday.")
    out = _run(capsys, "--db", db, "entities", "--top", "1")
    assert [r["name"] for r in out] == ["AcmeWidget"]  # tied counts: name asc


def test_cli_probe_and_extract(tmp_path, capsys, monkeypatch):
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")

    out = _run(capsys, "--db", db, "probe", "Docker")
    assert any(f["fact_id"] == 1 for f in out["results"])  # Docker extracted as entity at add time

    import io
    import sys
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        [{"role": "user", "content": "I prefer concise direct answers and the project uses Fastify with SQLite"}])))
    out = _run(capsys, "--db", db, "extract")
    assert out["added"] == 2  # one user_pref statement + one project statement


def test_cli_extract_broad_writes_below_floor(tmp_path, capsys, monkeypatch):
    """extract --broad: sentence-initial declaratives land at BROAD_TRUST with a
    -broad origin suffix, and stay out of search until promoted (docs/auto-extract.md)."""
    import io
    import sys

    db = str(tmp_path / "b.db")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        [{"role": "user",
          "content": "The auth service is the one that handles JWT signing."}])))
    out = _run(capsys, "--db", db, "extract", "--origin", "pi", "--broad")
    assert out["added"] == 1

    out = _run(capsys, "--db", db, "show", "1")
    f = out["fact"]
    assert f["trust_score"] == 0.2
    assert f["origin"] == "pi-broad"

    # Below the 0.3 recall floor: search sees nothing, list sees the row.
    out = _run(capsys, "--db", db, "search", "auth service JWT signing")
    assert out["results"] == []
    out = _run(capsys, "--db", db, "list")
    assert any(r["fact_id"] == 1 for r in out["results"])


def test_cli_extract_without_broad_ignores_declaratives(tmp_path, capsys, monkeypatch):
    """Default extract (broad off): a bare declarative is not harvested."""
    import io
    import sys

    db = str(tmp_path / "n.db")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        [{"role": "user",
          "content": "The auth service is the one that handles JWT signing."}])))
    out = _run(capsys, "--db", db, "extract", "--origin", "pi")
    assert out["added"] == 0


def test_cli_probe_top_caps_results(tmp_path, capsys):
    """probe honors --top; without it the default cap (10) applies, so a high-degree
    entity cannot dump an unbounded list into the caller's context."""
    db = str(tmp_path / "m.db")
    for i in range(12):
        _run(capsys, "--db", db, "add", f"Deploy job {i} runs Docker on builder host {i}.")

    out = _run(capsys, "--db", db, "probe", "Docker", "--top", "3")
    assert out["count"] == 3

    out = _run(capsys, "--db", db, "probe", "Docker")
    assert out["count"] == 10  # default cap, same as before --top existed


def test_cli_related_top_caps_results(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    for i in range(12):
        _run(capsys, "--db", db, "add", f"Deploy job {i} runs Docker on builder host {i}.")

    out = _run(capsys, "--db", db, "related", "Docker", "--top", "4")
    assert out["count"] == 4


def test_cli_add_reports_possible_duplicates(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")

    out = _run(capsys, "--db", db, "add", "Deploy pipeline uses Docker on the build host.")

    dups = out["possible_duplicates"]
    assert dups and dups[0]["fact_id"] == 1  # near-identical prior fact is surfaced
    assert "content" in dups[0] and "score" in dups[0]
    assert "remove the older" in out["note"]  # note is present and tells the agent what to do


def test_cli_add_omits_supplemental_fields_when_clean(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    out = _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")
    assert "possible_duplicates" not in out  # empty supplement is omitted — no noise on a clean add
    assert "note" not in out


def test_cli_list_since(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")

    assert _run(capsys, "--db", db, "list", "--since", "24h")["count"] == 1   # relative form
    assert _run(capsys, "--db", db, "list", "--since", "2000-01-01")["count"] == 1  # ISO date form

    rc = cli.main(["--db", db, "list", "--since", "banana"])
    assert rc == 1  # bad since is a JSON error + exit 1, not a traceback
    assert "error" in json.loads(capsys.readouterr().out.strip())


def test_cli_feedback_unknown_fact_id_is_json_error(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")

    rc = cli.main(["--db", db, "feedback", "999", "helpful"])

    assert rc == 1  # JSON error on stdout, exit 1 — not a traceback (the CLI contract)
    assert "error" in json.loads(capsys.readouterr().out.strip())


def test_cli_remove(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    out = _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")
    fid = out["fact_id"]

    out = _run(capsys, "--db", db, "remove", str(fid))
    assert out == {"removed": fid}

    out = _run(capsys, "--db", db, "search", "docker deploy host", "--top", "3")
    assert out["results"] == []  # fact row and its FTS entry are both gone

    rc = cli.main(["--db", db, "remove", "999"])
    assert rc == 1  # unknown id → JSON error, same contract as feedback
    assert "error" in json.loads(capsys.readouterr().out.strip())


def test_cli_update(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    out = _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")
    fid = out["fact_id"]

    out = _run(capsys, "--db", db, "update", str(fid),
               "--content", "The deploy pipeline uses Docker on the CI host.", "--tags", "deploy,docker")
    assert out == {"updated": fid}

    # New content is searchable under the new tokens; the removed token no longer matches
    # (the FTS update trigger reindexed, not just the facts row).
    out = _run(capsys, "--db", db, "search", "docker ci host", "--top", "3")
    assert out["results"][0]["fact_id"] == fid
    assert out["results"][0]["tags"] == "deploy,docker"
    out = _run(capsys, "--db", db, "search", "build", "--top", "3")
    assert out["results"] == []


def test_cli_update_trust_delta(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    out = _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")
    fid = out["fact_id"]

    out = _run(capsys, "--db", db, "update", str(fid), "--trust-delta", "0.25")
    assert out == {"updated": fid}
    out = _run(capsys, "--db", db, "list", "--top", "5")
    assert out["results"][0]["trust_score"] == 0.75  # 0.5 default + 0.25, clamped to [0, 1]


def test_cli_update_errors(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")

    rc = cli.main(["--db", db, "update", "999", "--content", "x"])
    assert rc == 1  # unknown id → JSON error, same contract as remove/feedback
    assert "error" in json.loads(capsys.readouterr().out.strip())

    rc = cli.main(["--db", db, "update", "1"])
    assert rc == 1  # no fields: a bare update is an error, not a silent updated_at touch
    assert "error" in json.loads(capsys.readouterr().out.strip())


def test_cli_contradict(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The Tiberius project stores facts in SQLite.")
    _run(capsys, "--db", db, "add", "The Tiberius project stores facts in PostgreSQL.")

    out = _run(capsys, "--db", db, "contradict", "--threshold", "0.0", "--top", "5")
    if not hrr._HAS_NUMPY:
        # contradict is HRR-only by design: content similarity needs vectors, so keyword
        # mode degrades to empty (no crash, no entity-sharing false positives)
        assert out["count"] == 0
        return
    assert out["count"] == 1
    pair = out["results"][0]
    assert "tiberius" in pair["shared_entities"]
    assert {pair["fact_a"]["content"], pair["fact_b"]["content"]} == {
        "The Tiberius project stores facts in SQLite.",
        "The Tiberius project stores facts in PostgreSQL.",
    }


def test_cli_list(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    out = _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")
    fid = out["fact_id"]

    out = _run(capsys, "--db", db, "list", "--top", "5")
    assert out["results"][0]["fact_id"] == fid
    assert "hrr_vector" not in out["results"][0]  # BLOBs never leak into CLI output


def test_cli_search_since_windows_results_and_total(tmp_path, capsys):
    """search --since: windowed results AND windowed total (the 'of N' marker)."""
    from hermes_plugin_tiberius.store import MemoryStore
    db = str(tmp_path / "c.db")
    first = _run(capsys, "--db", db, "add", "The widget factory shipped batch 0 to the docks.")
    _run(capsys, "--db", db, "add", "The widget factory shipped batch 1 to the docks.")
    _run(capsys, "--db", db, "add", "The widget factory shipped batch 2 to the docks.")
    store = MemoryStore(db_path=db)
    store._conn.execute("UPDATE facts SET created_at = '2026-01-01 00:00:00' WHERE fact_id = ?", (first["fact_id"],))
    store.close()
    out = _run(capsys, "--db", db, "search", "widget factory", "--top", "10", "--since", "24h")
    assert out["count"] == 2 and out["total"] == 2
    out = _run(capsys, "--db", db, "search", "widget factory", "--top", "10")
    assert out["count"] == 3 and out["total"] == 3


def test_cli_search_since_invalid_is_json_error(tmp_path, capsys):
    """bad --since value: JSON error on stdout, not a traceback."""
    db = str(tmp_path / "c.db")
    _run(capsys, "--db", db, "add", "The widget factory shipped batch 0.")
    out = _run(capsys, "--db", db, "search", "widget factory", "--since", "banana")
    assert "error" in out and "banana" in out["error"]


def test_cli_search_categories_and_exclude_filter_results_and_total(tmp_path, capsys):
    """search --categories a b + --exclude-category: both results and the 'of N' total are filtered."""
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The widget factory shipped batch 0 to the docks.", "--category", "project")
    _run(capsys, "--db", db, "add", "The widget factory shipped batch 1 to the docks.", "--category", "tool")
    _run(capsys, "--db", db, "add", "The widget factory shipped batch 2 to the docks.")  # general
    out = _run(capsys, "--db", db, "search", "widget factory docks",
               "--categories", "project", "tool", "--top", "10")
    assert out["count"] == 2 and out["total"] == 2
    assert {r["category"] for r in out["results"]} == {"project", "tool"}
    out = _run(capsys, "--db", db, "search", "widget factory docks",
               "--categories", "project", "tool", "--exclude-category", "tool", "--top", "10")
    assert out["count"] == 1 and out["total"] == 1
    assert out["results"][0]["category"] == "project"
    # --categories wins over --category when both are passed
    out = _run(capsys, "--db", db, "search", "widget factory docks",
               "--category", "general", "--categories", "project", "tool", "--top", "10")
    assert {r["category"] for r in out["results"]} == {"project", "tool"}


def test_cli_add_batch_reads_json_array_from_stdin(tmp_path, capsys, monkeypatch):
    """add-batch: JSON array on stdin (strings or objects) -> {added, duplicates, fact_ids}."""
    import io
    import sys
   
    db = str(tmp_path / "c.db")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps([
        "The widget factory ships batch 0 to the docks.",
        {"content": "The widget factory keeps its ledger in SQLite.", "category": "project"},
    ])))
    out = _run(capsys, "--db", db, "add-batch")
    assert out["added"] == 2 and out["duplicates"] == 0 and len(out["fact_ids"]) == 2
    ids = set(out["fact_ids"])
    out = _run(capsys, "--db", db, "search", "widget factory", "--top", "10")
    assert {r["fact_id"] for r in out["results"]} == ids


def test_cli_add_batch_empty_array_is_json_error(tmp_path, capsys, monkeypatch):
    import io
    import sys
    db = str(tmp_path / "c.db")
    monkeypatch.setattr(sys, "stdin", io.StringIO("[]"))
    out = _run(capsys, "--db", db, "add-batch")
    assert "error" in out and "non-empty" in out["error"]


def test_cli_feedback_comma_ids_batches_and_single_id_unchanged(tmp_path, capsys):
    """feedback 5,6,7 -> batch shape; feedback 5 -> today's exact single shape."""
    db = str(tmp_path / "c.db")
    a = _run(capsys, "--db", db, "add", "The widget factory ships batch 0 to the docks.")["fact_id"]
    b = _run(capsys, "--db", db, "add", "The widget factory keeps its ledger in SQLite.")["fact_id"]
    out = _run(capsys, "--db", db, "feedback", f"{a},{b}", "helpful")
    assert out["applied"] == 2 and all(r["ok"] for r in out["results"])
    out = _run(capsys, "--db", db, "feedback", str(a), "helpful")
    assert out["fact_id"] == a and "results" not in out  # single-id path byte-identical

def test_cli_stats_output(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The zephyr engine starts at dawn.")
    out = _run(capsys, "--db", db, "stats")
    assert out["total"] == 1
    assert out["by_category"] == {"general": 1}
    assert out["trust_buckets"] == {"0.5-0.7": 1}
    assert out["stale_count"] == 0


def test_cli_list_order_and_rejects_bad_order(tmp_path, capsys):
    db = str(tmp_path / "m.db")
    fid = _run(capsys, "--db", db, "add", "The zephyr engine starts at dawn.")["fact_id"]
    out = _run(capsys, "--db", db, "list", "--order", "recent")
    assert out["results"][0]["fact_id"] == fid
    with pytest.raises(SystemExit):
        _run(capsys, "--db", db, "list", "--order", "banana")  # argparse rejects unknown --order


def test_cli_probe_union_and_single(tmp_path, capsys):
    """CLI probe is variadic (docs/probe-union.md): `probe A B` unions the entity sets;
    one name still behaves exactly as before. The shared fact (linked to both entities)
    is pinned explicitly so an intersection bug — which would drop it — cannot hide
    behind the FTS fallback."""
    pytest.importorskip("numpy")
    db = str(tmp_path / "m.db")
    a = _run(capsys, "--db", db, "add", "Zephyr handles the nightly backups.")["fact_id"]
    b = _run(capsys, "--db", db, "add", "Nimbus fronts the public API gateway.")["fact_id"]
    shared = _run(capsys, "--db", db, "add", "Zephyr and Nimbus share the staging network.")["fact_id"]
    _run(capsys, "--db", db, "add", "Cirrus compiles the release artifacts.")["fact_id"]
    out = _run(capsys, "--db", db, "probe", "Zephyr", "Nimbus")
    ids = {r["fact_id"] for r in out["results"]}
    assert {a, b, shared} <= ids  # any-of union, shared fact included once
    assert len(ids) == len(out["results"])  # no duplicate rows
    out1 = _run(capsys, "--db", db, "probe", "Zephyr")
    ids1 = {r["fact_id"] for r in out1["results"]}
    assert a in ids1 and shared in ids1 and b not in ids1  # single name unchanged


def test_cli_checkpoint_roundtrip_replace_and_clear(tmp_path, capsys):
    """docs/checkpoint.md via the CLI: set (replace semantics) -> show -> set
    again -> clear."""
    db = str(tmp_path / "m.db")
    out = _run(capsys, "--db", db, "checkpoint", "set", "s1", "task: ship the AcmeWidget", "next: write tests")
    assert out["session"] == "s1"
    assert out["replaced"] == 0
    assert out["added"] == 2
    out = _run(capsys, "--db", db, "checkpoint", "show", "s1")
    assert out["count"] == 2
    assert {r["content"] for r in out["results"]} == {"task: ship the AcmeWidget", "next: write tests"}
    assert all(r["category"] == "checkpoint" for r in out["results"])
    out = _run(capsys, "--db", db, "checkpoint", "set", "s1", "task: done")
    assert out["replaced"] == 2
    assert _run(capsys, "--db", db, "checkpoint", "show", "s1")["count"] == 1
    assert _run(capsys, "--db", db, "checkpoint", "clear", "s1")["cleared"] == 1
    assert _run(capsys, "--db", db, "checkpoint", "show", "s1")["count"] == 0
    # an unknown session shows empty, not an error
    assert _run(capsys, "--db", db, "checkpoint", "show", "nope") == {"session": "nope", "results": [], "count": 0}


def test_cli_checkpoint_bounds_error(tmp_path, capsys):
    """More than 8 lines is a handoff-size violation: JSON error, exit 1, no
    partial write."""
    db = str(tmp_path / "m.db")
    rc = cli.main(["--db", db, "checkpoint", "set", "s1"] + [f"line {i}" for i in range(9)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert "1-8" in out["error"]
    assert _run(capsys, "--db", db, "checkpoint", "show", "s1")["count"] == 0


def test_cli_handoff_roundtrip_and_default_scope(tmp_path, capsys, monkeypatch):
    """docs/handoff.md via the CLI: set (replace semantics) -> show -> promote
    from a checkpoint -> clear. The scope defaults to the resolved working
    directory — a bare call means 'here' — and --scope overrides it."""
    db = str(tmp_path / "m.db")
    monkeypatch.chdir(tmp_path)
    here = str(tmp_path.resolve())
    out = _run(capsys, "--db", db, "handoff", "set", "task: ship the AcmeWidget", "next: write tests")
    assert out["scope"] == here  # default scope = cwd, resolved
    assert out["replaced"] == 0
    assert out["added"] == 2
    out = _run(capsys, "--db", db, "handoff", "show")
    assert out["count"] == 2
    assert {r["content"] for r in out["results"]} == {"task: ship the AcmeWidget", "next: write tests"}
    assert all(r["category"] == "handoff" for r in out["results"])
    out = _run(capsys, "--db", db, "handoff", "set", "--scope", str(tmp_path / "other"), "task: other scope")
    assert out["scope"] == str((tmp_path / "other").resolve())  # scopes are realpath-normalized
    # An unknown scope shows empty, not an error.
    assert _run(capsys, "--db", db, "handoff", "show", "--scope", str(tmp_path / "nope"))["count"] == 0
    # promote: the cwd's checkpoint becomes the cwd's handoff (replace).
    _run(capsys, "--db", db, "checkpoint", "set", "s1", "task: promoted line")
    out = _run(capsys, "--db", db, "handoff", "promote", "s1")
    assert out == {"session": "s1", "scope": here, "promoted": 1, "replaced": 2}
    out = _run(capsys, "--db", db, "handoff", "show")
    assert [r["content"] for r in out["results"]] == ["task: promoted line"]
    assert _run(capsys, "--db", db, "handoff", "clear")["cleared"] == 1
    assert _run(capsys, "--db", db, "handoff", "show")["count"] == 0


def test_cli_handoff_bounds_error(tmp_path, capsys):
    """More than 8 lines is a handoff-size violation: JSON error, exit 1, no
    partial write."""
    db = str(tmp_path / "m.db")
    rc = cli.main(["--db", db, "handoff", "set"] + [f"line {i}" for i in range(9)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert "1-8" in out["error"]
    assert _run(capsys, "--db", db, "handoff", "show")["count"] == 0


def test_cli_supersede_roundtrip_and_list_flag(tmp_path, capsys):
    """docs/supersede.md via the CLI: supersede replaces a fact, the old row
    is hidden from list by default, --include-superseded shows it, show still
    returns it with the pointer."""
    db = str(tmp_path / "m.db")
    fid = _run(capsys, "--db", db, "add", "The AcmeWidget service listens on port 7777.")["fact_id"]
    out = _run(capsys, "--db", db, "supersede", str(fid),
               "The AcmeWidget service now listens on port 8081.",
               "--category", "tool", "--tags", "ports,infra")
    assert out["superseded_fact_id"] == fid
    assert out["new_fact_id"] != fid
    assert _run(capsys, "--db", db, "show", str(fid))["fact"]["superseded_by"] == out["new_fact_id"]
    listed = _run(capsys, "--db", db, "list")["results"]
    assert all(r["fact_id"] != fid for r in listed)
    included = _run(capsys, "--db", db, "list", "--include-superseded")["results"]
    assert {r["fact_id"] for r in included} == {fid, out["new_fact_id"]}
    by_id = {r["fact_id"]: r for r in included}
    assert by_id[fid]["superseded_by"] == out["new_fact_id"]
    assert by_id[out["new_fact_id"]]["superseded_by"] is None


def test_cli_supersede_errors(tmp_path, capsys):
    """Unknown id and duplicate content are JSON errors with exit 1 — same
    contract as remove/update."""
    db = str(tmp_path / "m.db")
    fid = _run(capsys, "--db", db, "add", "The AcmeWidget service listens on port 7777.")["fact_id"]
    rc = cli.main(["--db", db, "supersede", "999", "A brand new statement."])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert "not found" in out["error"]
    rc = cli.main(["--db", db, "supersede", str(fid), "The AcmeWidget service listens on port 7777."])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert "content" in out["error"]
    assert len(_run(capsys, "--db", db, "list", "--include-superseded")["results"]) == 1


def test_cli_add_origin_defaults_to_cli(tmp_path, capsys):
    """docs/provenance.md: CLI writes are stamped 'cli' by default."""
    db = str(tmp_path / "m.db")
    fid = _run(capsys, "--db", db, "add", "The relay keeps the default writer tag.")["fact_id"]
    out = _run(capsys, "--db", db, "show", str(fid))
    assert out["fact"]["origin"] == "cli"
    fid2 = _run(capsys, "--db", db, "add", "The relay keeps a named writer tag.",
                "--origin", "opencode")["fact_id"]
    out = _run(capsys, "--db", db, "show", str(fid2))
    assert out["fact"]["origin"] == "opencode"


def test_cli_list_origin_filters(tmp_path, capsys):
    """list --origin includes one writer's rows; --exclude-origin drops one
    writer but keeps legacy NULL-origin rows."""
    from hermes_plugin_tiberius.store import MemoryStore
    db = str(tmp_path / "m.db")
    store = MemoryStore(db, hrr_dim=64)
    store.add_fact("The relay backup plan alpha.")  # legacy: no writer stamped
    store.close()
    _run(capsys, "--db", db, "add", "The relay backup plan beta.", "--origin", "cli")
    _run(capsys, "--db", db, "add", "The relay backup plan gamma.", "--origin", "opencode")
    out = _run(capsys, "--db", db, "list", "--origin", "cli")
    assert out["count"] == 1 and out["results"][0]["origin"] == "cli"
    out = _run(capsys, "--db", db, "list", "--exclude-origin", "cli")
    assert out["count"] == 2  # legacy NULL row + opencode row
    assert {f["origin"] for f in out["results"]} == {None, "opencode"}


def test_cli_add_project_recorded_at_write_time(tmp_path, capsys):
    """docs/project-facet.md: --project is stamped on the row at write time;
    a row written without one stays NULL (legacy-safe), and show carries it."""
    db = str(tmp_path / "m.db")
    fid = _run(capsys, "--db", db, "add", "The relay keeps the faceted route.",
                "--project", "acme/widgets")["fact_id"]
    out = _run(capsys, "--db", db, "show", str(fid))
    assert out["fact"]["project"] == "acme/widgets"
    fid2 = _run(capsys, "--db", db, "add", "The relay keeps the legacy route.")["fact_id"]
    out = _run(capsys, "--db", db, "show", str(fid2))
    assert out["fact"]["project"] is None


def test_cli_add_batch_stamps_project_on_every_row(tmp_path, capsys, monkeypatch):
    """add-batch --project stamps the batch-level facet on every row it adds."""
    import io
    import sys
    db = str(tmp_path / "m.db")
    monkeypatch.setattr(sys, "stdin",
                        io.StringIO(json.dumps(["Faceted batch one.", "Faceted batch two."])))
    out = _run(capsys, "--db", db, "add-batch", "--project", "acme/widgets")
    assert out["added"] == 2
    for fid in out["fact_ids"]:
        row = _run(capsys, "--db", db, "show", str(fid))
        assert row["fact"]["project"] == "acme/widgets"


def test_cli_search_project_filters(tmp_path, capsys):
    """search --project includes one project's rows; --exclude-project drops
    one but keeps legacy NULL-project rows (docs/project-facet.md)."""
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The relay backup plan alpha.")  # legacy: no facet
    _run(capsys, "--db", db, "add", "The relay backup plan beta.", "--project", "acme/widgets")
    _run(capsys, "--db", db, "add", "The relay backup plan gamma.", "--project", "zeta/dock")
    out = _run(capsys, "--db", db, "search", "relay backup plan", "--top", "10",
                "--project", "acme/widgets")
    assert {r["project"] for r in out["results"]} == {"acme/widgets"}
    out = _run(capsys, "--db", db, "search", "relay backup plan", "--top", "10",
                "--exclude-project", "acme/widgets")
    assert {r["project"] for r in out["results"]} == {None, "zeta/dock"}


def test_cli_list_rows_carry_project(tmp_path, capsys):
    """show/list rows carry the project field (docs/project-facet.md)."""
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The relay legacy route row.", "--project", "acme/widgets")
    out = _run(capsys, "--db", db, "list")
    assert out["results"][0]["project"] == "acme/widgets"


def test_cli_stats_reports_by_project(tmp_path, capsys):
    """stats reports the per-project breakdown; legacy rows count under 'null'."""
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "Stats row with no project.")
    _run(capsys, "--db", db, "add", "Stats row in acme.", "--project", "acme/widgets")
    out = _run(capsys, "--db", db, "stats")
    assert out["by_project"] == {"null": 1, "acme/widgets": 1}


def test_cli_search_origin_and_stats_breakdown(tmp_path, capsys):
    """search --origin filters the pool (and 'total' agrees); stats reports
    the per-origin breakdown with a 'null' bucket for legacy rows."""
    from hermes_plugin_tiberius.store import MemoryStore
    db = str(tmp_path / "m.db")
    store = MemoryStore(db, hrr_dim=64)
    store.add_fact("The relay service keeps route one.")  # legacy: no writer stamped
    store.close()
    _run(capsys, "--db", db, "add", "The relay service keeps route two.", "--origin", "cli")
    out = _run(capsys, "--db", db, "search", "relay service route", "--origin", "cli")
    assert out["total"] == 1 and out["count"] == 1
    assert out["results"][0]["origin"] == "cli"
    out = _run(capsys, "--db", db, "stats")
    assert out["by_origin"] == {"null": 1, "cli": 1}


def test_cli_merge_roundtrip(tmp_path, capsys):
    """docs/merge.md via the CLI: fold from into the survivor — the merged
    row is returned, the from row is gone from list, and errors are the JSON
    error envelope with a nonzero exit."""
    db = str(tmp_path / "m.db")
    survivor = _run(capsys, "--db", db, "add", "The AcmeWidget service listens on port 7777.")["fact_id"]
    other = _run(capsys, "--db", db, "add", "The ZetaCorp yard stores RelayX spares.")["fact_id"]
    out = _run(capsys, "--db", db, "merge", str(other), str(survivor))
    assert out["fact_id"] == survivor
    assert "RelayX" in out["content"] and "AcmeWidget" in out["content"]
    assert all(r["fact_id"] != other for r in _run(capsys, "--db", db, "list")["results"])
    out = _run(capsys, "--db", db, "merge", str(survivor), str(survivor))
    assert "distinct" in out["error"]
    out = _run(capsys, "--db", db, "merge", "99999", str(survivor))
    assert "not found" in out["error"]


def test_cli_hygiene_report_and_apply(tmp_path, capsys):
    """docs/hygiene.md via the CLI: the report carries all five sections with
    capped items + total counts, and --apply orphans prunes zero-fact entities only."""
    db = str(tmp_path / "hyg.db")
    a = _run(capsys, "--db", db, "add", "The AcmeWidget dock holds two gantries.")["fact_id"]
    b = _run(capsys, "--db", db, "add", "The AcmeWidget dock holds three gantries.")["fact_id"]
    gone = _run(capsys, "--db", db, "add", "OnlyQuarry is a quarry.")["fact_id"]
    _run(capsys, "--db", db, "remove", str(gone))
    rep = _run(capsys, "--db", db, "hygiene")
    assert set(rep) == {"orphan_entities", "near_duplicates", "oversized_facts", "low_trust", "superseded_count"}
    names = {i["name"]: i["fact_count"] for i in rep["orphan_entities"]["items"]}
    assert names.get("OnlyQuarry") == 0
    assert rep["near_duplicates"]["count"] == 1
    assert sorted(x["fact_id"] for x in rep["near_duplicates"]["clusters"][0]) == sorted((a, b))
    # caps: limit=1 keeps the count, trims the items
    capped = _run(capsys, "--db", db, "hygiene", "--limit", "1")
    assert len(capped["orphan_entities"]["items"]) <= 1
    assert capped["orphan_entities"]["count"] == rep["orphan_entities"]["count"]
    # apply: prunes the orphan, keeps single-fact entities, idempotent after
    out = _run(capsys, "--db", db, "hygiene", "--apply", "orphans")
    assert out["pruned_orphan_entities"] == 1
    assert _run(capsys, "--db", db, "hygiene", "--apply", "orphans")["pruned_orphan_entities"] == 0
    assert "OnlyQuarry" not in json.dumps(_run(capsys, "--db", db, "entities"))
    # the report itself wrote nothing
    assert _run(capsys, "--db", db, "list")["count"] == 2


def test_cli_search_filler_gate(tmp_path, capsys):
    """docs/filler-gate.md: a pure-filler search short-circuits with the
    filler_gated marker + note; --no-filler-gate bypasses; the skip surfaces
    in stats' filler.skips_7d."""
    db = str(tmp_path / "fg.db")
    _run(capsys, "--db", db, "add", "The widget factory ships to the docks on Tuesdays.")
    out = _run(capsys, "--db", db, "search", "sure")
    assert out["results"] == [] and out["count"] == 0 and out["total"] == 0
    assert out["filler_gated"] is True and "note" in out

    out = _run(capsys, "--db", db, "search", "widget factory")
    assert out["count"] == 1 and "filler_gated" not in out, "real queries pass through unmarked"

    stats = _run(capsys, "--db", db, "stats")
    assert stats["filler"]["skips_7d"] == 1, "the gated skip is counted"

    # bypass: gate off -> the search runs (honest empty for 'sure'), no marker
    out = _run(capsys, "--db", db, "search", "sure", "--no-filler-gate")
    assert "filler_gated" not in out


def test_cli_search_hit_carries_followup_note(tmp_path, capsys):
    """Supplemental output (ARCHITECTURE.md): a search hit carries one ready-to-run
    follow-up line — show <top id> plus a probe on an entity from the hit rows."""
    db = str(tmp_path / "fn.db")
    _run(capsys, "--db", db, "add", "Alice owns the search team and reviews retrieval changes.")
    out = _run(capsys, "--db", db, "search", "search team")
    assert out["note"].startswith("follow-up: show ")
    assert 'probe "Alice"' in out["note"]


def test_cli_search_empty_carries_retry_suggestions(tmp_path, capsys):
    """Empty search: retry suggestions — rephrase/entity discovery always, a probe when
    the query names a known entity (aliases included, canonical name suggested), and the
    drop-the-window hint when --since was set. No new telemetry: query_misses covers it."""
    db = str(tmp_path / "fe.db")
    _run(capsys, "--db", db, "add", "Session Cache aka Redis runs on port 6379.")
    out = _run(capsys, "--db", db, "search", "zzz nonexistent")
    assert out["note"].startswith("no matches — try:")
    assert "rephrase with the store's words" in out["note"]
    assert "probe" not in out["note"], "no entity named -> no probe suggestion"
    # query names the entity by alias -> the probe suggestion carries the canonical name
    out = _run(capsys, "--db", db, "search", "zzz redis", "--min-trust", "0.9")
    assert out["count"] == 0 and 'probe "Session Cache"' in out["note"]
    # window set -> the widen hint rides along
    out = _run(capsys, "--db", db, "search", "zzz nonexistent", "--since", "7d")
    assert "drop --since" in out["note"]


def test_cli_search_empty_names_two_entities_suggests_reason(tmp_path, capsys):
    """Two known entities named by an empty query -> the compositional follow-up (reason),
    not a single-entity probe."""
    db = str(tmp_path / "fr.db")
    _run(capsys, "--db", db, "add", "Alice owns the search team.")
    _run(capsys, "--db", db, "add", "The deploy pipeline runs on Docker and takes about eight minutes.")
    out = _run(capsys, "--db", db, "search", "zzz alice docker", "--min-trust", "0.9")
    assert out["count"] == 0
    assert 'reason "Alice"' in out["note"] and '"Docker"' in out["note"]


def test_cli_search_filler_note_suggests_rephrase(tmp_path, capsys):
    """The filler-gated note keeps its --no-filler-gate advice and gains the retry
    suggestion (rephrase with the content words)."""
    db = str(tmp_path / "ff.db")
    _run(capsys, "--db", db, "add", "The widget factory ships to the docks.")
    out = _run(capsys, "--db", db, "search", "sure")
    assert out["filler_gated"] is True
    assert "--no-filler-gate" in out["note"] and "rephrase" in out["note"]


def test_cli_search_compact_lists_one_line_per_hit(tmp_path, capsys):
    """search --compact: one triage line per hit (id | category | trust | first 80 chars),
    the note still rides, count/total unchanged."""
    db = str(tmp_path / "fc.db")
    out = _run(capsys, "--db", db, "add", "The deploy pipeline uses Docker on the build host.")
    fid = out["fact_id"]
    out = _run(capsys, "--db", db, "search", "docker", "--compact")
    line = out["results"][0]
    assert isinstance(line, str)
    line_id, cat, trust, snippet = [p.strip() for p in line.split(" | ", 3)]
    assert line_id == str(fid) and cat == "general" and trust == "0.50"
    assert snippet.startswith("The deploy pipeline uses Docker")
    assert out["count"] == 1 and out["total"] == 1 and "note" in out
    # long content truncates at 80 chars with an ellipsis
    _run(capsys, "--db", db, "add", "longfact " + "y" * 100 + " tail")
    out = _run(capsys, "--db", db, "search", "longfact", "--compact")
    snippet = out["results"][0].split(" | ", 3)[3]
    assert snippet.endswith("…") and len(snippet) == 81


def test_cli_search_note_is_search_only(tmp_path, capsys):
    """The note is search-only: probe/related/list ARE the follow-ups and carry none."""
    db = str(tmp_path / "fo.db")
    _run(capsys, "--db", db, "add", "Alice owns the search team.")
    for argv in (["probe", "Alice"], ["related", "Alice"], ["list"], ["contradict"]):
        out = _run(capsys, "--db", db, *argv)
        assert "note" not in out, argv


def test_cli_reextract_dry_run_then_apply(tmp_path, capsys):
    """docs/reextract.md: reextract is dry-run by default (report only); --apply
    rebuilds the links and prunes the orphaned junk entity."""
    db = str(tmp_path / "rx.db")
    out = _run(capsys, "--db", db, "add", "The AcmeWidget ships to the docks on Tuesdays.")
    fid = out["fact_id"]
    # inject a legacy junk link (old-resolver style) straight into the store
    import sqlite3
    conn = sqlite3.connect(db)
    cur = conn.execute("INSERT INTO entities (name) VALUES (?)", ("(the project",))
    eid = cur.lastrowid
    conn.execute("INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)", (fid, eid))
    conn.commit()
    conn.close()

    out = _run(capsys, "--db", db, "reextract")
    assert out["mode"] == "dry_run" and out["links_dropped"] == 1
    assert out["top_dropped"] == [{"name": "(the project", "facts": 1}]

    out = _run(capsys, "--db", db, "reextract", "--apply")
    assert out["mode"] == "apply" and out["facts_reextracted"] == 1 and out["orphans_pruned"] == 1

    entities = {e["name"] for e in _run(capsys, "--db", db, "entities")}
    assert "(the project" not in entities and "AcmeWidget" in entities


def test_cli_rows_carry_age_and_stale(tmp_path, capsys):
    """docs/staleness.md: recall rows carry age_days always; stale=true only when
    the store-local pi.json sets stale_after_days and the fact is past it.
    Annotation only — row order is untouched."""
    import datetime as dt, json, os, sqlite3
    db_dir = tmp_path / "staledb"
    db_dir.mkdir()
    db = str(db_dir / "m.db")
    out = _run(capsys, "--db", db, "add", "The AcmeWidget ships to the docks on Tuesdays.")
    fid = out["fact_id"]

    # backdate the fact 40 days (updated_at AND created_at — age keys on updated_at)
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE facts SET created_at = ?, updated_at = ? WHERE fact_id = ?", (old, old, fid))
    conn.commit()
    conn.close()

    # no threshold configured -> age shown, no stale flag
    out = _run(capsys, "--db", db, "search", "acme widget")
    row = out["results"][0]
    assert row["age_days"] == 40 and "stale" not in row

    # threshold configured -> stale flag appears
    (db_dir / "pi.json").write_text(json.dumps({"stale_after_days": 30}))
    out = _run(capsys, "--db", db, "search", "acme widget")
    row = out["results"][0]
    assert row["age_days"] == 40 and row["stale"] is True

    # brief rows carry the same annotation
    out = _run(capsys, "--db", db, "brief", "acme widget")
    brow = out["facts"][0]
    assert brow["age_days"] == 40 and brow["stale"] is True

    # fresh facts are never flagged, whatever the threshold
    _run(capsys, "--db", db, "add", "The GadgetWorks plant runs two shifts.")
    out = _run(capsys, "--db", db, "search", "gadgetworks")
    assert out["results"][0]["age_days"] == 0 and "stale" not in out["results"][0]


def test_cli_backup_produces_a_restorable_copy(tmp_path, capsys, monkeypatch):
    """backup (LIA-975): a consistent copy of the store via SQLite's online backup
    API — finalized to a single self-contained file, and restorable: the fact count
    and a sample query survive a bare copy of the backup."""
    import os
    import shutil

    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The backup verb uses the SQLite online backup API.")
    _run(capsys, "--db", db, "add", "Consistent copies matter under concurrent writers.")
    # This test is about the memory store; keep any dream queue out of it.
    monkeypatch.delenv("TIBERIUS_DREAM_DB", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)

    out = _run(capsys, "--db", db, "backup", "--no-dream")
    assert len(out["backups"]) == 1
    mem = out["backups"][0]
    assert mem["kind"] == "memory" and mem["table"] == "facts"
    assert mem["rows"] == 2 and mem["integrity"] == "ok"
    # Finalized to one file: no -wal/-shm companions that a bare copy would lose.
    assert not os.path.exists(mem["backup"] + "-wal")
    assert not os.path.exists(mem["backup"] + "-shm")

    # Restore drill: the copy stands on its own — fact count + a sample query.
    restored = tmp_path / "restore" / "m.db"
    restored.parent.mkdir(parents=True)
    shutil.copy(mem["backup"], restored)
    assert _run(capsys, "--db", str(restored), "stats")["total"] == 2
    hit = _run(capsys, "--db", str(restored), "search", "online backup API", "--top", "1")
    assert hit["results"][0]["content"] == "The backup verb uses the SQLite online backup API."


def test_cli_backup_includes_the_dream_queue(tmp_path, capsys, monkeypatch):
    """backup also copies the dream queue when one exists (LIA-975); --no-dream
    backs up the memory store alone."""
    db = str(tmp_path / "m.db")
    dream = str(tmp_path / "dream.db")
    _run(capsys, "--db", db, "add", "A fact for the backup test.")
    monkeypatch.setenv("TIBERIUS_DREAM_DB", dream)
    _run(capsys, "dream", "mark", "--source", "pi", "--session", "s1",
         "--event", "user_correction", "--turn", "t1", "--summary", "a correction", "--evidence", "ev")

    out = _run(capsys, "--db", db, "backup")
    by_kind = {b["kind"]: b for b in out["backups"]}
    assert set(by_kind) == {"memory", "dream"}
    assert by_kind["dream"]["table"] == "marks" and by_kind["dream"]["rows"] == 1
    assert by_kind["dream"]["integrity"] == "ok"

    out2 = _run(capsys, "--db", db, "backup", "--no-dream")
    assert [b["kind"] for b in out2["backups"]] == ["memory"]


# --- backup-sweep: the scheduled half of the backup story (LIA-1342) ----------

def _sweep_env(monkeypatch):
    """Keep the environment out of the sweep tests: the dream queue is not the
    regime under test (the backup tests delenv both — same discipline), and no
    TIBERIUS_BACKUP_* override may leak in from the host."""
    monkeypatch.delenv("TIBERIUS_DREAM_DB", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    for var in ("TIBERIUS_BACKUP_DEST", "TIBERIUS_BACKUP_INTERVAL_HOURS", "TIBERIUS_BACKUP_KEEP"):
        monkeypatch.delenv(var, raising=False)


def test_cli_backup_sweep_takes_the_first_snapshot(tmp_path, capsys, monkeypatch):
    """An empty dest means due: the sweep takes the first snapshot, reports the
    regime it applied, and writes the log line the regime is diagnosed from."""
    _sweep_env(monkeypatch)
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "The sweep backs up when the newest snapshot is stale.")
    dest = tmp_path / "backups"
    out = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest), "--no-dream")
    assert out["swept"] is True
    assert out["reason"] == "no snapshot yet"
    assert out["interval_hours"] == 24 and out["keep"] == 14  # the defaults
    assert len(out["backups"]) == 1
    assert out["backups"][0]["integrity"] == "ok" and out["backups"][0]["rows"] == 1
    files = list(dest.glob("*.backup-*.db"))
    assert [f.name for f in files] == [out["backups"][0]["backup"].split("/")[-1]]
    log = (dest / "sweep.log").read_text()
    assert log.count("swept ") == 1 and "integrity ok" in log


def test_cli_backup_sweep_skips_a_fresh_snapshot(tmp_path, capsys, monkeypatch):
    """A snapshot younger than the interval means skip — no second file, no log
    line, and the report says why (the age gate is the whole regime)."""
    _sweep_env(monkeypatch)
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "A fresh snapshot means the sweep does nothing.")
    dest = tmp_path / "backups"
    first = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest), "--no-dream")
    assert first["swept"] is True
    out = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest), "--no-dream")
    assert out["swept"] is False and "fresh" in out["reason"]
    assert out["age_hours"] is not None and out["age_hours"] < 1
    assert len(list(dest.glob("*.backup-*.db"))) == 1
    assert (dest / "sweep.log").read_text().count("swept ") == 1


def test_cli_backup_sweep_takes_a_stale_snapshot(tmp_path, capsys, monkeypatch):
    """The filename stamp is the age authority: a snapshot older than the
    interval is stale, and the sweep takes a new one beside it. The interval
    flag moves the gate."""
    _sweep_env(monkeypatch)
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "Staleness is judged by the snapshot's stamp.")
    dest = tmp_path / "backups"
    dest.mkdir()
    (dest / "m.backup-20261220T000000Z.db").write_bytes(b"")  # six days old
    out = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest), "--no-dream")
    assert out["swept"] is True and "stale" in out["reason"]
    assert out["age_hours"] > 24 * 5
    assert len(list(dest.glob("*.backup-*.db"))) == 2
    out2 = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest),
                "--interval-hours", "10000", "--no-dream")
    assert out2["swept"] is False and "fresh" in out2["reason"]


def test_cli_backup_sweep_rotates_to_keep_n(tmp_path, capsys, monkeypatch):
    """Rotation keeps the newest N per kind: the oldest snapshots are removed,
    the just-written one never is, and the report names what went."""
    _sweep_env(monkeypatch)
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "Rotation keeps the newest keep-N snapshots.")
    dest = tmp_path / "backups"
    dest.mkdir()
    old_stamps = ["20261201T000000Z", "20261202T000000Z", "20261203T000000Z",
                  "20261204T000000Z", "20261205T000000Z"]
    for st in old_stamps:
        (dest / f"m.backup-{st}.db").write_bytes(b"")
    out = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest), "--keep", "2", "--no-dream")
    assert out["swept"] is True
    # 5 old + 1 new = 6, keep 2 -> the 4 oldest removed, oldest first.
    assert out["rotated"] == [f"m.backup-{st}.db" for st in old_stamps[:4]]
    survivors = sorted(p.name for p in dest.glob("*.backup-*.db"))
    assert len(survivors) == 2
    assert "m.backup-20261205T000000Z.db" in survivors  # the newest old one
    assert out["backups"][0]["backup"].split("/")[-1] in survivors  # the new one


def test_cli_backup_sweep_reads_config_and_env_over_defaults(tmp_path, capsys, monkeypatch):
    """The regime resolves flags > env > store-adjacent pi.json > defaults:
    pi.json keys set the regime, env beats the file, flags beat both."""
    from datetime import datetime, timedelta, timezone

    _sweep_env(monkeypatch)
    db = str(tmp_path / "m.db")  # store-adjacent config = tmp_path/pi.json
    _run(capsys, "--db", db, "add", "The regime's keys sit in the store's pi.json.")
    (tmp_path / "pi.json").write_text(json.dumps(
        {"backup_interval_hours": 1, "backup_keep": 2}))
    dest = tmp_path / "backups"
    dest.mkdir()
    two_h_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y%m%dT%H%M%SZ")
    (dest / f"m.backup-{two_h_ago}.db").write_bytes(b"")

    # pi.json's 1 h interval: the 2 h snapshot is stale (the 24 h default would skip).
    out = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest), "--no-dream")
    assert out["swept"] is True
    assert out["interval_hours"] == 1 and out["keep"] == 2

    # env beats the file: reset the stale snapshot; interval 10000 h (env) must
    # skip it where pi.json's 1 h would have swept.
    for f in dest.glob("*.backup-*.db"):
        f.unlink()
    (dest / f"m.backup-{two_h_ago}.db").write_bytes(b"")
    monkeypatch.setenv("TIBERIUS_BACKUP_INTERVAL_HOURS", "10000")
    out2 = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest), "--no-dream")
    assert out2["swept"] is False and out2["interval_hours"] == 10000

    # flags beat env: interval 0.5 h (flag) makes the 2 h snapshot stale again.
    out3 = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest),
                "--interval-hours", "0.5", "--no-dream")
    assert out3["swept"] is True and out3["interval_hours"] == 0.5


def test_cli_backup_sweep_yields_to_a_held_lock(tmp_path, capsys, monkeypatch):
    """One sweep at a time per dest: a held lock makes the sweep report and
    return instead of racing (two pi instances share one store). flock is
    POSIX-only; Windows runs the sweep unlocked, so the test skips there."""
    fcntl = pytest.importorskip("fcntl")
    _sweep_env(monkeypatch)
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "Two instances share one store; one sweep at a time.")
    dest = tmp_path / "backups"
    dest.mkdir()
    lock = open(dest / ".sweep.lock", "a+")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        out = _run(capsys, "--db", db, "backup-sweep", "--dest", str(dest), "--no-dream")
        assert out["swept"] is False and "lock" in out["reason"]
        assert not list(dest.glob("*.backup-*.db"))  # nothing taken under the lock
    finally:
        lock.close()


def test_cli_backup_sweep_reports_a_missing_store(tmp_path, capsys, monkeypatch):
    """A missing store is the error report, never a crash — the hook's
    fire-and-forget contract depends on the JSON shape."""
    _sweep_env(monkeypatch)
    out = _run(capsys, "--db", str(tmp_path / "nope.db"), "backup-sweep")
    assert out["swept"] is False and "not found" in out["error"]


def test_cli_backup_sweep_reports_an_unwritable_dest(tmp_path, capsys):
    """A dest that cannot be created is an error report, never a crash."""
    db = str(tmp_path / "m.db")
    _run(capsys, "--db", db, "add", "An unwritable dest reports an error.")
    blocker = tmp_path / "blocker"
    blocker.write_text("x")  # a FILE where the dest's parent must be a dir
    out = _run(capsys, "--db", db, "backup-sweep", "--dest", str(blocker / "backups"), "--no-dream")
    assert out["swept"] is False and "error" in out


def test_cli_version_flag(capsys):
    """--version: exit 0, stdout carries the tiberius version + python + numpy
    state — the exact environment block the bug template asks for."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("tiberius ")
    assert "(python " in out and "numpy" in out
