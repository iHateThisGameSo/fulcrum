"""Optional second listener. No external private material enters this process."""

import grp
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import socketserver
import stat
import struct
import threading
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from fulcrum.bus import MEWIE, encode

SOCKET = Path("/run/fulcrum/mewie.sock")
LAUNCHER = Path("/usr/local/libexec/fulcrum-mewie/client")
EXTERNAL_TIMEOUT = 5.0
CORRELATION_RE = re.compile(r"[a-zA-Z0-9._-]{1,128}")


def validate_command(cmd):
    fields = {
        "bind": (), "peers": (), "ack": ("id",), "read": ("history",),
        "ack-receipt": ("recipient", "id"), "send": ("to", "body", "correlation"),
        "reply": ("id", "body"),
    }
    action = cmd["action"]
    if action not in fields or set(cmd).difference(fields[action], {"action"}):
        raise ValueError("Restricted command")
    for name, value in cmd.items():
        if type(value) is not (bool if name == "history" else str):
            raise ValueError("Invalid argument")
    if "correlation" in cmd and not CORRELATION_RE.fullmatch(cmd["correlation"]):
        raise ValueError("Bad correlation")
    if "id" in cmd and not cmd["id"]:
        raise ValueError("Invalid argument")


def credentials():
    account = pwd.getpwnam("musegadget")
    group = grp.getgrnam("fulcrum-mewie")
    # Only the dedicated setgid launcher may acquire this effective group.
    if group.gr_mem or any(u.pw_gid == group.gr_gid for u in pwd.getpwall()):
        raise ValueError("Reserved group has members")
    info = LAUNCHER.lstat()
    if (info.st_uid, info.st_gid, info.st_mode, info.st_nlink) != (
        0, group.gr_gid, stat.S_IFREG | 0o2755, 1
    ):
        raise ValueError("Invalid launcher")
    return account.pw_uid, group.gr_gid


class DeadlineReader:
    """Line-framed JSON reader enforcing a strict monotonic wall-clock deadline."""

    def __init__(self, sock, limit=65536):
        self.sock = sock
        self.limit = limit
        self._buf = bytearray()

    def receive_json(self, deadline):
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                if nl + 1 > self.limit:
                    raise ValueError("Bad packet")
                line = bytes(self._buf[: nl + 1])
                del self._buf[: nl + 1]
                return json.loads(line)
            if len(self._buf) >= self.limit:
                raise ValueError("Bad packet")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("External read deadline exceeded")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(min(4096, self.limit - len(self._buf) + 1))
            if not chunk:
                raise ValueError("Bad packet")
            self._buf.extend(chunk)


class RemoteSigner:
    def __init__(self, handler, public, deadline=None):
        self.handler = handler
        self.public = public
        self.deadline = deadline

    def sign(self, payload):
        from fulcrum.broker import receive
        deadline = (time.monotonic() + EXTERNAL_TIMEOUT) if self.deadline is None else self.deadline
        conn = getattr(self.handler, "connection", None)
        if conn is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("External sign deadline exceeded")
            conn.settimeout(remaining)
        self.handler.wfile.write(b'{"sign":' + payload + b'}\n')
        reader = getattr(self.handler, "reader", None)
        packet = reader.receive_json(deadline) if reader is not None else receive(self.handler.rfile)
        proof = bytes.fromhex(packet["proof"])
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(self.public)).verify(proof, payload)
        return proof


class ExternalHandler(socketserver.StreamRequestHandler):
    def handle(self):
        from fulcrum.broker import verify
        deadline = time.monotonic() + EXTERNAL_TIMEOUT
        self.reader = DeadlineReader(self.connection)
        try:
            self.connection.settimeout(EXTERNAL_TIMEOUT)
            _, uid, gid = struct.unpack("3i", self.connection.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if (uid, gid) != credentials():
                return
            challenge = secrets.token_hex(32)
            self.wfile.write(encode(dict(challenge=challenge)) + b"\n")
            peers = self.server.router.bus.peers()
            address, cmd = verify(peers, "muse", challenge, self.reader.receive_json(deadline))
            if address != MEWIE or not isinstance(cmd, dict):
                return
            signer = RemoteSigner(self, peers[address], deadline=time.monotonic() + EXTERNAL_TIMEOUT)
            result = self.server.router.route(address, cmd, signer=signer)
            response = dict(result=result)
        except (InvalidSignature, LookupError, TypeError, AttributeError, ValueError, OSError, TimeoutError):
            response = dict(error="Mewie request rejected")
        try:
            self.wfile.write(encode(response) + b"\n")
        except OSError:
            pass


def start_listener(router):
    from fulcrum.broker import Server
    _, gid = credentials()
    parent = SOCKET.parent.lstat()
    if (parent.st_uid, parent.st_gid, parent.st_mode) != (
        os.getuid(), gid, stat.S_IFDIR | 0o2710
    ):
        raise ValueError("Unsafe runtime directory")
    if SOCKET.is_socket() and SOCKET.lstat().st_uid == os.getuid():
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.connect(str(SOCKET))
            except ConnectionRefusedError:
                SOCKET.unlink()
            else:
                raise ValueError("Listener already active")
    server = Server(str(SOCKET), ExternalHandler)
    server.router = router
    SOCKET.chmod(0o660)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
