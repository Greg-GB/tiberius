"""Tests for the learning flywheel pass (hermes_plugin_tiberius.flywheel).

All tests run offline against fixture journal DBs and fixture store DBs —
the pass is read-only, and so are these tests.
"""

import sqlite3
import time

import pytest

from hermes_plugin_tiberius import flywheel
from hermes_plugin_tiberius.flywheel import (
    Mode,
    build_eval_case,
    build_holdout_manifest,
    build_promotion_row,
    build_rule,
    change_visibility,
    extract_failure_modes,
    run_pass,
)

NOW_MS = int(time.time() * 1000)
DAY_MS = 86_400_000


def _row(id_, status="ok", model="m1", agent="a1", ts_ms=None, **kw):
    r = {
        "id": id_, "ts_ms": ts_ms if ts_ms is not None else NOW_MS,
        "status": status, "model": model, "agent_id": agent,
        "session_id": f"s{id_}", "task_id": None, "backend": "b1",
        "fallback_routed": False, "guardrail_hits": 0, "latency_ms": 100,
        "prompt_tokens": 10, "completion_tokens": 5,
    }
    r.update(kw)
    return r


def _make_journal_db(path, rows):
    con = sqlite3.connect(path)
    cols = [c for c in flywheel._COLUMNS if c != "id"]
    con.execute(f"CREATE TABLE calls (id INTEGER PRIMARY KEY, " + ", ".join(cols) + ")")
    for r in rows:
        con.execute(
            f"INSERT INTO calls ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            tuple(r.get(c) for c in cols))
    con.commit()
    con.close()


def _make_store_db(path, facts=()):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE facts (fact_id INTEGER PRIMARY KEY, content TEXT, "
                "tags TEXT DEFAULT '', trust_score REAL DEFAULT 0.5)")
    con.execute("CREATE VIRTUAL TABLE facts_fts USING fts5(content, tags, "
                "content=facts, content_rowid=fact_id)")
    for i, (content, tags) in enumerate(facts, start=1):
        con.execute("INSERT INTO facts (fact_id, content, tags) VALUES (?, ?, ?)",
                    (i, content, tags))
        con.execute("INSERT INTO facts_fts (rowid, content, tags) VALUES (?, ?, ?)",
                    (i, content, tags))
    con.commit()
    con.close()


# ---------------------------------------------------------------- extraction

def test_extracts_recurring_failure_modes():
    rows = [
        _row(1, status="error:upstream_unavailable"),
        _row(2, status="error:upstream_unavailable"),
        _row(3, status="error:upstream_unavailable"),
        _row(4, status="error:some_one_off"),          # isolated: below threshold
        _row(5, status="ok", fallback_routed=True),
        _row(6, status="ok", fallback_routed=True),
    ]
    modes = extract_failure_modes(rows, min_occurrences=2)
    keys = {(m.mode_class, m.model, m.agent_id) for m in modes}
    assert ("error:upstream_unavailable", "m1", "a1") in keys
    assert ("fallback_routed", "m1", "a1") in keys
    assert ("error:some_one_off", "m1", "a1") not in keys  # 1 occurrence < 2
    by_class = {m.mode_class: m for m in modes}
    assert by_class["error:upstream_unavailable"].count == 3


def test_count_survives_evidence_cap():
    rows = [_row(i, status="error:x") for i in range(25)]
    modes = extract_failure_modes(rows, min_occurrences=2, max_evidence=20)
    assert len(modes) == 1
    assert modes[0].count_total == 25      # true count kept
    assert len(modes[0].rows) == 20        # evidence capped


def test_multi_class_row_counts_in_both_buckets():
    rows = [
        _row(1, status="error:y", fallback_routed=True),
        _row(2, status="error:y", fallback_routed=True),
    ]
    modes = extract_failure_modes(rows, min_occurrences=2)
    classes = {m.mode_class for m in modes}
    assert classes == {"error:y", "fallback_routed"}


# ---------------------------------------------------------------- case format

def test_eval_case_carries_standing_format_fields():
    m = Mode(mode_class="error:x", model="m1", agent_id="a1", count_total=2,
             rows=[_row(1, status="error:x"), _row(2, status="error:x")])
    case = build_eval_case(m, NOW_MS - DAY_MS, NOW_MS)
    assert case["kind"] == "promote"
    assert case["source"]["journal_rows"] == [1, 2]          # names its source
    assert case["controls"]                                   # controls present
    assert case["samples"] >= 2 and case["fail_threshold"] == 0.5
    assert "baseline" in case["expected"]                     # baseline comparison
    assert case["grader"] and "plain logic" in case["grader"]
    assert case["record_run_cost"] is True
    assert case["import_code_under_test_from_source"] is True


def test_holdout_excluded_from_promotion(tmp_path):
    rows = [_row(i, status="error:x") for i in range(3)]
    modes = extract_failure_modes(rows)
    promo = build_promotion_row(modes[0], build_rule(modes[0], 7),
                                build_eval_case(modes[0], NOW_MS - DAY_MS, NOW_MS))
    holdouts = build_holdout_manifest(modes, NOW_MS - DAY_MS, NOW_MS)
    assert len(holdouts) == 1 and holdouts[0]["kind"] == "holdout"
    # the promotion row names the promote case, never the holdout
    promote_case_id = build_eval_case(modes[0], NOW_MS - DAY_MS, NOW_MS)["case_id"]
    assert promote_case_id in promo["description"]
    assert holdouts[0]["case_id"] not in promo["description"]


# ---------------------------------------------------------------- change visibility

def test_change_visibility_modify_vs_new(tmp_path):
    store = str(tmp_path / "store.db")
    _make_store_db(store, facts=[(
        "When calls to model m1 from agent a1 hit error:upstream upstream unavailable, "
        "treat the path as degraded.", "flywheel")])
    m = Mode(mode_class="error:upstream_unavailable", model="m1", agent_id="a1",
             count_total=3, rows=[_row(i, status="error:upstream_unavailable") for i in (1, 2, 3)])
    rule = build_rule(m, 7)
    vis = change_visibility([{"rule": rule, "mode_class": m.mode_class}], store)
    assert vis[0]["change"] == "modify"
    assert vis[0]["before"] and vis[0]["after"] == rule["statement"]

    m2 = Mode(mode_class="error:quota_exhausted", model="m9", agent_id="a9",
              count_total=2, rows=[_row(i, status="error:quota_exhausted") for i in (4, 5)])
    rule2 = build_rule(m2, 7)
    vis2 = change_visibility([{"rule": rule2, "mode_class": m2.mode_class}], store)
    assert vis2[0]["change"] == "new"          # strong tokens absent
    assert vis2[0]["before"] is None


def test_change_visibility_weak_match_is_not_modify(tmp_path):
    """Regression: a fact sharing only generic words must NOT read as 'modify'.

    The first live run matched unrelated facts (a fallback-chain status, a
    working principle) on generic words and called every mode 'modify'. The
    strong-token gate exists because of that false verdict.
    """
    store = str(tmp_path / "store.db")
    _make_store_db(store, facts=[(
        "The failure mode is a fallback chain configured by the gateway owner.",
        "board")])
    m = Mode(mode_class="error:upstream_unavailable", model="m1", agent_id="a1",
             count_total=2, rows=[_row(i, status="error:upstream_unavailable") for i in (1, 2)])
    rule = build_rule(m, 7)
    vis = change_visibility([{"rule": rule, "mode_class": m.mode_class}], store)
    assert vis[0]["change"] == "new"           # shares words, not the mode's identity


def test_guardrail_hit_on_ok_call_is_not_a_failure_mode():
    """A guardrail firing on a successful call is the policy working, not a failure."""
    rows = [_row(i, status="ok", guardrail_hits=2) for i in (1, 2, 3)]
    modes = extract_failure_modes(rows, min_occurrences=2)
    assert modes == []


# ---------------------------------------------------------------- the pass

def test_run_pass_end_to_end_on_fixtures(tmp_path):
    jdb = str(tmp_path / "journal.db")
    _make_journal_db(jdb, [
        _row(1, status="error:upstream_unavailable"),
        _row(2, status="error:upstream_unavailable"),
        _row(3, status="error:upstream_unavailable"),
        _row(4, status="ok", ts_ms=NOW_MS - 30 * DAY_MS),   # outside the window
    ])
    sdb = str(tmp_path / "store.db")
    _make_store_db(sdb)
    report = run_pass(days=7, journal_db=jdb, store_db=sdb)
    assert report["rows_scanned"] == 3                       # window filter applied
    assert report["zero_findings"] is False
    assert report["modes_total"] == 1
    p = report["promotions"][0]
    assert p["occurrences"] == 3
    assert p["rule"]["status"] == "needs_review"             # never auto-promoted
    assert p["eval_case"]["kind"] == "promote"
    assert p["promotion_row"]["labels"] == ["observability", "flywheel"]
    assert p["change_visibility"]["change"] == "new"
    assert len(report["holdout_manifest"]) == 1
    assert report["run_cost"]["rows_scanned"] == 3


def test_zero_findings_is_honest(tmp_path):
    jdb = str(tmp_path / "journal.db")
    _make_journal_db(jdb, [_row(1, status="ok"), _row(2, status="ok")])
    report = run_pass(days=7, journal_db=jdb, store_db=None)
    assert report["zero_findings"] is True
    assert report["promotions"] == []
    md = flywheel.render_markdown(report)
    assert "Zero findings" in md