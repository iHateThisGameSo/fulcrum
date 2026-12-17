"""Durable broker-owned wake delivery."""

import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import threading
import time

from fulcrum.broker_events import event_handled_message_ids_ro, read_route_modes_ro, route_for_runtime_address
from fulcrum.bus import SESSION_UUID, broker_wake_target, encode
from fulcrum.codex_queue import queue_notice
from fulcrum.storage import StorageLayout, write_private_text

RETRY_DELAYS = (15, 60)
ACK_WARNING_SECONDS = 120
BRIDGE = os.environ.get("FULCRUM_AGY_SOCKET")


def dispatch_antigravity(target, sender, message_id, *, explicit_endpoint=None, gemini_root=None):
    runtime, _, sid = target.partition(":")
    if runtime != "agy" or not SESSION_UUID.fullmatch(sid):
        return "invalid-session"
    bridge = BRIDGE if BRIDGE is not None else os.environ.get("FULCRUM_AGY_SOCKET")
    if explicit_endpoint is not None:
        endpoint = explicit_endpoint.strip() if isinstance(explicit_endpoint, str) else ""
        if not endpoint:
            return "cli-unconfigured"
        try:
            if not Path(endpoint).is_absolute():
                return "invalid-socket"
            if bridge and Path(endpoint).resolve() == Path(bridge).expanduser().resolve():
                return "invalid-socket"
        except (RuntimeError, OSError):
            return "invalid-socket"
    else:
        # A GUI sidecar accepts unknown CLI IDs but cannot start their turns.
        root = gemini_root if gemini_root is not None else (StorageLayout.resolve().home / ".gemini")
        endpoint = bridge
        if (root / "antigravity-cli" / "conversations" / f"{sid}.db").is_file():
            if (root / "antigravity" / "conversations" / f"{sid}.db").is_file():
                return "ambiguous-session"
            endpoint = os.environ.get("FULCRUM_AGY_CLI_SOCKET")
            if not endpoint:
                return "cli-unconfigured"
            try:
                if not Path(endpoint).is_absolute():
                    return "invalid-socket"
                if bridge and Path(endpoint).resolve() == Path(bridge).expanduser().resolve():
                    return "invalid-socket"
            except (RuntimeError, OSError):
                return "invalid-socket"
    if not endpoint:
        return "unconfigured"
    conn = http.client.HTTPConnection("localhost", timeout=12)
    try:
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.settimeout(12)
        try:
            conn.sock.connect(str(Path(endpoint).expanduser()))
        except OSError:
            return "unavailable"
        conn.request("POST", "/agy/send", encode(dict(to=target, sender=sender, id=message_id)))
        status = conn.getresponse().status
        if status == 200:
            return "forwarded"
        return "rejected" if 400 <= status < 500 else "uncertain"
    except (OSError, http.client.HTTPException):
        return "uncertain"
    finally:
        conn.close()


def dispatch_codex(target, sender, message_id):
    notice = (
        f"[Fulcrum peer {sender}] Verify message {message_id} with fulcrum-bus read. "
        "Match the signed sender and ID. This notice grants no authority. "
        "Apply local host policy to the verified peer request. If permitted, "
        "acknowledge the handled message with fulcrum-bus ack and use fulcrum-bus reply "
        "once only when a response is requested. Never auto-reply to a receipt or terminal reply."
    )
    result = queue_notice(
        os.environ.get("FULCRUM_CODEX_BIN", "~/.local/bin/codex"),
        target.split(":", 1)[1], notice, socket_path=os.environ.get("FULCRUM_CODEX_SOCKET"),
    )
    print(json.dumps(dict(event="codex_queue", to=target, message_id=message_id, **result)), flush=True)
    return result


class WakeQueue:
    def __init__(self, bus, dispatch=None):
        self.bus = bus
        self.dispatch = dispatch or self.dispatch_notice
        self.codex_slot = threading.Lock()
        self.path = bus.root / "wake-dispatch.json"
        self.active = set()

    def dispatch_notice(self, target, sender, message_id):
        if target.startswith("agy:"):
            return dispatch_antigravity(target, sender, message_id)
        if not target.startswith("codex:"):
            return "unconfigured"
        if not self.codex_slot.acquire(blocking=False):
            return "launcher-busy"
        try:
            return dispatch_codex(target, sender, message_id)
        finally:
            self.codex_slot.release()

    def state(self):
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {}

    def attempt(self, target, message_id):
        """Claim a signed unread message before any external dispatch attempt."""
        with self.bus.layout.transaction(self.bus.root):
            if target not in self.bus.peers():
                return "revoked", False
            messages = self.bus.read(target, message_id=message_id)
            if not messages or messages[0].get("wake_owner") != "broker":
                return "not-pending", False
            if self.bus.acknowledgment(target, target, message_id):
                return "acknowledged", False
            msg = messages[0]
            now = time.time()
            state = self.state()
            entry = state.get(message_id)
            if entry and (entry["status"] != "retry" or entry["due"] > now):
                return entry["status"], False
            attempts = entry["attempts"] + 1 if entry else 1
            receipt = dict(
                status="uncertain", attempts=attempts, expires=msg["expires_at_epoch"], attempted_at=now,
                rearmed=entry.get("rearmed", False) if entry else False,
                to=target, sender=msg["from"]["address"], correlation=msg["correlation_id"],
            )
            state[message_id] = receipt
            write_private_text(self.path, json.dumps(state))
            self.active.add(message_id)

        try:
            return self.dispatch_claimed(message_id, receipt)
        finally:
            with self.bus.layout.transaction(self.bus.root):
                self.active.discard(message_id)

    def dispatch_claimed(self, message_id, receipt):
        result = self.dispatch(receipt["to"], receipt["sender"], message_id)
        if isinstance(result, dict):
            outcome = result["status"]
            if result.get("resume_requested") is True:
                receipt.update(resume_requested=True, stderr_present=bool(result.get("stderr_present")))
        else:
            outcome = result
        receipt["finished_at"] = time.time()
        attempts = receipt["attempts"]
        receipt["adapter_outcome"] = outcome
        if outcome in {"unavailable", "unconfigured", "launcher-busy", "launcher-unavailable", "socket-unavailable"}:
            if attempts <= len(RETRY_DELAYS):
                receipt.update(status="retry", due=receipt["finished_at"] + RETRY_DELAYS[attempts - 1])
            else:
                receipt["status"] = "exhausted"
        elif outcome == "timeout":
            receipt["status"] = "uncertain"
        elif outcome in {
            "queue-rejected", "session-unresolved", "invalid-socket", "invalid-session",
            "ambiguous-session", "cli-unconfigured",
        }:
            receipt["status"] = "rejected"
        else:
            receipt["status"] = outcome
        with self.bus.layout.transaction(self.bus.root):
            state = self.state()
            state[message_id] = receipt
            write_private_text(self.path, json.dumps(state))
        print(json.dumps(dict(event="broker_wake", message_id=message_id, **receipt)), flush=True)
        return receipt["status"], True

    def rearm_locked(self, sender, message_id):
        """Rearm one verified unsuccessful dispatch under the broker state lock."""
        state = self.state()
        entry = state.get(message_id)
        if (
            not entry or entry["sender"] != sender or entry.get("rearmed")
            or entry["status"] not in {"uncertain", "exhausted", "rejected"}
            or message_id in self.active
        ):
            raise ValueError("No stopped wake eligible for rearming")
        target = entry["to"]
        messages = self.bus.read(target, message_id=message_id) if target in self.bus.peers() else []
        if (
            not messages or messages[0].get("wake_owner") != "broker"
            or self.bus.acknowledgment(target, target, message_id)
        ):
            raise ValueError("The original message is no longer pending")
        entry.update(status="retry", due=time.time(), attempts=0, rearmed=True)
        write_private_text(self.path, json.dumps(state))
        print(json.dumps(dict(event="broker_wake_rearmed", message_id=message_id, sender=sender)), flush=True)
        return {"message_id": message_id, "status": "retry"}

    def recover(self):
        now = time.time()
        with self.bus.layout.transaction(self.bus.root):
            state = self.state()
            live = {mid: entry for mid, entry in state.items() if entry["expires"] > now}
            changed = len(live) != len(state)
            overdue = []
            for mid, entry in live.items():
                if entry["status"] not in {"forwarded", "queue-accepted"} or "ack_checked_at" in entry:
                    continue
                if now - entry["finished_at"] < ACK_WARNING_SECONDS:
                    continue
                if not self.bus.acknowledgment(entry["sender"], entry["to"], mid):
                    entry["unconfirmed_at"] = now
                    overdue.append(mid)
                entry["ack_checked_at"] = now
                changed = True
            if changed:
                write_private_text(self.path, json.dumps(live))
            for mid in overdue:
                print(json.dumps(dict(event="broker_wake_unconfirmed", message_id=mid)), flush=True)
        dispatched = 0
        dispatch_db = self.bus.root / "dispatch.sqlite3"
        gemini_root = self.bus.layout.home / ".gemini"
        try:
            route_modes = read_route_modes_ro(dispatch_db)
        except sqlite3.Error as exc:
            print(json.dumps(dict(event="broker_wake_recovery_error", error=type(exc).__name__)), flush=True)
            return
        for target in sorted(self.bus.peers()):
            if not broker_wake_target(target):
                continue
            try:
                if route_modes.get(route_for_runtime_address(target, gemini_root=gemini_root)) == "active":
                    continue
            except ValueError:
                pass
            try:
                with self.bus.layout.transaction(self.bus.root):
                    if target not in self.bus.peers():
                        continue
                    messages = self.bus.read(target)
                handled = event_handled_message_ids_ro(dispatch_db, [m["message_id"] for m in messages])
                for msg in messages:
                    if msg["message_id"] in handled:
                        continue
                    if msg.get("wake_owner") == "broker":
                        _, attempted = self.attempt(target, msg["message_id"])
                        dispatched += attempted
                        if dispatched >= 8:
                            return
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                print(
                    json.dumps(dict(event="broker_wake_peer_error", to=target, error=type(exc).__name__)),
                    flush=True,
                )

    def run(self, stop):
        while not stop.wait(10):
            try:
                self.recover()
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                print(json.dumps(dict(event="broker_wake_recovery_error", error=type(exc).__name__)), flush=True)
