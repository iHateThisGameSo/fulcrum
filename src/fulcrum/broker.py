"""Local conversation broker. The shared Linux account remains a trust boundary."""

import argparse
import collections
import json
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import struct
import sys
import threading
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fulcrum.storage import write_private_text
from fulcrum.bus import MEWIE, Bus, StorageLayout, broker_wake_target, canonical, encode
from fulcrum.wake import WakeQueue

MAX = 65536


def receive(stream):
    line = stream.readline(MAX + 1)
    if not line.endswith(b"\n") or len(line) > MAX:
        raise ValueError("Bad packet")
    return json.loads(line)


def request(bus, address, command):
    try:
        return _request_once(bus, address, command)
    except ValueError as exc:
        if command["action"] != "read" or str(exc) != "Bad packet":
            raise
    # A read has no effect to replay. A send or acknowledgment may already have committed.
    return _request_once(bus, address, command)


def _request_once(bus, address, command):
    key = bus.authenticate(address)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(45)
        sock.connect(str(bus.root / "broker.sock"))
        with sock.makefile("rb") as reader:
            challenge = receive(reader)["challenge"]
            data = dict(address=address, command=command, challenge=challenge)
            sock.sendall(encode([data, key.sign(encode(data)).hex()]) + b"\n")
            response = json.loads(reader.readline(8388608))
            if "error" in response:
                raise ValueError(response["error"])
            return response["result"]


def runtime_of(pid):
    names = {
        "codex": "codex",
        "grok-bot": "grok",
        "antigravity": "agy",
        "language_server": "agy",
        "agy": "agy",
        "agy-raw": "agy",
    }
    for _ in range(24):
        if pid <= 1:
            break
        stat = (Path("/proc") / str(pid) / "stat").read_text()
        name, tail = stat.split("(", 1)[1].rsplit(")", 1)
        if name in names:
            return names[name]
        pid = int(tail.split()[1])
    raise ValueError("No supported runtime found. Use a direct bot shell.")


def verify(peers, runtime, challenge, packet):
    data, proof = packet
    addr = canonical(data["address"])
    if data["challenge"] != challenge or addr.split(":")[0] != runtime:
        raise ValueError("Invalid session binding")
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(peers[addr])).verify(
        bytes.fromhex(proof), encode(data)
    )
    return addr, data["command"]


class Router:
    def __init__(self, bus):
        self.bus = bus
        self.lock = threading.Lock()
        self.traffic = collections.defaultdict(collections.deque)
        self.state = bus.root / "routing.json"
        self.wakes = WakeQueue(bus)

    def route(self, addr, cmd, *, signer=None):
        with self.lock, self.bus.layout.transaction(self.bus.root):
            if addr not in self.bus.peers():
                raise ValueError("Revoked")
            action = cmd["action"]
            if addr == MEWIE:
                if signer is None or signer.public != self.bus.peers()[addr]:
                    raise ValueError("External identity changed")
                from fulcrum.mewie import validate_command
                validate_command(cmd)
                if action == "bind":
                    return dict(bound=addr)
                if cmd.get("to") == "all":
                    raise ValueError("Direct messages only")
            if addr.startswith("grok:"):
                cmd = cmd.copy()
                digest = cmd.pop("binding", "")
                if not re.fullmatch("[0-9a-f]{64}", digest):
                    raise ValueError("Missing conversation binding")
                path = self.bus.root / "grok-bindings.json"
                bindings = json.loads(path.read_text()) if path.exists() else {}
                if action == "bind":
                    if digest not in bindings and addr not in bindings.values():
                        bindings[digest] = addr
                        write_private_text(path, json.dumps(bindings))
                    if bindings.get(digest) != addr:
                        raise ValueError("Conversation already bound or address in use")
                    return dict(bound=addr)
                if bindings.get(digest) != addr:
                    raise ValueError("Unpaired Grok conversation")
            if action == "peers":
                return sorted(self.bus.peers())
            if action == "read":
                return self.bus.read(addr, history=cmd.get("history", False), signer=signer)
            if action == "ack":
                return self.bus.read(addr, ack=cmd["id"], signer=signer)
            if action == "ack-receipt":
                return self.bus.acknowledgment(addr, canonical(cmd["recipient"]), cmd["id"])
            if action == "wake-retry":
                if cmd.get("confirmed_not_forwarded") is not True:
                    raise ValueError("Confirm the original notification was not forwarded")
                return self.wakes.rearm_locked(addr, cmd["id"])
            if action == "wake-status":
                receipt = self.wakes.state().get(cmd["id"])
                if receipt and addr in (receipt["sender"], receipt["to"]):
                    delivery = self.bus.original_delivery(addr, receipt["to"], cmd["id"])
                    if not delivery or (delivery[0], delivery[2]) != (receipt["sender"], receipt["correlation"]):
                        return None
                    ack = self.bus.acknowledgment(addr, receipt["to"], cmd["id"])
                    return dict(receipt, acknowledged=ack is not None)
                return None
            parent = None
            if action == "reply" and not set(cmd) - {"action", "id", "body", "ttl", "wake"}:
                parent, previous = self.bus.prepare_reply(addr, cmd["id"], cmd["body"], signer=signer)
                target = parent["from"]["address"]
                corr = parent["correlation_id"]
                if previous:
                    return dict(
                        correlation=corr, delivered={target: previous["message_id"]}, hop=previous["hop"],
                        notification_policy="wake", duplicate=True,
                    )
            elif action == "send" and not set(cmd) - {"action", "to", "body", "correlation", "ttl", "wake"}:
                target = cmd["to"]
                corr = cmd.get("correlation") or secrets.token_hex(16)
            else:
                raise ValueError("Unsupported command or routing override")
            if not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", corr):
                raise ValueError("Bad correlation")
            requested_wake = cmd.get("wake")
            if requested_wake is not None and type(requested_wake) is not bool:
                raise ValueError("Invalid wake preference")
            now = time.time()
            state = json.loads(self.state.read_text()) if self.state.exists() else {}
            state = {k: v for k, v in state.items() if v["expires"] > now}
            thread = state.get(corr, dict(hop=0, expires=now + 2592000))
            if parent:
                thread["hop"] = max(thread["hop"], parent["hop"])
            if thread["hop"] >= 4:
                raise ValueError("Conversation hop limit")
            # A queue-only broadcast can consume the entire window, even in large directories.
            capacity = 24
            count = min(capacity, max(1, len(self.bus.peers()) - 1)) if target == "all" else 1
            window = self.traffic[addr]
            while window and window[0] < now - 60:
                window.popleft()
            if len(window) + count > capacity:
                raise ValueError("Rate limit")
            ttl = cmd.get("ttl", 604800)
            if type(ttl) is not int or not isinstance(cmd["body"], str):
                raise ValueError("Bad payload")
            # Older clients send wake=False even when the user omitted the flag.
            result = self.bus.send(
                addr, target, cmd["body"], corr, ttl, hop=thread["hop"] + 1, broker_wake=True,
                in_reply_to=parent["message_id"] if parent else None, signer=signer,
            )
            thread["hop"] += 1
            thread["expires"] = now + 2592000
            state[corr] = thread

            write_private_text(self.state, json.dumps(state))
            window.extend([now] * count)
            result["hop"] = thread["hop"]
            print(json.dumps(dict(sender=addr, to=target, **result)), flush=True)
        if result["notification_policy"] == "wake":
            message_id = result["delivered"][target]
            if broker_wake_target(target):
                status, _ = self.wakes.attempt(target, message_id)
                result["notification"] = status if status in {"forwarded", "queue-accepted"} else "inbox"
                result["wake_status"] = status
            else:
                result["notification"] = "inbox"
            print(
                json.dumps(
                    dict(
                        event="wake_dispatch",
                        sender=addr,
                        to=target,
                        message_id=message_id,
                        correlation=corr,
                        notification=result["notification"],
                    )
                ),
                flush=True,
            )
        return result


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(5)
        try:
            pid, uid, _ = struct.unpack(
                "3i",
                self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12),
            )
            if uid != os.getuid():
                return
            nonce = secrets.token_hex(32)
            self.wfile.write(encode(dict(challenge=nonce)) + b"\n")
            packet = receive(self.rfile)
            router = self.server.router
            addr, cmd = verify(router.bus.peers(), runtime_of(pid), nonce, packet)
            reply = dict(result=router.route(addr, cmd))
        except (KeyError, InvalidSignature, TypeError, AttributeError, IndexError):
            reply = {"error": "Authentication or request rejected"}
        except ValueError as exc:
            reply = {"error": str(exc)[:140]}
        except OSError:
            return
        try:
            self.wfile.write(encode(reply) + b"\n")
        except OSError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    os.umask(0o077)
    bus = Bus(StorageLayout.resolve())
    socket_path = bus.root / "broker.sock"
    if socket_path.is_socket():
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.connect(str(socket_path))
            except ConnectionRefusedError:
                socket_path.unlink()
            else:
                sys.exit("Already running")
    with Server(str(socket_path), Handler) as server:
        server.router = Router(bus)
        stop = threading.Event()
        worker = threading.Thread(target=server.router.wakes.run, args=(stop,), daemon=True)
        from fulcrum.mewie import start_listener
        extra = None
        if os.getenv("FULCRUM_MEWIE") == "1":
            try:
                extra = start_listener(server.router)
            except (OSError, KeyError, ValueError):
                print("Mewie listener unavailable. Check runtime permissions.", file=sys.stderr, flush=True)
        worker.start()
        try:
            server.serve_forever()
        finally:
            stop.set()
            if extra:
                extra.shutdown()
                extra.server_close()


if __name__ == "__main__":
    main()
