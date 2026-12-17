"""Hermes provider wiring for `handoff` (docs/handoff.md).

Handoff facts are directory-scoped session state: one active handoff per
working directory, written before a session ends, read by the next session in
the same directory without the old session id. Synthetic fixtures only (the
eval fixture's rule): AcmeWidget — no real store content is ever a fixture.
"""

import json

from hermes_plugin_tiberius import TiberiusMemoryProvider


def _provider(tmp_path):
    config = {"db_path": str(tmp_path / "m.db"), "auto_extract": "false"}
    return TiberiusMemoryProvider(config=config)


def test_schema_handoff_action_and_params(tmp_path):
    p = _provider(tmp_path)
    p.initialize(session_id="t")
    try:
        schema = next(s for s in p.get_tool_schemas() if s["name"] == "fact_store")
        props = schema["parameters"]["properties"]
        assert "handoff" in props["action"]["enum"]
        assert props["op"]["enum"] == ["set", "show", "clear"]
        assert "scope" in props
        assert "facts" in props
    finally:
        p.shutdown()


def test_handoff_set_show_clear_roundtrip(tmp_path):
    p = _provider(tmp_path)
    p.initialize(session_id="t")
    try:
        scope = str(tmp_path / "project")
        out = json.loads(p.handle_tool_call("fact_store", {
            "action": "handoff", "scope": scope,
            "facts": ["task: ship the AcmeWidget", "next: write tests"]}))
        assert out["scope"] == scope
        assert out["replaced"] == 0
        assert out["added"] == 2
        out = json.loads(p.handle_tool_call("fact_store", {"action": "handoff", "op": "show", "scope": scope}))
        assert out["count"] == 2
        assert all(r["category"] == "handoff" for r in out["results"])
        # op defaults to set; the scope's handoff is replaced whole
        out = json.loads(p.handle_tool_call("fact_store", {
            "action": "handoff", "scope": scope, "facts": ["task: done"]}))
        assert out["replaced"] == 2
        out = json.loads(p.handle_tool_call("fact_store", {"action": "handoff", "op": "clear", "scope": scope}))
        assert out["cleared"] == 1
        out = json.loads(p.handle_tool_call("fact_store", {"action": "handoff", "op": "show", "scope": scope}))
        assert out["count"] == 0
    finally:
        p.shutdown()


def test_handoff_default_scope_is_the_process_cwd(tmp_path, monkeypatch):
    """No 'scope' given: the handoff lands on the engine process's working
    directory, resolved — the provider's zero-argument read/write path."""
    import os

    monkeypatch.chdir(tmp_path)
    p = _provider(tmp_path)
    p.initialize(session_id="t")
    try:
        out = json.loads(p.handle_tool_call("fact_store", {
            "action": "handoff", "facts": ["task: cwd handoff"]}))
        assert out["scope"] == os.path.realpath(str(tmp_path))
        out = json.loads(p.handle_tool_call("fact_store", {"action": "handoff", "op": "show"}))
        assert out["count"] == 1
        assert out["scope"] == os.path.realpath(str(tmp_path))
    finally:
        p.shutdown()


def test_handoff_validation_errors(tmp_path):
    p = _provider(tmp_path)
    p.initialize(session_id="t")
    try:
        for args, needle in (
            ({"action": "handoff", "facts": ["x"], "scope": "  "}, "scope"),
            ({"action": "handoff", "scope": str(tmp_path)}, "facts"),
            ({"action": "handoff", "scope": str(tmp_path), "facts": []}, "facts"),
            ({"action": "handoff", "scope": str(tmp_path), "facts": ["   "]}, "facts"),
            ({"action": "handoff", "scope": str(tmp_path), "facts": [str(i) for i in range(9)]}, "8"),
            ({"action": "handoff", "scope": str(tmp_path), "op": "banana"}, "op"),
            ({"action": "handoff", "scope": "/proj/a,b", "facts": ["x"]}, "comma"),
        ):
            assert needle in p.handle_tool_call("fact_store", args), args
    finally:
        p.shutdown()