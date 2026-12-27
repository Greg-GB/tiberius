"""Score-fusion knob tests (LIA-1366): reciprocal-rank fusion ("rrf") vs. the
weighted blend (default).

Env-agnostic by construction — every HRR-dependent case pins hrr_weight=0.0 or
monkeypatches ``holographic._HAS_NUMPY``, so the file runs in the bare suite too
(AGENTS.md invariant #4: the core suite runs anywhere). The exact-score tests
exploit single-candidate pools, where both signals trivially rank the candidate
#1, so the fused value is computable without knowing the signal values.
"""
from __future__ import annotations

import pytest

from hermes_plugin_tiberius import holographic as hrr
from hermes_plugin_tiberius.retrieval import _RRF_K, FactRetriever
from hermes_plugin_tiberius.store import MemoryStore


@pytest.fixture()
def store(tmp_path):
    s = MemoryStore(db_path=str(tmp_path / "m.db"), hrr_dim=64)
    s.add_fact("The database is PostgreSQL 16 with streaming replication")
    s.add_fact("The deploy pipeline uses GitHub Actions for CI")
    s.add_fact("Alice prefers terse answers")
    return s


def test_fusion_default_is_blend(store):
    """Zero behavior change by default (repo contract): the knob opts in."""
    assert FactRetriever(store).fusion == "blend"


def test_fusion_unknown_mode_raises(store):
    with pytest.raises(ValueError, match="fusion"):
        FactRetriever(store, fusion="bogus")


def test_rrf_single_candidate_score_is_exact(store):
    """Single-candidate pool: FTS rank and Jaccard both rank it #1, so the fused
    score is exactly 2/(k+1) × trust. hrr_weight=0.0 keeps the signal count
    env-independent (no HRR term with or without numpy)."""
    r = FactRetriever(store, hrr_weight=0.0, fusion="rrf")
    res = r.search("replication", limit=5)
    assert len(res) == 1
    expected = (1.0 / (_RRF_K + 1) + 1.0 / (_RRF_K + 1)) * res[0]["trust_score"]
    assert res[0]["score"] == pytest.approx(expected)


def test_rrf_does_not_redistribute_when_hrr_drops_out(store, monkeypatch):
    """The acceptance property: with the HRR signal unable to run (no numpy),
    blend rewrites the weights (0.6/0.4/0.0); rrf keeps the configured weights
    and simply leaves the signal out of the fusion — no redistribution needed."""
    monkeypatch.setattr(hrr, "_HAS_NUMPY", False)
    r_blend = FactRetriever(store, fusion="blend")
    assert (r_blend.fts_weight, r_blend.jaccard_weight, r_blend.hrr_weight) == (0.6, 0.4, 0.0)
    r_rrf = FactRetriever(store, fusion="rrf")
    assert (r_rrf.fts_weight, r_rrf.jaccard_weight, r_rrf.hrr_weight) == (0.4, 0.3, 0.3)
    assert r_rrf._hrr_active is False
    res = r_rrf.search("database replication", limit=5)
    assert res and res[0]["content"].startswith("The database")


def test_blend_and_rrf_agree_on_the_clear_winner(store):
    """Same fixture, both fusions: the fact that wins on signal agreement wins
    under either aggregation (parity on unambiguous queries)."""
    b = FactRetriever(store, fusion="blend").search("database replication", limit=5)
    r = FactRetriever(store, fusion="rrf").search("database replication", limit=5)
    assert b[0]["fact_id"] == r[0]["fact_id"]
    assert "PostgreSQL" in b[0]["content"]


def test_rrf_rank_fusion_rewards_signal_agreement(store):
    """A candidate matching on both FTS and Jaccard outranks an FTS-only match —
    rank fusion rewards agreement across signals, not one scale."""
    r = FactRetriever(store, hrr_weight=0.0, fusion="rrf")
    res = r.search("database postgresql replication", limit=5)
    assert res[0]["content"].startswith("The database")


def test_rrf_hrr_off_is_numpy_independent(store, monkeypatch):
    """hrr_weight=0.0 under rrf: the HRR signal is gated by weight, so numpy's
    presence must change nothing — same signals, same scores, same order, with
    or without the library importable (the mode-agnostic property)."""
    monkeypatch.setattr(hrr, "_HAS_NUMPY", False)
    degraded = FactRetriever(store, hrr_weight=0.0, fusion="rrf").search("database replication", limit=5)
    monkeypatch.setattr(hrr, "_HAS_NUMPY", True)
    full = FactRetriever(store, hrr_weight=0.0, fusion="rrf").search("database replication", limit=5)
    assert [(x["fact_id"], x["score"]) for x in degraded] == [(x["fact_id"], x["score"]) for x in full]
