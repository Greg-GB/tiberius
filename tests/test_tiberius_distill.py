"""Board distiller (LIA-1343, docs/distill.md): extraction precision, the
ephemeral corpus filter, the near-dup check, the hygiene backstop,
import discipline (floor trust + provenance origin), idempotent re-runs,
the --since window, the report surface, the fetcher's wire shape, and CLI
dispatch.

No network: fetch_board_notes is never called with a live socket — the
pipeline runs over fixture note dicts and the fetcher is proven with a
stubbed opener (AGENTS.md rule 4: no network calls in tests).

Fixture law (scripts/leak-scan.sh): the hygiene fixture carries redaction
shapes that the GENERIC leak set does NOT match — the dream-share
REDACTION-FIXTURE Bearer token shape and /root/ paths — so this test file
never trips the scanner.
"""

import json

import pytest

from hermes_plugin_tiberius import cli
from hermes_plugin_tiberius import distill
from hermes_plugin_tiberius.store import MemoryStore

_NOTE_CLEAN = {
    "key": "N1", "board": "test", "task_key": "LIA-101", "title": "Schedule the backup",
    "body": (
        "We decided to keep the compose as a single xenithium service.\n"
        "The backup regime is live now.\n"
    ),
    "created_at": "2026-12-26T20:00:00Z", "created_by": "pi", "sha": "abc123",
}
_NOTE_DIRTY = {
    "key": "N2", "board": "test", "task_key": "LIA-102", "title": "Rotate the deploy key",
    "body": (
        "We decided to rotate the deploy key.\n"
        "The old key is Bearer REDACTION-FIXTURE-not-a-real-secret at /root/secrets/key.pem.\n"
    ),
    "created_at": "2026-12-26T20:05:00Z", "created_by": "pi", "sha": "def456",
}
_NOTE_OLD = dict(_NOTE_CLEAN, key="N0", task_key="LIA-99", created_at="2026-01-01T00:00:00Z")

_DECISION = "We decided to keep the compose as a single xenithium service."
_DECLARATIVE = "The backup regime is live now."

# Ephemeral-corpus fixtures — the evidence classes from the 2026-12-26 harvest
# and the 2026-12-29 dry-run (5/5 kept samples were ephemeral). Generic names,
# no redaction shapes (fixture law above).
_NOTE_EPHEMERAL = {
    "key": "N4", "board": "test", "task_key": "LIA-104", "title": "Cross-board handoff",
    "body": (
        "The real task is on the staging board: LIA-1281.\n"
        "Your action is unchanged and fully unblocked: re-refresh your surface from the stamp.\n"
        "Length is deliberate: this is the row the owner asked for, and every claim below is anchored to board work.\n"
        "If the row is already done by the time your cron picks this up, post your read there anyway; it stays as history and I will decide.\n"
        "The gateway is serving the new build,…\n"
    ),
    "created_at": "2026-12-26T21:00:00Z", "created_by": "pi", "sha": "ghi789",
}
_NOTE_BOILERPLATE = {
    "key": "N5", "board": "test", "task_key": "LIA-105", "title": "Close notes",
    "body": (
        "The row is a record, not a gate — the merged PR is the verdict on record.\n"
        "The standing bar is green at the merge commit: gofmt clean, build and vet OK.\n"
        "My PASS verdict is on record (comment 1223; PR fact).\n"
    ),
    "created_at": "2026-12-26T21:05:00Z", "created_by": "pi", "sha": "jkl012",
}
# A durable statement: matches the broad pattern, fires no ephemeral class.
_DURABLE = "The gateway is serving the Qwen4 model on the local render card"
_NOTE_DURABLE = {
    "key": "N6", "board": "test", "task_key": "LIA-106", "title": "A durable fact",
    "body": _DURABLE + ".\n",
    "created_at": "2026-12-26T21:10:00Z", "created_by": "pi", "sha": "mno345",
}


def _store(tmp_path):
    return MemoryStore(db_path=str(tmp_path / "m.db"))


def test_distill_note_extracts_decisions_and_declaratives():
    out = distill.distill_note(_NOTE_CLEAN)
    kept = [s for s, _ in out["kept"]]
    assert _DECISION in kept, "the narrow decision pattern fires"
    assert _DECLARATIVE in kept, "the broad sentence-anchored pattern fires"
    assert out["dropped"] == []
    assert out["task_key"] == "LIA-101"


def test_distill_note_drops_redaction_shapes_never_scrubs():
    out = distill.distill_note(_NOTE_DIRTY)
    dropped = [s for s, _ in out["dropped"]]
    assert any("REDACTION-FIXTURE" in s for s in dropped), "the token/path sentence is dropped"
    assert all(reason.startswith("redaction:") for _, reason in out["dropped"])
    kept = " ".join(s for s, _ in out["kept"])
    assert "REDACTION-FIXTURE" not in kept and "/root/" not in kept, "never scrubbed into the store"


def test_harvest_writes_floor_trust_with_provenance(tmp_path):
    store = _store(tmp_path)
    try:
        rep = distill.harvest([_NOTE_CLEAN], store, "test")
        assert rep["added"] == 2 and rep["dupes"] == 0 and rep["dry_run"] is False
        rows = store.list_facts(order="recent", limit=10)
        assert len(rows) == 2
        for r in rows:
            assert r["trust_score"] == pytest.approx(distill.BOARD_TRUST)
            assert r["origin"] == "board:test:LIA-101"
    finally:
        store.close()


def test_harvest_reruns_never_duplicate_or_touch_trust(tmp_path):
    store = _store(tmp_path)
    try:
        distill.harvest([_NOTE_CLEAN], store, "test")
        fid = store.fact_id_for_content(_DECISION)
        assert fid is not None
        store.record_feedback(fid, helpful=True)  # +0.05 — owner feedback moves the row
        rep = distill.harvest([_NOTE_CLEAN], store, "test")
        assert rep["added"] == 0 and rep["dupes"] == 2
        assert store.get_fact(fid)["trust_score"] == pytest.approx(distill.BOARD_TRUST + 0.05), \
            "a re-run never resets an existing row's trust"
    finally:
        store.close()


def test_harvest_dry_run_writes_nothing_but_previews(tmp_path):
    store = _store(tmp_path)
    try:
        rep = distill.harvest([_NOTE_CLEAN], store, "test", dry_run=True)
        assert rep["dry_run"] is True and rep["added"] == 0
        assert rep["would_add"] == 2 and rep["dupes"] == 0
        assert store.list_facts(limit=10) == [], "dry-run writes no byte"
        assert rep["samples_kept"] and all("statement" in s for s in rep["samples_kept"])
    finally:
        store.close()


def test_harvest_window_excludes_old_notes(tmp_path):
    store = _store(tmp_path)
    try:
        rep = distill.harvest([_NOTE_OLD, _NOTE_CLEAN], store, "test", since="30d")
        assert rep["notes_seen"] == 2 and rep["notes_in_window"] == 1
        assert rep["added"] == 2, "only the in-window note is harvested"
    finally:
        store.close()


def test_harvest_counts_within_run_duplicates_once(tmp_path):
    """The same statement in two notes is harvested once per run — the dry-run's
    would_add and the real run's added tell the same story (measurement law)."""
    store = _store(tmp_path)
    try:
        twin = dict(_NOTE_CLEAN, key="N3", task_key="LIA-103")  # same body, different note
        rep = distill.harvest([_NOTE_CLEAN, twin], store, "test")
        assert rep["kept"] == 4 and rep["added"] == 2 and rep["dupes"] == 2
        rep2 = distill.harvest([_NOTE_CLEAN, twin], store, "test")
        assert rep2["added"] == 0 and rep2["dupes"] == 4
        dry = distill.harvest([_NOTE_CLEAN, twin], store, "test", dry_run=True)
        assert dry["would_add"] == 0 and dry["dupes"] == 4, "dry-run dupe detection matches the store"
    finally:
        store.close()


def test_board_report_counts_harvest_status(tmp_path):
    store = _store(tmp_path)
    try:
        store.add_fact("A plain stated fact with no board origin at all.")
        distill.harvest([_NOTE_CLEAN], store, "test")
        fid = store.fact_id_for_content(_DECISION)
        store.record_feedback(fid, helpful=True)  # promoted above the floor
        rep = distill.board_report(store)
        assert rep["trust_floor"] == distill.BOARD_TRUST and rep["total"] == 2, "non-board facts excluded"
        b = rep["boards"]["test"]
        assert b["total"] == 2 and b["promoted"] == 1 and b["at_floor"] == 1
        assert b["dead"] == 1, "the untouched row is dead (never recalled, never rated)"
        assert len(b["by_week_harvest"]) == 1 and sum(b["by_week_harvest"].values()) == 2
    finally:
        store.close()


def test_fact_id_for_content(tmp_path):
    store = _store(tmp_path)
    try:
        assert store.fact_id_for_content("nothing here") is None
        fid = store.add_fact("The deploy pipeline uses Docker on the build host.")
        assert store.fact_id_for_content("The deploy pipeline uses Docker on the build host.") == fid
    finally:
        store.close()


def test_fetch_board_notes_pages_and_authenticates(monkeypatch):
    """The fetcher's wire shape — proven with a stubbed opener (no network):
    the notes-face URL, the Bearer header, and cursor pagination."""
    pages = [
        {"items": [_NOTE_CLEAN], "next_cursor": "2"},
        {"items": [_NOTE_DIRTY]},
    ]
    calls = []

    class _Resp:
        def __init__(self, body):
            self._body = json.dumps(body).encode("utf-8")

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        calls.append((req.full_url, req.get_header("Authorization")))
        return _Resp(pages[len(calls) - 1])

    monkeypatch.setattr(distill.urllib.request, "urlopen", fake_urlopen)
    notes = distill.fetch_board_notes("test", base_url="http://board.invalid/", token="t0ken-value")
    assert [n["key"] for n in notes] == ["N1", "N2"]
    assert calls[0][0] == "http://board.invalid/api/v1/boards/test/notes?limit=200", "base URL normalized, page 1"
    assert calls[1][0] == "http://board.invalid/api/v1/boards/test/notes?limit=200&cursor=2", "cursor followed"
    assert calls[0][1] == "Bearer t0ken-value"


def _run(capsys, *argv):
    rc = cli.main(list(argv))
    return rc, json.loads(capsys.readouterr().out.strip())


def test_cli_distill_report_on_empty_store(tmp_path, capsys):
    rc, out = _run(capsys, "--db", str(tmp_path / "m.db"), "distill", "--report")
    assert rc == 0 and out["boards"] == {} and out["total"] == 0
    assert out["trust_floor"] == distill.BOARD_TRUST


def test_cli_distill_stats_board_key_zero_shaped(tmp_path, capsys):
    rc, out = _run(capsys, "--db", str(tmp_path / "m.db"), "stats")
    assert rc == 0 and out["board"] == {"total": 0, "sub_floor": 0, "promoted": 0}


def test_cli_distill_requires_board_or_report(tmp_path, capsys):
    rc, out = _run(capsys, "--db", str(tmp_path / "m.db"), "distill")
    assert rc == 1 and "error" in out and "--board" in out["error"]


def test_cli_distill_fetch_needs_credentials(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("TIBERIUS_BOARD_URL", raising=False)
    monkeypatch.delenv("TIBERIUS_BOARD_TOKEN_FILE", raising=False)
    rc, out = _run(capsys, "--db", str(tmp_path / "m.db"), "distill", "--board", "test")
    assert rc == 1 and "error" in out and "--board-url" in out["error"]


# --- ephemeral corpus + near-dup (LIA-1384, precision-first) ---


def test_distill_note_drops_the_ephemeral_corpus():
    """The 2026-12-29 dry-run's ephemeral kept samples + the 2026-12-26
    boilerplate corpus: every one drops with an ephemeral:<name> reason."""
    out = distill.distill_note(_NOTE_EPHEMERAL)
    assert out["kept"] == [], "not one ephemeral sample survives"
    reasons = [r for _, r in out["dropped"]]
    assert len(reasons) == 5
    assert all(r.startswith("ephemeral:") for r in reasons)
    names = {r.split(":", 1)[1] for r in reasons}
    assert names == {"routing", "address", "meta", "truncated"}, "every evidence class fires"
    out2 = distill.distill_note(_NOTE_BOILERPLATE)
    assert out2["kept"] == []
    assert all(r == "ephemeral:boilerplate" for _, r in out2["dropped"])


def test_distill_note_keeps_durable_statements():
    """The filter's false-negative check: a durable statement matching the
    broad pattern survives — no ephemeral class fires on it."""
    out = distill.distill_note(_NOTE_DURABLE)
    assert [s for s, _ in out["kept"]] == [_DURABLE + "."]
    assert out["dropped"] == []


def test_distill_note_drops_truncated_statements():
    """The [:400] extraction cap cut mid-word, and the note's own ellipsis:
    both are fragments, never facts. The cut lands at 399-400 chars (rstrip
    can shave the slice's trailing space) — the check covers the band."""
    long_body = "We decided " + ("x" * 500)  # deterministic: the cut ends mid-word
    out = distill.distill_note(dict(_NOTE_CLEAN, key="N10", task_key="LIA-110", body=long_body))
    truncated = [s for s, r in out["dropped"] if r == "ephemeral:truncated"]
    assert truncated, "the 400-char cap cut is dropped as truncated"
    assert 399 <= len(truncated[0]) <= 400
    ell = distill.distill_note(dict(_NOTE_CLEAN, key="N11", task_key="LIA-111",
                                    body="The gateway is serving the new build,…\n"))
    assert any(r == "ephemeral:truncated" for _, r in ell["dropped"])


def test_harvest_near_dupes_both_directions(tmp_path):
    """UNIQUE(content) is exact-only; the evidence pairs (strict-prefix twins,
    re-harvest with tail) slip past it — the substring check catches them."""
    store = _store(tmp_path)
    try:
        store.add_fact(_DURABLE)  # existing fact, >= NEAR_DUP_MIN_CHARS
        # direction 1: harvested statement CONTAINS the existing fact (+ tail)
        note = dict(_NOTE_CLEAN, key="N7", task_key="LIA-107",
                    body=_DURABLE + ", verified against the live endpoint.\n")
        rep = distill.harvest([note], store, "test", dry_run=True)
        assert rep["near_dupes"] == 1 and rep["would_add"] == 0 and rep["added"] == 0
        # direction 2: harvested statement IS a substring of the existing fact
        (tmp_path / "b").mkdir()
        store2 = _store(tmp_path / "b")
        try:
            store2.add_fact(_DURABLE + ", verified against the live endpoint.")
            note2 = dict(_NOTE_CLEAN, key="N8", task_key="LIA-108", body=_DURABLE + "\n")
            rep2 = distill.harvest([note2], store2, "test", dry_run=True)
            assert rep2["near_dupes"] == 1 and rep2["would_add"] == 0
        finally:
            store2.close()
    finally:
        store.close()


def test_near_dup_exempt_for_short_statements(tmp_path):
    """Substring matching below NEAR_DUP_MIN_CHARS is all false positives —
    short statements skip the check and would be added."""
    store = _store(tmp_path)
    try:
        store.add_fact("The build is green now. The deploy succeeded and the journal stayed clean.")
        note = dict(_NOTE_CLEAN, key="N9", task_key="LIA-109", body="The build is green now.\n")
        rep = distill.harvest([note], store, "test", dry_run=True)
        assert rep["would_add"] == 1 and rep["near_dupes"] == 0
    finally:
        store.close()


def test_dry_run_samples_show_the_write_set(tmp_path):
    """samples_kept carries the write set (post-dedup) — what the run would
    store — not every kept statement (the --dry-run contract)."""
    store = _store(tmp_path)
    try:
        store.add_fact(_DURABLE + ", verified against the live endpoint.")
        note = dict(_NOTE_CLEAN, key="N12", task_key="LIA-112", body=_DURABLE + "\n")
        rep = distill.harvest([note], store, "test", dry_run=True)
        assert rep["kept"] == 1 and rep["near_dupes"] == 1
        assert rep["samples_kept"] == [], "a near-dupe never reaches the write-set samples"
    finally:
        store.close()