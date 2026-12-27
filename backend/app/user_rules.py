"""User-written rules: a declarative spec compiled into the insights engine.

End users author rules in the dashboard; each rule is a JSON *spec* (never
code — specs can be shared and imported, so they must be inert data). A spec
compiles into the same ``fn(Snapshot) -> findings`` shape as the built-in rules
in ``insights.py``, so user findings reuse the existing lifecycle (fingerprints,
auto-resolve, sticky dismissal), evidence and Insights UI.

## Spec (version 1)
::

    {
      "version": 1,
      "name": "Agent queried a production database",
      "description": "optional",
      "pillar": "security",              # usability | cost | security
      "severity": "warn",                # info | warn | critical
      "type": "match",                   # match | threshold
      "scope": {"sources": ["claude"], "projects": ["~/work/*"]},   # optional
      "when": {"all": [
          {"field": "category", "op": "eq", "value": "shell"},
          {"field": "target", "op": "regex", "value": "psql .*prod"}
      ]},
      "subject": "target",               # match: what one finding is about
      "threshold": {...},                # threshold only, see below
      "recommendation": "Use the read replica.",
      "action": "finding"
    }

``when`` is a condition tree: ``{"all": [...]}``, ``{"any": [...]}``,
``{"not": {...}}`` or a leaf ``{"field", "op", "value"}``. ``threshold`` is
``{"group_by": [field...], "aggregate": "count"|"sum"|"distinct",
"field": <num field for sum / any field for distinct>, "op": "gte"|"gt"|...,
"value": <number>}`` and fires once per group whose aggregate passes.

## Enforcement
A rule whose action is ``ask`` or ``deny`` can stop a tool call before it runs.
The bridge asks ``POST /v1/decide/{source}`` from the agent's pre-tool hook,
:func:`decide_hook` answers from the in-memory rule cache, and the bridge maps
the answer onto that agent's hook reply. Only agents in
:data:`ENFORCEMENT_SUPPORT` can carry a decision today; every other agent keeps
observing. If the collector is slow or down the bridge allows the call.

* **One evaluator, two callers.** Conditions run over a flat *facts* mapping,
  not over SQLite rows. Stored events become facts via :func:`facts_from_event`;
  a live hook body becomes facts via :func:`facts_from_hook` (the same
  ``normalize()`` the collector ingests with). Detection and enforcement can
  never disagree about what a condition means.
* **Field phases.** Every field declares whether it is known *before* the tool
  runs (``pre``: source, project, category, tool, target…) or only after
  (``post``: status, duration, tokens, cost). A rule is *enforceable* only if it
  is a ``match`` rule over ``pre`` fields — the API reports this per rule so the
  UI can show which rules could block once enforcement ships.
* **Actions.** ``"finding"`` records an insight; ``"ask"`` and ``"deny"`` also
  block (they must be enforceable). :func:`decide` resolves a hook to the
  strictest matching decision.
* **Bounded cost.** Specs are size-capped, regexes are compiled once at load and
  matched against a capped prefix of the value, and compiled rules are cached —
  the hot path must stay well inside a hook's timeout.

## Adding a field or operator
Add a :class:`FieldDef` to :data:`FIELDS` (with its phase and a getter over the
facts mapping) or an entry in :data:`OPERATORS`; the ``/v1/rules/schema``
endpoint publishes both, so the form builder picks them up without UI changes.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import db, timeutil
from .passive import AGENTS as SOURCES  # every agent cot captures or imports
from .insight_snapshot import Event, Snapshot, event_from_row
from .pricing import cost_for

SPEC_VERSION = 1
RULE_TYPES = ("match", "threshold")
PILLARS = ("usability", "cost", "security")
SEVERITIES = ("info", "warn", "critical")
CATEGORIES = (
    "shell", "file_read", "file_edit", "context_read", "memory", "mcp", "web",
    "permission", "prompt", "question", "response", "thought", "plan",
    "subagent", "compaction", "lifecycle", "notification",
)

# "finding" records an insight. "ask"/"deny" are returned from the agent's
# pre-tool hook (and still record findings over history).
ACTIONS = ("finding", "ask", "deny")
ENFORCEMENT_ACTIONS = ("ask", "deny")
ENFORCEMENT_ENABLED = True

# Agents whose pre-tool hook reply can carry a decision, and which actions each
# honours. The bridge holds the matching reply shapes (``_hook_response``).
ENFORCEMENT_SUPPORT: dict[str, tuple[str, ...]] = {
    "claude": ("deny", "ask"),
    "cursor": ("deny", "ask"),
}
# The hook each agent fires before a tool runs.
PRE_TOOL_HOOKS = {"claude": "PreToolUse", "cursor": "preToolUse"}
# Settings key for the global "pause all blocks" switch.
PAUSED_KEY = "rules_enforcement_paused"
# What the bridge does with a pending tool call when it cannot reach the
# collector in time to decide (and cannot settle the call from its local
# snapshot): "allow" (fail open, the historical behaviour), "ask", or "deny".
UNAVAILABLE_KEY = "rules_enforcement_unavailable"
UNAVAILABLE_POSTURES = ("allow", "ask", "deny")
DEFAULT_UNAVAILABLE_POSTURE = "ask"

ID_PREFIX = "user."

# Spec bounds — specs come from end users and may be imported from others.
_MAX_CONDITIONS = 40
_MAX_DEPTH = 6
_MAX_LIST = 100
_MAX_TEXT = 500
_MAX_NAME = 120
_MAX_REC = 1000
# Regexes only ever see this much of a value, which bounds backtracking cost.
_MATCH_CHARS = 4096
_MAX_FINDINGS_PER_RULE = 25
# A quantified group that itself contains a quantifier — ``(a+)+``, ``(.*x)*`` —
# is the classic catastrophic-backtracking shape. Python's ``re`` has no
# timeout, and these will run inside a hook once rules can block, so refuse them.
_NESTED_QUANTIFIER = re.compile(r"\((?:[^()\\]|\\.)*[+*}](?:[^()\\]|\\.)*\)\s*(?:[+*]|\{\d*,)")
_OP_SYMBOL = {"gt": ">", "gte": "≥", "lt": "<", "lte": "≤", "eq": "="}
_EVIDENCE_CAP = 8


# --- facts ----------------------------------------------------------------------


def mcp_server(tool: str | None) -> str | None:
    if tool and tool.startswith("mcp__"):
        parts = tool.split("__", 2)
        if len(parts) == 3:
            return parts[1]
    return None


def _hour(ts: Any) -> int | None:
    parsed = timeutil.parse_ts(ts) if ts else None
    return parsed.astimezone().hour if parsed else None


def _program(facts: Mapping[str, Any]) -> str | None:
    """The program a shell command really runs (``git`` for ``cd x && rtk git status``)."""
    from .activity import parse_command  # activity imports insights, which imports us

    if facts.get("category") != "shell" or not facts.get("target"):
        return None
    return parse_command(str(facts["target"])[:_MATCH_CHARS]).program or None


# Facts that cost something to compute, filled in only when a rule reads them.
_DERIVED: dict[str, Callable[[Mapping[str, Any]], Any]] = {"program": _program}


class Facts(dict):
    """A facts mapping whose derived fields are computed on first read."""

    def get(self, key: str, default: Any = None) -> Any:
        if key not in self and key in _DERIVED:
            self[key] = _DERIVED[key](self)
        return super().get(key, default)


def _base_facts(m: Mapping[str, Any]) -> Facts:
    tool = m.get("tool")
    return Facts({
        "source": m.get("source"),
        "project": m.get("cwd"),
        "session": m.get("session_id"),
        "hook": m.get("hook"),
        "category": m.get("category"),
        "tool": tool,
        "mcp_server": mcp_server(tool),
        "target": m.get("target"),
        "title": m.get("title"),
        "detail": m.get("detail"),
        "model": m.get("model"),
        "status": m.get("status"),
        "duration_ms": m.get("duration_ms"),
        "hour": _hour(m.get("ts")),
    })


def facts_from_event(e: Event) -> Facts:
    """Facts for a stored event (detection path)."""
    facts = _base_facts({k: e[k] for k in e.keys()})
    tokens = e.input_tokens + e.output_tokens + e.cache_read_tokens + e.cache_write_tokens
    facts["tokens"] = tokens
    facts["cost_usd"] = (
        cost_for(e.model, e.input_tokens, e.output_tokens, e.cache_read_tokens, e.cache_write_tokens)
        if e.model and tokens else 0.0
    ) or 0.0
    return facts


def snapshot_facts(snap: Snapshot) -> list[tuple[Event, dict[str, Any]]]:
    """Facts for every countable event in a snapshot, built once and shared by all rules."""
    if snap.rule_facts is None:
        snap.rule_facts = [
            (e, facts_from_event(e)) for e in snap.events
            if e.hook not in ("PreToolUse", "preToolUse")
        ]
    return snap.rule_facts


def facts_from_hook(source: str, body: Mapping[str, Any]) -> Facts:
    """Facts for a live hook payload (future enforcement path).

    Runs the collector's own ``normalize`` so category/tool/target mean exactly
    what they mean for stored events. Post-phase fields are absent: the tool
    has not run yet.
    """
    from .normalize import normalize

    norm = normalize(source, dict(body))  # type: ignore[arg-type]
    facts = _base_facts(norm)
    for name, fd in FIELDS.items():
        if fd.phase == "post":
            facts[name] = None
    return facts


# --- fields & operators ---------------------------------------------------------


@dataclass(frozen=True)
class FieldDef:
    name: str
    label: str
    kind: str  # "text" | "number" | "enum"
    phase: str  # "pre" — known before the tool runs; "post" — only after
    options: tuple[str, ...] = ()
    groupable: bool = True


FIELDS: dict[str, FieldDef] = {
    f.name: f
    for f in (
        FieldDef("source", "Agent", "enum", "pre", SOURCES),
        FieldDef("project", "Project folder", "text", "pre"),
        FieldDef("session", "Session", "text", "pre"),
        FieldDef("category", "Activity type", "enum", "pre", CATEGORIES),
        FieldDef("tool", "Tool name", "text", "pre"),
        FieldDef("program", "Program (shell)", "text", "pre"),
        FieldDef("mcp_server", "MCP server", "text", "pre"),
        FieldDef("target", "Command / path / URL", "text", "pre"),
        FieldDef("title", "Title", "text", "pre"),
        FieldDef("hook", "Hook event", "text", "pre"),
        FieldDef("hour", "Hour of day (local)", "number", "pre"),
        # Read for prompts and shell commands only (see db._INSIGHT_DETAIL_COLUMN).
        FieldDef("detail", "Prompt text or command output", "text", "post", groupable=False),
        FieldDef("model", "Model", "text", "post"),
        FieldDef("status", "Result", "enum", "post", ("ok", "error")),
        FieldDef("duration_ms", "Duration (ms)", "number", "post", groupable=False),
        FieldDef("tokens", "Tokens", "number", "post", groupable=False),
        FieldDef("cost_usd", "Cost (USD)", "number", "post", groupable=False),
    )
}


def _as_text(v: Any) -> str:
    return "" if v is None else str(v)[:_MATCH_CHARS]


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _expand(pattern: str) -> str:
    return os.path.expanduser(pattern)


def _outside_project(facts: Mapping[str, Any]) -> bool:
    target, project = facts.get("target"), facts.get("project")
    if not target or not project or not str(target).startswith(("/", "~")):
        return False
    path = os.path.normpath(os.path.expanduser(str(target)))
    root = os.path.normpath(os.path.expanduser(str(project)))
    return path != root and not path.startswith(root.rstrip("/") + "/")


def _sensitive_path(v: Any) -> bool:
    from .insights import match_sensitive_path

    return bool(v) and match_sensitive_path(str(v)) is not None


def _risky_command(v: Any) -> bool:
    from .insights import match_risky_command

    return bool(v) and match_risky_command(str(v)) is not None


@dataclass(frozen=True)
class OpDef:
    name: str
    label: str
    kinds: tuple[str, ...]
    value: str  # "none" | "one" | "list"


OPERATORS: dict[str, OpDef] = {
    o.name: o
    for o in (
        OpDef("eq", "is", ("text", "number", "enum"), "one"),
        OpDef("ne", "is not", ("text", "number", "enum"), "one"),
        OpDef("in", "is one of", ("text", "enum"), "list"),
        OpDef("not_in", "is none of", ("text", "enum"), "list"),
        OpDef("contains", "contains", ("text",), "one"),
        OpDef("not_contains", "does not contain", ("text",), "one"),
        OpDef("starts_with", "starts with", ("text",), "one"),
        OpDef("ends_with", "ends with", ("text",), "one"),
        OpDef("glob", "matches pattern", ("text",), "one"),
        OpDef("regex", "matches regex", ("text",), "one"),
        OpDef("gt", ">", ("number",), "one"),
        OpDef("gte", "≥", ("number",), "one"),
        OpDef("lt", "<", ("number",), "one"),
        OpDef("lte", "≤", ("number",), "one"),
        OpDef("exists", "is set", ("text", "number", "enum"), "none"),
        OpDef("missing", "is empty", ("text", "number", "enum"), "none"),
        # cot's curated detectors, so users don't have to rewrite them.
        OpDef("is_sensitive_path", "is a sensitive file", ("text",), "none"),
        OpDef("is_risky_command", "is a risky command", ("text",), "none"),
        OpDef("outside_project", "is outside the project", ("text",), "none"),
    )
}


# --- validation -----------------------------------------------------------------


class SpecError(ValueError):
    """A user-facing validation error; ``path`` points into the spec."""

    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}" if path else message)
        self.path = path
        self.message = message


def _text(spec: Mapping[str, Any], key: str, limit: int, *, required: bool = False) -> str | None:
    v = spec.get(key)
    if v is None or v == "":
        if required:
            raise SpecError(key, "is required")
        return None
    if not isinstance(v, str):
        raise SpecError(key, "must be text")
    v = v.strip()
    if required and not v:
        raise SpecError(key, "is required")
    if len(v) > limit:
        raise SpecError(key, f"must be at most {limit} characters")
    return v


def _choice(spec: Mapping[str, Any], key: str, options: tuple[str, ...], default: str | None = None) -> str:
    v = spec.get(key, default)
    if v not in options:
        raise SpecError(key, f"must be one of {', '.join(options)}")
    return v  # type: ignore[return-value]


class _Counter:
    def __init__(self) -> None:
        self.n = 0


def _validate_condition(node: Any, path: str, depth: int, counter: _Counter) -> dict[str, Any]:
    if depth > _MAX_DEPTH:
        raise SpecError(path, f"nests deeper than {_MAX_DEPTH} levels")
    if not isinstance(node, Mapping):
        raise SpecError(path, "must be a condition")
    for group in ("all", "any"):
        if group in node:
            items = node[group]
            if not isinstance(items, list) or not items:
                raise SpecError(f"{path}.{group}", "must be a non-empty list")
            return {group: [
                _validate_condition(c, f"{path}.{group}[{i}]", depth + 1, counter)
                for i, c in enumerate(items)
            ]}
    if "not" in node:
        return {"not": _validate_condition(node["not"], f"{path}.not", depth + 1, counter)}

    counter.n += 1
    if counter.n > _MAX_CONDITIONS:
        raise SpecError("when", f"has more than {_MAX_CONDITIONS} conditions")
    field, op = node.get("field"), node.get("op")
    fd = FIELDS.get(field) if isinstance(field, str) else None
    if fd is None:
        raise SpecError(f"{path}.field", f"unknown field {field!r}")
    od = OPERATORS.get(op) if isinstance(op, str) else None
    if od is None:
        raise SpecError(f"{path}.op", f"unknown operator {op!r}")
    if fd.kind not in od.kinds or (op == "outside_project" and field != "target"):
        raise SpecError(f"{path}.op", f"'{od.label}' doesn't apply to {fd.label}")
    out: dict[str, Any] = {"field": field, "op": op}
    value = node.get("value")
    if od.value == "one":
        if fd.kind == "number":
            if _num(value) is None:
                raise SpecError(f"{path}.value", "must be a number")
            value = _num(value)
        else:
            if not isinstance(value, (str, int, float)) or isinstance(value, bool) or str(value) == "":
                raise SpecError(f"{path}.value", "is required")
            value = str(value)
            if len(value) > _MAX_TEXT:
                raise SpecError(f"{path}.value", f"must be at most {_MAX_TEXT} characters")
            if fd.kind == "enum" and value not in fd.options:
                raise SpecError(f"{path}.value", f"must be one of {', '.join(fd.options)}")
            if op == "regex":
                try:
                    re.compile(value)
                except re.error as exc:
                    raise SpecError(f"{path}.value", f"invalid regex: {exc}") from None
                if _NESTED_QUANTIFIER.search(value):
                    raise SpecError(
                        f"{path}.value",
                        "this pattern repeats a repeated group, which can hang matching — simplify it",
                    )
        out["value"] = value
    elif od.value == "list":
        if not isinstance(value, list) or not value:
            raise SpecError(f"{path}.value", "must be a non-empty list")
        if len(value) > _MAX_LIST:
            raise SpecError(f"{path}.value", f"must have at most {_MAX_LIST} entries")
        items = [str(v) for v in value if str(v) != ""]
        if fd.kind == "enum":
            bad = [v for v in items if v not in fd.options]
            if bad:
                raise SpecError(f"{path}.value", f"unknown {fd.label}: {', '.join(bad)}")
        out["value"] = items
    return out


def _validate_threshold(t: Any) -> dict[str, Any]:
    if not isinstance(t, Mapping):
        raise SpecError("threshold", "is required for threshold rules")
    group_by = t.get("group_by") or []
    if not isinstance(group_by, list) or len(group_by) > 3:
        raise SpecError("threshold.group_by", "must be a list of up to 3 fields")
    for g in group_by:
        fd = FIELDS.get(g) if isinstance(g, str) else None
        if fd is None or not fd.groupable:
            raise SpecError("threshold.group_by", f"can't group by {g!r}")
    aggregate = _choice(t, "aggregate", ("count", "sum", "distinct"), "count")
    out: dict[str, Any] = {"group_by": list(group_by), "aggregate": aggregate}
    if aggregate != "count":
        field = t.get("field")
        fd = FIELDS.get(field) if isinstance(field, str) else None
        if fd is None:
            raise SpecError("threshold.field", "is required")
        if aggregate == "sum" and fd.kind != "number":
            raise SpecError("threshold.field", f"can't sum {fd.label}")
        out["field"] = field
    out["op"] = _choice(t, "op", ("gt", "gte", "lt", "lte", "eq"), "gte")
    value = _num(t.get("value"))
    if value is None:
        raise SpecError("threshold.value", "must be a number")
    out["value"] = value
    return out


def validate(spec: Any, *, allow_enforcement: bool | None = None) -> dict[str, Any]:
    """Validate and canonicalize a spec. Raises :class:`SpecError`."""
    if allow_enforcement is None:
        allow_enforcement = ENFORCEMENT_ENABLED
    if not isinstance(spec, Mapping):
        raise SpecError("", "rule must be an object")
    version = spec.get("version", SPEC_VERSION)
    if version != SPEC_VERSION:
        raise SpecError("version", f"unsupported version {version!r}")
    out: dict[str, Any] = {
        "version": SPEC_VERSION,
        "name": _text(spec, "name", _MAX_NAME, required=True),
        "description": _text(spec, "description", _MAX_REC),
        "pillar": _choice(spec, "pillar", PILLARS, "security"),
        "severity": _choice(spec, "severity", SEVERITIES, "warn"),
        "type": _choice(spec, "type", RULE_TYPES, "match"),
        "recommendation": _text(spec, "recommendation", _MAX_REC),
        "action": _choice(spec, "action", ACTIONS, "finding"),
    }
    if out["action"] in ENFORCEMENT_ACTIONS and not allow_enforcement:
        raise SpecError("action", "blocking rules aren't available yet — use 'finding'")

    scope = spec.get("scope") or {}
    if not isinstance(scope, Mapping):
        raise SpecError("scope", "must be an object")
    sources = scope.get("sources") or []
    if not isinstance(sources, list) or any(s not in SOURCES for s in sources):
        raise SpecError("scope.sources", f"must be a list of {', '.join(SOURCES)}")
    projects = scope.get("projects") or []
    if (not isinstance(projects, list) or len(projects) > _MAX_LIST
            or any(not isinstance(p, str) or not p.strip() or len(p) > _MAX_TEXT for p in projects)):
        raise SpecError("scope.projects", "must be a list of folder patterns")
    out["scope"] = {"sources": list(sources), "projects": [p.strip() for p in projects]}

    if "when" not in spec:
        raise SpecError("when", "add at least one condition")
    out["when"] = _validate_condition(spec["when"], "when", 0, _Counter())

    if out["type"] == "match":
        subject = spec.get("subject", "target")
        if subject != "rule" and (subject not in FIELDS or not FIELDS[subject].groupable):
            raise SpecError("subject", f"can't report per {subject!r}")
        out["subject"] = subject
    else:
        out["threshold"] = _validate_threshold(spec.get("threshold"))
        if out["action"] in ENFORCEMENT_ACTIONS:
            raise SpecError("action", "only match rules can block")
    if out["action"] in ENFORCEMENT_ACTIONS:
        _check_blockable(out)
    return out


def _check_blockable(spec: Mapping[str, Any]) -> None:
    """A blocking rule must be decidable before the tool runs, on an agent that can block."""
    late = sorted(f for f in _fields_used(spec["when"]) if FIELDS[f].phase == "post")
    if late:
        labels = ", ".join(FIELDS[f].label for f in late)
        raise SpecError("action", f"can't block on {labels}: it's only known after the tool runs")
    sources = spec["scope"]["sources"]
    if sources and not any(s in ENFORCEMENT_SUPPORT for s in sources):
        raise SpecError("scope.sources", f"blocking works for {_support_labels()} today")


def _support_labels() -> str:
    labels = {"claude": "Claude Code", "cursor": "Cursor"}
    return " and ".join(labels.get(s, s) for s in ENFORCEMENT_SUPPORT)


def _fields_used(node: Mapping[str, Any]) -> set[str]:
    if "all" in node or "any" in node:
        return set().union(*(_fields_used(c) for c in node.get("all") or node.get("any")))
    if "not" in node:
        return _fields_used(node["not"])
    return {node["field"]}


def enforceable(spec: Mapping[str, Any]) -> bool:
    """Whether the rule could be decided before a tool runs (match over pre fields)."""
    return spec["type"] == "match" and all(
        FIELDS[f].phase == "pre" for f in _fields_used(spec["when"])
    )


# --- compilation ----------------------------------------------------------------

Predicate = Callable[[Mapping[str, Any]], bool]


def _compile_leaf(node: Mapping[str, Any]) -> Predicate:
    field, op, value = node["field"], node["op"], node.get("value")
    kind = FIELDS[field].kind

    if op == "exists":
        return lambda f: f.get(field) not in (None, "")
    if op == "missing":
        return lambda f: f.get(field) in (None, "")
    if op == "is_sensitive_path":
        return lambda f: _sensitive_path(f.get(field))
    if op == "is_risky_command":
        return lambda f: _risky_command(f.get(field))
    if op == "outside_project":
        return _outside_project

    if kind == "number":
        ops: dict[str, Callable[[float, float], bool]] = {
            "eq": lambda a, b: a == b, "ne": lambda a, b: a != b,
            "gt": lambda a, b: a > b, "gte": lambda a, b: a >= b,
            "lt": lambda a, b: a < b, "lte": lambda a, b: a <= b,
        }
        cmp = ops[op]

        def num_pred(f: Mapping[str, Any]) -> bool:
            v = _num(f.get(field))
            return v is not None and cmp(v, value)

        return num_pred

    # Text and enum comparisons are case-insensitive: users type "Bash", agents say "bash".
    if op in ("in", "not_in"):
        wanted = {str(v).lower() for v in value}
        if op == "in":
            return lambda f: _as_text(f.get(field)).lower() in wanted
        return lambda f: f.get(field) not in (None, "") and _as_text(f.get(field)).lower() not in wanted
    if op == "regex":
        pat = re.compile(value, re.IGNORECASE)
        return lambda f: f.get(field) is not None and pat.search(_as_text(f.get(field))) is not None
    if op == "glob":
        pattern = _expand(value).lower()
        return lambda f: f.get(field) is not None and fnmatch.fnmatchcase(
            os.path.expanduser(_as_text(f.get(field))).lower(), pattern
        )
    v = str(value).lower()
    text_ops: dict[str, Callable[[str], bool]] = {
        "eq": lambda s: s == v,
        "ne": lambda s: s != v,
        "contains": lambda s: v in s,
        "not_contains": lambda s: v not in s,
        "starts_with": lambda s: s.startswith(v),
        "ends_with": lambda s: s.endswith(v),
    }
    test = text_ops[op]
    if op in ("ne", "not_contains"):
        return lambda f: f.get(field) in (None, "") or test(_as_text(f.get(field)).lower())
    return lambda f: f.get(field) is not None and test(_as_text(f.get(field)).lower())


def compile_condition(node: Mapping[str, Any]) -> Predicate:
    if "all" in node:
        parts = [compile_condition(c) for c in node["all"]]
        return lambda f: all(p(f) for p in parts)
    if "any" in node:
        parts = [compile_condition(c) for c in node["any"]]
        return lambda f: any(p(f) for p in parts)
    if "not" in node:
        inner = compile_condition(node["not"])
        return lambda f: not inner(f)
    return _compile_leaf(node)


def _compile_scope(scope: Mapping[str, Any]) -> Predicate:
    sources = {s.lower() for s in scope.get("sources") or []}
    projects = [_expand(p).rstrip("/") for p in scope.get("projects") or []]

    def in_project(cwd: Any) -> bool:
        if not cwd:
            return False
        path = os.path.expanduser(str(cwd)).rstrip("/")
        return any(
            fnmatch.fnmatchcase(path, p) or path == p or path.startswith(p + "/")
            for p in projects
        )

    def pred(f: Mapping[str, Any]) -> bool:
        if sources and _as_text(f.get("source")).lower() not in sources:
            return False
        return not projects or in_project(f.get("project"))

    return pred


@dataclass
class CompiledRule:
    id: str
    spec: dict[str, Any]
    enabled: bool
    predicate: Predicate  # scope AND when
    enforceable: bool

    @property
    def name(self) -> str:
        return self.spec["name"]

    def matches(self, facts: Mapping[str, Any]) -> bool:
        return self.predicate(facts)

    def run(self, snap: Snapshot) -> list[dict[str, Any]]:
        if self.spec["type"] == "threshold":
            return self._run_threshold(snap)
        return self._run_match(snap)

    # Claude/Codex store a start row before every tool result; skip it so
    # counts are per call — mirrors ``insights._is_tool_start``.
    def matching(self, snap: Snapshot) -> list[tuple[Event, dict[str, Any]]]:
        return [(e, facts) for e, facts in snapshot_facts(snap) if self.predicate(facts)]

    def _run_match(self, snap: Snapshot) -> list[dict[str, Any]]:
        subject = self.spec["subject"]
        groups: dict[str, list[tuple[Event, dict[str, Any]]]] = {}
        for e, facts in self.matching(snap):
            key = "rule" if subject == "rule" else _as_text(facts.get(subject)) or "(empty)"
            groups.setdefault(key, []).append((e, facts))
        ranked = sorted(groups.items(), key=lambda kv: len(kv[1]), reverse=True)
        out = []
        for key, hits in ranked[:_MAX_FINDINGS_PER_RULE]:
            sessions = {e.session_id for e, _ in hits}
            n = len(hits)
            label = FIELDS[subject].label.lower() if subject != "rule" else None
            detail = (
                f"Matched {n} time(s) across {len(sessions)} session(s)."
                if subject == "rule"
                else f"{label.capitalize()} `{key[:120]}` matched {n} time(s) across {len(sessions)} session(s)."
            )
            out.append(self._finding(
                key, n, "matches", detail, [e for e, _ in reversed(hits)],
            ))
        return out

    def _run_threshold(self, snap: Snapshot) -> list[dict[str, Any]]:
        t = self.spec["threshold"]
        groups: dict[tuple[str, ...], dict[str, Any]] = {}
        for e, facts in self.matching(snap):
            key = tuple(_as_text(facts.get(g)) for g in t["group_by"])
            g = groups.setdefault(key, {"n": 0, "sum": 0.0, "distinct": set(), "events": []})
            g["n"] += 1
            if t["aggregate"] == "sum":
                g["sum"] += _num(facts.get(t["field"])) or 0.0
            elif t["aggregate"] == "distinct":
                v = facts.get(t["field"])
                if v not in (None, ""):
                    g["distinct"].add(_as_text(v))
            g["events"].append(e)
        cmp = {
            "gt": lambda a, b: a > b, "gte": lambda a, b: a >= b,
            "lt": lambda a, b: a < b, "lte": lambda a, b: a <= b, "eq": lambda a, b: a == b,
        }[t["op"]]
        rows = []
        for key, g in groups.items():
            value = (
                g["n"] if t["aggregate"] == "count"
                else round(g["sum"], 4) if t["aggregate"] == "sum"
                else len(g["distinct"])
            )
            if cmp(value, t["value"]):
                rows.append((key, value, g))
        rows.sort(key=lambda r: r[1], reverse=True)
        unit = (
            "events" if t["aggregate"] == "count"
            else FIELDS[t["field"]].label.lower() if t["aggregate"] == "sum"
            else f"distinct {FIELDS[t['field']].label.lower()}"
        )
        out = []
        for key, value, g in rows[:_MAX_FINDINGS_PER_RULE]:
            parts = [
                f"{FIELDS[f].label} `{v[:80]}`" for f, v in zip(t["group_by"], key) if v
            ]
            where = ", ".join(parts) or "Across all activity"
            shown = f"{value:g}" if isinstance(value, float) else str(value)
            detail = f"{where}: {shown} {unit} (limit {_OP_SYMBOL[t['op']]} {t['value']:g})."
            out.append(self._finding(
                "|".join(key) or "all", value, unit, detail, list(reversed(g["events"])),
            ))
        return out

    def _finding(
        self, subject: str, value: Any, unit: str, detail: str, events: list[Event]
    ) -> dict[str, Any]:
        spec = self.spec
        title = spec["name"] if subject in ("rule", "all") else f"{spec['name']}: {subject[:80]}"
        return {
            "id": self.id,
            "fingerprint": fingerprint(self.id, subject),
            "group_title": spec["name"],
            "pillar": spec["pillar"],
            "tier": 2,
            "severity": spec["severity"],
            "title": title,
            "detail": detail,
            "recommendation": spec.get("recommendation") or "Review the matching activity.",
            "metric": {"value": value, "unit": unit, "label": unit},
            "evidence": [
                {
                    "session_id": e.session_id,
                    "event_id": e.id,
                    "label": (e.target or e.title or e.tool or e.category or "event")[:200],
                    "value": e.status,
                    "ts": e.ts,
                }
                for e in events[:_EVIDENCE_CAP]
            ],
            "user_rule": True,
        }


def fingerprint(rule_id: str, subject: str) -> str:
    return hashlib.sha1(f"{rule_id}|{subject}".encode("utf-8"), usedforsecurity=False).hexdigest()


def compile_rule(rule_id: str, spec: dict[str, Any], enabled: bool = True) -> CompiledRule:
    when = compile_condition(spec["when"])
    scope = _compile_scope(spec.get("scope") or {})
    return CompiledRule(
        id=rule_id,
        spec=spec,
        enabled=enabled,
        predicate=lambda f: scope(f) and when(f),
        enforceable=enforceable(spec),
    )


# --- enforcement ---------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    action: str  # "ask" | "deny"
    rule_id: str
    rule_name: str
    reason: str


_ACTION_RANK = {"deny": 0, "ask": 1}


def _reason(action: str, r: CompiledRule) -> str:
    """What the agent and the person see: which rule, and the rule's advice."""
    lead = f"Blocked by cot rule “{r.name}”" if action == "deny" else f"cot rule “{r.name}” asks first"
    rec = (r.spec.get("recommendation") or "").strip()
    return f"{lead}. {rec}" if rec else f"{lead}."


def decide(facts: Mapping[str, Any], rules: list[CompiledRule] | None = None) -> Decision | None:
    """The strictest enforcement decision for a pending tool call, or None to allow.

    Only enabled, enforceable rules with an ``ask``/``deny`` action take part.
    """
    pool = rules if rules is not None else compiled_rules()
    best: Decision | None = None
    for r in pool:
        action = r.spec.get("action")
        if not r.enabled or not r.enforceable or action not in ENFORCEMENT_ACTIONS:
            continue
        if not r.matches(facts):
            continue
        d = Decision(action=action, rule_id=r.id, rule_name=r.name, reason=_reason(action, r))
        if best is None or _ACTION_RANK[action] < _ACTION_RANK[best.action]:
            best = d
    return best


# cot's own bridge runs as a shell command from some agents' tools; blocking it
# could cut off the hooks that do the blocking.
_COT_SELF = re.compile(r"(^|[\s/])\.cot/bin/cot(\s|$)")


def decide_hook(source: str, body: Mapping[str, Any]) -> Decision | None:
    """The decision for a live pre-tool hook body, or None to allow.

    Reads only the in-memory rule cache once it is warm, so it stays well
    inside the bridge's short decide timeout.
    """
    supported = ENFORCEMENT_SUPPORT.get(source)
    if not supported or enforcement_paused():
        return None
    hook = body.get("hook_event_name") or body.get("hook") or body.get("event")
    if hook != PRE_TOOL_HOOKS.get(source):
        return None
    if not any(r.enabled and r.spec.get("action") in ENFORCEMENT_ACTIONS for r in compiled_rules()):
        return None
    facts = facts_from_hook(source, body)
    if _COT_SELF.search(_as_text(facts.get("target"))):
        return None
    d = decide(facts)
    return d


def enforcement_paused() -> bool:
    if _cache["paused"] is None:
        _cache["paused"] = db.get_setting(PAUSED_KEY) == "1"
    return bool(_cache["paused"])


def set_enforcement_paused(paused: bool) -> None:
    db.set_setting(PAUSED_KEY, "1" if paused else "0")
    _cache["paused"] = paused
    _refresh_enforcement_snapshot()


def unavailable_posture() -> str:
    """The fallback the bridge applies when it cannot reach the collector in
    time and cannot settle the call from its local snapshot."""
    val = db.get_setting(UNAVAILABLE_KEY)
    return val if val in UNAVAILABLE_POSTURES else DEFAULT_UNAVAILABLE_POSTURE


def set_unavailable_posture(posture: str) -> None:
    if posture not in UNAVAILABLE_POSTURES:
        raise SpecError(
            "unavailable_posture", f"must be one of {', '.join(UNAVAILABLE_POSTURES)}"
        )
    db.set_setting(UNAVAILABLE_KEY, posture)
    _refresh_enforcement_snapshot()


def enforcement_snapshot_rules() -> list[dict[str, Any]]:
    """The enabled ask/deny rules that can be decided before a tool runs, in the
    shape the bridge evaluates locally when the collector is unreachable."""
    out: list[dict[str, Any]] = []
    for r in compiled_rules():
        action = r.spec.get("action")
        if not r.enabled or not r.enforceable or action not in ENFORCEMENT_ACTIONS:
            continue
        out.append(
            {
                "id": r.id,
                "name": r.name,
                "action": action,
                "recommendation": r.spec.get("recommendation") or "",
                "scope": r.spec.get("scope") or {"sources": [], "projects": []},
                "when": r.spec["when"],
            }
        )
    return out


def _refresh_enforcement_snapshot() -> None:
    """Rewrite the on-disk snapshot the bridge falls back to. Best-effort: a
    write failure must never break a rule edit."""
    try:
        from . import enforcement_snapshot

        enforcement_snapshot.write_snapshot()
    except Exception:
        pass


# --- storage & cache --------------------------------------------------------------

# The collector is the only writer of ``user_rules`` (every write goes through
# this module), so the stored rows live in memory after the first read and are
# dropped on each write. Listing rules then never touches SQLite, which matters
# because a read there can queue for seconds behind a long findings pass plus a
# pending writer (rollback-journal mode). Keyed by DB path: tests and the replay
# store swap databases under the same process.
_cache: dict[str, Any] = {"path": None, "rows": None, "compiled": None, "paused": None}


def _invalidate() -> None:
    _cache.update(path=None, rows=None, compiled=None, paused=None)
    # Findings computed with the old rule set are shared for a few seconds;
    # drop them so a saved rule shows up straight away.
    from .insights import forget_shared_insights  # insights imports this module

    forget_shared_insights()
    _refresh_enforcement_snapshot()


def _rows() -> list[dict[str, Any]]:
    path = str(db.db_path())
    if _cache["path"] != path or _cache["rows"] is None:
        rows = [dict(r) for r in db.list_user_rules()]
        _cache.update(path=path, rows=rows, compiled=None, paused=None)
    return _cache["rows"]


def compiled_rules() -> list[CompiledRule]:
    """All stored rules, compiled once per change."""
    rows = _rows()
    if _cache["compiled"] is None:
        rules = []
        for row in rows:
            try:
                spec = validate(json.loads(row["spec"]), allow_enforcement=True)
            except (SpecError, json.JSONDecodeError):
                continue  # a spec that no longer validates is skipped, never crashes compute
            rules.append(compile_rule(row["id"], spec, bool(row["enabled"])))
        _cache["compiled"] = rules
    return _cache["compiled"]


def active_rules() -> list[CompiledRule]:
    return [r for r in compiled_rules() if r.enabled]


def group_title(rule_id: str) -> str | None:
    for r in compiled_rules():
        if r.id == rule_id:
            return r.name
    return None


def _row_out(row: Mapping[str, Any]) -> dict[str, Any]:
    spec = json.loads(row["spec"])
    try:
        canonical = validate(spec, allow_enforcement=True)
        valid, error, can_enforce = True, None, enforceable(canonical)
    except SpecError as exc:
        valid, error, can_enforce = False, str(exc), False
    return {
        "id": row["id"],
        "spec": spec,
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "valid": valid,
        "error": error,
        "enforceable": can_enforce,
    }


def list_rules() -> list[dict[str, Any]]:
    return [_row_out(r) for r in _rows()]


def get_rule(rule_id: str) -> dict[str, Any] | None:
    row = next((r for r in _rows() if r["id"] == rule_id), None)
    return _row_out(row) if row else None


def create_rule(spec: Any, enabled: bool = True) -> dict[str, Any]:
    canonical = validate(spec)
    rule_id = ID_PREFIX + uuid.uuid4().hex[:10]
    db.upsert_user_rule(rule_id, json.dumps(canonical), enabled)
    _invalidate()
    return get_rule(rule_id)  # type: ignore[return-value]


def update_rule(rule_id: str, spec: Any | None = None, enabled: bool | None = None) -> dict[str, Any] | None:
    row = next((r for r in _rows() if r["id"] == rule_id), None)
    if row is None:
        return None
    spec_json = json.dumps(validate(spec)) if spec is not None else row["spec"]
    db.upsert_user_rule(rule_id, spec_json, bool(row["enabled"]) if enabled is None else enabled)
    if enabled is False or spec is not None:
        # A disabled or rewritten rule's old findings would otherwise linger as
        # active until the grace period; the next compute re-detects what still matches.
        db.delete_insight_findings_for_rule(rule_id)
    _invalidate()
    return get_rule(rule_id)


def delete_rule(rule_id: str) -> bool:
    ok = db.delete_user_rule(rule_id)
    if ok:
        db.delete_insight_findings_for_rule(rule_id)
        _invalidate()
    return ok


def preview(spec: Any, days: int = 30) -> dict[str, Any]:
    """Dry-run an unsaved spec over recent history. Nothing is persisted."""
    from .insights import cutoff_iso

    canonical = validate(spec)
    rule = compile_rule(ID_PREFIX + "preview", canonical)
    rows = db.read_rule_events(
        cutoff=cutoff_iso(days), with_detail="detail" in _fields_used(canonical["when"])
    )
    snap = Snapshot(events=[event_from_row(r) for r in rows])
    matched = rule.matching(snap)
    findings = rule.run(snap)
    examples: dict[str, dict[str, Any]] = {}
    for e, facts in matched:
        label = _as_text(facts.get("target") or facts.get("tool") or facts.get("title"))[:300] or "(no detail)"
        ex = examples.setdefault(label, {"label": label, "count": 0, "session_id": e.session_id, "event_id": e.id})
        ex["count"] += 1
        ex["session_id"], ex["event_id"] = e.session_id, e.id  # newest wins: events are ts-ordered per session
    top = sorted(examples.values(), key=lambda x: x["count"], reverse=True)[:6]
    return {
        "spec": canonical,
        "enforceable": rule.enforceable,
        "examples": top,
        "distinct_examples": len(examples),
        "window_days": days,
        "events_scanned": len(snap.events),
        "events_matched": len(matched),
        "sessions_matched": len({e.session_id for e, _ in matched}),
        "findings": findings,
    }


def schema() -> dict[str, Any]:
    """Everything the form builder needs to render fields and operators."""
    return {
        "version": SPEC_VERSION,
        "types": list(RULE_TYPES),
        "pillars": list(PILLARS),
        "severities": list(SEVERITIES),
        "actions": [a for a in ACTIONS if ENFORCEMENT_ENABLED or a not in ENFORCEMENT_ACTIONS],
        "enforcement_enabled": ENFORCEMENT_ENABLED,
        "enforcement_sources": {s: list(a) for s, a in ENFORCEMENT_SUPPORT.items()},
        "enforcement_paused": enforcement_paused(),
        "enforcement_unavailable": unavailable_posture(),
        "enforcement_postures": list(UNAVAILABLE_POSTURES),
        "sources": list(SOURCES),
        "fields": [
            {"name": f.name, "label": f.label, "kind": f.kind, "phase": f.phase,
             "options": list(f.options), "groupable": f.groupable}
            for f in FIELDS.values()
        ],
        "operators": [
            {"name": o.name, "label": o.label, "kinds": list(o.kinds), "value": o.value}
            for o in OPERATORS.values()
        ],
        "aggregates": ["count", "sum", "distinct"],
    }
