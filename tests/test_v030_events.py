"""Scale, concurrency, recovery, and adapter safety tests for Fulcrum v0.3.0 events."""

from __future__ import annotations

import hashlib
import hmac
import json
import stat
import time
from pathlib import Path

from fulcrum.cli import main as cli_main
from fulcrum.events import EventDispatcher, route_for_address
from fulcrum.events_adapters import (
    VALID_ROUTES,
    AdapterResult,
    AgyCliAdapter,
    AgyGuiAdapter,
    CodexDesktopAdapter,
    CodexRemoteAdapter,
    DispatchTarget,
    GrokWebhookAdapter,
    MewieAdapter,
    build_capabilities_matrix,
)
from fulcrum.storage import StorageLayout


def _uid(idx: int) -> str:
    return f"00000000-0000-4000-8000-{idx:012x}"


def _target(
    idx: int,
    *,
    recipient: str = "codex:00000000-0000-0000-0000-000000000001",
    sender: str = "agy:00000000-0000-0000-0000-000000000002",
    route: str = "codex_local",
    corr: str | None = None,
    hop: int = 1,
    created: float = 1000.0,
    expires: float = 999999.0,
) -> DispatchTarget:
    return DispatchTarget(
        message_id=_uid(idx),
        recipient=recipient,
        route=route,
        event_type="wake",
        sender=sender,
        correlation_id=corr or f"corr-{idx % 50}",
        hop=hop,
        created_at_epoch=created + idx * 0.0001,
        expires_at_epoch=expires,
    )


def test_10200_synthetic_deliveries_scale_recovery_and_latency(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "dispatch.sqlite3"
    counts: dict[str, int] = {}

    class FastAdapter:
        def __init__(self, route_name: str, outcome: str = "accepted") -> None:
            self.route_name = route_name
            self._outcome = outcome

        def dispatch(self, item: DispatchTarget, batch=None) -> AdapterResult:
            key = f"{item.message_id}:{item.recipient}"
            counts[key] = counts.get(key, 0) + 1
            return AdapterResult(outcome=self._outcome, batch_ms=0.2, network_ms=0.4)  # type: ignore[arg-type]

        def probe_status(self, item: DispatchTarget):
            return None

    adapters = {
        "codex_local": FastAdapter("codex_local", "native_started"),
        "agy_gui": FastAdapter("agy_gui", "accepted"),
        "grok": FastAdapter("grok", "accepted"),
    }
    disp = EventDispatcher(
        db_path,
        adapters=adapters,  # type: ignore[arg-type]
        max_inflight_per_recipient=64,
    )
    try:
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        assert disp.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert disp.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

        for r in ("codex_local", "agy_gui", "grok"):
            disp.set_route_mode(r, "active")

        recipients = [
            ("codex:00000000-0000-0000-0000-000000000101", "codex_local"),
            ("codex:00000000-0000-0000-0000-000000000102", "codex_local"),
            ("agy:00000000-0000-0000-0000-000000000201", "agy_gui"),
            ("grok:agent1", "grok"),
        ]
        total = 10200
        # Dispatch in realistic 100-message bursts across distinct correlations to measure event-loop latency.
        for burst_start in range(0, total, 100):
            now_t = time.time()
            with disp._tx():
                for i in range(burst_start, burst_start + 100):
                    rec, route = recipients[i % len(recipients)]
                    disp.conn.execute(
                        """
                        INSERT INTO dispatches (
                            message_id, recipient, route, event_type, sender, correlation_id, hop,
                            source_type, expect_reply, is_receipt, is_terminal_reply, state,
                            outcome_reason, persisted_at, created_at_epoch, expires_at_epoch, queued_at
                        ) VALUES (?, ?, ?, 'wake', ?, ?, 1, 'bus.v1', 0, 0, 0, 'queued', '', ?, ?, ?, ?)
                        """,
                        (
                            _uid(i),
                            rec,
                            route,
                            "agy:00000000-0000-0000-0000-000000000009",
                            f"corr-{i}",
                            now_t,
                            now_t + i * 1e-6,
                            now_t + 3600.0,
                            now_t,
                        ),
                    )
            assert disp.run_once(max_batch=128) == 100

        # Simulate unsignaled persisted rows across a crash before consumer wakeup.
        unsignaled_start = total
        crash_t = time.time()
        for j in range(10):
            rec, route = recipients[j % len(recipients)]
            disp.persist_intent(
                _target(unsignaled_start + j, recipient=rec, route=route, corr=f"corr-crash-{j}", created=crash_t, expires=crash_t + 3600),
                signal=False,
                now=crash_t,
            )

        # Reopen after simulated restart and drain all remaining 10 valid messages.
        disp.close()
        disp = EventDispatcher(
            db_path,
            adapters=adapters,  # type: ignore[arg-type]
            max_inflight_per_recipient=64,
        )
        drained = 0
        for _ in range(100):
            step = disp.run_once(max_batch=128)
            drained += step
            if step == 0:
                break
        assert drained == 10

        metrics = disp.metrics_snapshot()
        assert metrics["total"] == 10210
        assert metrics["backlog_count"] == 0
        assert metrics["empty_queue_ai_calls"] == 0
        assert all(v == 1 for v in counts.values())
        assert metrics["stage_latency_ms"]["persist_to_attempt"]["p95"] is not None
        assert metrics["stage_latency_ms"]["persist_to_attempt"]["p95"] < 1000.0
    finally:
        disp.close()


def test_crash_at_each_state_transition_reconciles_without_blind_resend(tmp_path: Path) -> None:
    calls: list[str] = []
    probe_state = {"val": None}

    class CrashProbeAdapter:
        route_name = "codex_local"

        def dispatch(self, item: DispatchTarget, batch=None) -> AdapterResult:
            calls.append(item.message_id)
            return AdapterResult(outcome="ambiguous_outcome", reason="timeout_after_write")

        def probe_status(self, item: DispatchTarget):
            return probe_state["val"]  # type: ignore[return-value]

    db_path = tmp_path / "dispatch.sqlite3"
    disp = EventDispatcher(db_path, adapters={"codex_local": CrashProbeAdapter()}, base_backoff_s=0.01)
    try:
        disp.set_route_mode("codex_local", "active")
        t1 = _target(1, corr="c-1", created=100.0, expires=5000.0)
        assert disp.persist_intent(t1, expect_reply=True, signal=True, now=100.0) == "queued"

        # 1. Dispatch yields ambiguous_outcome -> parks in queued/uncertain without blind resend.
        assert disp.run_once(now=101.0) == 1
        rec = disp.get_record(t1.message_id, t1.recipient)
        assert rec is not None and rec["outcome_reason"] == "uncertain"
        assert len(calls) == 1

        # 2. Next cycle reconciles via probe_status=None -> does NOT resend via dispatch().
        assert disp.run_once(now=102.0) == 0
        assert len(calls) == 1

        # 3. Probe later confirms acceptance -> transitions to adapter_accepted (distinct from native_started/acked).
        probe_state["val"] = "accepted"  # type: ignore[assignment]
        assert disp.run_once(now=105.0) == 0
        rec = disp.get_record(t1.message_id, t1.recipient)
        assert rec is not None and rec["state"] == "adapter_accepted"
        assert rec["native_started_at"] is None and rec["acked_at"] is None

        # 4. Separate native start, ack, and reply transitions.
        assert disp.record_native_started(t1.message_id, t1.recipient, at=106.0)
        assert disp.record_ack(t1.message_id, t1.recipient, at=107.0)
        assert disp.record_reply(t1.message_id, t1.recipient, at=108.0)
        final = disp.get_record(t1.message_id, t1.recipient)
        assert final is not None and final["state"] == "replied"
    finally:
        disp.close()


def test_anti_loop_revocation_expiry_fifo_legacy_and_observe_revert(tmp_path: Path) -> None:
    legacy_dir = tmp_path / "legacy_inbox"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "unsigned.json").write_text('{"body":"untrusted"}', encoding="utf-8")

    revoked: set[str] = set()
    dispatched_ids: list[str] = []

    class RecAdapter:
        route_name = "codex_local"

        def dispatch(self, item: DispatchTarget, batch=None) -> AdapterResult:
            dispatched_ids.append(item.message_id)
            return AdapterResult(outcome="accepted")

        def probe_status(self, item: DispatchTarget):
            return None

    disp = EventDispatcher(
        tmp_path / "dispatch.sqlite3",
        adapters={"codex_local": RecAdapter()},
        is_revoked=lambda addr: addr in revoked,
        legacy_inbox_dir=legacy_dir,
    )
    try:
        # Legacy unsigned file is observed by metadata only, never turned into a queued command.
        assert disp.scan_legacy_inbox() == 1
        assert disp.scan_legacy_inbox() == 0
        assert disp.metrics_snapshot()["total"] == 0

        # Anti-loop: receipts, terminal replies, self-sends, broadcasts are silent; expect_reply=0 blocks reply transition.
        r1 = _target(10, corr="loop-1")
        assert disp.persist_intent(r1, is_receipt=True, now=100.0) == "suppressed_silent"
        assert disp.persist_intent(_target(11, corr="loop-2"), is_terminal_reply=True, now=100.0) == "suppressed_silent"
        assert disp.persist_intent(_target(12, sender="codex:1", recipient="codex:1"), now=100.0) == "suppressed_silent"
        assert disp.persist_intent(_target(13, recipient="broadcast"), now=100.0) == "suppressed_silent"
        normal = _target(14, corr="no-reply-req", now=100.0) if False else _target(14, corr="no-reply-req", created=100.0, expires=500.0)
        assert disp.persist_intent(normal, expect_reply=False, now=100.0) == "queued"
        assert not disp.record_reply(normal.message_id, normal.recipient, at=101.0)

        # Observe mode logs shadow decision without calling adapter.
        disp.set_route_mode("codex_local", "observe", now=100.0)
        assert disp.run_once(now=101.0) == 0
        assert dispatched_ids == []
        obs = disp.conn.execute("SELECT decision, reason FROM observe_decisions WHERE message_id = ?", (normal.message_id,)).fetchone()
        assert obs is not None and obs["decision"] == "dispatch"

        # Pre-dispatch revocation and expiration checks.
        rev_msg = _target(15, sender="agy:bad", corr="c-rev", created=100.0, expires=500.0)
        exp_msg = _target(16, corr="c-exp", created=100.0, expires=105.0)
        disp.persist_intent(rev_msg, now=100.0)
        disp.persist_intent(exp_msg, now=100.0)
        revoked.add("agy:bad")

        # Promote to active and run at t=110 (exp_msg is now expired, rev_msg is revoked).
        disp.set_route_mode("codex_local", "active", now=110.0)
        assert disp.run_once(now=110.0) == 1
        assert dispatched_ids == [normal.message_id]
        assert disp.get_record(rev_msg.message_id, rev_msg.recipient)["outcome_reason"] == "revoked"  # type: ignore[index]
        assert disp.get_record(exp_msg.message_id, exp_msg.recipient)["outcome_reason"] == "expired"  # type: ignore[index]

        # Revert restores legacy ownership without losing message IDs or receipts.
        disp.conn.execute("UPDATE dispatches SET state = 'attempting' WHERE message_id = ?", (normal.message_id,))
        rev = disp.revert_route("codex_local", now=112.0)
        assert rev["reconciled_inflight"] == 1
        assert disp.route_modes()["codex_local"] == "legacy"
        assert disp.get_record(normal.message_id, normal.recipient)["outcome_reason"] == "uncertain"  # type: ignore[index]
    finally:
        disp.close()


def test_wait_for_work_pipe_and_all_six_route_adapters(tmp_path: Path) -> None:
    disp = EventDispatcher(tmp_path / "w.sqlite3", safety_reconcile_s=0.1)
    try:
        disp.signal_wake()
        assert disp.wait_for_work() is True
    finally:
        disp.close()

    item = _target(50, recipient="grok:main", route="grok")
    # CodexDesktop busy vs idle
    assert CodexDesktopAdapter(session_probe=lambda _r: "busy").dispatch(item).reason == "session_busy"
    assert CodexRemoteAdapter().dispatch(item).reason == "no_authorized_remote_endpoint"
    assert AgyGuiAdapter(socket_exists=lambda: False).dispatch(item).outcome == "unavailable"
    assert AgyCliAdapter().dispatch(item).reason == "no_cli_endpoint_inbox_only"
    assert MewieAdapter(socket_path=tmp_path / "missing.sock").dispatch(item).outcome == "unavailable"

    # GrokWebhookAdapter: HMAC signature verified, HTTP 200 -> accepted, 500 -> ambiguous, 403 -> refused.
    secret = b"test-secret"
    seen_sigs: list[str] = []

    def ok_transport(_path: str, payload: bytes, headers: dict[str, str], _timeout: float) -> int:
        expected = "sha256=" + hmac.new(secret, payload, hashlib.sha256).hexdigest()
        assert headers["X-Fulcrum-Signature"] == expected
        seen_sigs.append(expected)
        return 200

    grok = GrokWebhookAdapter(host="example.invalid", secret=secret, transport=ok_transport)
    res_ok = grok.dispatch(item, batch=[item, _target(51, recipient="grok:main", route="grok")])
    assert res_ok.outcome == "accepted" and len(seen_sigs) == 1

    res_500 = GrokWebhookAdapter(host="example.invalid", secret=secret, transport=lambda *_: 503).dispatch(item)
    assert res_500.outcome == "ambiguous_outcome"

    res_403 = GrokWebhookAdapter(host="example.invalid", secret=secret, transport=lambda *_: 403).dispatch(item)
    assert res_403.outcome == "refused"

    matrix = build_capabilities_matrix({r: "legacy" for r in VALID_ROUTES}, {"codex_local": True}, {})
    assert {row["route"]: row["status"] for row in matrix}["codex_local"] == "limited"
    assert route_for_address("agy:cli-1", agy_mode="cli") == "agy_cli"
    assert route_for_address("codex:r-1", is_remote=True) == "codex_remote"


def test_cli_events_subcommands_emit_valid_json(tmp_path: Path, monkeypatch, capsys) -> None:
    db_path = tmp_path / "cli-events.sqlite3"
    monkeypatch.setenv("FULCRUM_HOME", str(tmp_path))
    monkeypatch.setenv("FULCRUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FULCRUM_CONFIG_DIR", str(tmp_path / "config"))
    _ = StorageLayout.resolve()

    assert cli_main(["events", "dispatch-metrics", "--db", str(db_path)]) == 0
    metrics = json.loads(capsys.readouterr().out)
    assert metrics["empty_queue_ai_calls"] == 0

    assert cli_main(["events", "routes", "--db", str(db_path)]) == 0
    routes = json.loads(capsys.readouterr().out)
    assert len(routes) == 6
