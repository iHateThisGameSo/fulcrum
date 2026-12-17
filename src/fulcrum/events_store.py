"""SQLite WAL schema, private connection helpers, and metrics aggregation for events."""

from __future__ import annotations

import ctypes
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from fulcrum.events_adapters import VALID_ROUTES, DispatchTarget, build_capabilities_matrix
from fulcrum.storage import StorageLayout, ensure_private_dir

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS routes (
    route TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK(mode IN ('legacy', 'observe', 'active')),
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS dispatches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    route TEXT NOT NULL,
    event_type TEXT NOT NULL,
    sender TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    hop INTEGER NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'bus.v1',
    expect_reply INTEGER NOT NULL DEFAULT 0,
    is_receipt INTEGER NOT NULL DEFAULT 0,
    is_terminal_reply INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL CHECK(state IN (
        'persisted', 'queued', 'attempting', 'adapter_accepted',
        'native_started', 'acked', 'replied'
    )),
    outcome_reason TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL,
    persisted_at REAL NOT NULL,
    created_at_epoch REAL NOT NULL,
    expires_at_epoch REAL NOT NULL,
    queued_at REAL,
    attempt_started_at REAL,
    accepted_at REAL,
    native_started_at REAL,
    acked_at REAL,
    replied_at REAL,
    batch_ms REAL,
    network_ms REAL,
    lease_owner TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    UNIQUE(message_id, recipient, event_type)
);

CREATE INDEX IF NOT EXISTS idx_dispatches_queue
    ON dispatches(state, route, next_retry_at, created_at_epoch, id);

CREATE INDEX IF NOT EXISTS idx_dispatches_corr
    ON dispatches(correlation_id, created_at_epoch, id);

CREATE TABLE IF NOT EXISTS observe_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    route TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    UNIQUE(message_id, recipient, route)
);
"""


class Tx:
    """Immediate SQLite transaction context manager."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")


def open_private_sqlite(db_path: Path) -> sqlite3.Connection:
    """Open WAL SQLite database pre-created with 0600 permissions inside a 0700 parent dir."""
    ensure_private_dir(db_path.parent)
    if not db_path.exists():
        fd = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
    if db_path.stat().st_mode & 0o777 != 0o600:
        os.chmod(db_path, 0o600)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    idx = max(0, min(len(sorted_vals) - 1, int((pct / 100.0) * (len(sorted_vals) - 1))))
    return round(sorted_vals[idx], 3)


def row_to_target(row: sqlite3.Row) -> DispatchTarget:
    return DispatchTarget(
        message_id=str(row["message_id"]),
        recipient=str(row["recipient"]),
        route=str(row["route"]),
        event_type=str(row["event_type"]),
        sender=str(row["sender"]),
        correlation_id=str(row["correlation_id"]),
        hop=int(row["hop"]),
        created_at_epoch=float(row["created_at_epoch"]),
        expires_at_epoch=float(row["expires_at_epoch"]),
    )


def query_metrics_snapshot(
    conn: sqlite3.Connection,
    route_modes: dict[str, str],
    empty_queue_ai_calls: int,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute SQL-side telemetry without touching message bodies, secrets, or tokens."""
    ts = time.time() if now is None else float(now)
    by_state = {
        r["state"]: int(r["cnt"])
        for r in conn.execute("SELECT state, COUNT(*) AS cnt FROM dispatches GROUP BY state")
    }
    by_reason = {
        r["outcome_reason"]: int(r["cnt"])
        for r in conn.execute(
            "SELECT outcome_reason, COUNT(*) AS cnt FROM dispatches WHERE outcome_reason != '' GROUP BY outcome_reason"
        )
    }
    backlog_row = conn.execute(
        "SELECT COUNT(*) AS cnt, MIN(persisted_at) AS oldest FROM dispatches "
        "WHERE state IN ('persisted', 'queued') AND outcome_reason IN ('', 'pre_send_failed', 'unavailable', 'uncertain')"
    ).fetchone()
    backlog_count = int(backlog_row["cnt"])
    oldest = backlog_row["oldest"]
    max_queue_age_s = round(max(0.0, ts - float(oldest)), 3) if oldest is not None else 0.0

    p_to_a: list[float] = []
    batch_vals: list[float] = []
    net_vals: list[float] = []
    start_vals: list[float] = []
    ack_vals: list[float] = []
    for r in conn.execute(
        "SELECT persisted_at, attempt_started_at, batch_ms, network_ms, native_started_at, acked_at "
        "FROM dispatches WHERE attempt_started_at IS NOT NULL OR native_started_at IS NOT NULL OR acked_at IS NOT NULL"
    ):
        if r["attempt_started_at"] is not None:
            p_to_a.append(max(0.0, (float(r["attempt_started_at"]) - float(r["persisted_at"])) * 1000.0))
        if r["batch_ms"] is not None:
            batch_vals.append(float(r["batch_ms"]))
        if r["network_ms"] is not None:
            net_vals.append(float(r["network_ms"]))
        if r["native_started_at"] is not None:
            start_vals.append(max(0.0, (float(r["native_started_at"]) - float(r["persisted_at"])) * 1000.0))
        if r["acked_at"] is not None:
            ack_vals.append(max(0.0, (float(r["acked_at"]) - float(r["persisted_at"])) * 1000.0))

    for lst in (p_to_a, batch_vals, net_vals, start_vals, ack_vals):
        lst.sort()

    return {
        "total": sum(by_state.values()),
        "by_state": by_state,
        "by_reason": by_reason,
        "backlog_count": backlog_count,
        "max_queue_age_s": max_queue_age_s,
        "empty_queue_ai_calls": empty_queue_ai_calls,
        "routes": route_modes,
        "stage_latency_ms": {
            "persist_to_attempt": {"samples": len(p_to_a), "p50": percentile(p_to_a, 50), "p95": percentile(p_to_a, 95)},
            "batch": {"samples": len(batch_vals), "p50": percentile(batch_vals, 50), "p95": percentile(batch_vals, 95)},
            "network": {"samples": len(net_vals), "p50": percentile(net_vals, 50), "p95": percentile(net_vals, 95)},
            "native_start": {"samples": len(start_vals), "p50": percentile(start_vals, 50), "p95": percentile(start_vals, 95)},
            "ack": {"samples": len(ack_vals), "p50": percentile(ack_vals, 50), "p95": percentile(ack_vals, 95)},
        },
    }


def open_inotify(directory: Path | None) -> int | None:
    """Open a non-blocking Linux inotify fd watching IN_CLOSE_WRITE | IN_MOVED_TO."""
    if directory is None:
        return None
    ensure_private_dir(directory)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        init1 = getattr(libc, "inotify_init1", None)
        add_watch = getattr(libc, "inotify_add_watch", None)
        if init1 is None or add_watch is None:
            return None
        fd = int(init1(os.O_NONBLOCK | os.O_CLOEXEC))
        if fd < 0:
            return None
        mask = 0x00000008 | 0x00000080  # IN_CLOSE_WRITE | IN_MOVED_TO
        wd = int(add_watch(fd, os.fsencode(directory), mask))
        if wd < 0:
            os.close(fd)
            return None
        return fd
    except OSError:
        return None


def cli_events(cmd: str, layout: StorageLayout, *, db_path: str | None = None) -> int:
    """Handle `fulcrum events` CLI subcommands read-only against the WAL dispatch store."""
    target_db = Path(db_path) if db_path else (layout.state_dir / "bus" / "dispatch.sqlite3")
    conn = open_private_sqlite(target_db)
    try:
        conn.executescript(SCHEMA_SQL)
        now = time.time()
        with Tx(conn):
            for route in VALID_ROUTES:
                conn.execute(
                    "INSERT OR IGNORE INTO routes(route, mode, updated_at) VALUES (?, 'legacy', ?)",
                    (route, now),
                )
        modes = {r["route"]: r["mode"] for r in conn.execute("SELECT route, mode FROM routes ORDER BY route")}
        if cmd == "dispatch-metrics":
            print(json.dumps(query_metrics_snapshot(conn, modes, 0), indent=2, sort_keys=True))
            return 0
        if cmd == "routes":
            print(json.dumps(build_capabilities_matrix(modes), indent=2))
            return 0
    finally:
        conn.close()
    return 2
