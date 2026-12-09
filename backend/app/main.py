"""cot collector API.

Receives agent hook events and serves them back for the dashboard. Everything
is stored in one local SQLite file; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import platform as _platform
import re
import shlex
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import urllib.error

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import (
    __version__, activity, ai_insights, analysis, analysis_personas, analysis_tools, context_cost, cron, db, edits,
    enforcement_snapshot, extension_usage, folders, hooks_guard, hooks_install, insights, mcp_install, otlp, outcomes, passive, recovery, rule_drafts, semantic,
    session_html, session_markdown, session_shape, store, timeutil, usage_line, user_rules, watch,
)

app = FastAPI(title="cot collector", version=__version__)

AGENTS = ("claude", "cursor", "codex", "opencode", "hermes")
EXPECTED_HOOKS = {
    "claude": [
        "SessionStart",
        "SessionEnd",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "Stop",
        "SubagentStop",
        "PreCompact",
        "Notification",
    ],
    "cursor": [
        "sessionStart",
        "sessionEnd",
        "beforeSubmitPrompt",
        "afterAgentResponse",
        "afterAgentThought",
        "preToolUse",
        "postToolUse",
        "postToolUseFailure",
        "subagentStart",
        "subagentStop",
        "preCompact",
        "stop",
    ],
    "codex": [
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PermissionRequest",
        "PreCompact",
        "PostCompact",
        "SubagentStart",
        "SubagentStop",
        "Stop",
    ],
    "opencode": [
        "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
        "PostToolUseFailure", "afterAgentResponse", "afterAgentThought",
        "OpenCodeUsage", "PermissionRequest", "PostCompact", "Stop",
    ],
    "hermes": [
        "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure",
        "afterAgentResponse", "ModelUsage", "ApiRequestError", "PermissionRequest",
        "PermissionGranted", "PermissionDenied", "Notification", "SubagentStart",
        "SubagentStop", "PostCompact", "Stop", "SessionEnd",
    ],
}
HOOK_LABELS = {
    "SessionStart": "Session start",
    "SessionEnd": "Session end",
    "UserPromptSubmit": "Prompt submitted",
    "PreToolUse": "Tool start",
    "PostToolUse": "Tool finish",
    "PostToolUseFailure": "Tool failed",
    "Stop": "Session stopped",
    "SubagentStart": "Subagent start",
    "SubagentStop": "Subagent finish",
    "PreCompact": "Compaction start",
    "PostCompact": "Compaction finish",
    "Notification": "Notification",
    "PermissionRequest": "Permission requested",
    "PermissionGranted": "Permission granted",
    "PermissionDenied": "Permission denied",
    "ApiRequestError": "API request failed",
    "sessionStart": "Session start",
    "sessionEnd": "Session end",
    "beforeSubmitPrompt": "Prompt submitted",
    "afterAgentResponse": "Response",
    "afterAgentThought": "Thought",
    "preToolUse": "Tool start",
    "postToolUse": "Tool finish",
    "postToolUseFailure": "Tool failed",
    "subagentStart": "Subagent start",
    "subagentStop": "Subagent finish",
    "preCompact": "Compaction start",
    "stop": "Session stopped",
    "OpenCodeUsage": "Model usage",
    "ModelUsage": "Model usage",
}

# --- Local-only network hardening -------------------------------------------
#
# The collector binds to loopback and stores the developer's most sensitive data
# (prompts, responses, shell commands, file paths, code). It is unauthenticated,
# so the *browser* boundary must be enforced explicitly — otherwise any website
# the user visits could read or destroy that data via the local API.
#
#   * Origins  : only loopback browser origins may read responses (no more "*").
#   * Hosts    : only loopback Host headers are served, defeating DNS rebinding.
#   * Writes   : a present, non-loopback Origin on a mutating request is rejected
#                (CSRF defense), while header-less clients (the bridge) pass.
#
# Non-standard deployments (reverse proxy, custom hostnames) can widen these with
# COT_ALLOWED_ORIGINS / COT_ALLOWED_HOSTS (comma-separated; "*" disables a guard).

_LOCAL_ORIGIN_RE = re.compile(r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$")
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def _configured_origins() -> list[str]:
    raw = os.environ.get("COT_ALLOWED_ORIGINS", "")
    return [o.strip() for o in raw.split(",") if o.strip()]


def _is_allowed_origin(origin: str) -> bool:
    allowed = _configured_origins()
    if allowed:
        return "*" in allowed or origin in allowed
    return bool(_LOCAL_ORIGIN_RE.match(origin))


def _allowed_hosts() -> list[str]:
    raw = os.environ.get("COT_ALLOWED_HOSTS", "")
    hosts = [h.strip() for h in raw.split(",") if h.strip()]
    if hosts:
        return hosts
    # Loopback names/addresses, plus the docker-compose service hostname the Vite
    # dev proxy targets. TrustedHostMiddleware strips the port before matching.
    return ["localhost", "127.0.0.1", "[::1]", "api"]


@app.middleware("http")
async def _enforce_local_origin(request: Request, call_next):
    """CSRF / DNS-rebind defense for state-changing requests.

    Browsers attach an Origin header to cross-origin (and most same-origin)
    writes; non-browser callers (the bridge, curl, health checks) send none and
    are allowed through. A present but non-loopback Origin is rejected before the
    handler runs, so a malicious page cannot trigger destructive actions
    (retention wipe, import reset, settings changes) even though CORS already
    prevents it from reading any response.
    """
    if request.method not in _SAFE_METHODS:
        origin = request.headers.get("origin")
        if origin and not _is_allowed_origin(origin):
            return JSONResponse(
                {"detail": "Cross-origin request forbidden"}, status_code=403
            )
    return await call_next(request)


@app.middleware("http")
async def _select_store(request: Request, call_next):
    """``?store=replay`` runs the request against the Session Replay DB, so the
    session page, export and search work unchanged on imported sessions while
    they stay out of the traced sessions and every aggregate."""
    name = request.query_params.get("store")
    if name is None:
        return await call_next(request)
    if name != "replay":
        return JSONResponse({"detail": "store must be 'replay'"}, status_code=400)
    await asyncio.to_thread(db.ensure_replay_store)
    with store.use(store.replay_path()):
        return await call_next(request)


app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed_hosts())

_cors_kwargs: dict[str, Any] = {"allow_methods": ["*"], "allow_headers": ["*"]}
_explicit_origins = _configured_origins()
if _explicit_origins:
    _cors_kwargs["allow_origins"] = _explicit_origins
else:
    _cors_kwargs["allow_origin_regex"] = _LOCAL_ORIGIN_RE.pattern
app.add_middleware(CORSMiddleware, **_cors_kwargs)
# Compress every response a client accepts gzip for: a large session detail is
# several MB of JSON, and the dashboard bundle over a MB. The SSE stream is left
# alone (Starlette excludes text/event-stream), as is anything already encoded
# (the extensions list, which caches its gzipped body).
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)


class _ResponseTiming:
    """Stamp each response with how long the collector took to produce it
    (``Server-Timing: app;dur=…`` for DevTools, ``X-Response-Time`` for curl),
    so a slow view can be traced to its endpoint without server logs. Measured
    to the response headers, so a stream reports its setup time, not its life."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()

        async def send_timed(message: Any) -> None:
            if message["type"] == "http.response.start":
                ms = (time.perf_counter() - started) * 1000
                headers = list(message.get("headers", []))
                headers.append((b"server-timing", f"app;dur={ms:.1f}".encode()))
                headers.append((b"x-response-time", f"{ms:.1f}ms".encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_timed)


app.add_middleware(_ResponseTiming)

def _bridge_dir() -> Path:
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent.parent / "bridge", here.parent.parent / "bridge"):
        if candidate.exists():
            return candidate
    return here.parent.parent.parent / "bridge"


_BRIDGE_DIR = _bridge_dir()


def _refresh_installed_bridge() -> bool:
    """Bring ``~/.cot/bin/cot`` up to this collector's bridge.

    Only install.sh writes that file, so after an app update agents kept running
    the old bridge (and its old ``cot mcp`` tools) until hooks were reinstalled.
    Keeps the shebang install.sh chose; never installs a bridge that isn't there.
    """
    target = mcp_install.bridge_path()
    source = _BRIDGE_DIR / "cot"
    if not target.is_file() or not source.is_file():
        return False
    installed = target.read_bytes()
    shebang, _, _ = installed.partition(b"\n")
    bundled_shebang, _, body = source.read_bytes().partition(b"\n")
    if not shebang.startswith(b"#!"):
        shebang = bundled_shebang
    updated = shebang + b"\n" + body
    if updated == installed:
        return False
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(updated)
        shutil.copymode(target, tmp)
        # Hooks run this file constantly; a rename never shows them half a script.
        os.replace(tmp, target)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


_search_index_building = False


def _build_search_index() -> None:
    global _search_index_building
    _search_index_building = True
    try:
        db.ensure_search_index()
    finally:
        _search_index_building = False
    # Same reason as the search index: a first build on a large DB is a scan.
    try:
        db.ensure_insight_indexes()
    except sqlite3.Error:
        pass  # findings still work without it, only slower; retried next start
    try:
        db.ensure_query_indexes()
    except sqlite3.Error:
        pass  # queries still work without them, only slower; retried next start
    try:
        db.backfill_composer_mode()
    except sqlite3.Error:
        pass  # reads keep falling back to the payload; resumes next start
    try:
        activity.warm()
    except sqlite3.Error:
        pass  # the first Activity visit parses it instead
    # Compute the default findings window now, so the dashboard's first request
    # for it is served from memory instead of waiting on a multi-second pass.
    try:
        insights.warm_shared_insights(30)
    except Exception:  # noqa: BLE001 - the first request computes it instead
        pass
    # Last, so it never delays a read: a one-time batched pass on existing DBs.
    try:
        db.prune_import_raw_payloads()
    except sqlite3.Error:
        pass  # resumes next start


# A findings pass is seconds of pure-Python work, and every SQLite call drops
# and re-takes the GIL. At the default 5ms switch interval a request thread that
# holds a DB lock waits up to 5ms per call to get the GIL back, so a small ingest
# write could hold its lock for seconds while a pass ran, stalling every other
# request behind it. 0.5ms cut those stalls from ~5s to under 1s under load
# (the pass itself got faster too: less convoying).
_GIL_SWITCH_INTERVAL_S = 0.0005


@app.on_event("startup")
async def _startup() -> None:
    sys.setswitchinterval(_GIL_SWITCH_INTERVAL_S)
    db.init_db(build_search_index=False)
    # Publish the enforcement snapshot the bridge falls back to when it cannot
    # reach the collector, so it is current from the first tool call.
    enforcement_snapshot.write_snapshot()
    try:
        _refresh_installed_bridge()
    except OSError:
        pass  # agents keep the bridge they have; install.sh still replaces it
    # A first-time search index build can take longer than the desktop app waits
    # for /health; search scans until it lands.
    threading.Thread(target=_build_search_index, name="search-index", daemon=True).start()
    # First run copies every past MCP/skill event into extension_uses; keep it
    # off the startup path for the same reason.
    threading.Thread(target=extension_usage.sync_quietly, name="extension-uses", daemon=True).start()
    # Opt-in telemetry runs in the background so it never blocks request handling
    # and degrades silently when offline/air-gapped.
    asyncio.create_task(_telemetry_loop())
    passive.start_scheduler()
    # Watching sets up an FSEvents/inotify stream per transcript folder (inotify
    # walks the tree), so it starts off the startup path too.
    threading.Thread(target=watch.start, name="transcript-watch-start", daemon=True).start()
    semantic.start()
    # Re-reads agent configs when they change and re-wires connected agents.
    hooks_guard.start(_BRIDGE_DIR / "cot")


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": __version__,
        "db_path": str(store.path()),
        # What this collector accepts beyond the original API, for a bridge that
        # may be newer or older than it. ingest_batch: /v1/ingest/{source}
        # takes a JSON array of hook bodies.
        "features": ["ingest_batch"],
    }


def _hook_label(name: str) -> str:
    return HOOK_LABELS.get(name, name)


def _repair_agents(value: str | None) -> list[str]:
    if not value:
        return list(AGENTS)
    requested = [part.strip().lower() for part in value.replace(",", " ").split()]
    return [a for a in AGENTS if a in requested]


def _repair_script(agents: list[str], endpoint: str | None = None) -> str:
    agent_args = " ".join(agents)
    # Default to the URL this script was fetched from, so repair still targets
    # the right collector when the installer picked a non-default port.
    default_endpoint = (endpoint or "http://127.0.0.1:31337").rstrip("/")
    return f"""#!/bin/sh
set -e
COT_ENDPOINT="${{COT_ENDPOINT:-{default_endpoint}}}"
COT_HOME="${{HOME}}/.cot"
TARGET="${{COT_HOME}}/bin/cot"
mkdir -p "${{COT_HOME}}/bin"
curl -fsSL "${{COT_ENDPOINT}}/cot" -o "${{TARGET}}"
chmod +x "${{TARGET}}"
env COT_ENDPOINT="${{COT_ENDPOINT}}" COT_REPAIR=1 "${{TARGET}}" install {agent_args}
printf '%s\\n' "cot hook repair complete. Return to the hook setup screen."
"""


# Where the published "latest version" manifest lives. Overridable for testing.
_VERSION_MANIFEST_URL = os.environ.get(
    "COT_VERSION_MANIFEST_URL", "https://cot.run/version.json"
)
# Re-check at most this often; the result is cached in-memory between calls.
_VERSION_CACHE_TTL = 6 * 60 * 60  # 6 hours
_version_cache: dict[str, Any] = {"fetched_at": 0.0, "latest": None, "url": None}


def _parse_semver(value: str) -> tuple[int, ...]:
    parts = value.strip().lstrip("v").split(".")
    out: list[int] = []
    for part in parts:
        # Take the leading digit run only, dropping any pre-release/build
        # suffix (e.g. "1.2.0-rc1" -> the "0" component stops at "-").
        num = ""
        for ch in part:
            if not ch.isdigit():
                break
            num += ch
        if not num:
            break
        out.append(int(num))
    return tuple(out) if out else (0,)


def _fetch_latest() -> tuple[str | None, str | None]:
    """Fetch the published manifest, caching the result. Returns (latest, url).

    Never raises: any network/parse failure returns the last known value (or
    Nones), so an offline or air-gapped collector degrades silently.
    """
    now = time.time()
    if now - _version_cache["fetched_at"] < _VERSION_CACHE_TTL and _version_cache["latest"]:
        return _version_cache["latest"], _version_cache["url"]
    try:
        req = urllib.request.Request(
            _VERSION_MANIFEST_URL, headers={"User-Agent": f"cot/{__version__}"}
        )
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        latest = str(data["version"]).strip()
        url = data.get("url")
        _version_cache.update(fetched_at=now, latest=latest, url=url)
        return latest, url
    except Exception:
        # Mark the attempt so we don't retry on every request while offline.
        _version_cache["fetched_at"] = now
        return _version_cache["latest"], _version_cache["url"]


@app.get("/v1/version")
def version_info(refresh: bool = False) -> dict[str, Any]:
    """Current vs. latest published version. Self-hosters can disable the
    outbound check entirely with COT_DISABLE_UPDATE_CHECK=1."""
    if os.environ.get("COT_DISABLE_UPDATE_CHECK") in ("1", "true", "yes"):
        return {"current": __version__, "latest": None, "update_available": False, "url": None}
    if refresh:
        _version_cache["fetched_at"] = 0.0
    latest, url = _fetch_latest()
    update_available = bool(latest) and _parse_semver(latest) > _parse_semver(__version__)
    return {
        "current": __version__,
        "latest": latest,
        "update_available": update_available,
        "url": url,
    }


# --- Opt-in telemetry ---------------------------------------------------------
#
# When enabled (on by default, toggled in onboarding/settings), the collector
# periodically POSTs *anonymous aggregate* metrics to cot.run so we can spot and
# fix issues across installs. It only sends counts and identifiers that carry no
# user content: never prompts, responses, thoughts, file paths, commands, or
# arguments. Users only need to allow outbound access to cot.run; self-hosters
# can hard-disable it with COT_DISABLE_TELEMETRY=1.

_TELEMETRY_URL = os.environ.get("COT_TELEMETRY_URL", "https://cot.run/v1/telemetry")
# Don't report more often than this, even across restarts.
_TELEMETRY_MIN_INTERVAL = 20 * 60 * 60  # 20 hours
_TELEMETRY_PERIOD = 24 * 60 * 60  # 24 hours


def _telemetry_env_disabled() -> bool:
    return os.environ.get("COT_DISABLE_TELEMETRY") in ("1", "true", "yes")


def _telemetry_enabled() -> bool:
    """Effective opt-in state: the stored preference (default on), unless an
    env override has hard-disabled it for this deployment."""
    if _telemetry_env_disabled():
        return False
    return db.get_setting("telemetry_enabled", "1") in ("1", "true", "yes", "on")


def _complete_event_breakdown(
    rows: list[dict[str, Any]],
    dimension: str,
    total_events: int,
) -> list[dict[str, Any]]:
    breakdown = [
        {dimension: row.get(dimension), "events": row.get("events", 0)}
        for row in rows
    ]
    unattributed_events = max(
        0,
        total_events - sum(row["events"] for row in breakdown),
    )
    if unattributed_events:
        breakdown.append({dimension: "unknown", "events": unattributed_events})
    return breakdown


def _telemetry_payload() -> dict[str, Any]:
    """Build the anonymous aggregate report. Content-free by construction: we
    hand-pick count-only fields and drop anything path/text-bearing."""
    install_id = db.get_install_id()
    installed_at = db.get_setting("installed_at")
    m = db.metrics(active_since=installed_at)
    totals = m.get("totals", {})
    fun = m.get("fun", {})
    activity_days = m.get("by_day", [])
    days_active = m.get("active_days_since")
    if days_active is None:
        days_active = len(activity_days)
    by_model = _complete_event_breakdown(
        m.get("by_model", []),
        "model",
        totals.get("events", 0),
    )
    by_category = _complete_event_breakdown(
        m.get("by_category", []),
        "category",
        totals.get("events", 0),
    )
    return {
        "schema_version": 2,
        "report_kind": "current_database_snapshot",
        "install_id": install_id,
        "version": __version__,
        "sent_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runtime": {
            "python": _platform.python_version(),
            "os": _platform.system(),
            "arch": _platform.machine(),
        },
        "metrics": {
            "sessions": totals.get("sessions", 0),
            "events": totals.get("events", 0),
            "tool_calls": totals.get("tool_calls", 0),
            "projects": totals.get("projects", 0),
            "errors": totals.get("errors", 0),
            "permissions": totals.get("permissions", 0),
            "error_rate": fun.get("error_rate", 0.0),
            "tokens_total": m.get("tokens", {}).get("total", 0),
            "days_active": days_active,
            "history_days_active": len(activity_days),
            "installed_at": installed_at,
            "by_source": [
                {"source": r.get("source"), "events": r.get("events", 0)}
                for r in m.get("by_source", [])
            ],
            "by_category": by_category,
            "by_model": by_model,
        },
    }


def _send_telemetry(force: bool = False) -> None:
    """Send one report if enabled and not throttled. Never raises."""
    try:
        if not _telemetry_enabled():
            return
        now = time.time()
        if not force:
            last = db.get_setting("telemetry_last_sent")
            if last:
                try:
                    if now - float(last) < _TELEMETRY_MIN_INTERVAL:
                        return
                except ValueError:
                    pass
        body = json.dumps(_telemetry_payload()).encode("utf-8")
        req = urllib.request.Request(
            _TELEMETRY_URL,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"cot/{__version__}",
            },
        )
        with urllib.request.urlopen(req, timeout=5):
            pass
        db.set_setting("telemetry_last_sent", str(now))
    except Exception:
        # Offline/air-gapped/blocked: drop silently, try again next cycle.
        pass


async def _telemetry_loop() -> None:
    # Small initial delay so startup isn't competing with the first report.
    await asyncio.sleep(60)
    while True:
        try:
            await asyncio.to_thread(_send_telemetry, False)
        except Exception:
            pass
        await asyncio.sleep(_TELEMETRY_PERIOD)


@app.get("/v1/settings")
def get_settings() -> dict[str, Any]:
    provider = ai_insights.stored_provider()
    cfg = ai_insights.resolve_config()
    endpoint_override = ai_insights.stored_endpoint(provider)
    return {
        "install_id": db.get_install_id(),
        "telemetry_enabled": _telemetry_enabled(),
        "telemetry_env_disabled": _telemetry_env_disabled(),
        "telemetry_endpoint": _TELEMETRY_URL,
        "ai_provider": provider,
        "ai_model": (db.get_setting("ai_model") or "").strip() or None,
        "ai_default_model": ai_insights.default_model(provider),
        "ai_endpoint": endpoint_override,
        "ai_default_endpoint": ai_insights.default_endpoint(provider),
        "ai_effective_endpoint": ai_insights.provider_call_endpoint(
            provider, ai_insights.resolve_endpoint(provider)
        ),
        "ai_configured": cfg is not None,
        # Shape only (first4+last4); the raw key is never returned.
        "ai_key_masked": insights.mask_secret(cfg.api_key) if cfg else None,
        "ai_key_source": cfg.key_source if cfg else None,
        "ai_env_disabled": ai_insights.env_disabled(),
        # Dashboard layout, kept here rather than in browser storage so it
        # survives opening the dashboard on a different origin or app shell.
        "ui_nav_collapsed": db.get_setting("ui_nav_collapsed") == "1",
        "ui_sidebar_open": db.get_setting("ui_sidebar_open", "1") != "0",
        "ui_onboarded": db.get_setting("ui_onboarded") == "1",
        "ui_onboarding_agents": _stored_onboarding_agents(),
        # macOS notifications from the Mac app for new inbox items.
        "notify_desktop": db.get_setting("notify_desktop", "1") != "0",
        # Re-wire connected agents when their hooks disappear (hooks_guard.py).
        "hooks_keep_wired": hooks_guard.keep_wired(),
        # Reading project folders macOS protects (Documents, Desktop …); see folders.py.
        "read_protected_folders": folders.allowed(),
        "protected_folder_sessions": folders.sessions_in_protected(),
    }


_ONBOARDING_AGENTS = AGENTS


def _stored_onboarding_agents() -> list[str]:
    try:
        value = json.loads(db.get_setting("ui_onboarding_agents") or "[]")
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [a for a in value if a in _ONBOARDING_AGENTS]


def _validate_ai_endpoint(value: str) -> str:
    endpoint = value.strip()
    if not endpoint:
        return ""
    parsed = urllib.parse.urlparse(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail="ai_endpoint must be a full http(s) URL",
        )
    return endpoint


@app.put("/v1/settings")
async def update_settings(request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    if "telemetry_enabled" in body:
        enabled = bool(body["telemetry_enabled"])
        db.set_setting("telemetry_enabled", "1" if enabled else "0")
        db.record_audit_event(
            "settings.telemetry.updated",
            target="telemetry_enabled",
            detail={"telemetry_enabled": enabled},
        )
        # Opting in: send a first report promptly (best-effort, off-thread) so the
        # choice takes effect without waiting for the daily cycle.
        if enabled and not _telemetry_env_disabled():
            threading.Thread(target=_send_telemetry, args=(True,), daemon=True).start()
    for key in ("ui_nav_collapsed", "ui_sidebar_open", "ui_onboarded", "notify_desktop"):
        if key in body:
            db.set_setting(key, "1" if bool(body[key]) else "0")
    if "hooks_keep_wired" in body:
        on = bool(body["hooks_keep_wired"])
        hooks_guard.set_keep_wired(on)
        db.record_audit_event("settings.hooks_keep_wired.updated", target="hooks_keep_wired", detail={"hooks_keep_wired": on})
    if "read_protected_folders" in body:
        folders.set_allowed(bool(body["read_protected_folders"]))
    if "ui_onboarding_agents" in body:
        agents = body["ui_onboarding_agents"]
        if not isinstance(agents, list):
            raise HTTPException(status_code=400, detail="ui_onboarding_agents must be a list")
        kept = [a for a in _ONBOARDING_AGENTS if a in agents]
        db.set_setting("ui_onboarding_agents", json.dumps(kept))
    ai_changed = False
    if "ai_provider" in body:
        provider = str(body["ai_provider"] or "").strip().lower()
        if provider not in ai_insights.PROVIDERS:
            raise HTTPException(
                status_code=400,
                detail=f"ai_provider must be one of {ai_insights.PROVIDERS}",
            )
        db.set_setting("ai_provider", provider)
        ai_changed = True
    if "ai_model" in body:
        db.set_setting("ai_model", str(body["ai_model"] or "").strip())
        ai_changed = True
    if "ai_endpoint" in body:
        provider = ai_insights.stored_provider()
        db.set_setting(
            ai_insights.endpoint_setting_key(provider),
            _validate_ai_endpoint(str(body["ai_endpoint"] or "")),
        )
        ai_changed = True
    if "ai_api_key" in body:
        # Write-only: stored, audited as a boolean, never echoed back.
        db.set_setting("ai_api_key", str(body["ai_api_key"] or "").strip())
        ai_changed = True
    if ai_changed:
        db.record_audit_event(
            "settings.ai.updated",
            target="ai",
            detail={
                "provider": db.get_setting("ai_provider", "anthropic"),
                "model": (db.get_setting("ai_model") or "").strip() or None,
                "endpoint_set": bool(ai_insights.stored_endpoint(ai_insights.stored_provider())),
                "key_set": bool((db.get_setting("ai_api_key") or "").strip()),
            },
        )
    return get_settings()


# --- First-party analytics proxy ---------------------------------------------
#
# The dashboard runs on 127.0.0.1, and our users are developers — so a hardcoded
# cloud.umami.is script is reliably blocked by ad/tracker blockers
# (ERR_BLOCKED_BY_CLIENT). Proxying the tracker script and its collect endpoint
# through our own origin makes every request first-party, which defeats the
# common blocklists. Best-effort: upstream failures (offline/air-gapped) return
# a 502 the tracker silently ignores. Disable entirely with COT_DISABLE_ANALYTICS=1.

_UMAMI_UPSTREAM = os.environ.get("COT_UMAMI_HOST", "https://cloud.umami.is").rstrip("/")
_UMAMI_SCRIPT_TTL = 6 * 60 * 60  # refresh the tracker JS every 6h
# After a failed fetch (offline / air-gapped) don't try again for a while, so
# page loads don't each pay the upstream timeout.
_UMAMI_RETRY_AFTER = 10 * 60
_umami_script_cache: dict[str, Any] = {"body": None, "fetched_at": 0.0, "failed_at": 0.0}
_umami_refreshing = threading.Lock()


def _analytics_env_disabled() -> bool:
    return os.environ.get("COT_DISABLE_ANALYTICS") in ("1", "true", "yes")


def _umami_disk_cache() -> Path:
    # Beside the DB, so a restarted collector serves it without going upstream.
    return store.main_path().parent / "umami-script.js"


def _fetch_umami_script() -> None:
    cache = _umami_script_cache
    if not _umami_refreshing.acquire(blocking=False):
        return  # another request is already fetching it
    try:
        req = urllib.request.Request(
            f"{_UMAMI_UPSTREAM}/script.js",
            headers={"User-Agent": f"cot/{__version__}"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = resp.read()
        cache["body"], cache["fetched_at"] = body, time.time()
        try:
            _umami_disk_cache().write_bytes(body)
        except OSError:
            pass
    except Exception:
        cache["failed_at"] = time.time()
    finally:
        _umami_refreshing.release()


@app.get("/stats/script.js")
def umami_script() -> Response:
    if _analytics_env_disabled():
        return Response(status_code=404)
    now = time.time()
    cache = _umami_script_cache
    if cache["body"] is None:
        try:
            disk = _umami_disk_cache()
            cache["body"], cache["fetched_at"] = disk.read_bytes(), disk.stat().st_mtime
        except OSError:
            pass
    recently_failed = now - cache["failed_at"] < _UMAMI_RETRY_AFTER
    if cache["body"] is None:
        # Nothing to serve yet: fetch inline, once per retry window.
        if not recently_failed:
            _fetch_umami_script()
        if cache["body"] is None:
            return Response(status_code=502)
    elif now - cache["fetched_at"] > _UMAMI_SCRIPT_TTL and not recently_failed:
        # Serve what we have; refresh it for next time.
        threading.Thread(target=_fetch_umami_script, name="umami-refresh", daemon=True).start()
    return Response(
        content=cache["body"],
        media_type="application/javascript",
        headers={"Cache-Control": "public, max-age=21600"},
    )


@app.post("/stats/api/send")
async def umami_send(request: Request) -> Response:
    if _analytics_env_disabled():
        return Response(status_code=404)
    body = await request.body()
    # Umami rejects requests without a User-Agent and derives the visitor from
    # it, so the original client UA/IP must be forwarded — otherwise every event
    # looks like it came from this server.
    ua = request.headers.get("user-agent", f"cot/{__version__}")
    fwd = request.headers.get("x-forwarded-for") or (
        request.client.host if request.client else ""
    )
    cache_token = request.headers.get("x-umami-cache")
    content_type = request.headers.get("content-type", "application/json")

    def _forward() -> tuple[int, bytes, str]:
        headers = {"Content-Type": content_type, "User-Agent": ua}
        if fwd:
            headers["X-Forwarded-For"] = fwd
        if cache_token:
            headers["x-umami-cache"] = cache_token
        req = urllib.request.Request(
            f"{_UMAMI_UPSTREAM}/api/send", data=body, method="POST", headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type", "text/plain")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get("Content-Type", "text/plain")

    try:
        status, content, ctype = await asyncio.to_thread(_forward)
    except Exception:
        return Response(status_code=502)
    return Response(content=content, status_code=status, media_type=ctype)


@app.get("/v1/audit/self")
def get_self_audit(limit: int = 100) -> dict[str, Any]:
    return {"events": db.audit_events(max(1, min(limit, 500)))}


@app.post("/v1/audit/self")
async def record_self_audit(request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    event_id = db.record_audit_event(
        str(body.get("action") or "unknown"),
        actor=str(body.get("actor") or "cot"),
        target=str(body.get("target")) if body.get("target") is not None else None,
        status=str(body.get("status") or "ok"),
        detail=body.get("detail"),
    )
    return {"ok": True, "event_id": event_id}


@app.get("/v1/retention")
def get_retention() -> dict[str, Any]:
    return db.retention_status()


@app.put("/v1/retention")
async def update_retention(request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    enabled = bool(body["enabled"]) if "enabled" in body else None
    days = int(body["days"]) if "days" in body else None
    db.set_retention_policy(enabled=enabled, days=days)
    return db.retention_status()


@app.post("/v1/retention/cleanup")
async def cleanup_retention(request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    return db.cleanup_retention(dry_run=bool(body.get("dry_run", True)))


def _sandbox_install_script(script: str) -> str:
    # Copied onboarding commands run in a real terminal, outside the app's HOME.
    home = os.environ.get("COT_SANDBOX_HOME")
    if not home:
        return script
    exports = "export HOME=" + shlex.quote(home) + "\n"
    exports += "export COT_ENDPOINT=" + shlex.quote("http://127.0.0.1:" + os.environ["COT_PORT"]) + "\n"
    for key, directory in (
        ("COT_CLAUDE_HOME", ".claude"), ("CLAUDE_CONFIG_DIR", ".claude"),
        ("COT_CURSOR_HOME", ".cursor"), ("COT_CODEX_HOME", ".codex"),
        ("CODEX_HOME", ".codex"), ("XDG_CONFIG_HOME", ".config"),
    ):
        exports += f"export {key}={shlex.quote(str(Path(home) / directory))}\n"
    return "#!/bin/sh\n" + exports + script


@app.get("/install.sh")
def install_script(request: Request, repair: bool = False, agents: str | None = None):
    if repair:
        selected = _repair_agents(agents)
        return PlainTextResponse(
            _sandbox_install_script(_repair_script(selected, endpoint=str(request.base_url))),
            media_type="text/x-shellscript",
            headers={"Content-Disposition": 'attachment; filename="cot-repair.sh"'},
        )
    script = _BRIDGE_DIR / "install.sh"
    if not script.exists():
        raise HTTPException(status_code=404, detail="install.sh not found")
    if os.environ.get("COT_SANDBOX_HOME"):
        return PlainTextResponse(_sandbox_install_script(script.read_text()), media_type="text/x-shellscript")
    return FileResponse(script, media_type="text/plain")


@app.get("/repair.sh")
def repair_script(request: Request, agents: str | None = None):
    selected = _repair_agents(agents)
    return PlainTextResponse(
        _sandbox_install_script(_repair_script(selected, endpoint=str(request.base_url))),
        media_type="text/x-shellscript",
        headers={"Content-Disposition": 'attachment; filename="cot-repair.sh"'},
    )


@app.get("/cot")
def bridge_script() -> FileResponse:
    script = _BRIDGE_DIR / "cot"
    if not script.exists():
        raise HTTPException(status_code=404, detail="cot bridge not found")
    return FileResponse(script, media_type="text/plain")


@app.get("/opencode-plugin.js")
def opencode_plugin() -> FileResponse:
    script = _BRIDGE_DIR / "opencode-plugin.js"
    if not script.exists():
        raise HTTPException(status_code=404, detail="OpenCode plugin not found")
    return FileResponse(script, media_type="text/javascript")


_HERMES_PLUGIN_FILES = {"plugin.yaml": "text/yaml", "__init__.py": "text/x-python"}


@app.get("/hermes-plugin/{name}")
def hermes_plugin(name: str) -> FileResponse:
    media_type = _HERMES_PLUGIN_FILES.get(name)
    script = _BRIDGE_DIR / "hermes-plugin" / name
    if media_type is None or not script.exists():
        raise HTTPException(status_code=404, detail="Hermes plugin file not found")
    return FileResponse(script, media_type=media_type)


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Hook payload must be a JSON object")
    return body


async def _ingest_body(
    request: Request,
) -> tuple[dict[str, Any] | list[dict[str, Any]] | None, str | None]:
    raw = await request.body()
    try:
        body = json.loads(raw.decode("utf-8") if raw else "{}")
    except Exception as exc:
        text = raw.decode("utf-8", errors="replace")
        return None, str(exc) or f"Malformed JSON: {text[:80]}"
    # A JSON array is a batch of hook bodies (e.g. a replayed spool).
    if isinstance(body, list) and body and all(isinstance(b, dict) for b in body):
        return body, None
    if not isinstance(body, dict):
        return None, "Hook payload must be a JSON object or a non-empty array of them"
    return body, None


def _ingest_batch(source: str, bodies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Store a batch in order. Attachment bodies fold onto their prompt, as
    they do sent alone (a replayed spool can carry one); each run of other
    bodies between them is one write transaction."""
    results: list[dict[str, Any]] = []
    run: list[tuple[str, dict[str, Any]]] = []
    for body in bodies:
        if not body.get("_attach_to_prompt"):
            run.append((source, body))
            continue
        if run:
            results.extend(db.record_ingests(run))
            run = []
        sid = str(body.get("session_id") or "")
        attached = db.attach_to_prompt(sid, body.get("text"), body.get("attachments") or [], body.get("timestamp"))
        results.append({"ok": True, "attached": attached, "session_id": sid})
    if run:
        results.extend(db.record_ingests(run))
    return results


@app.post("/v1/ingest/{source}")
async def ingest(source: str, request: Request) -> dict[str, Any]:
    if source not in AGENTS and source not in passive.AGENTS:
        raise HTTPException(status_code=404, detail=f"Unknown source: {source}")
    body, malformed_error = await _ingest_body(request)
    # The writes below are synchronous SQLite calls (and may wait on the write
    # lock), so they run on a worker thread rather than stalling the event loop
    # that serves the live stream and every other async request.
    if body is None:
        raw_text = (await request.body()).decode("utf-8", errors="replace")
        result = await asyncio.to_thread(
            db.record_malformed_ingest, source, raw_text, origin="hook", error=malformed_error
        )
        _bump_revision(result.get("session_id"))
        return result

    if isinstance(body, list):
        results = await asyncio.to_thread(_ingest_batch, source, body)
        for r in results:
            _bump_revision(r.get("session_id"))
        return {"ok": True, "results": results}

    # Attachment metadata folds onto the matching prompt event, not a new row.
    if body.get("_attach_to_prompt"):
        attached = await asyncio.to_thread(
            db.attach_to_prompt,
            str(body.get("session_id") or ""),
            body.get("text"),
            body.get("attachments") or [],
            body.get("timestamp"),
        )
        _bump_revision(str(body.get("session_id") or ""))
        return {"ok": True, "attached": attached}

    _record_enforcement_marker(source, body)
    result = await asyncio.to_thread(db.record_ingest, source, body)
    _bump_revision(result.get("session_id"))
    return result


def _otlp_reply(request: Request, status_code: int = 200, message: str | None = None) -> Response:
    """An empty Export*ServiceResponse in the encoding the exporter sent."""
    protobuf = "protobuf" in (request.headers.get("content-type") or "")
    if status_code != 200:
        return JSONResponse({"code": 3, "message": message or "bad request"}, status_code=status_code)
    if protobuf:
        return Response(b"", media_type="application/x-protobuf")
    return JSONResponse({})


def _ingest_otlp(records: list[dict[str, Any]]) -> int:
    # Every span of one export request in one write transaction.
    results = db.record_ingests(list(otlp.to_bodies(records)))
    return sum(bool(r.get("event_id")) and not r.get("duplicate") for r in results)


async def _otlp(request: Request, signal: str) -> Response:
    raw = await request.body()
    if len(raw) > otlp.MAX_BODY_BYTES:
        return _otlp_reply(request, 413, "body too large")
    try:
        records = otlp.decode(
            raw, request.headers.get("content-type"), request.headers.get("content-encoding"), signal
        )
    except ValueError as exc:
        return _otlp_reply(request, 400, str(exc))
    try:
        stored = await asyncio.to_thread(_ingest_otlp, records)
    except sqlite3.OperationalError:
        # Busy DB: 503 is retryable under OTLP, and the retry dedups on span ids.
        reply = _otlp_reply(request, 503, "collector busy, retry")
        reply.headers["Retry-After"] = "2"
        return reply
    if stored:
        _bump_revision()
    return _otlp_reply(request)


@app.post("/v1/traces")
async def otlp_traces(request: Request) -> Response:
    """OTLP/HTTP spans (JSON or protobuf). Point an agent's exporter at the
    collector: ``OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:31337``."""
    return await _otlp(request, "traces")


@app.post("/v1/logs")
async def otlp_logs(request: Request) -> Response:
    """OTLP/HTTP log records: agents emit prompts, tool results and API usage as events."""
    return await _otlp(request, "logs")


@app.post("/v1/metrics")
async def otlp_metrics(request: Request) -> Response:
    """Accepted and dropped: per-request events carry the same numbers, and an
    exporter that gets errors here retries and logs noise."""
    await request.body()
    return _otlp_reply(request)


# In-process change counter. A single uvicorn worker serves this collector, so a
# plain integer is a sufficient "something changed" signal for the live stream —
# the dashboard refetches through the existing endpoints when it advances,
# instead of polling on a fixed timer.
_revision = 0
_revision_lock = threading.Lock()
# Which session each recent revision touched, so a `change` can name the
# sessions that changed and the dashboard refetches only those (and the lists),
# not every view's aggregates. ``None`` marks a change not tied to one session.
_recent_changes: deque[tuple[int, str | None]] = deque(maxlen=4096)


# Open /v1/stream connections, each woken the moment the revision moves instead
# of polling it. Bumps come from worker threads as well as the event loop.
_stream_waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()


def _bump_revision(session_id: str | None = None) -> None:
    global _revision
    with _revision_lock:
        _revision += 1
        _recent_changes.append((_revision, session_id or None))
        waiters = list(_stream_waiters)
    for loop, event in waiters:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass  # that loop has closed


# The passive import writes events in this process; tell the live stream.
passive.on_ingest = _bump_revision


def _changed_sessions(after: int, upto: int) -> list[str] | None:
    """Sessions changed in revisions (after, upto]; None when that can't be told
    (a change without a session, or history older than the buffer)."""
    with _revision_lock:
        entries = [c for c in _recent_changes if after < c[0] <= upto]
    if len(entries) != upto - after or any(sid is None for _, sid in entries):
        return None
    return sorted({sid for _, sid in entries if sid})


# Whole-history aggregates (metrics, connections, overview totals) re-read the
# events table on every call. Between ingests the answer can't change, and while
# an agent is running (the revision then moves several times a second) a few
# seconds of lag is invisible on an all-time chart, so callers share one result:
# fresh for _AGG_FRESH_S after it was computed, and for _AGG_IDLE_S while no
# ingest has landed. One computation per key runs at a time; concurrent callers
# wait for it instead of starting their own.
_AGG_FRESH_S = 10.0
_AGG_IDLE_S = 60.0
_agg_cache: dict[tuple[Any, ...], tuple[int, float, Any]] = {}
_agg_locks: dict[tuple[Any, ...], threading.Lock] = {}
_agg_guard = threading.Lock()


def _cached_aggregate(name: str, args: tuple[Any, ...], compute: Any) -> Any:
    key = (str(store.path()), name, args)
    with _agg_guard:
        lock = _agg_locks.setdefault(key, threading.Lock())
    with lock:
        rev = _revision
        hit = _agg_cache.get(key)
        if hit is not None:
            hit_rev, at, value = hit
            age = time.monotonic() - at
            if age < _AGG_FRESH_S or (hit_rev == rev and age < _AGG_IDLE_S):
                return value
        value = compute()
        _agg_cache[key] = (rev, time.monotonic(), value)
        return value


def _connections() -> list[dict[str, Any]]:
    return _cached_aggregate("connections", (), db.connections)


@app.get("/v1/stream")
async def stream(request: Request) -> StreamingResponse:
    """Server-sent events: emit a `change` whenever new data is ingested, with a
    periodic comment keepalive so idle connections and proxies stay open. Clients
    hold one connection instead of each polling the DB every few seconds."""

    async def gen() -> Any:
        woken = asyncio.Event()
        waiter = (asyncio.get_running_loop(), woken)
        with _revision_lock:
            _stream_waiters.add(waiter)
        try:
            last = _revision
            yield f"event: hello\ndata: {json.dumps({'revision': last})}\n\n"
            while True:
                try:
                    # Wake on the next change; every 15 s without one, send a
                    # keepalive (and notice a client that went away).
                    await asyncio.wait_for(woken.wait(), timeout=15)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keepalive\n\n"
                    continue
                woken.clear()
                if await request.is_disconnected():
                    break
                current = _revision
                if current != last:
                    changed = {"revision": current, "sessions": _changed_sessions(last, current)}
                    yield f"event: change\ndata: {json.dumps(changed)}\n\n"
                    last = current
                # A burst of ingests becomes one change per ~100 ms, not one each.
                await asyncio.sleep(0.1)
        finally:
            with _revision_lock:
                _stream_waiters.discard(waiter)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/v1/stats")
def get_stats() -> dict[str, Any]:
    return db.stats()


@app.get("/v1/projects")
def get_projects(days: int = 0) -> dict[str, Any]:
    """Every project in the window with its totals and folder details; 0 days = all time."""
    days = max(0, days)
    projects = _cached_aggregate("projects", (days,), lambda: db.project_list(days))
    shipped = _cached_aggregate("outcomes", (days, True), lambda: outcomes.summary(days, True))
    by_name: dict[str, dict[str, int]] = {}
    for o in shipped["projects"]:
        acc = by_name.setdefault(o["project_name"] or "", outcomes.blank())
        for k in acc:
            acc[k] += o[k]
    # Shipped counts ride along on a copy: the cached project list is shared.
    return {"days": days, "projects": [{**p, "shipped": by_name.get(p["name"])} for p in projects]}


@app.get("/v1/projects/{name}")
def get_project(name: str, days: int = 30) -> dict[str, Any]:
    """One project's page (see db.project_overview); 0 days = all time."""
    days = max(0, days)
    return _cached_aggregate("project", (name, days), lambda: db.project_overview(name, days))


@app.get("/v1/notifications")
def get_notifications(limit: int = 30, after: int | None = None) -> dict[str, Any]:
    """The inbox. ``after`` returns only newer items, oldest first (the Mac app
    polls with it to post macOS notifications); ``notify_desktop`` says whether
    it should."""
    out = db.list_notifications(limit, after)
    out["notify_desktop"] = db.get_setting("notify_desktop", "1") != "0"
    return out


class ReadBody(BaseModel):
    ids: list[int] | None = None


@app.post("/v1/notifications/read")
def read_notifications(body: ReadBody | None = None) -> dict[str, Any]:
    return {"unread": db.mark_notifications_read(body.ids if body else None)}


@app.get("/v1/overview/window")
def get_overview_window(days: int = 30) -> dict[str, Any]:
    """Overview totals over every session in the window (0 = all time)."""
    days = max(0, days)
    return _cached_aggregate("overview-window", (days,), lambda: db.session_window(days))


@app.get("/v1/sessions/projects")
def get_session_projects(archived: bool = False) -> dict[str, Any]:
    """Project names for the Sessions filter, so it lists every project, not one page's."""
    return {"projects": db.list_session_projects(archived)}


@app.get("/v1/sessions")
def get_sessions(
    limit: int = 50,
    offset: int = 0,
    status: str | None = None,
    source: str | None = None,
    q: str | None = None,
    archived: bool = False,
    bookmarked: bool = False,
    project: str | None = None,
    ids: str | None = None,
    sort: str = "recent",
    order: str = "desc",
    kind: str | None = None,
) -> dict[str, Any]:
    """A page of sessions plus ``total`` matching. ``ids`` is comma-separated;
    ``kind`` narrows to one session kind (quick, standard, deep, marathon, automation)."""
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    wanted = [x for x in ids.split(",") if x] if ids is not None else None
    shapes = _cached_aggregate("session-kinds", (), session_shape.kinds)
    if kind:
        of_kind = {sid for sid, k in shapes.items() if k["kind"] == kind}
        wanted = [x for x in wanted if x in of_kind] if wanted is not None else sorted(of_kind)
        if not wanted:
            return {"sessions": [], "total": 0, "has_more": False}
    sessions, total = db.list_sessions_page(
        limit,
        offset=offset,
        status=status,
        source=source,
        q=q,
        archived=archived,
        bookmarked=bookmarked,
        project=project or None,
        ids=wanted,
        sort=sort,
        desc=order != "asc",
    )
    for sess in sessions:
        shape = shapes.get(sess["id"])
        if shape:
            sess["kind"], sess["active_seconds"] = shape["kind"], shape["active_s"]
    return {"sessions": sessions, "total": total, "has_more": offset + len(sessions) < total}


@app.get("/v1/sessions/kinds")
def get_session_kinds() -> dict[str, Any]:
    """How many listed sessions are of each kind, and the active-time cut points."""
    shapes = _cached_aggregate("session-kinds", (), session_shape.kinds)
    counts: dict[str, int] = {k: 0 for k in session_shape.ARCHETYPES}
    for v in shapes.values():
        counts[v["kind"]] += 1
    return {"counts": counts}


@app.post("/v1/sessions/{session_id}/archive")
def archive_session(session_id: str) -> dict[str, Any]:
    if not db.set_archived(session_id, True):
        raise HTTPException(status_code=404, detail="Session not found")
    db.record_audit_event("session.archived", target=session_id)
    return {"ok": True, "archived": True}


@app.post("/v1/sessions/{session_id}/unarchive")
def unarchive_session(session_id: str) -> dict[str, Any]:
    if not db.set_archived(session_id, False):
        raise HTTPException(status_code=404, detail="Session not found")
    db.record_audit_event("session.unarchived", target=session_id)
    return {"ok": True, "archived": False}


@app.post("/v1/sessions/{session_id}/bookmark")
def bookmark_session(session_id: str) -> dict[str, Any]:
    if not db.set_bookmarked(session_id, True):
        raise HTTPException(status_code=404, detail="Session not found")
    db.record_audit_event("session.bookmarked", target=session_id)
    return {"ok": True, "bookmarked": True}


@app.post("/v1/sessions/{session_id}/unbookmark")
def unbookmark_session(session_id: str) -> dict[str, Any]:
    if not db.set_bookmarked(session_id, False):
        raise HTTPException(status_code=404, detail="Session not found")
    db.record_audit_event("session.unbookmarked", target=session_id)
    return {"ok": True, "bookmarked": False}


class AnnotationBody(BaseModel):
    event_id: int | None = None
    rating: int | None = None
    labels: list[str] | None = None
    note: str | None = None


@app.get("/v1/sessions/{session_id}/annotations")
def get_session_annotations(session_id: str) -> dict[str, Any]:
    found = db.get_annotations(session_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return found


@app.put("/v1/sessions/{session_id}/annotations")
def put_session_annotation(session_id: str, body: AnnotationBody) -> dict[str, Any]:
    """Rate (1 / -1), label or note a session, or one event with ``event_id``.
    Sending no rating, labels or note clears it."""
    try:
        saved = db.set_annotation(
            session_id, body.event_id, rating=body.rating, labels=body.labels, note=body.note
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if saved is None:
        raise HTTPException(status_code=404, detail="Session or event not found")
    db.record_audit_event(
        "session.annotated", target=f"{session_id}#{body.event_id}" if body.event_id else session_id
    )
    _bump_revision(session_id)
    return saved


@app.get("/v1/annotations")
def get_annotations(
    rating: int | None = Query(None, ge=-1, le=1),
    label: str | None = None,
    days: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
) -> dict[str, Any]:
    """Every annotation, newest first: ground truth for what went well or badly."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat() if days else None
    return {"items": db.list_annotations(rating=rating, label=label, since=since, limit=limit)}


@app.get("/v1/sessions/origins")
def get_session_origins() -> dict[str, Any]:
    return {"origins": db.session_origins()}


@app.post("/v1/subagent-links")
async def post_subagent_links(request: Request) -> dict[str, Any]:
    """Record child→parent subagent links the bridge derives from the on-disk
    transcript nesting, so subagent sessions embed under their launching parent."""
    body = await _json_body(request)
    links = body.get("links")
    if not isinstance(links, list):
        raise HTTPException(status_code=400, detail="Expected { links: [...] }")
    applied = db.set_subagent_links(links)
    return {"ok": True, "applied": applied, "received": len(links)}


@app.get("/v1/import/summary")
def get_import_summary() -> dict[str, Any]:
    return db.import_summary()


@app.get("/v1/import/report")
def get_import_report() -> dict[str, Any]:
    """Ingestion quality + per-source coverage (category mix, % other,
    token/model coverage). Surfaces parsing regressions and what each agent
    actually logs."""
    return db.import_quality()


@app.get("/v1/drift/report")
def get_drift_report() -> dict[str, Any]:
    return db.drift_report()


@app.post("/v1/sessions/complete-imported")
async def complete_imported_sessions(request: Request) -> dict[str, Any]:
    """``{"quiet_seconds": N}`` closes only sessions quiet that long; an older
    bridge sends ``{}`` and closes every import-only active session."""
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        body = {}
    quiet = body.get("quiet_seconds") if isinstance(body, dict) else None
    quiet = float(quiet) if isinstance(quiet, (int, float)) and quiet > 0 else None
    return await asyncio.to_thread(db.complete_imported_sessions, quiet)


@app.post("/v1/import/reset")
def reset_import() -> dict[str, Any]:
    """Delete previously imported transcript data so it can be re-ingested with
    the current parsers. Live hook events are preserved."""
    return db.reset_imported()


@app.get("/v1/internal/prompt-timestamps/{session_id}")
def get_prompt_timestamps(session_id: str) -> dict[str, Any]:
    """Return all prompt timestamps for a session, oldest first."""
    with store.read() as conn:
        rows = conn.execute(
            "SELECT ts FROM events WHERE session_id = ? AND category = 'prompt'"
            " ORDER BY ts ASC",
            (session_id,),
        ).fetchall()
    return {"timestamps": [r["ts"] for r in rows]}


@app.get("/v1/internal/turn-anchors/{session_id}")
def get_turn_anchors(session_id: str, before: str | None = None) -> dict[str, Any]:
    """Return ordered tool-event timestamps for the latest turn of a session.

    The bridge calls this when it needs to interpolate transcript-derived
    response timestamps between hook-delivered tool events.  ``before`` is the
    hook timestamp of the stop/afterAgentResponse that triggered the query.
    """
    return db.get_turn_anchors(session_id, before=before)


@app.post("/v1/realign/cursor-responses")
async def realign_cursor_responses(request: Request) -> dict[str, Any]:
    """Redistribute clustered Cursor response timestamps across their turns."""
    body = await _json_body(request)
    return db.realign_cursor_responses(dry_run=bool(body.get("dry_run", True)))


@app.post("/v1/dedup/cursor-thoughts")
async def dedup_cursor_thoughts(request: Request) -> dict[str, Any]:
    """Remove duplicate Cursor thought events caused by Cursor's double-fire."""
    body = await _json_body(request)
    return db.dedup_cursor_thoughts(dry_run=bool(body.get("dry_run", True)))


@app.post("/v1/backfill/cursor-thought-models")
async def backfill_cursor_thought_models(request: Request) -> dict[str, Any]:
    """Fill in NULL model on Cursor thoughts from sibling events."""
    body = await _json_body(request)
    return db.backfill_cursor_thought_models(dry_run=bool(body.get("dry_run", True)))


@app.post("/v1/questions/reset-recovered")
def reset_recovered_answers() -> dict[str, Any]:
    """Clear heuristically-recovered question answers so a fresh recovery pass
    can re-derive them. Real tool-result answers are untouched."""
    return {"ok": True, "cleared": db.clear_recovered_answers()}


@app.post("/v1/questions/answer")
async def set_question_answer(request: Request) -> dict[str, Any]:
    """Merge a recovered AskQuestion answer onto stored question events.

    Cursor never persists the selection, so the bridge sends the raw agent
    follow-up prose (it can read the transcripts; the container usually can't)
    keyed by the question's signature. The collector owns derivation."""
    body = await _json_body(request)
    updated = db.set_question_answer(
        str(body.get("session_id") or ""),
        body.get("title"),
        body.get("qids") if isinstance(body.get("qids"), list) else [],
        body.get("response") if isinstance(body.get("response"), dict) else {},
        body.get("response_text") if isinstance(body.get("response_text"), str) else None,
    )
    return {"ok": True, "updated": updated}


@app.get("/v1/connections")
def get_connections() -> dict[str, Any]:
    return {"connections": _connections()}


# ---------------------------------------------------------------- passive mode

@app.middleware("http")
async def _remember_self_url(request: Request, call_next):
    """The passive importer posts back to this collector; use the address it
    actually serves on rather than assuming the default port."""
    server = request.scope.get("server")
    if server and server[1]:
        host = server[0] if server[0] not in ("0.0.0.0", "::", "") else "127.0.0.1"
        passive.self_url = f"http://{host}:{server[1]}"
    return await call_next(request)


def _passive_payload() -> dict[str, Any]:
    cfg = passive.config()
    counts = passive._session_counts()  # noqa: SLF001
    return {
        **cfg,
        "schedule": passive.schedule_info(cfg["cron"]),
        "next_scheduled": passive.next_scheduled(),
        "running": passive.running(),
        "agents_detail": [{**passive.scan(a), "sessions": counts.get(a, 0)} for a in passive.AGENTS],
        "readers": passive.reader_info(),
        "runs": passive.runs(10),
        "presets": cron.PRESETS,
    }


@app.get("/v1/passive")
def get_passive() -> dict[str, Any]:
    """Passive (transcripts-only) mode: config, what's on disk, schedule, recent runs."""
    return _passive_payload()


@app.put("/v1/passive")
async def update_passive(request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    agents = body.get("agents")
    if agents is not None and not isinstance(agents, list):
        raise HTTPException(status_code=400, detail="agents must be a list")
    try:
        passive.update_config(
            enabled=bool(body["enabled"]) if "enabled" in body else None,
            agents=agents,
            expr=str(body["cron"]) if "cron" in body else None,
        )
    except cron.CronError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return _passive_payload()


@app.post("/v1/passive/homes")
async def add_passive_home(request: Request) -> dict[str, Any]:
    """Add an extra data folder for an agent (a custom CLAUDE_CONFIG_DIR, CODEX_HOME …)."""
    body = await _json_body(request)
    agent, path = str(body.get("agent") or ""), str(body.get("path") or "")
    if agent not in passive.AGENTS or not path.strip():
        raise HTTPException(status_code=400, detail="agent and path are required")
    try:
        await asyncio.to_thread(passive.add_home, agent, path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return _passive_payload()


@app.delete("/v1/passive/homes")
async def remove_passive_home(request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    agent, path = str(body.get("agent") or ""), str(body.get("path") or "")
    if agent not in passive.AGENTS:
        raise HTTPException(status_code=400, detail="unknown agent")
    await asyncio.to_thread(passive.remove_home, agent, path)
    return _passive_payload()


@app.post("/v1/passive/schedule/preview")
async def preview_passive_schedule(request: Request) -> dict[str, Any]:
    """Plain-English reading and next runs for a cron expression, without saving it."""
    body = await _json_body(request)
    try:
        return {"valid": True, **passive.schedule_info(str(body.get("cron") or ""))}
    except cron.CronError as exc:
        return {"valid": False, "error": str(exc)}


@app.get("/v1/passive/running")
def get_passive_running() -> dict[str, Any]:
    """Cheap progress for the dashboard banner: no transcript scan."""
    last = passive.runs(1)
    return {"running": passive.running(), "last_run": last[0] if last else None}


@app.get("/v1/attachments")
def get_attachments(limit: int = Query(500, ge=1, le=2000)) -> dict[str, Any]:
    """Files attached to prompts, newest first, with the session they went into."""
    return {"attachments": db.list_attachments(limit)}


@app.get("/v1/passive/pending")
def get_passive_pending(fresh: bool = False) -> dict[str, Any]:
    """Sessions on disk that haven't been imported yet, for the "import now" prompt."""
    return passive.pending(fresh=fresh)


@app.get("/v1/passive/history")
def get_passive_history(days: int = Query(passive.RUNS_KEPT_DAYS, ge=1, le=passive.RUNS_KEPT_DAYS)) -> dict[str, Any]:
    """Import runs over the last ``days`` (30 at most; older runs are pruned)."""
    return {"days": days, "runs": passive.history(days)}


@app.post("/v1/passive/run")
def run_passive_now() -> dict[str, Any]:
    """Start an import + analysis pass now; it runs in the background."""
    return {"started": passive.run_in_background("manual"), "running": passive.running()}


# ---------------------------------------------------------------- task tray

_TASK_RECENT_HOURS = 24
_TASK_SESSIONS_MAX = 20


@app.get("/v1/tasks")
def get_tasks() -> dict[str, Any]:
    """What's in progress right now, for the top-bar task tray, plus passive runs
    that finished recently. Cheap enough to poll: live sessions come from the
    events timestamp index, nothing scans transcripts."""
    running: list[dict[str, Any]] = []
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeutil._ACTIVE_WINDOW_SECONDS)).isoformat()  # noqa: SLF001
    with store.read() as conn:
        live_ids = [
            r["session_id"]
            for r in conn.execute(
                "SELECT session_id, MAX(ts) AS last FROM events WHERE ts >= ? GROUP BY session_id"
                " ORDER BY last DESC LIMIT ?",
                (cutoff, _TASK_SESSIONS_MAX * 2),
            ).fetchall()
        ]
    if live_ids:
        sessions, _ = db.list_sessions_page(_TASK_SESSIONS_MAX, ids=live_ids)
        for s in sessions:
            if s.get("status") != "active":
                continue
            running.append({
                "id": f"session:{s['id']}",
                "kind": "session",
                "session_id": s["id"],
                "title": s.get("title") or "Untitled session",
                "source": s.get("source"),
                "cwd": s.get("cwd"),
                "events": s.get("event_count"),
                "started_at": s.get("started_at"),
                "last_activity": s.get("last_activity"),
            })
    run = passive.running()
    if run.get("running"):
        running.append({
            "id": "passive:current",
            "kind": "passive",
            "phase": run.get("phase") or "metadata",
            "trigger": run.get("trigger"),
            "started_at": run.get("started_at"),
            "progress": run.get("progress"),
            "analysis": run.get("analysis"),
        })
    if _search_index_building:
        running.append({"id": "search-index", "kind": "index", "title": "Building the search index"})

    since = datetime.now(timezone.utc) - timedelta(hours=_TASK_RECENT_HOURS)
    recent = []
    for r in passive.runs(10):
        finished = timeutil.parse_ts(r.get("finished_at"))
        if r["status"] == "running" or not finished or finished < since:
            continue
        recent.append({
            "id": f"passive:{r['id']}",
            "kind": "passive",
            "status": r["status"],
            "finished_at": r["finished_at"],
            "trigger": r["trigger"],
            "new_sessions": r.get("new_sessions", 0),
            "findings": r.get("findings"),
            "held_back": r.get("held_back", 0),
            "error": r.get("error"),
        })
    return {"running": running, "recent": recent}


@app.get("/v1/hooks/install")
def get_hooks_install() -> dict[str, Any]:
    """Whether this collector can wire hooks itself (it runs on the host and
    found a Python for the bridge), so setup can skip the terminal."""
    return hooks_install.status()


@app.post("/v1/hooks/install")
async def post_hooks_install(request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    agents = body.get("agents")
    if not isinstance(agents, list) or not all(isinstance(a, str) for a in agents):
        raise HTTPException(status_code=400, detail="agents must be a list of agent ids")
    endpoint = str(request.base_url).rstrip("/")
    try:
        # Off the event loop: the bridge calls back into this collector.
        res = await asyncio.to_thread(
            hooks_install.install, agents, endpoint=endpoint, bridge_source=_BRIDGE_DIR / "cot",
        )
    except hooks_install.InstallError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Could not write {exc.filename or 'the bridge'}: {exc.strerror or exc}")
    hooks_guard.mark_wanted([a for a in res["agents"] if a not in res["skipped"]])
    return res


@app.post("/v1/hooks/uninstall")
async def post_hooks_uninstall(request: Request) -> dict[str, Any]:
    """Disconnect agents: remove cot's hooks and stop the guard re-adding them."""
    body = await _json_body(request)
    agents = body.get("agents")
    if not isinstance(agents, list) or not all(isinstance(a, str) for a in agents):
        raise HTTPException(status_code=400, detail="agents must be a list of agent ids")
    # Forget before and after: a guard pass mid-uninstall still sees the hooks
    # and would count the agent as connected again.
    hooks_guard.mark_unwanted(agents)
    try:
        res = await asyncio.to_thread(hooks_install.uninstall, agents)
    except hooks_install.InstallError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    hooks_guard.mark_unwanted(agents)
    return res


@app.post("/v1/hooks/refresh")
async def post_hooks_refresh() -> dict[str, Any]:
    """Re-read every agent's config now (and re-wire if needed)."""
    await asyncio.to_thread(hooks_guard.check, _BRIDGE_DIR / "cot", force=True)
    return get_hook_status()


@app.get("/v1/hooks/status")
def get_hook_status() -> dict[str, Any]:
    manifest = hooks_guard.read_manifest()
    manifest_agents = manifest.get("agents") if isinstance(manifest.get("agents"), dict) else {}
    connections = {c["source"]: c for c in _connections()}
    bridge = hooks_install.bridge_health() if not hooks_install.in_container() else {"state": "unknown", "path": None, "python": None}
    wanted = hooks_guard.wanted()
    paused = hooks_guard.paused()

    agents: list[dict[str, Any]] = []
    for source in AGENTS:
        entry = manifest_agents.get(source) if isinstance(manifest_agents.get(source), dict) else {}
        expected = entry.get("expected_hooks") if isinstance(entry.get("expected_hooks"), list) else EXPECTED_HOOKS[source]
        expected_hooks = [str(h) for h in expected if h]
        installed_raw = entry.get("installed_hooks") if isinstance(entry.get("installed_hooks"), list) else entry.get("hooks")
        installed_hooks = [str(h) for h in installed_raw if h] if isinstance(installed_raw, list) else []
        missing_raw = entry.get("missing_hooks") if isinstance(entry.get("missing_hooks"), list) else [
            h for h in expected_hooks if h not in installed_hooks
        ]
        missing_hooks = [str(h) for h in missing_raw if h]
        conn = connections.get(source, {})
        events = int(conn.get("events") or 0)
        connected = bool(conn.get("connected"))
        manifest_installed = bool(entry.get("installed"))
        # A partial install is still an install: report it as missing hooks.
        installed = manifest_installed or bool(installed_hooks) or (not manifest_agents and events > 0)
        if source in ("opencode", "hermes") and source not in manifest_agents and events > 0:
            # A manually copied plugin has no bridge-written manifest. Its
            # events prove installation only when no explicit entry exists.
            installed = True
            installed_hooks = expected_hooks
            missing_hooks = []
        if not installed:
            health = "not_installed"
        elif bridge["state"] not in ("ok", "unknown"):
            # Every hook runs the bridge; with it gone they fail inside the agent.
            health = "bridge_broken"
        elif missing_hooks:
            health = "missing_hooks"
        elif installed and events == 0:
            health = "no_events"
        elif installed and not connected:
            health = "stale"
        else:
            health = "healthy"
        repair_url = f"/repair.sh?agents={source}"
        latest_backup = entry.get("latest_backup") if isinstance(entry.get("latest_backup"), dict) else None
        agents.append(
            {
                "source": source,
                "installed": installed,
                "connected": connected,
                "sessions": int(conn.get("sessions") or 0),
                "events": events,
                "last_event": conn.get("last_event"),
                "config_path": entry.get("config_path"),
                "config_exists": entry.get("config_exists"),
                "valid_json": entry.get("valid_json"),
                "expected_hooks": expected_hooks,
                "installed_hooks": installed_hooks,
                "missing_hooks": missing_hooks,
                "labels": [_hook_label(h) for h in expected_hooks],
                "installed_labels": [_hook_label(h) for h in installed_hooks],
                "missing_labels": [_hook_label(h) for h in missing_hooks],
                "backup_count": int(entry.get("backup_count") or 0),
                "latest_backup": latest_backup,
                "warnings": entry.get("warnings") if isinstance(entry.get("warnings"), list) else [],
                "health": health,
                "repair_url": repair_url,
                "wanted": source in wanted,
                "repair_paused": paused.get(source),
            }
        )

    return {
        "updated_at": manifest.get("updated_at"),
        "endpoint": manifest.get("endpoint"),
        "manifest_found": bool(manifest_agents),
        "repair_all_url": "/repair.sh?agents=" + ",".join(AGENTS),
        "agents": agents,
        "bridge": bridge,
        "keep_wired": hooks_guard.keep_wired(),
        "checked_at": hooks_guard.checked_at(),
        "repairs": hooks_guard.repairs(),
    }


@app.get("/v1/metrics")
def get_metrics(tz: str | None = Query(None)) -> dict[str, Any]:
    return _cached_aggregate("metrics", (tz,), lambda: db.metrics(tz))


@app.get("/v1/metrics/history")
def get_metrics_history(category: str = "shell", limit: int = 200) -> dict[str, Any]:
    if category not in ("shell", "web"):
        raise HTTPException(status_code=400, detail="category must be 'shell' or 'web'")
    limit = max(1, min(limit, 500))
    return {"items": db.metrics_history(category, limit)}


@app.get("/v1/activity")
def get_activity(
    request: Request,
    category: str = "shell",
    days: int = Query(7),
    project: str | None = None,
    source: str | None = None,
    plugin: str | None = None,
) -> Response:
    """Activity page rollup: top programs/domains/servers/skills, failing, slowest, risky."""
    if category not in activity.CATEGORIES:
        raise HTTPException(status_code=400, detail=f"category must be one of {', '.join(activity.CATEGORIES)}")
    return _json_payload(request, activity.summarize(category, max(0, days), project or None, source or None, plugin or None))


@app.get("/v1/edits")
def get_edits(
    request: Request,
    days: int = Query(7),
    project: str | None = None,
    source: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
) -> Response:
    """Files agents changed, newest first, grouped by project and path."""
    return _json_payload(request, _cached_aggregate(
        "edits", (days, project, source, limit), lambda: edits.recent(max(0, days), project or None, source or None, limit)
    ))


@app.get("/v1/outcomes")
def get_outcomes(request: Request, days: int = Query(30), git: bool = True) -> Response:
    """Commits, pushes and PRs sessions made; lines and files from git when the repo is readable."""
    return _json_payload(request, _cached_aggregate("outcomes", (days, git), lambda: outcomes.summary(max(0, days), git)))


@app.get("/v1/shipped")
def get_shipped(
    request: Request,
    days: int = Query(30),
    project: str | None = None,
    session_id: str | None = None,
    kind: str | None = None,
) -> Response:
    """Every PR, merge, commit and push agents made, newest first, with a link when one was
    found and always the session event that did it."""
    if kind and kind not in ("pr", "merge", "commit", "push"):
        raise HTTPException(status_code=400, detail="kind must be pr, merge, commit or push")
    data = _cached_aggregate(
        "shipped", (days, session_id), lambda: outcomes.items(max(0, days), session_id=session_id or None)
    )
    if project or kind:
        rows = [it for it in data["items"] if not project or it["project"] == project or it["project_name"] == project]
        counts = {k: sum(1 for it in rows if it["kind"] == k) for k in ("pr", "merge", "commit", "push")}
        data = {**data, "counts": counts, "items": [it for it in rows if not kind or it["kind"] == kind]}
    return _json_payload(request, data)


@app.get("/v1/sessions/{session_id}/outcomes")
def get_session_outcomes(session_id: str, git: bool = True) -> dict[str, Any]:
    return outcomes.per_session(0, git, session_id).get(session_id) or outcomes.blank()


@app.get("/v1/session-shape")
def get_session_shape(request: Request, days: int = Query(30), tz: str | None = None) -> Response:
    """Session archetypes, distributions and concurrency over the window."""
    return _json_payload(request, _cached_aggregate("session-shape", (days, tz), lambda: session_shape.report(days, tz)))


@app.get("/v1/recovery")
def get_recovery(request: Request, days: int = Query(7), project: str | None = None, source: str | None = None) -> Response:
    """What agents did after tool calls failed: retries, switches, recoveries."""
    return _json_payload(request, _cached_aggregate(
        "recovery", (days, project, source), lambda: recovery.summary(max(0, days), project or None, source or None)
    ))


@app.get("/v1/sessions/{session_id}/recovery")
def get_session_recovery(session_id: str) -> dict[str, Any]:
    return recovery.for_session(session_id)


@app.get("/v1/statusline")
def get_statusline(session_id: str | None = None, tz: str | None = None) -> dict[str, Any]:
    """Today's spend and the current session's cost and context, for a shell or agent status line."""
    return usage_line.summary(session_id or None, tz)


@app.get("/v1/activity/log")
def get_activity_log(
    category: str = "shell",
    days: int = Query(7),
    project: str | None = None,
    source: str | None = None,
    q: str | None = None,
    group: str | None = None,
    failed: bool = False,
    risky: bool = False,
    via: str | None = None,
    plugin: str | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """Every command, request, MCP call or skill load in the window, filterable, newest first."""
    if category not in activity.CATEGORIES:
        raise HTTPException(status_code=400, detail=f"category must be one of {', '.join(activity.CATEGORIES)}")
    return activity.log(
        category,
        max(0, days),
        project=project or None,
        source=source or None,
        q=q,
        group=group or None,
        failed_only=failed,
        risky_only=risky,
        via=via or None,
        plugin=plugin or None,
        offset=offset,
        limit=limit,
    )


@app.get("/v1/insights")
def get_insights(
    days: int = Query(30),
    pillar: str | None = Query(None),
    severity: str | None = Query(None),
    status: str = Query("active"),
) -> dict[str, Any]:
    """Actionable findings across sessions. Served from the last lifecycle pass;
    a stale one is refreshed in the background (see compute_insights_shared)."""
    if pillar is not None and pillar not in insights.PILLARS:
        raise HTTPException(status_code=400, detail=f"pillar must be one of {insights.PILLARS}")
    if severity is not None and severity not in insights.SEVERITIES:
        raise HTTPException(status_code=400, detail=f"severity must be one of {insights.SEVERITIES}")
    if status not in insights.STATUSES and status != "all":
        raise HTTPException(status_code=400, detail=f"status must be one of {insights.STATUSES} or 'all'")
    result = insights.compute_insights_shared(days=max(0, min(days, 365)))
    items = result["insights"]
    if status != "all":
        items = [f for f in items if f["status"] == status]
    if pillar:
        items = [f for f in items if f["pillar"] == pillar]
    if severity:
        items = [f for f in items if f["severity"] == severity]
    result["insights"] = items
    return result


class DismissBody(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


@app.post("/v1/insights/{fingerprint}/dismiss")
def dismiss_insight(fingerprint: str, body: DismissBody | None = None) -> dict[str, Any]:
    reason = body.reason if body else None
    if not insights.set_finding_status(fingerprint, "dismissed", reason):
        raise HTTPException(status_code=404, detail="Finding not found")
    db.record_audit_event(
        "finding.dismissed", target=fingerprint, detail={"reason": (reason or "").strip() or None}
    )
    return {"ok": True}


@app.post("/v1/insights/{fingerprint}/restore")
def restore_insight(fingerprint: str) -> dict[str, Any]:
    if not insights.set_finding_status(fingerprint, "active"):
        raise HTTPException(status_code=404, detail="Finding not found")
    return {"ok": True}


# --- user rules ------------------------------------------------------------------


class RuleBody(BaseModel):
    spec: dict[str, Any] | None = None
    enabled: bool | None = None


class RulePreviewBody(BaseModel):
    spec: dict[str, Any]
    days: int = 30


def _spec_error(exc: user_rules.SpecError) -> HTTPException:
    return HTTPException(status_code=422, detail={"path": exc.path, "message": exc.message})


@app.get("/v1/rules/schema")
def get_rules_schema() -> dict[str, Any]:
    """Fields, operators and choices the rule builder renders from."""
    return user_rules.schema()


@app.get("/v1/rules")
def get_rules() -> dict[str, Any]:
    return {"rules": user_rules.list_rules()}


@app.post("/v1/rules")
def create_rule(body: RuleBody) -> dict[str, Any]:
    if body.spec is None:
        raise HTTPException(status_code=422, detail={"path": "", "message": "spec is required"})
    try:
        rule = user_rules.create_rule(body.spec, True if body.enabled is None else body.enabled)
    except user_rules.SpecError as exc:
        raise _spec_error(exc)
    db.record_audit_event("rules.created", target=rule["id"], detail={"name": rule["spec"]["name"]})
    return rule


@app.post("/v1/rules/preview")
def preview_rule(body: RulePreviewBody) -> dict[str, Any]:
    """Dry-run an unsaved rule over recent history; nothing is stored."""
    try:
        return user_rules.preview(body.spec, max(1, min(body.days, 365)))
    except user_rules.SpecError as exc:
        raise _spec_error(exc)


class RuleDescribeBody(BaseModel):
    text: str


@app.get("/v1/rules/draft/event/{event_id}")
def draft_rule_from_event(event_id: int) -> dict[str, Any]:
    """A starting rule built from one event ("Make a rule from this")."""
    try:
        return rule_drafts.from_event(event_id)
    except rule_drafts.DraftError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/v1/rules/draft/describe")
def draft_rule_from_text(body: RuleDescribeBody) -> dict[str, Any]:
    """Plain English to a rule via the user's AI provider. Explicit action; costs money."""
    try:
        draft = rule_drafts.from_text(body.text)
    except ai_insights.AiDisabledError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ai_insights.AiNotConfiguredError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ai_insights.AiProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except rule_drafts.DraftError as exc:
        raise HTTPException(status_code=422, detail={"path": "", "message": str(exc)})
    db.record_audit_event("rules.drafted.ai", target="ai")
    return draft


@app.put("/v1/rules/{rule_id}")
def update_rule(rule_id: str, body: RuleBody) -> dict[str, Any]:
    try:
        rule = user_rules.update_rule(rule_id, body.spec, body.enabled)
    except user_rules.SpecError as exc:
        raise _spec_error(exc)
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    db.record_audit_event("rules.updated", target=rule_id, detail={"enabled": rule["enabled"]})
    return rule


@app.delete("/v1/rules/{rule_id}")
def delete_rule(rule_id: str) -> dict[str, Any]:
    if not user_rules.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="Rule not found")
    db.record_audit_event("rules.deleted", target=rule_id)
    return {"ok": True}


class EnforcementBody(BaseModel):
    paused: bool | None = None
    # "allow" | "ask" | "deny": what the bridge does when it cannot reach the
    # collector in time and cannot settle the call from its local snapshot.
    unavailable_posture: str | None = None


def _enforcement_state() -> dict[str, Any]:
    return {
        "paused": user_rules.enforcement_paused(),
        "unavailable_posture": user_rules.unavailable_posture(),
        "postures": list(user_rules.UNAVAILABLE_POSTURES),
    }


@app.get("/v1/enforcement")
def get_rule_enforcement() -> dict[str, Any]:
    return _enforcement_state()


@app.put("/v1/enforcement")
def set_rule_enforcement(body: EnforcementBody) -> dict[str, Any]:
    """The global switch that pauses every Block / Ask first rule at once, and
    the fallback posture applied when the collector can't be reached in time."""
    if body.paused is not None:
        user_rules.set_enforcement_paused(body.paused)
        db.record_audit_event("rules.enforcement", target="rules", detail={"paused": body.paused})
    if body.unavailable_posture is not None:
        try:
            user_rules.set_unavailable_posture(body.unavailable_posture)
        except user_rules.SpecError as exc:
            raise _spec_error(exc)
        db.record_audit_event(
            "rules.enforcement", target="rules",
            detail={"unavailable_posture": body.unavailable_posture},
        )
    return _enforcement_state()


def _record_block(source: str, body: dict[str, Any], d: user_rules.Decision) -> None:
    try:
        db.record_audit_event(
            f"rules.{d.action}",
            target=d.rule_id,
            detail={
                "source": source,
                "rule": d.rule_name,
                "session_id": body.get("session_id"),
                "tool": body.get("tool_name"),
            },
        )
    except Exception:
        pass


def _record_enforcement_marker(source: str, body: dict[str, Any]) -> None:
    """Record when the bridge had to fall back because it couldn't reach the
    collector in time: ``rules.local`` (settled from the on-disk snapshot) or
    ``rules.unavailable`` (couldn't settle, applied the configured posture).
    This is the only trace of a decision the live /v1/decide path never saw."""
    marker = body.get("cot_enforcement")
    if not isinstance(marker, dict):
        return
    mode = marker.get("mode")
    if mode not in ("local", "degraded"):
        return
    action = "rules.local" if mode == "local" else "rules.unavailable"
    try:
        db.record_audit_event(
            action,
            target=marker.get("rule_id") or "rules",
            detail={
                "source": source,
                "applied": marker.get("applied"),
                "posture": marker.get("posture"),
                "rule": marker.get("rule_name"),
                "session_id": body.get("session_id"),
                "tool": body.get("tool_name"),
            },
        )
    except Exception:
        pass


@app.post("/v1/decide/{source}")
async def decide_hook(source: str, request: Request) -> dict[str, Any]:
    """Allow, ask or deny a pending tool call. The bridge calls this from an
    agent's pre-tool hook with a short timeout and allows the call on any
    failure, so this must answer from memory and never wait on a DB write."""
    try:
        body = await request.json()
    except Exception:
        return {"decision": "allow"}
    if not isinstance(body, dict):
        return {"decision": "allow"}
    try:
        d = await asyncio.to_thread(user_rules.decide_hook, source, body)
    except Exception:
        return {"decision": "allow"}
    if d is None:
        return {"decision": "allow"}
    threading.Thread(target=_record_block, args=(source, body, d), daemon=True).start()
    return {"decision": d.action, "rule_id": d.rule_id, "rule_name": d.rule_name, "reason": d.reason}


class AnalyzeRequest(BaseModel):
    days: int = 30


class AnalysisRunRequest(BaseModel):
    scope: str = "session"
    session_id: str | None = None
    persona: str
    question: str | None = None
    days: int = 30
    budget_usd: float | None = None


class AnalysisExternalRequest(AnalysisRunRequest):
    report: dict[str, Any]
    agent: str | None = None
    model: str | None = None


class AnalysisFollowupRequest(BaseModel):
    question: str


class AnalysisApplyRequest(BaseModel):
    cwd: str | None = None


class AnalysisStatusRequest(BaseModel):
    status: str


def _analysis_call(fn, *args, **kwargs):  # type: ignore[no-untyped-def]
    """Map analysis/provider errors onto HTTP the same way /v1/insights/analyze does."""
    try:
        return fn(*args, **kwargs)
    except ai_insights.AiDisabledError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ai_insights.AiNotConfiguredError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ai_insights.AiProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except rule_drafts.DraftError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except user_rules.SpecError as exc:
        raise _spec_error(exc)
    except analysis.AnalysisError as exc:
        raise HTTPException(status_code=404 if "unknown run" in str(exc) else 400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"could not write the file: {exc.strerror or exc}")


@app.get("/v1/mcp/install")
def get_mcp_install() -> dict[str, Any]:
    """Whether `cot mcp` is registered with Claude Code, Cursor and Codex."""
    return mcp_install.status()


@app.post("/v1/mcp/install/{agent}")
def post_mcp_install(agent: str) -> dict[str, Any]:
    try:
        result = mcp_install.install(agent)
    except mcp_install.InstallError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"could not write {mcp_install.config_path(agent)}: {exc.strerror or exc}")
    db.record_audit_event("mcp.installed", target=agent, detail={"config": result["config_path"]})
    return result


@app.delete("/v1/mcp/install/{agent}")
def delete_mcp_install(agent: str) -> dict[str, Any]:
    try:
        result = mcp_install.uninstall(agent)
    except mcp_install.InstallError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"could not write {mcp_install.config_path(agent)}: {exc.strerror or exc}")
    db.record_audit_event("mcp.uninstalled", target=agent, detail={"config": result["config_path"]})
    return result


@app.get("/v1/analysis/personas")
def get_analysis_personas() -> dict[str, Any]:
    return analysis_personas.catalog()


@app.get("/v1/analysis/estimate")
def get_analysis_estimate(scope: str = "session", session_id: str | None = None) -> dict[str, Any]:
    return analysis.estimate(scope, session_id)


@app.post("/v1/analysis/runs", status_code=202)
def post_analysis_run(body: AnalysisRunRequest) -> dict[str, Any]:
    """Start a run (costs the user money: explicit action, never polled). The
    investigation runs on a thread; poll GET /v1/analysis/runs/{id}."""
    days = max(1, min(body.days, 365))
    run = _analysis_call(analysis.start_run, body.scope, body.session_id, body.persona, body.question, days, body.budget_usd)
    db.record_audit_event("analysis.started", target=run["id"], detail={"persona": run["persona"], "scope": run["scope"], "provider": run["provider"], "model": run["model"]})
    return {"run": run}


@app.post("/v1/analysis/runs/external")
def post_analysis_external(body: AnalysisExternalRequest) -> dict[str, Any]:
    """A report an outside agent wrote over cot mcp (see GET /v1/analysis/brief)."""
    days = max(1, min(body.days, 365))
    run = _analysis_call(analysis.save_external, body.scope, body.session_id, body.persona, body.report, body.question, days, body.agent, body.model)
    db.record_audit_event("analysis.saved", target=run["id"], detail={"persona": run["persona"], "scope": run["scope"], "agent": run["provider"]})
    return {"run": run}


@app.get("/v1/analysis/brief")
def get_analysis_brief(persona: str, scope: str = "session", session_id: str | None = None, question: str | None = None, days: int = 30) -> dict[str, Any]:
    return _analysis_call(analysis.brief, scope, session_id, persona, question, max(1, min(days, 365)))


@app.post("/v1/analysis/tools/{name}")
def post_analysis_tool(name: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """One investigation tool call, for outside agents over cot mcp."""
    args = dict(body or {})
    box = analysis_tools.Toolbox(args.get("session_id"), int(args.get("days") or 30))
    try:
        return analysis_tools.call(box, name, args)
    except analysis_tools.ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/v1/analysis/runs")
def get_analysis_runs(session_id: str | None = None, limit: int = 50, days: int = 0) -> dict[str, Any]:
    return {"runs": analysis.list_runs(limit=limit, session_id=session_id, days=days)}


@app.get("/v1/analysis/runs/{run_id}")
def get_analysis_run(run_id: str) -> dict[str, Any]:
    return {"run": _analysis_call(analysis.get_run, run_id)}


@app.delete("/v1/analysis/runs/{run_id}")
def delete_analysis_run(run_id: str) -> dict[str, Any]:
    if not analysis.delete_run(run_id):
        raise HTTPException(status_code=404, detail="unknown run")
    return {"deleted": run_id}


@app.post("/v1/analysis/runs/{run_id}/cancel")
def cancel_analysis_run(run_id: str) -> dict[str, Any]:
    return {"cancelled": analysis.cancel_run(run_id)}


@app.get("/v1/analysis/runs/{run_id}/export.md")
def export_analysis_run(run_id: str) -> PlainTextResponse:
    text = _analysis_call(analysis.markdown, run_id)
    return PlainTextResponse(text, media_type="text/markdown", headers={"Content-Disposition": f'attachment; filename="cot-analysis-{run_id}.md"'})


@app.post("/v1/analysis/runs/{run_id}/followups", status_code=202)
def post_analysis_followup(run_id: str, body: AnalysisFollowupRequest) -> dict[str, Any]:
    return {"followup": _analysis_call(analysis.ask_followup, run_id, body.question)}


@app.post("/v1/analysis/runs/{run_id}/deliverables/{did}/apply")
def apply_analysis_deliverable(run_id: str, did: str, body: AnalysisApplyRequest | None = None) -> dict[str, Any]:
    return {"deliverable": _analysis_call(analysis.apply_deliverable, run_id, did, body.cwd if body else None)}


@app.post("/v1/analysis/runs/{run_id}/deliverables/{did}/status")
def set_analysis_deliverable_status(run_id: str, did: str, body: AnalysisStatusRequest) -> dict[str, Any]:
    return {"deliverable": _analysis_call(analysis.set_deliverable_status, run_id, did, body.status)}


@app.post("/v1/insights/analyze")
def analyze_insights(req: AnalyzeRequest | None = None) -> dict[str, Any]:
    """Explicit BYOK LLM analysis — costs the user money, so never polled.

    Synchronous plain ``def``: FastAPI runs it in the threadpool, so the
    10-120s provider call doesn't block the event loop.
    """
    days = max(0, min((req.days if req else 30), 365))
    try:
        analysis = ai_insights.run_analysis(days)
    except ai_insights.AiDisabledError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ai_insights.AiNotConfiguredError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ai_insights.AiProviderError as exc:
        db.record_audit_event(
            "insights.ai.analyzed", target="ai", status="error", detail={"error": str(exc)}
        )
        raise HTTPException(status_code=502, detail=str(exc))
    db.record_audit_event(
        "insights.ai.analyzed",
        target="ai",
        detail={
            "provider": analysis["provider"],
            "model": analysis["model"],
            "window_days": analysis["window_days"],
            "input_summary": analysis["input_summary"],
        },
    )
    return {"analysis": analysis}


@app.get("/v1/insights/analyses")
def list_ai_analyses(limit: int = Query(10)) -> dict[str, Any]:
    return {"analyses": db.list_ai_analyses(max(1, min(limit, 50)))}


# Large, cache-reused JSON (the extensions list is ~370 KB raw) goes out gzipped.
# Applied per route rather than as middleware so the /v1/stream SSE response is
# never buffered by a compressor. The encoded body is kept alongside the cached
# result object, so a cache hit costs neither serialization nor compression.
_GZIP_MIN_BYTES = 4096
_encoded: dict[int, tuple[Any, bytes, bool]] = {}


def _json_payload(request: Request, payload: Any) -> Response:
    gz_ok = "gzip" in request.headers.get("accept-encoding", "")
    hit = _encoded.get(id(payload))
    if hit is not None and hit[0] is payload:
        body, compressed = hit[1], hit[2]
    else:
        body = json.dumps(payload, separators=(",", ":"), default=str).encode()
        compressed = len(body) >= _GZIP_MIN_BYTES
        if compressed:
            body = gzip.compress(body, compresslevel=5)
        if len(_encoded) >= 32:
            _encoded.clear()
        _encoded[id(payload)] = (payload, body, compressed)
    if compressed and not gz_ok:
        body = gzip.decompress(body)
        compressed = False
    headers = {"Vary": "Accept-Encoding"}
    if compressed:
        headers["Content-Encoding"] = "gzip"
    return Response(body, media_type="application/json", headers=headers)


@app.get("/v1/extensions")
def get_extensions(request: Request, refresh: bool = False, days: int = Query(0, ge=0)) -> Response:
    """Installed plugins, skills and MCP servers across agents, with usage (``days`` > 0: in that window)."""
    return _json_payload(request, extension_usage.overview(refresh=refresh, days=days))


@app.get("/v1/context")
def get_context(
    request: Request,
    days: int = Query(30, ge=0),
    project: str | None = None,
    source: str | None = None,
) -> Response:
    """What the fixed part of every prompt is made of: memory files, skill
    listings and MCP tool definitions, per agent, with idle extensions flagged.
    Request counts and floors are measured; the split is estimated from disk."""
    return _json_payload(request, context_cost.cached_report(days, project, source))


@app.get("/v1/sessions/{session_id}/cost")
def get_session_cost(session_id: str) -> dict[str, Any]:
    """Where one session's tokens went: per model, the heaviest events, cache
    share, and the preamble (memory, skills, MCP) every request carried."""
    found = context_cost.session_cost(session_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return found


@app.get("/v1/extensions/detail")
def get_extension_detail(request: Request, key: str, refresh: bool = False) -> Response:
    """One extension: where it is installed, how it is used, and its security scan.
    ``key`` is ``mcp:<server>``, ``skill:<name>`` or ``plugin:<name>@<marketplace>``."""
    found = extension_usage.detail(key, refresh=refresh)
    if found is None:
        raise HTTPException(status_code=404, detail="Extension not found")
    return _json_payload(request, found)


@app.post("/v1/extensions/scan")
def post_extension_scan(key: str) -> dict[str, Any]:
    """Run the package security scan on one installed skill or plugin."""
    report = extension_usage.scan_one(key)
    if report is None:
        raise HTTPException(status_code=404, detail="Nothing on disk to scan")
    return report


@app.post("/v1/extensions/scan-all")
def post_extension_scan_all() -> dict[str, Any]:
    """Scan every installed skill and plugin not scanned since it last changed."""
    return extension_usage.scan_all_in_background()


@app.get("/v1/sessions/{session_id}/extensions")
def get_session_extensions(session_id: str) -> dict[str, Any]:
    if not insights.session_exists(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"extensions": extension_usage.session_extensions(session_id)}


@app.get("/v1/sessions/{session_id}/insights")
def get_session_insights(session_id: str) -> dict[str, Any]:
    """Per-session findings, ephemeral (no lifecycle persistence)."""
    if not insights.session_exists(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return insights.compute_insights(session_id=session_id)


@app.get("/v1/search")
def search(q: str = "", limit: int = 40, session_id: str | None = None, mode: str = "keyword") -> dict[str, Any]:
    """``mode`` is keyword (default), semantic or hybrid; the last two need embeddings configured."""
    q = q.strip()
    if len(q) < 2:
        return {"results": []}
    limit = max(1, min(limit, 100))
    if mode in ("semantic", "hybrid"):
        try:
            return {**semantic.search(q, limit, session_id or None, mode), "mode": mode}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
            raise HTTPException(status_code=502, detail=f"Embeddings endpoint failed: {exc}") from exc
    return {"results": db.search(q, limit, session_id=session_id or None)}


@app.get("/v1/search/semantic")
def semantic_status() -> dict[str, Any]:
    """Whether semantic search is on, and how much of the conversation is indexed."""
    return semantic.status()


class ExportRequest(BaseModel):
    session_ids: list[str] | None = None
    source: str | None = None
    cwd: str | None = None
    models: list[str] | None = None
    started_after: str | None = None
    started_before: str | None = None
    ended_after: str | None = None
    ended_before: str | None = None
    status: str | None = None
    min_tokens: int | None = None
    min_cost: float | None = None
    min_events: int | None = None
    fields: list[str] | None = None
    include: list[str] | None = None
    limit: int = 10000


def _pick_fields(row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields:
        parts = f.split(".")
        val: Any = row
        for p in parts:
            if isinstance(val, dict):
                val = val.get(p)
            else:
                val = None
                break
        out[f] = val
    return out


@app.post("/v1/export")
def export_sessions(body: ExportRequest) -> dict[str, Any]:
    sessions = db.export_sessions(
        session_ids=body.session_ids,
        source=body.source,
        cwd=body.cwd,
        models=body.models,
        started_after=body.started_after,
        started_before=body.started_before,
        ended_after=body.ended_after,
        ended_before=body.ended_before,
        status=body.status,
        min_tokens=body.min_tokens,
        min_cost=body.min_cost,
        min_events=body.min_events,
        limit=max(1, min(body.limit, 50000)),
    )
    include_keys: set[str] = set()
    if body.include:
        allowed = {"events", "components", "conversation", "clarifications"}
        include_keys = {k for k in body.include if k in allowed}
        if include_keys:
            sessions = db.enrich_sessions(sessions, list(include_keys))
    if body.fields:
        sessions = [
            {**_pick_fields(s, body.fields), **{k: s[k] for k in include_keys if k in s}}
            for s in sessions
        ]
    return {"sessions": sessions, "count": len(sessions)}


@app.get("/v1/sessions/{session_id}/events/{event_id}")
def get_event_detail(session_id: str, event_id: int) -> dict[str, Any]:
    """Full detail for one event, lazy-loaded when a truncated event is
    selected so the session list payload stays small."""
    detail = db.get_event_detail(session_id, event_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return detail


# The largest real export seen was ~41MB; leave room without accepting anything.
_REPLAY_IMPORT_MAX_BYTES = 200 * 1024 * 1024


@app.post("/v1/replay/import")
async def import_replay_session(request: Request) -> dict[str, Any]:
    """Import a session export (the request body) into Session Replay."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > _REPLAY_IMPORT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 200 MB.")
    raw = await request.body()
    if len(raw) > _REPLAY_IMPORT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 200 MB.")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="The file isn't valid JSON.") from None
    await asyncio.to_thread(db.ensure_replay_store)

    def _import() -> dict[str, Any]:
        with store.use(store.replay_path()):
            return db.import_session_export(data)

    try:
        return await asyncio.to_thread(_import)
    except db.ExportFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.delete("/v1/sessions/{session_id}")
def delete_session(session_id: str) -> dict[str, Any]:
    """Delete a Session Replay import (``?store=replay``) or a traced session."""
    if store.path() == store.replay_path():
        if not db.delete_imported_session(session_id):
            raise HTTPException(status_code=404, detail="No imported session with this id")
    elif not db.delete_session(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    db.record_audit_event("session.deleted", target=session_id)
    return {"deleted": session_id}


class ImportNoteBody(BaseModel):
    note: str | None = Field(default=None, max_length=db.IMPORT_NOTE_MAX)


@app.put("/v1/sessions/{session_id}/import-note")
def set_import_note(session_id: str, body: ImportNoteBody) -> dict[str, Any]:
    """Context for a Session Replay import. Run with ``?store=replay``."""
    if not db.set_import_note(session_id, body.note):
        raise HTTPException(status_code=404, detail="No imported session with this id")
    return {"session_id": session_id, "import_note": (body.note or "").strip() or None}


class SessionHtmlExport(BaseModel):
    redact: list[str] = Field(default_factory=list)
    terms: list[str] = Field(default_factory=list)
    thoughts: bool = True
    outputs: bool = True


@app.get("/v1/sessions/{session_id}/export/scan")
def scan_session_export(session_id: str, thoughts: bool = True, outputs: bool = True) -> dict[str, Any]:
    """What might be a password or token in the HTML export: suggestions for
    the export dialog. Nothing is hidden unless the person picks it."""
    found = session_html.scan(session_id, session_html.Options(thoughts=thoughts, outputs=outputs))
    if found is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"suggestions": found}


@app.post("/v1/sessions/{session_id}/export/html")
def export_session_html(session_id: str, body: SessionHtmlExport) -> Response:
    """The branded HTML page with the person's chosen redactions."""
    terms = [t.strip() for t in body.terms if t.strip()][:200]
    page = session_html.render(
        session_id, body.redact, terms, session_html.Options(thoughts=body.thoughts, outputs=body.outputs)
    )
    if page is None:
        raise HTTPException(status_code=404, detail="Session not found")
    day = datetime.now().strftime("%Y%m%d")
    return Response(
        content=page,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="cot-session-{session_id[:8]}-{day}.html"'},
    )


@app.get("/v1/sessions/{session_id}/export")
def export_session(session_id: str, format: str = Query("json", pattern="^(json|md|html)$")) -> Response:  # noqa: A002
    """The whole session as a downloadable JSON file, ``format=md`` for a
    readable Markdown transcript, or ``format=html`` for a branded, shareable page."""
    day = datetime.now().strftime("%Y%m%d")
    if format == "html":
        page = session_html.render(session_id)
        if page is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return Response(
            content=page,
            media_type="text/html; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="cot-session-{session_id[:8]}-{day}.html"'},
        )
    if format == "md":
        from .session_read import build_session_detail

        detail = build_session_detail(session_id, full_detail=True)
        if detail is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return Response(
            content=session_markdown.render(detail),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="cot-session-{session_id[:8]}-{day}.md"'},
        )
    data = db.export_session(session_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Session not found")
    filename = f"cot-session-{session_id[:8]}-{day}.json"
    return Response(
        content=json.dumps(data, indent=2, ensure_ascii=False, default=str),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/v1/sessions/{session_id}")
def get_session(session_id: str, compat: int = 0, first: int | None = Query(None, ge=1, le=5000)) -> dict[str, Any]:
    """``first=N`` returns only the opening N events (``partial: true`` when
    there are more), for a quick first paint; the page then loads the rest."""
    session = db.get_session_detail(session_id, first=first)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    # The deprecated parent-only `timeline` repeats every parent row already in
    # `events` (the dashboard filters `events` by owner instead), roughly doubling
    # the payload of a big session. Old callers can still ask for it.
    if not compat:
        session.pop("timeline", None)
    return session


class DashboardFiles(StaticFiles):
    """Hashed bundles under /assets never change; everything else (index.html)
    must be revalidated, or a webview's heuristic cache keeps loading an old
    page whose bundles are gone after an upgrade: a blank window."""

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        response = await super().get_response(path, scope)
        if path.startswith("assets/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


# Serve the built dashboard so the whole app runs from one container. Mounted
# last so the API routes above take precedence. Absent in local dev (Vite serves
# the frontend), so this is skipped there.
_STATIC_DIR = Path(
    os.environ.get("COT_STATIC_DIR", str(Path(__file__).resolve().parent.parent / "static"))
)
if _STATIC_DIR.is_dir():
    app.mount("/", DashboardFiles(directory=str(_STATIC_DIR), html=True), name="dashboard")
