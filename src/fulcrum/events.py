"""Event-driven SQLite WAL dispatch engine and reconciler (v0.3.0)."""

from __future__ import annotations

import errno
import os
import re
import select
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fulcrum.events_adapters import VALID_ROUTES, AdapterResult, DispatchTarget, RouteAdapter, route_for_address
from fulcrum.events_store import (
    SCHEMA_SQL,
    Tx,
    cli_events,
    open_inotify,
    open_private_sqlite,
    query_metrics_snapshot,
    row_to_target,
)
from fulcrum.storage import StorageLayout

STATES = (
    "persisted",
    "queued",
    "attempting",
    "adapter_accepted",
    "native_started",
    "acked",
    "replied",
)
ROUTE_MODES = ("legacy", "observe", "active")
_VALID_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


__all__ = ["EventDispatcher", "ROUTE_MODES", "STATES", "route_for_address", "run_cli_events"]


def run_cli_events(cmd: str, layout: StorageLayout, *, db_path: str | None = None) -> int:
    return cli_events(cmd, layout, db_path=db_path)


class EventDispatcher:
    """Persistent WAL event-driven dispatcher with single-route ownership and reconciliation."""

    def __init__(
        self,
        db_path: Path,
        *,
        adapters: dict[str, RouteAdapter] | None = None,
        is_revoked: Callable[[str], bool] | None = None,
        max_inflight_per_recipient: int = 2,
        max_attempts: int = 5,
        max_hops: int = 4,
        base_backoff_s: float = 1.0,
        safety_reconcile_s: float = 15.0,
        legacy_inbox_dir: Path | None = None,
    ) -> None:
        self.db_path = db_path
        self.conn = open_private_sqlite(db_path)
        self.conn.executescript(SCHEMA_SQL)
        self._adapters: dict[str, RouteAdapter] = dict(adapters or {})
        self._is_revoked = is_revoked or (lambda _addr: False)
        self.max_inflight_per_recipient = max(1, int(max_inflight_per_recipient))
        self.max_attempts = max(1, int(max_attempts))
        self.max_hops = max(1, int(max_hops))
        self.base_backoff_s = max(0.01, float(base_backoff_s))
        self.safety_reconcile_s = max(0.1, float(safety_reconcile_s))
        self.legacy_inbox_dir = legacy_inbox_dir
        self._legacy_cursor: dict[str, tuple[int, int]] = {}
        self._wake_r, self._wake_w = os.pipe2(os.O_NONBLOCK)
        self._inotify_fd = open_inotify(legacy_inbox_dir)
        self._rr_cursor = 0
        self._empty_queue_ai_calls = 0
        self._closed = False
        self._init_routes()

    def _init_routes(self) -> None:
        now = time.time()
        with self._tx():
            for route in VALID_ROUTES:
                self.conn.execute(
                    "INSERT OR IGNORE INTO routes(route, mode, updated_at) VALUES (?, 'legacy', ?)",
                    (route, now),
                )

    def _tx(self) -> Tx:
        return Tx(self.conn)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for fd in (self._wake_r, self._wake_w, self._inotify_fd):
            if fd is None:
                continue
            try:
                os.close(fd)
            except OSError:
                pass
        self._inotify_fd = None
        self.conn.close()

    def signal_wake(self) -> None:
        if self._closed:
            return
        try:
            os.write(self._wake_w, b"w")
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise

    def set_route_mode(self, route: str, mode: str, *, now: float | None = None) -> None:
        if route not in VALID_ROUTES:
            raise ValueError(f"Unknown route {route!r}")
        if mode not in ROUTE_MODES:
            raise ValueError(f"Invalid mode {mode!r}")
        ts = time.time() if now is None else float(now)
        with self._tx():
            self.conn.execute(
                "INSERT INTO routes(route, mode, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(route) DO UPDATE SET mode = excluded.mode, updated_at = excluded.updated_at",
                (route, mode, ts),
            )

    def route_modes(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT route, mode FROM routes ORDER BY route").fetchall()
        return {row["route"]: row["mode"] for row in rows}

    def revert_route(self, route: str, *, now: float | None = None) -> dict[str, int]:
        """Suspend new dispatches on route, reconcile attempting rows, and restore legacy mode."""
        if route not in VALID_ROUTES:
            raise ValueError(f"Unknown route {route!r}")
        ts = time.time() if now is None else float(now)
        with self._tx():
            self.conn.execute("UPDATE routes SET mode = 'legacy', updated_at = ? WHERE route = ?", (ts, route))
            cur = self.conn.execute(
                "UPDATE dispatches SET state = 'queued', outcome_reason = 'uncertain', "
                "lease_owner = '', next_retry_at = ? WHERE route = ? AND state = 'attempting'",
                (ts, route),
            )
            reconciled = cur.rowcount
        self.signal_wake()
        return {"reconciled_inflight": reconciled}

    def persist_intent(
        self,
        target: DispatchTarget,
        *,
        event_type: str = "wake",
        expect_reply: bool = False,
        is_receipt: bool = False,
        is_terminal_reply: bool = False,
        source_type: str = "bus.v1",
        signal: bool = True,
        now: float | None = None,
    ) -> str:
        """Persist dispatch intent durably before signaling any consumer."""
        if not _VALID_ID_RE.fullmatch(target.message_id):
            raise ValueError("Invalid message_id UUID")
        if target.route not in VALID_ROUTES:
            raise ValueError(f"Unsupported route {target.route!r}")
        if (target.recipient not in ("broadcast", "all") and ":" not in target.recipient) or ":" not in target.sender:
            raise ValueError("Invalid sender or recipient address")

        ts = time.time() if now is None else float(now)
        suppress = (
            target.recipient == target.sender
            or target.recipient in ("broadcast", "all")
            or is_receipt
            or is_terminal_reply
        )
        if suppress:
            reason = "suppressed_silent"
        elif target.hop > self.max_hops:
            reason = "max_hops"
        elif target.expires_at_epoch <= ts:
            reason = "expired"
        else:
            reason = ""

        with self._tx():
            self.conn.execute(
                """
                INSERT OR IGNORE INTO dispatches (
                    message_id, recipient, route, event_type, sender, correlation_id, hop,
                    source_type, expect_reply, is_receipt, is_terminal_reply, state,
                    outcome_reason, persisted_at, created_at_epoch, expires_at_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'persisted', ?, ?, ?, ?)
                """,
                (
                    target.message_id,
                    target.recipient,
                    target.route,
                    event_type,
                    target.sender,
                    target.correlation_id,
                    int(target.hop),
                    source_type,
                    1 if expect_reply else 0,
                    1 if is_receipt else 0,
                    1 if is_terminal_reply else 0,
                    reason,
                    ts,
                    float(target.created_at_epoch),
                    float(target.expires_at_epoch),
                ),
            )
            if signal and reason == "":
                self.conn.execute(
                    "UPDATE dispatches SET state = 'queued', queued_at = COALESCE(queued_at, ?) "
                    "WHERE message_id = ? AND recipient = ? AND event_type = ? "
                    "AND state = 'persisted' AND outcome_reason = ''",
                    (ts, target.message_id, target.recipient, event_type),
                )

        if signal and reason == "":
            self.signal_wake()
        row = self.conn.execute(
            "SELECT state, outcome_reason FROM dispatches "
            "WHERE message_id = ? AND recipient = ? AND event_type = ?",
            (target.message_id, target.recipient, event_type),
        ).fetchone()
        return str(row["outcome_reason"] or row["state"])

    def scan_legacy_inbox(self) -> int:
        """Observe closed local legacy files by (mtime_ns, size) without executing as commands."""
        if self.legacy_inbox_dir is None or not self.legacy_inbox_dir.is_dir():
            return 0
        observed = 0
        for path in sorted(self.legacy_inbox_dir.iterdir()):
            if path.is_symlink() or not path.is_file() or not path.name.endswith(".json"):
                continue
            if path.name.endswith(".bus.json") or path.name.endswith(".ack.json"):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            if self._legacy_cursor.get(path.name) == sig:
                continue
            self._legacy_cursor[path.name] = sig
            observed += 1
        return observed

    def reconcile_startup(self, *, now: float | None = None, stale_attempt_s: float = 30.0) -> dict[str, int]:
        """Recover unsignaled persisted rows and stale attempting rows without blind resends."""
        ts = time.time() if now is None else float(now)
        with self._tx():
            c1 = self.conn.execute(
                "UPDATE dispatches SET state = 'queued', queued_at = COALESCE(queued_at, ?) "
                "WHERE state = 'persisted' AND outcome_reason = ''",
                (ts,),
            )
            c2 = self.conn.execute(
                "UPDATE dispatches SET state = 'queued', outcome_reason = 'uncertain', "
                "lease_owner = '', next_retry_at = COALESCE(next_retry_at, ?) "
                "WHERE state = 'attempting' AND COALESCE(attempt_started_at, 0) <= ?",
                (ts, ts - stale_attempt_s),
            )
        self.scan_legacy_inbox()
        return {"promoted_persisted": c1.rowcount, "recovered_uncertain": c2.rowcount}

    def _reconcile_uncertain_rows(self, ts: float) -> int:
        rows = self.conn.execute(
            "SELECT * FROM dispatches WHERE state = 'queued' AND outcome_reason = 'uncertain' "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) ORDER BY created_at_epoch, id LIMIT 64",
            (ts,),
        ).fetchall()
        resolved = 0
        for row in rows:
            adapter = self._adapters.get(row["route"])
            probed = adapter.probe_status(row_to_target(row)) if adapter is not None else None
            with self._tx():
                if probed in ("accepted", "native_started"):
                    new_state = "native_started" if probed == "native_started" else "adapter_accepted"
                    self.conn.execute(
                        "UPDATE dispatches SET state = ?, outcome_reason = '', "
                        "accepted_at = COALESCE(accepted_at, ?), next_retry_at = NULL WHERE id = ?",
                        (new_state, ts, row["id"]),
                    )
                    resolved += 1
                elif probed == "unavailable":
                    self.conn.execute(
                        "UPDATE dispatches SET outcome_reason = 'unavailable', next_retry_at = ? WHERE id = ?",
                        (ts + self.base_backoff_s, row["id"]),
                    )
                elif row["attempts"] >= self.max_attempts:
                    self.conn.execute(
                        "UPDATE dispatches SET outcome_reason = 'uncertain', next_retry_at = NULL WHERE id = ?",
                        (row["id"],),
                    )
                else:
                    self.conn.execute(
                        "UPDATE dispatches SET attempts = attempts + 1, next_retry_at = ? WHERE id = ?",
                        (ts + self.base_backoff_s * (2 ** min(row["attempts"], 5)), row["id"]),
                    )
        return resolved

    def _record_observe_only(self, rows: list[sqlite3.Row], ts: float) -> None:
        if not rows:
            return
        with self._tx():
            for row in rows:
                reason = (
                    "expired"
                    if row["expires_at_epoch"] <= ts
                    else ("revoked" if self._is_revoked(row["sender"]) or self._is_revoked(row["recipient"]) else "would_dispatch")
                )
                decision = "drop" if reason in ("expired", "revoked") else "dispatch"
                self.conn.execute(
                    "INSERT OR IGNORE INTO observe_decisions(message_id, recipient, route, decision, reason, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (row["message_id"], row["recipient"], row["route"], decision, reason, ts),
                )

    def _reserve_batch(self, worker_id: str, ts: float, max_batch: int = 8) -> list[sqlite3.Row]:
        """Atomically reserve work for active routes enforcing round-robin fairness and correlation FIFO."""
        reserved: list[sqlite3.Row] = []
        with self._tx():
            candidates = self.conn.execute(
                """
                SELECT d.* FROM dispatches d
                JOIN routes r ON r.route = d.route
                WHERE r.mode = 'active'
                  AND d.state = 'queued'
                  AND d.outcome_reason IN ('', 'pre_send_failed', 'unavailable')
                  AND (d.next_retry_at IS NULL OR d.next_retry_at <= ?)
                ORDER BY d.created_at_epoch ASC, d.id ASC
                LIMIT ?
                """,
                (ts, max(256, max_batch * 4)),
            ).fetchall()
            if not candidates:
                return []

            inflight_rows = self.conn.execute(
                "SELECT recipient, correlation_id, COUNT(*) AS cnt "
                "FROM dispatches WHERE state = 'attempting' GROUP BY recipient, correlation_id"
            ).fetchall()
            inflight: dict[str, int] = {}
            active_corrs: set[str] = set()
            for r in inflight_rows:
                rec = str(r["recipient"])
                inflight[rec] = inflight.get(rec, 0) + int(r["cnt"])
                active_corrs.add(str(r["correlation_id"]))

            eligible_by_recipient: dict[str, list[sqlite3.Row]] = {}
            for row in candidates:
                if row["expires_at_epoch"] <= ts:
                    self.conn.execute(
                        "UPDATE dispatches SET outcome_reason = 'expired', next_retry_at = NULL WHERE id = ?",
                        (row["id"],),
                    )
                    continue
                if self._is_revoked(row["sender"]) or self._is_revoked(row["recipient"]):
                    self.conn.execute(
                        "UPDATE dispatches SET outcome_reason = 'revoked', next_retry_at = NULL WHERE id = ?",
                        (row["id"],),
                    )
                    continue
                if row["attempts"] >= self.max_attempts:
                    self.conn.execute(
                        "UPDATE dispatches SET outcome_reason = 'max_attempts', next_retry_at = NULL WHERE id = ?",
                        (row["id"],),
                    )
                    continue
                eligible_by_recipient.setdefault(row["recipient"], []).append(row)

            recipients = sorted(eligible_by_recipient)
            if not recipients:
                return []
            start_idx = self._rr_cursor % len(recipients)
            ordered = recipients[start_idx:] + recipients[:start_idx]
            self._rr_cursor = (self._rr_cursor + 1) % len(recipients)
            per_rec_idx = {rec: 0 for rec in ordered}

            progressed = True
            while len(reserved) < max_batch and progressed:
                progressed = False
                for rec in ordered:
                    if len(reserved) >= max_batch:
                        break
                    cur_inflight = inflight.get(rec, 0)
                    if cur_inflight >= self.max_inflight_per_recipient:
                        continue
                    rows_for_rec = eligible_by_recipient[rec]
                    idx = per_rec_idx[rec]
                    while idx < len(rows_for_rec) and str(rows_for_rec[idx]["correlation_id"]) in active_corrs:
                        idx += 1
                    per_rec_idx[rec] = idx + 1
                    if idx >= len(rows_for_rec):
                        continue
                    row = rows_for_rec[idx]
                    res = self.conn.execute(
                        "UPDATE dispatches SET state = 'attempting', outcome_reason = '', "
                        "attempts = attempts + 1, attempt_started_at = ?, lease_owner = ? "
                        "WHERE id = ? AND state = 'queued'",
                        (ts, worker_id, row["id"]),
                    )
                    if res.rowcount == 1:
                        inflight[rec] = cur_inflight + 1
                        active_corrs.add(str(row["correlation_id"]))
                        reserved.append(row)
                        progressed = True
        return reserved

    def run_once(self, *, worker_id: str = "worker-1", now: float | None = None, max_batch: int = 16) -> int:
        """Execute one deterministic reconciliation and dispatch pass."""
        ts = time.time() if now is None else float(now)
        self.reconcile_startup(now=ts)
        self._reconcile_uncertain_rows(ts)

        observe_rows = self.conn.execute(
            """
            SELECT d.* FROM dispatches d
            JOIN routes r ON r.route = d.route
            WHERE r.mode = 'observe' AND d.state = 'queued'
            ORDER BY d.created_at_epoch ASC, d.id ASC LIMIT 128
            """
        ).fetchall()
        self._record_observe_only(observe_rows, ts)

        batch = self._reserve_batch(worker_id, ts, max_batch=max_batch)
        if not batch:
            return 0

        dispatched = 0
        by_route: dict[str, list[sqlite3.Row]] = {}
        for row in batch:
            by_route.setdefault(row["route"], []).append(row)

        for route, group in by_route.items():
            adapter = self._adapters.get(route)
            if route == "grok" and adapter is not None and len(group) > 1:
                targets = [row_to_target(r) for r in group]
                result = adapter.dispatch(targets[0], batch=targets)
                self._apply_batch_result(group, result, ts)
                dispatched += len(group)
                continue
            results = [
                (
                    row,
                    AdapterResult(outcome="unavailable", reason="missing_adapter")
                    if adapter is None
                    else adapter.dispatch(row_to_target(row)),
                )
                for row in group
            ]
            self._apply_individual_results(results, ts)
            dispatched += len(group)
        return dispatched

    def _apply_batch_result(self, rows: list[sqlite3.Row], result: AdapterResult, ts: float) -> None:
        self._apply_individual_results([(row, result) for row in rows], ts)

    def _apply_individual_results(
        self,
        items: list[tuple[sqlite3.Row, AdapterResult]],
        ts: float,
    ) -> None:
        with self._tx():
            for row, result in items:
                outcome = result.outcome
                attempts = int(row["attempts"]) + 1
                backoff = self.base_backoff_s * (2 ** min(attempts - 1, 5))
                if outcome == "accepted":
                    self.conn.execute(
                        "UPDATE dispatches SET state = 'adapter_accepted', outcome_reason = '', "
                        "accepted_at = ?, batch_ms = ?, network_ms = ?, lease_owner = '', next_retry_at = NULL "
                        "WHERE id = ? AND state = 'attempting'",
                        (ts, result.batch_ms, result.network_ms, row["id"]),
                    )
                elif outcome == "native_started":
                    started = result.native_started_at if result.native_started_at is not None else ts
                    self.conn.execute(
                        "UPDATE dispatches SET state = 'native_started', outcome_reason = '', "
                        "accepted_at = COALESCE(accepted_at, ?), native_started_at = ?, "
                        "batch_ms = ?, network_ms = ?, lease_owner = '', next_retry_at = NULL "
                        "WHERE id = ? AND state = 'attempting'",
                        (ts, started, result.batch_ms, result.network_ms, row["id"]),
                    )
                elif outcome == "pre_send_failed":
                    retry_at = (ts + backoff) if attempts < self.max_attempts else None
                    final_reason = "pre_send_failed" if retry_at is not None else "max_attempts"
                    self.conn.execute(
                        "UPDATE dispatches SET state = 'queued', outcome_reason = ?, "
                        "next_retry_at = ?, lease_owner = '', last_error = ? WHERE id = ?",
                        (final_reason, retry_at, result.reason[:200], row["id"]),
                    )
                elif outcome == "ambiguous_outcome":
                    self.conn.execute(
                        "UPDATE dispatches SET state = 'queued', outcome_reason = 'uncertain', "
                        "next_retry_at = ?, batch_ms = ?, network_ms = ?, lease_owner = '', last_error = ? "
                        "WHERE id = ?",
                        (ts + backoff, result.batch_ms, result.network_ms, result.reason[:200], row["id"]),
                    )
                elif outcome == "refused":
                    self.conn.execute(
                        "UPDATE dispatches SET state = 'queued', outcome_reason = 'refused', "
                        "next_retry_at = NULL, lease_owner = '', last_error = ? WHERE id = ?",
                        (result.reason[:200], row["id"]),
                    )
                else:
                    retry_at = (ts + backoff) if attempts < self.max_attempts else None
                    final_reason = "unavailable" if retry_at is not None else "max_attempts"
                    self.conn.execute(
                        "UPDATE dispatches SET state = 'queued', outcome_reason = ?, "
                        "next_retry_at = ?, lease_owner = '', last_error = ? WHERE id = ?",
                        (final_reason, retry_at, result.reason[:200], row["id"]),
                    )

    def record_native_started(self, message_id: str, recipient: str, *, event_type: str = "wake", at: float | None = None) -> bool:
        ts = time.time() if at is None else float(at)
        with self._tx():
            cur = self.conn.execute(
                "UPDATE dispatches SET state = 'native_started', outcome_reason = '', "
                "native_started_at = COALESCE(native_started_at, ?) "
                "WHERE message_id = ? AND recipient = ? AND event_type = ? "
                "AND state IN ('adapter_accepted', 'attempting', 'queued')",
                (ts, message_id, recipient, event_type),
            )
            return cur.rowcount == 1

    def record_ack(self, message_id: str, recipient: str, *, event_type: str = "wake", at: float | None = None) -> bool:
        ts = time.time() if at is None else float(at)
        with self._tx():
            cur = self.conn.execute(
                "UPDATE dispatches SET state = 'acked', outcome_reason = '', "
                "acked_at = COALESCE(acked_at, ?) "
                "WHERE message_id = ? AND recipient = ? AND event_type = ?",
                (ts, message_id, recipient, event_type),
            )
            return cur.rowcount == 1

    def record_reply(self, message_id: str, recipient: str, *, event_type: str = "wake", at: float | None = None) -> bool:
        ts = time.time() if at is None else float(at)
        with self._tx():
            cur = self.conn.execute(
                "UPDATE dispatches SET state = 'replied', outcome_reason = '', "
                "replied_at = COALESCE(replied_at, ?) "
                "WHERE message_id = ? AND recipient = ? AND event_type = ? AND expect_reply = 1",
                (ts, message_id, recipient, event_type),
            )
            return cur.rowcount == 1

    def wait_for_work(self, *, now: float | None = None) -> bool:
        """Sleep until wake pipe or inotify signals, or next retry/safety deadline arrives."""
        if self._closed:
            return False
        ts = time.time() if now is None else float(now)
        row = self.conn.execute(
            "SELECT MIN(next_retry_at) AS next_due FROM dispatches "
            "WHERE state = 'queued' AND next_retry_at IS NOT NULL"
        ).fetchone()
        next_due = row["next_due"] if row is not None else None
        timeout = self.safety_reconcile_s if next_due is None else max(0.0, min(self.safety_reconcile_s, float(next_due) - ts))
        watch_fds = [self._wake_r] + ([self._inotify_fd] if self._inotify_fd is not None else [])
        rlist, _, _ = select.select(watch_fds, [], [], timeout)
        if not rlist:
            return False
        for fd in rlist:
            while True:
                try:
                    if not os.read(fd, 4096):
                        break
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        break
                    raise
        return True

    def get_record(self, message_id: str, recipient: str, event_type: str = "wake") -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM dispatches WHERE message_id = ? AND recipient = ? AND event_type = ?",
            (message_id, recipient, event_type),
        ).fetchone()
        return dict(row) if row is not None else None

    def metrics_snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        return query_metrics_snapshot(self.conn, self.route_modes(), self._empty_queue_ai_calls, now=now)
