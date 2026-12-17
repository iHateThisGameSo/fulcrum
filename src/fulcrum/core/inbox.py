"""Durable cross-agent messaging via JSON envelopes on disk.

No daemon, no broker, no database. Messages live under
`<state_dir>/inbox/<runtime>/<session_id>/<message_id>.json`.
Payloads are strictly treated as untrusted data, never executed as commands.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from pathlib import Path
from typing import Any

from fulcrum.core.identity import RuntimeIdentity, parse_address, validate_session_id
from fulcrum.storage import StorageLayout, ensure_private_dir, write_private_text


def _now_ts() -> float:
    return time.time()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _box_dir(layout: StorageLayout, runtime: str, session_id: str) -> Path:
    validate_session_id(session_id)
    return layout.inbox_dir / runtime / session_id


def _write_envelope(path: Path, data: dict[str, Any]) -> None:
    write_private_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _is_expired(env: dict[str, Any], now: float | None = None) -> bool:
    exp = env.get("expires_at_epoch")
    if exp is None or isinstance(exp, bool):
        return False
    try:
        val = float(exp)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(val):
        return False
    check = _now_ts() if now is None else now
    return val <= check


def send_message(
    layout: StorageLayout,
    *,
    sender: RuntimeIdentity,
    to: str,
    body: Any,
    msg_type: str = "message",
    correlation_id: str | None = None,
    reply_to: str | None = None,
    idempotency_key: str | None = None,
    ttl_seconds: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Deliver a durable JSON envelope to `<runtime>:<session_id>`."""
    dst_runtime, dst_sid = parse_address(to)
    box = _box_dir(layout, dst_runtime, dst_sid)
    with layout.transaction(layout.inbox_dir):
        ensure_private_dir(box.parent)
        ensure_private_dir(box)
        now = _now_ts()

        if idempotency_key:
            for existing_path in sorted(box.glob("*.json")):
                try:
                    existing = json.loads(existing_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if existing.get("idempotency_key") == idempotency_key and not _is_expired(existing, now):
                    return existing, False

        msg_id = str(uuid.uuid4())
        envelope: dict[str, Any] = {
            "schema_version": 1,
            "message_id": msg_id,
            "created_at": _now_iso(),
            "created_at_epoch": now,
            "expires_at_epoch": (now + ttl_seconds) if ttl_seconds is not None else None,
            "from": sender.to_dict(),
            "to": f"{dst_runtime}:{dst_sid}",
            "type": msg_type,
            "correlation_id": correlation_id,
            "reply_to": reply_to,
            "idempotency_key": idempotency_key,
            "payload_is_data": True,
            "body": body,
            "acked": False,
            "acked_at": None,
        }
        _write_envelope(box / f"{msg_id}.json", envelope)
        return envelope, True


def read_messages(
    layout: StorageLayout,
    *,
    runtime: str,
    session_id: str,
    unread_only: bool = False,
    include_expired: bool = False,
) -> list[dict[str, Any]]:
    """Read envelopes from a session's durable inbox."""
    box = _box_dir(layout, runtime, session_id)
    if not box.exists():
        return []
    now = _now_ts()
    messages: list[dict[str, Any]] = []
    for path in sorted(box.glob("*.json")):
        try:
            env = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not include_expired and _is_expired(env, now):
            continue
        if unread_only and env.get("acked"):
            continue
        messages.append(env)
    messages.sort(key=lambda item: float(item.get("created_at_epoch") or 0.0))
    return messages


def ack_message(
    layout: StorageLayout,
    *,
    runtime: str,
    session_id: str,
    message_id: str,
) -> dict[str, Any]:
    """Mark a message in `<runtime>:<session_id>` as acknowledged."""
    validate_session_id(message_id)
    path = _box_dir(layout, runtime, session_id) / f"{message_id}.json"
    with layout.transaction(layout.inbox_dir):
        if not path.exists():
            raise KeyError(f"Message not found: {message_id}")
        env = json.loads(path.read_text(encoding="utf-8"))
        env["acked"] = True
        env["acked_at"] = _now_iso()
        ensure_private_dir(path.parent.parent)
        ensure_private_dir(path.parent)
        _write_envelope(path, env)
        return env


def reply_message(
    layout: StorageLayout,
    *,
    sender: RuntimeIdentity,
    runtime: str,
    session_id: str,
    message_id: str,
    body: Any,
    msg_type: str = "reply",
) -> tuple[dict[str, Any], bool]:
    """Reply to a received message using its sender's canonical address."""
    validate_session_id(message_id)
    path = _box_dir(layout, runtime, session_id) / f"{message_id}.json"
    if not path.exists():
        raise KeyError(f"Message not found: {message_id}")
    original = json.loads(path.read_text(encoding="utf-8"))
    orig_from = original.get("from") or {}
    reply_target = orig_from.get("address")
    if not reply_target:
        raise ValueError(f"Original message {message_id} has no replyable sender address.")
    return send_message(
        layout,
        sender=sender,
        to=reply_target,
        body=body,
        msg_type=msg_type,
        correlation_id=original.get("correlation_id") or message_id,
        reply_to=message_id,
    )


def _iter_expired_legacy_paths(inbox_dir: Path, check_now: float) -> list[Path]:
    expired: list[Path] = []
    for path in sorted(inbox_dir.rglob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            env = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(env, dict):
            continue
        # Preserve signed bus envelopes so historical ack receipts and reply uniqueness remain verifiable.
        if str(env.get("type") or "").startswith("bus."):
            continue
        if _is_expired(env, check_now):
            expired.append(path)
    return expired


def prune_expired_messages(
    layout: StorageLayout,
    *,
    dry_run: bool = False,
    now: float | None = None,
) -> int:
    """Self-healing cleanup: remove expired legacy inbox envelopes across all sessions."""
    if not layout.inbox_dir.exists():
        return 0
    check_now = _now_ts() if now is None else now
    if dry_run:
        return len(_iter_expired_legacy_paths(layout.inbox_dir, check_now))
    with layout.transaction(layout.inbox_dir):
        removed = 0
        for path in _iter_expired_legacy_paths(layout.inbox_dir, check_now):
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        return removed
