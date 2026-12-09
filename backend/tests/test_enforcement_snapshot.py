"""The enforcement snapshot the bridge falls back to, the configurable
unavailable posture, and the audit trail the collector keeps when the bridge
had to fall back because it couldn't reach the collector in time."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import db, enforcement_snapshot, user_rules


def _spec(**over) -> dict:
    spec = {
        "name": "No krash.dev",
        "pillar": "security",
        "severity": "warn",
        "type": "match",
        "action": "deny",
        "when": {"all": [
            {"field": "category", "op": "eq", "value": "web"},
            {"field": "target", "op": "contains", "value": "krash.dev"},
        ]},
    }
    spec.update(over)
    return spec


@pytest.fixture(autouse=True)
def _use_fresh_db(fresh_db):
    user_rules._invalidate()
    return fresh_db


def _read_snapshot() -> dict:
    return json.loads(enforcement_snapshot.snapshot_path().read_text())


def test_snapshot_written_on_rule_change():
    user_rules.create_rule(_spec())
    snap = _read_snapshot()
    assert snap["version"] == enforcement_snapshot.SNAPSHOT_VERSION
    assert snap["active"] is True
    assert snap["posture"] == "ask"  # default
    assert snap["paused"] is False
    assert len(snap["rules"]) == 1
    rule = snap["rules"][0]
    assert rule["action"] == "deny"
    assert rule["when"] == _spec()["when"]
    assert "id" in rule and "name" in rule


def test_finding_rules_are_not_in_the_snapshot():
    user_rules.create_rule(_spec(action="finding"))
    assert _read_snapshot()["active"] is False
    assert _read_snapshot()["rules"] == []


def test_paused_clears_the_snapshot_rules():
    user_rules.create_rule(_spec())
    user_rules.set_enforcement_paused(True)
    snap = _read_snapshot()
    assert snap["paused"] is True
    assert snap["active"] is False
    assert snap["rules"] == []


def test_posture_setting_roundtrip_and_validation():
    assert user_rules.unavailable_posture() == "ask"
    user_rules.set_unavailable_posture("deny")
    assert user_rules.unavailable_posture() == "deny"
    assert _read_snapshot()["posture"] == "deny"
    with pytest.raises(user_rules.SpecError):
        user_rules.set_unavailable_posture("nonsense")


def test_enforcement_endpoint_reads_and_writes_posture():
    from app.main import app

    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/v1/enforcement").json()["unavailable_posture"] == "ask"

    out = client.put("/v1/enforcement", json={"unavailable_posture": "deny"}).json()
    assert out["unavailable_posture"] == "deny"
    assert user_rules.unavailable_posture() == "deny"

    # paused and posture can be set independently; paused alone leaves posture.
    out = client.put("/v1/enforcement", json={"paused": True}).json()
    assert out["paused"] is True and out["unavailable_posture"] == "deny"

    assert client.put("/v1/enforcement", json={"unavailable_posture": "bogus"}).status_code == 422


def _audit_actions() -> list[str]:
    return [e["action"] for e in db.audit_events(limit=50)]


def test_ingest_records_degraded_fallback():
    from app.main import app

    client = TestClient(app, base_url="http://127.0.0.1")
    body = {
        "hook_event_name": "PreToolUse",
        "tool_name": "WebFetch",
        "tool_input": {"url": "https://krash.dev"},
        "session_id": "s1",
        "cot_enforcement": {"mode": "degraded", "applied": "ask", "posture": "ask"},
    }
    assert client.post("/v1/ingest/claude", json=body).status_code == 200
    assert "rules.unavailable" in _audit_actions()


def test_ingest_records_local_fallback():
    from app.main import app

    client = TestClient(app, base_url="http://127.0.0.1")
    body = {
        "hook_event_name": "PreToolUse",
        "tool_name": "WebFetch",
        "tool_input": {"url": "https://krash.dev"},
        "session_id": "s1",
        "cot_enforcement": {
            "mode": "local", "applied": "deny",
            "rule_id": "user.x", "rule_name": "No krash.dev",
        },
    }
    assert client.post("/v1/ingest/claude", json=body).status_code == 200
    assert "rules.local" in _audit_actions()


def test_ingest_without_marker_records_nothing():
    from app.main import app

    client = TestClient(app, base_url="http://127.0.0.1")
    body = {"hook_event_name": "PreToolUse", "tool_name": "WebFetch",
            "tool_input": {"url": "https://example.com"}, "session_id": "s1"}
    assert client.post("/v1/ingest/claude", json=body).status_code == 200
    actions = _audit_actions()
    assert "rules.unavailable" not in actions and "rules.local" not in actions
