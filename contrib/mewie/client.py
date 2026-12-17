"""Local signing client. Run init once as musegadget before public enrollment."""

import argparse
import json
import os
from pathlib import Path
import pwd
import socket
import stat
import struct
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ADDRESS = "muse:mewie"
ROOT = Path("/home/musegadget/.local/state/fulcrum")
MAX_RESPONSE = 8388608


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def local_key(root, init=False):
    if init:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = root.lstat()
    if info.st_mode != stat.S_IFDIR | 0o700 or info.st_uid != os.getuid():
        raise ValueError("Unsafe state directory")
    path = root / "mewie.ed25519"
    if init:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as out:
                out.write(Ed25519PrivateKey.generate().private_bytes_raw())
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        info = os.fstat(src.fileno())
        if (info.st_uid, info.st_mode, info.st_nlink) != (os.getuid(), stat.S_IFREG | 0o600, 1):
            raise ValueError("Unsafe key permissions")
        return Ed25519PrivateKey.from_private_bytes(src.read(33))


def check_frame(frame, cmd, public):
    if frame.get("type") == "bus.ack.v1":
        if (cmd["action"] == "ack" and frame["recipient"] == ADDRESS
                and frame["recipient_identity"] == public and frame["message_id"] == cmd["id"]):
            return
    elif frame.get("type") == "bus.v1" and frame["from"]["address"] == ADDRESS:
        if (frame["body"] == cmd.get("body") and frame.get("transport") == "broker-v2"
                and frame["delegated_authority"] is False):
            if cmd["action"] == "reply" and frame.get("in_reply_to") == cmd["id"]:
                return
            if (cmd["action"] == "send" and frame["to"] == cmd["to"]
                    and "in_reply_to" not in frame):
                if "correlation" in cmd and cmd["correlation"] is not None:
                    if not cmd["correlation"] or frame["correlation_id"] != cmd["correlation"]:
                        raise ValueError("Unexpected signature request")
                return
    raise ValueError("Unexpected signature request")


def _read_line(source, limit):
    line = source.readline(limit + 1)
    if len(line) > limit:
        raise ValueError("Response too large")
    if not line.endswith(b"\n"):
        raise ValueError("Bad packet")
    return json.loads(line)


def exchange(sock, key, command):
    sock.settimeout(45)
    with sock.makefile("rb") as source:
        nonce = _read_line(source, 1024)["challenge"]
        data = dict(address=ADDRESS, challenge=nonce, command=command)
        packet = encode([data, key.sign(encode(data)).hex()]) + b"\n"
        if len(packet) > 65536:
            raise ValueError("Request too large")
        sock.sendall(packet)
        result = _read_line(source, MAX_RESPONSE)
        if "sign" in result:
            frame = result["sign"]
            check_frame(frame, command, key.public_key().public_bytes_raw().hex())
            sock.sendall(encode(dict(proof=key.sign(encode(frame)).hex())) + b"\n")
            result = _read_line(source, MAX_RESPONSE)
        if "error" in result:
            raise ValueError("Broker rejected request")
        return result["result"]


def main():
    os.umask(0o077)
    if os.getuid() != pwd.getpwnam("musegadget").pw_uid:
        raise PermissionError()
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("init", "bind", "peers", "probe"):
        actions.add_parser(action)
    actions.add_parser("read").add_argument("--history", action="store_true")
    actions.add_parser("ack").add_argument("id")
    receipt = actions.add_parser("ack-receipt")
    receipt.add_argument("recipient")
    receipt.add_argument("id")
    send = actions.add_parser("send")
    send.add_argument("to")
    send.add_argument("body")
    send.add_argument("--correlation", default=argparse.SUPPRESS)
    reply = actions.add_parser("reply")
    reply.add_argument("id")
    reply.add_argument("body")
    if sys.argv[1:] == ["json"]:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise ValueError("Request too large")
        cmd = json.loads(raw)
        if not isinstance(cmd, dict) or cmd.get("action") not in (
            "bind", "peers", "read", "ack", "send", "reply", "ack-receipt"
        ):
            raise ValueError("Invalid command")
    else:
        cmd = vars(parser.parse_args())
    if cmd["action"] == "init":
        return dict(public=local_key(ROOT, True).public_key().public_bytes_raw().hex())
    with socket.socket(fileno=3) as sock:
        pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != int(Path("/usr/local/libexec/fulcrum-mewie/broker.uid").read_text()):
            raise PermissionError()
        if cmd["action"] == "probe":
            result = exchange(sock, local_key(ROOT), {"action": "bind"})
            return dict(result, pid=pid, uid=uid)
        return exchange(sock, local_key(ROOT), cmd)


if __name__ == "__main__":
    try:
        result = main()
        if sys.argv[1:] == ["json"]:
            result = dict(result=result)
        print(json.dumps(result))
    except (OSError, LookupError, ValueError, TypeError):
        print(json.dumps(dict(error="Mewie operation failed")))
        sys.exit(1)
