"""Dreaming on the pi surface: the bundled pi skill and the pi sweep prompt.

The mark-recording half lives in the pi extension (settled handler — covered
by the pi test suite); these tests pin the pass-delivery artifacts:
`skills/pi/tiberius-dreaming/SKILL.md` (the on-demand dream pass) and
`dreams/sweep-prompt-pi.md` (the opt-in nightly sweep). Design:
docs/dreaming.md.
"""

import re
from pathlib import Path

from hermes_plugin_tiberius import cli

HERE = Path(__file__).resolve().parent.parent
PI_SKILL = HERE / "skills" / "pi" / "tiberius-dreaming" / "SKILL.md"
SWEEP = HERE / "dreams" / "sweep-prompt-pi.md"
DOC = HERE / "docs" / "dreaming.md"

DREAM_VERBS = {"mark", "list", "done", "prune", "target"}


def _skill_text() -> str:
    assert PI_SKILL.is_file(), "the bundled pi dreaming skill is missing"
    return PI_SKILL.read_text(encoding="utf-8")


def test_pi_skill_is_well_formed():
    text = _skill_text()
    fm = cli._parse_skill_frontmatter(text)
    assert fm.get("name") == "tiberius-dreaming"
    assert fm.get("description")
    body = text.split("---", 2)[2]
    assert len(body.strip()) > 200
    # the pass core: drain, close, target, prune
    for phrase in ("dream list --status pending", "dream done", "dream target", "dream prune"):
        assert phrase in body, f"skill body lost the pass step: {phrase}"


def test_pi_skill_uses_pi_tools_not_hermes_tools():
    # guard against copy-paste drift from the hermes skill: the pi pass runs
    # on the memory_* tool surface, not the hermes fact_store/session_search
    text = _skill_text()
    for hermes_only in ("session_search", "fact_store", "delegate_task"):
        assert hermes_only not in text, f"hermes tool leaked into the pi skill: {hermes_only}"
    for pi_tool in ("memory_show", "memory_update", "memory_supersede",
                    "memory_merge", "memory_feedback", "memory_add"):
        assert pi_tool in text, f"pi skill lost a repair tool: {pi_tool}"


def test_sweep_prompt_uses_only_valid_dream_verbs():
    assert SWEEP.is_file(), "the pi sweep prompt is missing"
    text = SWEEP.read_text(encoding="utf-8")
    verbs = set(re.findall(r"tiberius dream (\w+)", text))
    assert verbs, "the sweep prompt references no dream verbs"
    assert verbs <= DREAM_VERBS, f"unknown dream verbs: {verbs - DREAM_VERBS}"
    # the sweep must drain, close, target, and prune — the full pass
    assert {"list", "done", "target", "prune"} <= verbs


def test_sweep_prompt_has_no_real_environment_markers():
    # public-repo hygiene: no IPs, no real hostnames in committed content
    text = SWEEP.read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text), "an IP address leaked into the sweep prompt"
    assert "10.89" not in text


def test_dreaming_doc_covers_the_pi_surface():
    text = DOC.read_text(encoding="utf-8")
    assert "Pi profiles" in text, "docs/dreaming.md lost the pi enablement section"
    assert "sweep-prompt-pi" in text
    assert "skills/pi" in text
