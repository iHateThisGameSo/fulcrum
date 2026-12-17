"""End-to-end live integration tests for v0.3.0 Broker, Notifier, EventsWorker, and CLI cutover."""

from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import threading
import time
from pathlib import Path

from fulcrum.broker import Router
from fulcrum.broker_events import pulse_wake_socket, recover_signed_inbox, route_for_runtime_address
from fulcrum.bus import Bus
from fulcrum.cli import main as cli_main
from fulcrum.events import EventDispatcher
from fulcrum.events_adapters import AdapterResult, DispatchTarget, GrokWebhookAdapter
from fulcrum.events_worker import _open_wake_dgram_socket, main as worker_main
from fulcrum.notify import Effects, new_state, run_cycle
from fulcrum.notify_plan import plan, scan
from fulcrum.storage import StorageLayout


def _setup_env(tmp_path: Path, monkeypatch) -> StorageLayout:
    monkeypatch.setenv("FULCRUM_HOME", str(tmp_path))
    monkeypatch.setenv("FULCRUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FULCRUM_CONFIG_DIR", str(tmp_path / "config"))
    return StorageLayout.resolve()


def test_router_events_cutover_observe_active_ack_reply_and_revert(tmp_path: Path, monkeypatch) -> None:
    layout = _setup_env(tmp_path, monkeypatch)
    bus = Bus(layout)
    sender = "agy:00000000-0000-4000-8000-000000000001"
    codex = "codex:00000000-0000-4000-8000-000000000002"
    grok = "grok:alpha"
    for addr in (sender, codex, grok):
        bus.change(addr)

    wake_calls: list[str] = []
    router = Router(bus)
    router.wakes.dispatch = lambda target, _s, mid: (wake_calls.append(f"{target}:{mid}") or "queue-accepted")
    try:
        # 1. Default 'legacy' route: Router records dispatch intent AND still runs WakeQueue.
        r1 = router.route(sender, {"action": "send", "to": codex, "body": "Legacy phase", "correlation": "c-leg"})
        m1 = r1["delivered"][codex]
        assert len(wake_calls) == 1
        rec1 = router.events._dispatcher().get_record(m1, codex)
        assert rec1 is not None and rec1["state"] == "queued" and rec1["expect_reply"] == 1

        # Acknowledge through Router.route -> updates dispatches.state == 'acked'.
        router.route(codex, {"action": "ack", "id": m1})
        rec1_acked = router.events._dispatcher().get_record(m1, codex)
        assert rec1_acked is not None and rec1_acked["state"] == "acked"

        # 2. Switch codex_local -> 'observe' via CLI: WakeQueue still delivers; observe_decisions logs decision.
        assert cli_main(["events", "set-mode", "codex_local", "observe"]) == 0
        r2 = router.route(sender, {"action": "send", "to": codex, "body": "Observe phase", "correlation": "c-obs"})
        m2 = r2["delivered"][codex]
        assert len(wake_calls) == 2

        # 3. Switch codex_local -> 'active' via CLI: WakeQueue MUST skip attempt and recover!
        assert cli_main(["events", "set-mode", "codex_local", "active"]) == 0
        r3 = router.route(sender, {"action": "send", "to": codex, "body": "Active phase", "correlation": "c-act"})
        m3 = r3["delivered"][codex]
        assert r3["notification"] == "events-queued"
        assert r3["wake_status"] == "events-active"
        assert len(wake_calls) == 2

        # Reply on m2 goes to agy_gui (still 'legacy'), so WakeQueue handles the reply wake while skipping active codex_local.
        r_rep = router.route(codex, {"action": "reply", "id": m2, "body": "Handled"})
        m_rep = r_rep["delivered"][sender]
        disp = router.events._dispatcher()
        rec2_rep = disp.get_record(m2, codex)
        rec_rep = disp.get_record(m_rep, sender)
        assert rec2_rep is not None and rec2_rep["state"] == "replied"
        assert rec_rep is not None and rec_rep["expect_reply"] == 0
        assert disp.record_reply(m_rep, sender) is False
        assert len(wake_calls) == 3 and not any(m3 in c for c in wake_calls)

        # WakeQueue.recover skips active codex_local target completely.
        router.wakes.recover()
        assert len(wake_calls) == 3 and not any(m3 in c for c in wake_calls)

        # Active route dispatches once via EventDispatcher; revert restores legacy mode cleanly.
        class _AcceptAdapter:
            route_name = "codex_local"

            def dispatch(self, item: DispatchTarget, batch=None) -> AdapterResult:
                return AdapterResult(outcome="accepted", reason="ok")

            def probe_status(self, item: DispatchTarget):
                return None

        disp._adapters["codex_local"] = _AcceptAdapter()
        assert disp.run_once(now=time.time()) == 1
        rec3 = disp.get_record(m3, codex)
        assert rec3 is not None and rec3["state"] == "adapter_accepted"

        assert cli_main(["events", "revert", "codex_local"]) == 0
        assert disp.route_modes()["codex_local"] == "legacy"
    finally:
        router.events.close()


def test_notify_skips_active_grok_route_while_worker_delivers_stripe_webhook(tmp_path: Path, monkeypatch) -> None:
    layout = _setup_env(tmp_path, monkeypatch)
    secret_path = layout.config_dir / "grok-webhook.secret"
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    secret_bytes = b"top-secret-hmac-key"
    secret_path.write_bytes(secret_bytes)

    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            sig_hdr = self.headers["X-Fulcrum-Signature"]
            ts_str, _, v1 = sig_hdr.partition(",")
            t_val = int(ts_str.split("=", 1)[1])
            expected = hmac.new(secret_bytes, f"{t_val}.".encode() + raw, hashlib.sha256).hexdigest()
            assert v1 == f"v1={expected}"
            received.append(json.loads(raw.decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg_file = layout.config_dir / "notify.json"
        cfg = {
            "recipients": "enrolled",
            "peers_file": "",
            "webhook_url": f"http://127.0.0.1:{port}/hook",
            "secret_file": "~/.config/fulcrum/grok-webhook.secret",
            "grok_names": ["alpha"],
            "fresh_seconds": 7200,
            "reminder_seconds": 0,
            "preview_chars": 0,
            "webhook_timeout": 5,
            "agent_grace_seconds": 600,
            "agent_cooldown_seconds": 1800,
            "codex_wake": "log",
            "codex_bin": "codex",
            "codex_socket": "",
            "done_retention_seconds": 3600,
            "backoff_max_seconds": 60,
        }
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

        bus = Bus(layout)
        sender = "agy:00000000-0000-4000-8000-000000000001"
        grok = "grok:alpha"
        grok_excluded = "grok:beta"
        for addr in (sender, grok, grok_excluded):
            bus.change(addr)

        # Deliver signed message onto disk directly via Bus.send without Router, testing recover_signed_inbox too.
        sent = bus.send(sender, grok, "Hello Grok active", correlation="c-grok")
        mid = sent["delivered"][grok]

        # Set grok -> 'active': notify.run_cycle must skip grok:alpha completely (0 webhook posts).
        assert cli_main(["events", "set-mode", "grok", "active"]) == 0
        notify_paths = {
            "inbox": layout.inbox_dir,
            "state": tmp_path / "notify-state",
            "config": cfg_file,
        }
        unread, _, _ = scan(layout.inbox_dir, new_state(), cfg, time.time())
        decision = plan(unread, new_state(), cfg, time.time(), inbox=layout.inbox_dir)
        assert decision["excluded_by_active_events"] == {grok: 1}
        summary = run_cycle(notify_paths, cfg, Effects(cfg))
        assert summary["notified"] == 0 and summary["excluded_by_active_events"] == {grok: 1}
        assert received == []

        # Out-of-process fulcrum-events --once recovers signed inbox and sends one Stripe-style webhook.
        assert worker_main(["--once", "--config", str(cfg_file)]) == 0
        assert len(received) == 1
        assert received[0]["source"] == "fulcrum-notify"
        assert [m["message_id"] for m in received[0]["messages"]] == [mid]

        # GrokWebhookAdapter refuses recipients filtered out by grok_names cleanly.
        excluded_target = DispatchTarget(
            message_id="00000000-0000-4000-8000-000000000099",
            recipient=grok_excluded,
            route="grok",
            event_type="wake",
            sender=sender,
            correlation_id="c-ex",
            hop=1,
            created_at_epoch=time.time(),
            expires_at_epoch=time.time() + 3600,
        )
        res = GrokWebhookAdapter.from_notify_config(cfg, secret_dir=layout.config_dir).dispatch(excluded_target)
        assert res.outcome == "refused" and res.reason == "excluded_by_grok_names"
    finally:
        server.shutdown()
        server.server_close()


def test_wake_dgram_socket_and_runtime_address_routing(tmp_path: Path, monkeypatch) -> None:
    layout = _setup_env(tmp_path, monkeypatch)
    bus = Bus(layout)
    gem = tmp_path / ".gemini"
    cli_sid = "11111111-1111-4111-8111-111111111111"
    gui_sid = "22222222-2222-4222-8222-222222222222"
    (gem / "antigravity-cli" / "conversations").mkdir(parents=True)
    (gem / "antigravity-cli" / "conversations" / f"{cli_sid}.db").write_text("", encoding="utf-8")
    (gem / "antigravity" / "conversations").mkdir(parents=True)
    (gem / "antigravity" / "conversations" / f"{gui_sid}.db").write_text("", encoding="utf-8")

    assert route_for_runtime_address(f"agy:{cli_sid}", gemini_root=gem) == "agy_cli"
    assert route_for_runtime_address(f"agy:{gui_sid}", gemini_root=gem) == "agy_gui"
    assert route_for_runtime_address("muse:mewie") == "muse_mewie"

    sock_path = bus.root / "events-wake.sock"
    sock = _open_wake_dgram_socket(sock_path)
    disp = EventDispatcher(bus.root / "dispatch.sqlite3", safety_reconcile_s=5.0, extra_wake_fd=sock.fileno())
    try:
        # Pulsing the AF_UNIX socket wakes EventDispatcher.wait_for_work immediately.
        t0 = time.monotonic()
        pulse_wake_socket(bus.root)
        assert disp.wait_for_work(now=time.time()) is True
        assert time.monotonic() - t0 < 1.0
        assert recover_signed_inbox(bus, disp) == 0
    finally:
        disp.close()
        sock.close()
