"""Regression tests for #57682 — tiberius auto_extract harvested
context-compaction handoff summaries into fact_store, and ran even when
configured off.

Two compounding defects:

1. Gate: the plugin's config schema declares ``auto_extract`` as a string enum
   (``"false"``/``"true"``), and the ``on_session_end`` gate used plain
   truthiness — ``not "false"`` is ``False`` — so extraction ran despite being
   explicitly configured off.

2. Eligibility: ``_auto_extract_facts`` scanned every ``role == "user"``
   message. Compaction handoff summaries can be inserted as ``role="user"``
   messages, and their prose reliably matches the decision patterns
   (``we decided/agreed/chose``, ``the project uses/needs/requires``), so the
   compactor's own output was stored as a durable ``project`` fact on every
   session rollover that followed a compaction.
"""

import pytest

from agent.context_compressor import (
    COMPRESSED_SUMMARY_METADATA_KEY,
    SUMMARY_PREFIX,
    _MERGED_PRIOR_CONTEXT_HEADER,
    _MERGED_SUMMARY_DELIMITER,
    is_compaction_summary_message,
)
from hermes_plugin_tiberius import TiberiusMemoryProvider


def _make_provider(tmp_path, **config):
    base = {"db_path": str(tmp_path / "tiberius_store.db"), "hrr_dim": 64}
    base.update(config)
    provider = TiberiusMemoryProvider(config=base)
    provider.initialize(session_id="test-session")
    return provider


def _fact_contents(provider):
    return [f["content"] for f in provider._store.list_facts(limit=100)]


def _user(content, **extra):
    msg = {"role": "user", "content": content}
    msg.update(extra)
    return msg


DECISION_MSG = "we decided to use PostgreSQL for the persistence layer"
SUMMARY_MSG = (
    f"{SUMMARY_PREFIX}\n## Historical Task Snapshot\n"
    "The project uses a kanban board for all dispatch. "
    "We agreed to route reviews through the fan-in consumer."
)


# ---------------------------------------------------------------------------
# Defect 1 — string-boolean gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("off_value", [False, "false", "False", "no", "off", "0", None, ""])
def test_auto_extract_off_values_disable_extraction(tmp_path, off_value):
    provider = _make_provider(tmp_path, auto_extract=off_value)
    provider.on_session_end([_user(DECISION_MSG)])
    assert _fact_contents(provider) == []
    provider.shutdown()


# ---------------------------------------------------------------------------
# Defect 2 — compaction summaries harvested as facts
# ---------------------------------------------------------------------------


def test_compaction_summary_not_harvested(tmp_path):
    """The exact failure mode from #57682: summary prose matches the decision
    patterns but must not become a fact."""
    provider = _make_provider(tmp_path, auto_extract=True)
    provider.on_session_end([_user(SUMMARY_MSG)])
    assert _fact_contents(provider) == []
    provider.shutdown()


def test_metadata_marked_summary_not_harvested(tmp_path):
    """In-process summaries carry COMPRESSED_SUMMARY_METADATA_KEY even if a
    future prefix rewrite changes the content sentinel."""
    provider = _make_provider(tmp_path, auto_extract=True)
    marked = _user(DECISION_MSG, **{COMPRESSED_SUMMARY_METADATA_KEY: True})
    provider.on_session_end([marked])
    assert _fact_contents(provider) == []
    provider.shutdown()


def test_merged_into_tail_summary_suffix_not_harvested_prefix_content_ignored(tmp_path):
    """Merge-into-tail summaries embed the handoff prefix after the delimiter,
    not at the start of the message. The wrapped pre-delimiter segment here has
    no fact-pattern match, so nothing is harvested from either side."""
    provider = _make_provider(tmp_path, auto_extract=True)
    merged = _user(
        f"{_MERGED_PRIOR_CONTEXT_HEADER}\nplease fix the login bug\n"
        f"{_MERGED_SUMMARY_DELIMITER}\n{SUMMARY_MSG}"
    )
    provider.on_session_end([merged])
    assert _fact_contents(provider) == []
    provider.shutdown()


def test_real_user_messages_still_extracted_alongside_summary(tmp_path):
    """The guard must skip only the summary, not suppress extraction for the
    genuine user turns around it."""
    provider = _make_provider(tmp_path, auto_extract=True)
    provider.on_session_end(
        [
            _user(SUMMARY_MSG),
            _user("I prefer tabs over spaces for indentation"),
        ]
    )
    facts = _fact_contents(provider)
    assert len(facts) == 1
    assert "tabs over spaces" in facts[0]
    provider.shutdown()


# ---------------------------------------------------------------------------
# is_compaction_summary_message — public helper contract
# ---------------------------------------------------------------------------


def test_helper_detects_prefix_metadata_and_merged_forms():
    assert is_compaction_summary_message(_user(SUMMARY_MSG))
    assert is_compaction_summary_message(
        _user("anything", **{COMPRESSED_SUMMARY_METADATA_KEY: True})
    )
    assert is_compaction_summary_message(
        _user(f"prior tail\n{_MERGED_SUMMARY_DELIMITER}\n{SUMMARY_MSG}")
    )
    assert not is_compaction_summary_message(_user(DECISION_MSG))
    assert not is_compaction_summary_message(_user(""))


# ---------------------------------------------------------------------------
# Matched span — conversational preambles must not be stored as facts
# ---------------------------------------------------------------------------


def test_extract_stores_matched_span_not_whole_message(tmp_path):
    """Only the statement the pattern matched is stored; chat filler around it is dropped."""
    provider = _make_provider(tmp_path, auto_extract=True)
    provider.on_session_end([_user("sure, I prefer tabs over spaces for indentation")])
    facts = _fact_contents(provider)
    assert facts == ["I prefer tabs over spaces for indentation"]
    provider.shutdown()


def test_extract_skips_questions_and_trims_question_tails(tmp_path):
    """Questions are not facts: a pure question stores nothing; a statement + question tail keeps only the statement."""
    provider = _make_provider(tmp_path, auto_extract=True)
    provider.on_session_end([_user("Can you print what I need to run?")])
    assert _fact_contents(provider) == []  # pure question: nothing stored
    provider.on_session_end([_user("I want to use Pinchtab in OpenWebUI. Can you make it work?")])
    facts = _fact_contents(provider)
    assert len(facts) == 1
    assert "Pinchtab" in facts[0] and "Can you" not in facts[0]
    provider.shutdown()

# ---------------------------------------------------------------------------
# Broad auto-extraction (docs/auto-extract.md)
# ---------------------------------------------------------------------------

BROAD_DECLARATIVE = "The auth service is the one that handles JWT signing."


def test_broad_extract_off_by_default(tmp_path):
    """auto_extract alone keeps the narrow set; a bare declarative is not harvested."""
    provider = _make_provider(tmp_path, auto_extract=True)
    provider.on_session_end([_user(BROAD_DECLARATIVE)])
    assert _fact_contents(provider) == []
    provider.shutdown()


def test_broad_extract_string_false_gate(tmp_path):
    """broad_extract is a string enum: the literal 'false' must stay off (defect 1's
    truthiness trap)."""
    provider = _make_provider(tmp_path, auto_extract=True, broad_extract="false")
    provider.on_session_end([_user(BROAD_DECLARATIVE)])
    assert _fact_contents(provider) == []
    provider.shutdown()


def test_broad_extract_on_writes_below_floor_with_broad_origin(tmp_path):
    provider = _make_provider(tmp_path, auto_extract=True, broad_extract=True)
    provider.on_session_end([_user(BROAD_DECLARATIVE)])
    rows = provider._store.list_facts(limit=10)
    assert len(rows) == 1
    assert rows[0]["content"] == BROAD_DECLARATIVE
    assert rows[0]["trust_score"] == 0.2
    assert rows[0]["origin"].endswith("-broad")
    provider.shutdown()


def test_broad_extract_narrow_statements_keep_default_trust(tmp_path):
    """Broad mode adds broad declaratives; the narrow set is untouched (default trust)."""
    provider = _make_provider(tmp_path, auto_extract=True, broad_extract=True)
    provider.on_session_end([_user("we decided to use PostgreSQL. The auth service is the one that handles JWT signing.")])
    rows = {r["content"]: r for r in provider._store.list_facts(limit=10)}
    assert len(rows) == 2
    assert [r["trust_score"] for r in rows.values()] == [0.5, 0.2]
    provider.shutdown()
