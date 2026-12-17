"""AF_UNIX bridge between the Fulcrum broker/notifier and v0.3.0 event dispatch."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from fulcrum.events import EventDispatcher
from fulcrum.events_adapters import VALID_ROUTES, DispatchTarget

EVENTS_WAKE_SOCKET = "events-wake.sock"
TRIAGE_FEED_SOCKET = "triage-feed.sock"


def pulse_wake_socket(bus_root: Path, *, dgram_sock: socket.socket | None = None) -> None:
    """Send a best-effort non-blocking wakeup byte to the event worker AF_UNIX datagram socket."""
    sock_path = bus_root / EVENTS_WAKE_SOCKET
    if not sock_path.is_socket():
        return
    try:
        if dgram_sock is not None:
            dgram_sock.sendto(b"w", str(sock_path))
            return
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(b"w", str(sock_path))
    except OSError:
        pass


def emit_triage_datagram(
    bus_root: Path,
    payload: dict[str, Any],
    *,
    dgram_sock: socket.socket | None = None,
) -> bool:
    """Best-effort non-blocking metadata tap to out-of-process triage (no-op unless active)."""
    sock_path = bus_root / TRIAGE_FEED_SOCKET
    if not sock_path.is_socket():
        return False
    try:
        raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(raw) > 8192:
            return False
        if dgram_sock is not None:
            dgram_sock.sendto(raw, str(sock_path))
            return True
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(raw, str(sock_path))
            return True
    except (OSError, TypeError, ValueError):
        return False


def route_for_runtime_address(address: str, *, gemini_root: Path | None = None) -> str:
    """Resolve canonical Fulcrum event route from a recipient session address."""
    if ":" not in address:
        raise ValueError(f"Invalid session address {address!r}")
    runtime, _, sid = address.partition(":")
    runtime = runtime.strip().lower()
    if runtime == "codex":
        return "codex_local"
    if runtime == "agy":
        root = gemini_root if gemini_root is not None else (Path.home() / ".gemini")
        cli_db = root / "antigravity-cli" / "conversations" / f"{sid}.db"
        gui_db = root / "antigravity" / "conversations" / f"{sid}.db"
        if sid and cli_db.is_file() and not gui_db.is_file():
            return "agy_cli"
        return "agy_gui"
    if runtime == "grok":
        return "grok"
    if runtime == "muse":
        if address != "muse:mewie":
            raise ValueError(f"Unsupported muse address {address!r}")
        return "muse_mewie"
    raise ValueError(f"Unsupported runtime {runtime!r}")


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
    except Exception:
        conn.close()
        raise
    return conn


def read_route_modes_ro(db_path: Path) -> dict[str, str]:
    """Read route modes read-only; raise on live DB errors instead of failing open to legacy."""
    modes = {route: "legacy" for route in VALID_ROUTES}
    if not db_path.exists() or db_path.stat().st_size == 0:
        return modes
    conn = _connect_ro(db_path)
    try:
        for row in conn.execute("SELECT route, mode FROM routes"):
            route_name = str(row[0])
            mode_val = str(row[1])
            if route_name in modes and mode_val in ("legacy", "observe", "active"):
                modes[route_name] = mode_val
    finally:
        conn.close()
    return modes


def event_handled_message_ids_ro(db_path: Path, message_ids: list[str] | set[str]) -> set[str]:
    """Return message IDs already settled or frozen by v0.3.0 event dispatch (never blind-resend)."""
    if not message_ids or not db_path.exists() or db_path.stat().st_size == 0:
        return set()
    ids = [str(m) for m in message_ids if isinstance(m, str) and m]
    if not ids:
        return set()
    conn = _connect_ro(db_path)
    try:
        handled: set[str] = set()
        for start in range(0, len(ids), 200):
            chunk = ids[start : start + 200]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                f"SELECT message_id FROM dispatches WHERE message_id IN ({placeholders}) "
                "AND (state IN ('adapter_accepted', 'native_started', 'acked', 'replied') "
                "OR outcome_reason IN ('refused', 'max_attempts', 'uncertain', 'uncertain_exhausted', "
                "'suppressed_silent', 'max_hops', 'expired', 'revoked'))"
            )
            for row in conn.execute(sql, chunk):
                handled.add(str(row[0]))
        return handled
    finally:
        conn.close()


class BrokerEventsBridge:
    """Records broker deliveries, acks, and replies into dispatch.sqlite3 over WAL."""

    def __init__(self, bus: Any) -> None:
        self.bus = bus
        self.db_path: Path = bus.root / "dispatch.sqlite3"
        self.gemini_root: Path = bus.layout.home / ".gemini"
        self._lock = threading.RLock()
        self._disp: EventDispatcher | None = None
        self._dgram_sock: socket.socket | None = None
        self._triage_active: bool = False
        self._triage_checked_at: float = -1.0

    def _get_dgram_sock(self) -> socket.socket:
        with self._lock:
            if self._dgram_sock is None:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                sock.setblocking(False)
                self._dgram_sock = sock
            return self._dgram_sock

    def _dispatcher(self) -> EventDispatcher:
        with self._lock:
            if self._disp is None:
                self._disp = EventDispatcher(
                    self.db_path,
                    is_revoked=lambda addr: addr in self.bus.revoked_addresses(),
                )
            return self._disp

    def close(self) -> None:
        with self._lock:
            if self._dgram_sock is not None:
                try:
                    self._dgram_sock.close()
                except OSError:
                    pass
                self._dgram_sock = None
            if self._disp is not None:
                self._disp.close()
                self._disp = None

    def route_mode(self, target: str) -> str:
        if target in ("all", "broadcast"):
            return "legacy"
        try:
            route = route_for_runtime_address(target, gemini_root=self.gemini_root)
        except ValueError:
            return "legacy"
        return read_route_modes_ro(self.db_path).get(route, "legacy")

    def on_delivery(
        self,
        sender: str,
        recipient: str,
        message_id: str,
        correlation_id: str,
        hop: int,
        created_at_epoch: float,
        expires_at_epoch: float,
        *,
        notification_policy: str,
        is_reply: bool = False,
        parent_id: str | None = None,
        body: str | None = None,
    ) -> None:
        try:
            route = route_for_runtime_address(recipient, gemini_root=self.gemini_root)
        except ValueError:
            # Non-event runtimes (e.g. claude/gemini/chatgpt) remain inbox-only without failing delivery.
            return
        disp = self._dispatcher()
        if is_reply and parent_id:
            disp.record_reply(parent_id, sender, at=created_at_epoch)
        expect_reply = (not is_reply) and (notification_policy == "wake")
        target = DispatchTarget(
            message_id=message_id,
            recipient=recipient,
            route=route,
            event_type="wake",
            sender=sender,
            correlation_id=correlation_id,
            hop=int(hop),
            created_at_epoch=float(created_at_epoch),
            expires_at_epoch=float(expires_at_epoch),
        )
        disp.persist_intent(
            target,
            event_type="wake",
            expect_reply=expect_reply,
            is_receipt=(notification_policy != "wake"),
            is_terminal_reply=False,
            source_type="bus.v1",
            signal=True,
            now=created_at_epoch,
        )
        dgram_sock = self._get_dgram_sock()
        pulse_wake_socket(self.bus.root, dgram_sock=dgram_sock)
        if body is not None:
            now_mono = time.monotonic()
            if (now_mono - self._triage_checked_at) >= 0.05 or self._triage_checked_at < 0.0:
                self._triage_active = (self.bus.root / TRIAGE_FEED_SOCKET).is_socket()
                self._triage_checked_at = now_mono
            if self._triage_active and not emit_triage_datagram(
                self.bus.root,
                {
                    "message_id": message_id,
                    "correlation_id": correlation_id,
                    "sender": sender,
                    "recipient": recipient,
                    "body": body[:2048],
                    "created_at_epoch": float(created_at_epoch),
                    "expires_at_epoch": float(expires_at_epoch),
                    "hop": int(hop),
                    "awaiting_reply": expect_reply,
                },
                dgram_sock=dgram_sock,
            ):
                self._triage_active = False

    def on_ack(self, recipient: str, message_id: str) -> None:
        disp = self._dispatcher()
        disp.record_ack(message_id, recipient)
        pulse_wake_socket(self.bus.root, dgram_sock=self._get_dgram_sock())


def recover_signed_inbox(bus: Any, disp: EventDispatcher, *, now: float | None = None) -> int:
    """Reconcile any unread signed bus.v1 envelopes on disk not yet recorded in dispatch.sqlite3."""
    from fulcrum.bus import InvalidSignature, verify_delivery

    ts = time.time() if now is None else float(now)
    inbox_dir: Path = bus.layout.inbox_dir
    if not inbox_dir.is_dir():
        return 0
    peers = bus.peers()
    gemini_root = bus.layout.home / ".gemini"
    with disp._lock:
        assert disp.conn is not None
        known = {
            (str(r[0]), str(r[1]))
            for r in disp.conn.execute("SELECT message_id, recipient FROM dispatches WHERE event_type = 'wake'")
        }
    recovered = 0
    for rt_dir in sorted(inbox_dir.iterdir()):
        if rt_dir.is_symlink() or not rt_dir.is_dir():
            continue
        for box in sorted(rt_dir.iterdir()):
            if box.is_symlink() or not box.is_dir():
                continue
            addr = f"{rt_dir.name}:{box.name}"
            if addr not in peers:
                continue
            for env_path in box.glob("*.json"):
                if env_path.is_symlink() or not env_path.is_file():
                    continue
                mid = env_path.stem
                if (mid, addr) in known:
                    continue
                try:
                    raw = json.loads(env_path.read_text(encoding="utf-8"))
                    frame = verify_delivery(raw, addr, mid, peers)
                except (OSError, ValueError, KeyError, TypeError, OverflowError, InvalidSignature):
                    continue
                if frame.get("recipient_identity") != peers.get(addr):
                    continue
                if float(frame["expires_at_epoch"]) <= ts:
                    continue
                if raw.get("acked") or (frame.get("ack_policy") == "signed-v1" and bus.acknowledgment(addr, addr, mid)):
                    continue
                try:
                    route = route_for_runtime_address(addr, gemini_root=gemini_root)
                except ValueError:
                    continue
                policy = str(frame.get("notification_policy") or "queue")
                is_reply = bool(frame.get("in_reply_to"))
                target = DispatchTarget(
                    message_id=mid,
                    recipient=addr,
                    route=route,
                    event_type="wake",
                    sender=str(frame["from"]["address"]),
                    correlation_id=str(frame["correlation_id"]),
                    hop=int(frame.get("hop") or 1),
                    created_at_epoch=float(frame["created_at_epoch"]),
                    expires_at_epoch=float(frame["expires_at_epoch"]),
                )
                disp.persist_intent(
                    target,
                    expect_reply=(not is_reply) and (policy == "wake"),
                    is_receipt=(policy != "wake"),
                    is_terminal_reply=False,
                    signal=True,
                    now=ts,
                )
                recovered += 1
    return recovered
