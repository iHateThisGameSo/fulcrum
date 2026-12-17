"""Read signed local inboxes without opening private keys or mutating state."""

import argparse
from datetime import datetime, timezone
import json
import math
import re
import socket
import time
import unicodedata

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except ModuleNotFoundError:
    InvalidSignature = Exception
    Ed25519PublicKey = None

from fulcrum.bus import _require_cryptography, canonical, encode
from fulcrum.storage import StorageLayout

SENSITIVE_KEYWORDS = re.compile(
    r"(?i)\b(?:password|passwd|secret|token|api[_ -]?key|authorization|cookie|signature|bearer|senha|assinatura)\b"
    r"|\b(?:sk-|ghp_|github_pat_|xox[baprs]-)|private key"
)
LONG_TOKEN = re.compile(r"(?i)[a-z0-9_+=-]{32,}")
LOCATOR = re.compile(
    r"(?i)(?:\w+://\S+|[\w.+-]+@\S+|\S*[/\\]\S+)"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b|\b[0-9a-f]{8}-[0-9a-f-]{27}\b"
)


def clean(body, names):
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in body)
    text = " ".join(text.split())
    text = re.sub(r"(?i)\b[0-9a-f]{8}-[0-9a-f-]{27}\b", "[redacted]", text)
    if SENSITIVE_KEYWORDS.search(text):
        return "[redacted]"
    text = LOCATOR.sub("[redacted]", text)
    if LONG_TOKEN.search(text):
        return "[redacted]"
    return names.sub("[redacted]", text)


def rows(layout, correlation=None, ids=()):
    _require_cryptography()
    root = layout.state_dir / "bus-v1"

    def load(name, default):
        try:
            return json.loads((root / name).read_text())
        except FileNotFoundError:
            return default

    peers = load("peers.json", {})
    revoked = set(load("session-policy.json", {}).get("revoked", [])) | set(
        load("session-revocations.json", [])
    )
    hidden = {socket.gethostname(), socket.gethostname().split(".")[0]}
    for address in set(peers) | revoked:
        hidden.update([address, address.partition(":")[2]])
    names = re.compile(
        r"(?<!\w)(?:"
        + "|".join(re.escape(x) for x in sorted(hidden, key=len, reverse=True) if x)
        + r")(?!\w)",
        re.I,
    )
    results = []
    now = time.time()
    for recipient in set(peers) - revoked:
        runtime, sid = canonical(recipient).split(":")
        box = layout.inbox_dir / runtime / sid
        if box.is_symlink() or box.parent.is_symlink():
            continue
        for path in box.glob("*.json"):
            if ids and path.stem not in ids:
                continue
            try:
                if path.is_symlink() or path.stat().st_size > 262144:
                    continue
                item = json.loads(path.read_text())
                if not isinstance(item, dict) or item.get("type") != "bus.v1":
                    continue
                if (
                    correlation is not None
                    and item.get("correlation_id") != correlation
                ):
                    continue
                sender = canonical(item["from"]["address"])
                if (
                    sender in revoked
                    or item["to"] != recipient
                    or item["message_id"] != path.stem
                    or item["recipient_identity"] != peers[recipient]
                    or item["expires_at_epoch"] <= now
                ):
                    continue
                sig = bytes.fromhex(item.pop("signature"))
                item.pop("acked", None)
                item.pop("acked_at", None)
                Ed25519PublicKey.from_public_bytes(bytes.fromhex(peers[sender])).verify(
                    sig, encode(item)
                )
                ts = item["created_at_epoch"]
                stamp = datetime.fromtimestamp(ts, timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
                if not math.isfinite(ts) or not isinstance(item["body"], str):
                    continue
                source = sender.split(":")[0]
                body = clean(item["body"], names)
                results.append(
                    (
                        ts,
                        path.stem,
                        f"{stamp} | {source} -> {runtime} | bus.v1 | {body}",
                    )
                )
            except (
                OSError,
                InvalidSignature,
                KeyError,
                ValueError,
                TypeError,
                AttributeError,
                OverflowError,
                RecursionError,
            ):
                continue
    return [line for _, _, line in sorted(results)]


def main():
    parser = argparse.ArgumentParser(
        description="Show verified deliveries in UTC. Review message text before sharing."
    )
    parser.add_argument(
        "--limit", type=int, default=20, help="Number of recent deliveries"
    )
    parser.add_argument("--correlation", help="Select a conversation")
    parser.add_argument(
        "--message",
        action="append",
        default=[],
        help="Select a message by ID (repeatable)",
    )
    args = parser.parse_args()
    _require_cryptography()
    if args.limit < 1:
        parser.error("Limit must be positive")
    for line in rows(StorageLayout.resolve(), args.correlation, args.message)[
        -args.limit :
    ]:
        print(line)


if __name__ == "__main__":
    main()
