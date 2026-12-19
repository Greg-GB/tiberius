"""Broad auto-extraction (docs/auto-extract.md): sentence-initial declaratives are
written below the recall floor and join recall only after helpful feedback.

Invariants under test:

- Broad patterns fire only at sentence start. Mid-message declaratives, questions,
  and ephemeral states ("I am tired", "we're going to…") are not harvested.
- Broad statements are written at BROAD_TRUST (0.2) — below the 0.3 recall floor:
  they appear in list/stats but never in search/brief until promoted.
- Two helpful ratings lift a broad fact exactly to the floor (0.30), where it
  joins search.
- Promotion is capped at BROAD_PROMOTION_CAP (0.6): a broad fact can never outrank
  a stated fact, which keeps climbing from the 0.5 default.
- The narrow pattern set is untouched: same statements, store-default trust.

Runs in the bare test environment (no Hermes core needed) — the same file the
Hermes-environment suite picks up.
"""

import pytest

from hermes_plugin_tiberius.retrieval import FactRetriever
from hermes_plugin_tiberius.store import BROAD_PROMOTION_CAP, BROAD_TRUST, NARROW_TRUST, MemoryStore, extract_statements


@pytest.fixture()
def store(tmp_path):
    return MemoryStore(str(tmp_path / "broad.db"), hrr_dim=64)


@pytest.fixture()
def retriever(store):
    return FactRetriever(store)


# ---------------------------------------------------------------------------
# Extraction fixtures
# ---------------------------------------------------------------------------

# (message, expected (statement, category) pairs) — broad only.
BROAD_POSITIVES = [
    ("The auth service is the one that handles JWT signing.",
     [("The auth service is the one that handles JWT signing.", "project")]),
    ("We use Redis for the session store.",
     [("We use Redis for the session store.", "project")]),
    ("The server runs on the inference host.",
     [("The server runs on the inference host.", "project")]),
    ("I work on the billing pipeline every morning.",
     [("I work on the billing pipeline every morning.", "user_pref")]),
    # declarative as the SECOND sentence: sentence-initial, so it fires
    ("okay fine. The cache layer is a Redis cluster.",
     [("The cache layer is a Redis cluster.", "project")]),
]

# Messages from which broad extraction must harvest NOTHING.
BROAD_NEGATIVES = [
    "Is the auth service down?",                                   # question
    "I am tired.",                                                # ephemeral state
    "We are going to ship tomorrow.",                             # ephemeral intent
    "I think the deploy is fine.",                                # hedged
    "hmm, the server is at 192.0.2.5.",                            # mid-sentence (one long sentence)
    "sure, but the server is at 192.0.2.5",                        # preamble before the declarative
]


@pytest.mark.parametrize("message,expected", BROAD_POSITIVES)
def test_broad_positive_fixtures(message, expected):
    got = [(s, c) for s, c, t in extract_statements(message, broad=True)]
    assert got == expected
    for _, _, trust in extract_statements(message, broad=True):
        assert trust == BROAD_TRUST


@pytest.mark.parametrize("message", BROAD_NEGATIVES)
def test_broad_negative_fixtures(message):
    # broad-only view: strip the narrow set (none of these match it, but be explicit)
    got = extract_statements(message, broad=True)
    assert got == [], f"unexpected broad extraction from {message!r}"


def test_narrow_set_unchanged_by_broad_flag():
    msg = "we decided to use PostgreSQL for the persistence layer"
    assert extract_statements(msg, broad=False) == extract_statements(msg, broad=True)
    for _, _, trust in extract_statements(msg, broad=True):
        assert trust == NARROW_TRUST


def test_broad_off_by_default():
    msg = "The auth service is the one that handles JWT signing."
    assert extract_statements(msg) == []  # broad patterns never run without broad=True


def test_one_statement_per_sentence_no_duplicates(store):
    # two patterns can match the same sentence; the first wins, no dup rows
    msg = "The auth service is the one that handles JWT signing."
    pairs = extract_statements(msg, broad=True)
    assert len(pairs) == 1


# ---------------------------------------------------------------------------
# Floor, promotion, cap
# ---------------------------------------------------------------------------

def test_broad_fact_below_floor_is_invisible_to_search(store, retriever):
    fid = store.add_fact(
        "The auth service is the one that handles JWT signing.",
        category="project", origin="pi-broad", trust=BROAD_TRUST)
    assert fid not in [r["fact_id"] for r in retriever.search("auth service JWT signing")]
    assert fid in [r["fact_id"] for r in store.list_facts(limit=10)]  # list sees everything


def test_two_helpful_promotes_broad_fact_to_the_floor(store, retriever):
    fid = store.add_fact(
        "The auth service is the one that handles JWT signing.",
        category="project", origin="pi-broad", trust=BROAD_TRUST)
    store.record_feedback(fid, helpful=True)
    store.record_feedback(fid, helpful=True)
    assert store.get_fact(fid)["trust_score"] == 0.3
    assert fid in [r["fact_id"] for r in retriever.search("auth service JWT signing")]


def test_promotion_cap_keeps_broad_below_stated(store):
    broad = store.add_fact(
        "The auth service is the one that handles JWT signing.",
        category="project", origin="pi-broad", trust=BROAD_TRUST)
    for _ in range(20):
        store.record_feedback(broad, helpful=True)
    capped = store.get_fact(broad)["trust_score"]
    assert capped <= BROAD_PROMOTION_CAP + 1e-9

    stated = store.add_fact(
        "The auth service runs on the inference host",
        category="project", origin="pi")
    for _ in range(3):
        store.record_feedback(stated, helpful=True)
    assert store.get_fact(stated)["trust_score"] > capped


def test_unhelpful_rating_still_depresses_broad_facts(store):
    fid = store.add_fact(
        "The auth service is the one that handles JWT signing.",
        category="project", origin="pi-broad", trust=BROAD_TRUST)
    store.record_feedback(fid, helpful=True)   # 0.25
    store.record_feedback(fid, helpful=False)  # 0.15
    assert store.get_fact(fid)["trust_score"] == pytest.approx(0.15)


def test_duplicate_broad_content_dedupes(store):
    a = store.add_fact("We use Redis for the session store.", category="project",
                       origin="pi-broad", trust=BROAD_TRUST)
    b = store.add_fact("We use Redis for the session store.", category="project",
                       origin="pi-broad", trust=BROAD_TRUST)
    assert a == b
