"""A small on-disk snapshot of the live enforcement state, written next to the
database in ``~/.cot`` so the bridge can decide a pending tool call locally when
it cannot reach the collector in time.

The collector is the single source of truth: it rewrites this file whenever
rules or enforcement settings change, and on startup. The bridge only ever reads
it, and treats a missing file as "no enforcement information" (so it keeps the
historical fail-open behaviour rather than prompting on every call).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from . import db, timeutil, user_rules

SNAPSHOT_VERSION = 1
SNAPSHOT_NAME = "enforcement.json"


def snapshot_path() -> Path:
    return db.db_path().parent / SNAPSHOT_NAME


def build_snapshot() -> dict[str, Any]:
    paused = user_rules.enforcement_paused()
    # When enforcement is paused there is nothing for the bridge to apply, so
    # the snapshot carries no rules and the bridge allows.
    rules = [] if paused else user_rules.enforcement_snapshot_rules()
    return {
        "version": SNAPSHOT_VERSION,
        "updated_at": timeutil.now(),
        "paused": paused,
        "active": bool(rules),
        "posture": user_rules.unavailable_posture(),
        "rules": rules,
    }


def write_snapshot() -> Path | None:
    """Atomically write the snapshot. Returns the path, or None on failure."""
    path = snapshot_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    data = json.dumps(build_snapshot(), ensure_ascii=False)
    try:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".enforcement.", suffix=".tmp")
    except OSError:
        return None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return None
    return path
