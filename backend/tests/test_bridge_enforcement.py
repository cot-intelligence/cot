"""The bridge's local enforcement fallback (used when it can't reach the
collector in time), and the parity between the bridge's own tool classifier and
the collector's, so a rule decided locally means the same thing it would on the
server."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os

import pytest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _load_bridge():
    path = os.path.join(_REPO, "bridge", "cot")
    loader = importlib.machinery.SourceFileLoader("cot_bridge_enforce_under_test", path)
    spec = importlib.util.spec_from_loader("cot_bridge_enforce_under_test", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


bridge = _load_bridge()


@pytest.fixture
def snap_path(tmp_path, monkeypatch):
    path = tmp_path / "enforcement.json"
    monkeypatch.setattr(bridge, "ENFORCE_SNAPSHOT_PATH", path)
    bridge._enforce_cache.update(mtime=None, data=None)
    return path


def _write_snap(path, rules, *, posture="ask", paused=False, active=None):
    snap = {
        "version": 1,
        "paused": paused,
        "active": bool(rules) if active is None else active,
        "posture": posture,
        "rules": rules,
    }
    path.write_text(json.dumps(snap))
    bridge._enforce_cache.update(mtime=None, data=None)


def _rule(when, action="deny", rid="user.x", name="No krash.dev", rec="", scope=None):
    return {
        "id": rid, "name": name, "action": action, "recommendation": rec,
        "scope": scope or {"sources": [], "projects": []}, "when": when,
    }


WEB_WHEN = {"all": [
    {"field": "category", "op": "eq", "value": "web"},
    {"field": "target", "op": "contains", "value": "krash.dev"},
]}


def _web_body(url="https://krash.dev"):
    return {
        "hook_event_name": "PreToolUse", "tool_name": "WebFetch",
        "tool_input": {"url": url}, "cwd": "/work", "session_id": "s1",
        "timestamp": "2026-12-09T00:00:00+00:00",
    }


def _bash_body(command):
    return {
        "hook_event_name": "PreToolUse", "tool_name": "Bash",
        "tool_input": {"command": command}, "cwd": "/work", "session_id": "s1",
    }


# --- classifier parity with the collector ---------------------------------------

_CALLS = [
    ("WebFetch", {"url": "https://krash.dev"}),
    ("WebSearch", {"query": "cot intelligence"}),
    ("WebSearch", {"search_term": "cot"}),
    ("Bash", {"command": "psql -h prod.db -c 'select 1'"}),
    ("Shell", {"command": "npm publish\n" + "x" * 200}),
    ("Grep", {"pattern": "TODO", "path": "src"}),
    ("Glob", {"glob_pattern": "**/*.ts"}),
    ("SemanticSearch", {"query": "where is auth"}),
    ("ListDir", {"path": "src"}),
    ("List", {"path": "src"}),
    ("Read", {"file_path": "/work/app/CLAUDE.md"}),
    ("Read", {"path": "/work/app/main.py"}),
    ("Read", {}),
    ("Write", {"file_path": "/work/app/.env"}),
    ("StrReplace", {"path": "/work/app/main.py"}),
    ("Edit", {"file_path": "/home/u/.claude/memory/x.md"}),
    ("Delete", {"path": "/work/app/old.py"}),
    ("ApplyPatch", {"command": "*** Begin Patch\n*** Update File: a/b.py\n"}),
    ("ApplyPatch", "*** Begin Patch\n*** Delete File: a/c.py\n"),
    ("ApplyPatch", {"path": "a/d.py"}),
    ("mcp__github__search_issues", {"q": "bug"}),
    ("mcp__memory__store", {"text": "x"}),
    ("mcp__pw__browser_navigate", {"url": "https://example.com"}),
    ("mcp__broken", {}),
    ("MCP:browser_navigate", {"url": "https://example.com"}),
    ("MCP:browser_navigate", {}),
    ("MCP:browser_click", {"ref": "e1"}),
    ("CallMcpTool", {"server": "github", "toolName": "create_issue", "arguments": {}}),
    ("CallMcpTool", {"server": "pw", "toolName": "browser_navigate", "arguments": '{"url": "https://a.b"}'}),
    ("Task", {"description": "Look around", "subagent_type": "explore"}),
    ("Subagent", {"prompt": "Look around"}),
    ("AskQuestion", {"questions": [{"id": "q1", "prompt": "Which one?"}]}),
    ("AskUserQuestion", {"questions": [{"question": "A?"}, {"question": "B?"}]}),
    ("CreatePlan", {"name": "Plan", "todos": []}),
    ("Skill", {"skill": "tdd"}),
    ("TodoWrite", {"todos": []}),
    ("SomethingNew", {"x": 1}),
    ("Shell", '{"command": "ls -la"}'),
]


def _pre_tool_body(source, tool, tool_input):
    if source == "cursor":
        return {"hook_event_name": "preToolUse", "conversation_id": "c1", "generation_id": "g1",
                "workspace_roots": ["/work/app", "/work/lib"], "cursor_version": "3.1",
                "tool_name": tool, "tool_input": tool_input, "tool_use_id": "t1"}
    return {"hook_event_name": "PreToolUse", "cwd": "/work", "session_id": "s1",
            "tool_name": tool, "tool_input": tool_input}


@pytest.mark.parametrize("source", ["claude", "cursor"])
@pytest.mark.parametrize("tool,tool_input", _CALLS)
def test_facts_match_the_collector(source, tool, tool_input):
    """Every fact the bridge claims to know is the one the collector would use."""
    from app import user_rules

    body = _pre_tool_body(source, tool, tool_input)
    expected = user_rules.facts_from_hook(source, dict(body))
    facts, computable = bridge._bridge_facts(source, body)

    assert {"source", "project", "session", "hook", "tool", "category",
            "target", "mcp_server", "hour"} <= computable
    # Only the collector can tell which program a shell command really runs.
    assert ("program" in computable) == (expected["category"] != "shell")
    for field in computable:
        assert facts.get(field) == expected.get(field), field


@pytest.mark.parametrize("ts", ["2026-12-09T00:30:00Z", "2026-12-09T00:30:00", 1765240200, "nonsense"])
def test_the_hour_matches_the_collector(ts):
    from app import user_rules

    body = {**_pre_tool_body("claude", "Bash", {"command": "ls"}), "timestamp": ts}
    facts, _ = bridge._bridge_facts("claude", body)
    assert facts["hour"] == user_rules.facts_from_hook("claude", dict(body))["hour"]


# --- _enforce: authoritative path ------------------------------------------------

def test_authoritative_block_is_passed_through(monkeypatch):
    decision = {"decision": "deny", "rule_id": "user.x", "rule_name": "n", "reason": "no"}
    monkeypatch.setattr(bridge, "_decide", lambda s, b: decision)
    assert bridge._enforce("claude", _web_body()) == (decision, None)


def test_authoritative_allow_lets_it_through(monkeypatch):
    monkeypatch.setattr(bridge, "_decide", lambda s, b: bridge._DECIDE_ALLOW)
    assert bridge._enforce("claude", _web_body()) == (None, None)


# --- _enforce: local fallback (collector unavailable) ----------------------------

@pytest.fixture
def _unavailable(monkeypatch):
    monkeypatch.setattr(bridge, "_decide", lambda s, b: bridge._DECIDE_UNAVAILABLE)


def test_local_block_from_snapshot(snap_path, _unavailable):
    _write_snap(snap_path, [_rule(WEB_WHEN, rec="Ask the owner.")])
    decision, marker = bridge._enforce("claude", _web_body())
    assert decision["decision"] == "deny"
    assert "No krash.dev" in decision["reason"] and "Ask the owner." in decision["reason"]
    assert marker == {"mode": "local", "applied": "deny",
                      "rule_id": "user.x", "rule_name": "No krash.dev"}


def test_local_allow_when_rule_does_not_match(snap_path, _unavailable):
    _write_snap(snap_path, [_rule(WEB_WHEN)])
    assert bridge._enforce("claude", _web_body("https://example.com")) == (None, None)


def test_no_snapshot_keeps_historical_fail_open(snap_path, _unavailable):
    # snap_path points at a file that does not exist.
    assert not snap_path.exists()
    assert bridge._enforce("claude", _web_body()) == (None, None)


def test_paused_snapshot_allows(snap_path, _unavailable):
    _write_snap(snap_path, [_rule(WEB_WHEN)], paused=True, active=False)
    assert bridge._enforce("claude", _web_body()) == (None, None)


def test_cot_self_is_never_blocked(snap_path, _unavailable):
    shell_when = {"all": [{"field": "category", "op": "eq", "value": "shell"},
                          {"field": "target", "op": "contains", "value": "cot"}]}
    _write_snap(snap_path, [_rule(shell_when)])
    assert bridge._enforce("claude", _bash_body("~/.cot/bin/cot hook claude")) == (None, None)


# --- _enforce: posture fallback (can't settle locally) ---------------------------

PROGRAM_WHEN = {"all": [{"field": "program", "op": "eq", "value": "psql"}]}


def test_indeterminate_rule_applies_ask_posture(snap_path, _unavailable):
    # `program` is a field only the collector can compute, so the bridge can't
    # settle this rule and applies the configured posture (default: ask).
    _write_snap(snap_path, [_rule(PROGRAM_WHEN, action="deny")], posture="ask")
    decision, marker = bridge._enforce("claude", _bash_body("psql prod"))
    assert decision["decision"] == "ask"
    assert marker == {"mode": "degraded", "applied": "ask", "posture": "ask"}


def test_indeterminate_rule_with_allow_posture(snap_path, _unavailable):
    _write_snap(snap_path, [_rule(PROGRAM_WHEN)], posture="allow")
    decision, marker = bridge._enforce("claude", _bash_body("psql prod"))
    assert decision is None
    assert marker == {"mode": "degraded", "applied": "allow", "posture": "allow"}


def test_indeterminate_rule_with_deny_posture(snap_path, _unavailable):
    _write_snap(snap_path, [_rule(PROGRAM_WHEN)], posture="deny")
    decision, marker = bridge._enforce("claude", _bash_body("psql prod"))
    assert decision["decision"] == "deny"
    assert marker["applied"] == "deny"


def test_determinate_block_wins_over_indeterminate(snap_path, _unavailable):
    # A matching web deny and an unevaluatable program rule: the real match wins,
    # no posture guess.
    _write_snap(snap_path, [_rule(WEB_WHEN, rid="user.web"),
                            _rule(PROGRAM_WHEN, rid="user.prog")])
    decision, marker = bridge._enforce("claude", _web_body())
    assert decision["decision"] == "deny" and marker["mode"] == "local"


NPM_PUBLISH = {"all": [
    {"field": "category", "op": "eq", "value": "shell"},
    {"field": "target", "op": "contains", "value": "npm publish"},
]}


@pytest.mark.parametrize("source", ["claude", "cursor"])
def test_a_rule_only_stops_what_it_is_about(source, snap_path, _unavailable):
    _write_snap(snap_path, [_rule(NPM_PUBLISH)])
    decision, marker = bridge._enforce(source, _pre_tool_body(source, "Shell", {"command": "npm publish"}))
    assert decision["decision"] == "deny" and marker["mode"] == "local"
    for tool, tool_input in [("Shell", {"command": "ls"}), ("Read", {"path": "a.py"}), ("SomethingNew", {})]:
        assert bridge._enforce(source, _pre_tool_body(source, tool, tool_input)) == (None, None)


@pytest.mark.parametrize("when", [
    PROGRAM_WHEN, {"all": [{"field": "mcp_server", "op": "eq", "value": "github"}]},
])
def test_a_program_or_server_rule_does_not_ask_about_other_tools(when, snap_path, _unavailable):
    _write_snap(snap_path, [_rule(when)])
    assert bridge._enforce("claude", _pre_tool_body("claude", "Read", {"path": "a.py"})) == (None, None)


def test_a_rule_can_be_for_cursor_only(snap_path, _unavailable):
    _write_snap(snap_path, [_rule(NPM_PUBLISH, scope={"sources": ["cursor"], "projects": ["/work/app"]})])
    call = ("Shell", {"command": "npm publish"})
    assert bridge._enforce("cursor", _pre_tool_body("cursor", *call))[0]["decision"] == "deny"
    assert bridge._enforce("claude", _pre_tool_body("claude", *call)) == (None, None)
