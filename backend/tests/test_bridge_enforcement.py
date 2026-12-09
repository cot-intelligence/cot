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

_PARITY_BODIES = [
    {"tool_name": "WebFetch", "tool_input": {"url": "https://krash.dev"}},
    {"tool_name": "WebSearch", "tool_input": {"query": "cot intelligence"}},
    {"tool_name": "Bash", "tool_input": {"command": "psql -h prod.db -c 'select 1'"}},
    {"tool_name": "Grep", "tool_input": {"pattern": "TODO", "path": "src"}},
    {"tool_name": "Read", "tool_input": {"file_path": "/work/app/CLAUDE.md"}},
    {"tool_name": "Read", "tool_input": {"file_path": "/work/app/main.py"}},
    {"tool_name": "Write", "tool_input": {"file_path": "/work/app/.env"}},
    {"tool_name": "Edit", "tool_input": {"file_path": "/home/u/.claude/memory/x.md"}},
    {"tool_name": "mcp__github__search_issues", "tool_input": {"q": "bug"}},
    {"tool_name": "mcp__pw__browser_navigate", "tool_input": {"url": "https://example.com"}},
]


@pytest.mark.parametrize("raw", _PARITY_BODIES)
def test_classifier_matches_the_collector(raw):
    from app.normalize import normalize

    body = {"hook_event_name": "PreToolUse", "cwd": "/work", "session_id": "s1", **raw}
    expected = normalize("claude", dict(body))
    facts, computable = bridge._bridge_facts("claude", body)

    assert "category" in computable, f"bridge should classify {raw['tool_name']}"
    assert facts["category"] == expected["category"]
    if expected.get("target") is not None and "target" in computable:
        assert facts["target"] == expected["target"]
    tool = expected.get("tool", "")
    if tool.startswith("mcp__"):
        # mcp_server is a derived fact in user_rules, not part of normalize output.
        from app import user_rules
        assert facts.get("mcp_server") == user_rules.mcp_server(tool)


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


def test_non_claude_source_falls_back_to_posture(snap_path, _unavailable):
    _write_snap(snap_path, [_rule(WEB_WHEN)], posture="ask")
    decision, marker = bridge._enforce("cursor", _web_body())
    assert decision["decision"] == "ask" and marker["mode"] == "degraded"
