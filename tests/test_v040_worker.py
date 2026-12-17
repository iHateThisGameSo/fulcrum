"""Out-of-process triage daemon, broker tap, and CLI control tests (v0.4.0)."""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

from fulcrum.broker import Router
from fulcrum.bus import Bus
from fulcrum.cli import main as cli_main
from fulcrum.storage import StorageLayout
from fulcrum.triage_worker import (
    TRIAGE_FEED_SOCKET,
    TriageDaemon,
    _parse_feed_item,
    main as worker_main,
    query_triage_ctl,
)


def _setup_env(tmp_path: Path, monkeypatch) -> StorageLayout:
    monkeypatch.setenv("FULCRUM_HOME", str(tmp_path))
    monkeypatch.setenv("FULCRUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FULCRUM_CONFIG_DIR", str(tmp_path / "config"))
    return StorageLayout.resolve()


def test_out_of_process_triage_daemon_hot_disable_and_cli_controls(tmp_path: Path, monkeypatch, capsys) -> None:
    layout = _setup_env(tmp_path, monkeypatch)
    bus = Bus(layout)
    sender = "agy:00000000-0000-4000-8000-000000000001"
    codex = "codex:00000000-0000-4000-8000-000000000002"
    bus.change(sender)
    bus.change(codex)

    # Stopped daemon fails closed with mode=off, running=False without failing CLI.
    assert cli_main(["triage", "status"]) == 0
    offline = json.loads(capsys.readouterr().out)
    assert offline["running"] is False and offline["mode"] == "off"
    assert cli_main(["triage", "set-mode", "off"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "off"
    assert cli_main(["triage", "set-mode", "observe"]) == 1
    capsys.readouterr()

    daemon = TriageDaemon(bus.root, initial_mode="observe", poll_interval_s=0.02)
    stop = threading.Event()

    def _serve() -> None:
        while not stop.is_set():
            daemon.step(timeout_s=0.02)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    router = Router(bus)
    try:
        # Malformed/oversized/NaN feed datagrams fail closed without crashing daemon.
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as raw_sock:
            raw_sock.sendto(b"{not-json", str(bus.root / TRIAGE_FEED_SOCKET))
            raw_sock.sendto(b"x" * 9000, str(bus.root / TRIAGE_FEED_SOCKET))
        assert _parse_feed_item(b'{"message_id":"m1","correlation_id":"c","sender":"a","recipient":"b","body":"hi","created_at_epoch":NaN,"expires_at_epoch":100,"hop":1,"awaiting_reply":false}') is None

        # Broker dispatch completes while daemon sits in observe mode; suggestions remain empty in observe.
        r1 = router.route(sender, {"action": "send", "to": codex, "body": "URGENT P0 production database outage blocking writes"})
        capsys.readouterr()
        assert codex in r1["delivered"]
        deadline = time.monotonic() + 2.0
        processed = 0
        while time.monotonic() < deadline:
            assert cli_main(["triage", "status"]) == 0
            st = json.loads(capsys.readouterr().out)
            processed = st["processed"]
            if processed >= 1:
                break
            time.sleep(0.03)
        assert processed >= 1
        assert cli_main(["triage", "suggestions"]) == 0
        assert json.loads(capsys.readouterr().out)["suggestions"] == []

        # Promote triage -> suggest: suggestions appear for urgent items without altering bus delivery.
        assert cli_main(["triage", "set-mode", "suggest"]) == 0
        capsys.readouterr()
        router.route(sender, {"action": "send", "to": codex, "body": "Rollback production billing checkout immediately"})
        capsys.readouterr()
        deadline = time.monotonic() + 2.0
        suggestions = []
        while time.monotonic() < deadline:
            assert cli_main(["triage", "suggestions"]) == 0
            suggestions = json.loads(capsys.readouterr().out)["suggestions"]
            if suggestions:
                break
            time.sleep(0.03)
        assert len(suggestions) >= 1 and suggestions[0]["is_urgent"] is True

        # Hot-switch triage -> off: unlinks triage-feed.sock and clears suggestions without touching broker.
        assert cli_main(["triage", "set-mode", "off"]) == 0
        st_off = json.loads(capsys.readouterr().out)
        assert st_off["mode"] == "off"
        assert not (bus.root / TRIAGE_FEED_SOCKET).exists()
        assert cli_main(["triage", "suggestions"]) == 0
        assert json.loads(capsys.readouterr().out)["suggestions"] == []
        assert query_triage_ctl(bus.root, {"cmd": "unknown"})["ok"] is False
    finally:
        router.events.close()
        stop.set()
        thread.join(timeout=2.0)
        daemon.close()

    # Single-shot --once entrypoint starts cleanly in default off mode and exits 0.
    assert worker_main(["--once"]) == 0
