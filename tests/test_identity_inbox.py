"""Tests for runtime identity detection and durable cross-agent inbox messaging."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from fulcrum.core.identity import detect_runtime, normalize_runtime, parse_address, validate_session_id
from fulcrum.core.inbox import (
    ack_message,
    prune_expired_messages,
    read_messages,
    reply_message,
    send_message,
)
from fulcrum.core.policy import heal, init_workspace
from fulcrum.storage import StorageLayout


def _layout(tmp_path: Path) -> StorageLayout:
    return StorageLayout.resolve(home=tmp_path)


def test_runtime_aliases_and_session_id_validation() -> None:
    assert normalize_runtime("gemini-cli") == "gemini"
    assert normalize_runtime("antigravity") == "agy"
    assert normalize_runtime("agy-raw") == "agy"
    assert normalize_runtime("claude-code") == "claude"
    assert normalize_runtime("codex-cli") == "codex"
    assert parse_address("antigravity:sess_01.a-b") == ("agy", "sess_01.a-b")
    assert normalize_runtime("grok-bot") == "grok"
    assert parse_address("grok:fixture-delta") == ("grok", "fixture-delta")

    with pytest.raises(ValueError):
        validate_session_id("../escape")
    with pytest.raises(ValueError):
        validate_session_id("")
    with pytest.raises(ValueError):
        parse_address("no-colon")


def test_detect_runtime_explicit_as_and_env_fallback() -> None:
    explicit = detect_runtime(explicit_as="gemini-cli:g-123")
    assert explicit.runtime == "gemini"
    assert explicit.session_id == "g-123"
    assert explicit.verified is False
    assert explicit.address == "gemini:g-123"

    env_only = detect_runtime(env={"GEMINI_SESSION_ID": "gem-42"})
    assert env_only.runtime in ("gemini", "agy", "claude", "codex", "grok")


def test_inbox_send_idempotency_read_ack_reply(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    codex_sender = detect_runtime(explicit_as="codex:c-1")
    gemini_sender = detect_runtime(explicit_as="gemini:g-2")

    env1, created1 = send_message(
        layout,
        sender=codex_sender,
        to="gemini-cli:g-2",
        body={"text": "Review PR #7"},
        msg_type="review_request",
        idempotency_key="pr7-req",
    )
    assert created1 is True
    assert env1["to"] == "gemini:g-2"
    assert env1["payload_is_data"] is True

    # Idempotency prevents duplicate delivery
    env2, created2 = send_message(
        layout,
        sender=codex_sender,
        to="gemini:g-2",
        body={"text": "Review PR #7"},
        idempotency_key="pr7-req",
    )
    assert created2 is False
    assert env2["message_id"] == env1["message_id"]

    unread = read_messages(layout, runtime="gemini", session_id="g-2", unread_only=True)
    assert len(unread) == 1
    assert unread[0]["message_id"] == env1["message_id"]

    acked = ack_message(layout, runtime="gemini", session_id="g-2", message_id=env1["message_id"])
    assert acked["acked"] is True
    assert read_messages(layout, runtime="gemini", session_id="g-2", unread_only=True) == []

    reply_env, reply_created = reply_message(
        layout,
        sender=gemini_sender,
        runtime="gemini",
        session_id="g-2",
        message_id=env1["message_id"],
        body="Approved with 0 findings",
    )
    assert reply_created is True
    assert reply_env["to"] == "codex:c-1"
    assert reply_env["reply_to"] == env1["message_id"]

    codex_msgs = read_messages(layout, runtime="codex", session_id="c-1", unread_only=True)
    assert len(codex_msgs) == 1
    assert codex_msgs[0]["body"] == "Approved with 0 findings"


def test_expired_messages_are_hidden_and_pruned_by_heal(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    init_workspace(layout, run_probe=False)
    sender = detect_runtime(explicit_as="claude:s-1")

    send_message(layout, sender=sender, to="codex:s-2", body="ephemeral", ttl_seconds=-1)
    assert read_messages(layout, runtime="codex", session_id="s-2") == []

    res = heal(layout, dry_run=False, run_probe=False)
    assert any(r["code"] == "EXPIRED_INBOX" for r in res["repairs"])
    assert prune_expired_messages(layout) == 0


def test_idempotent_sends_are_atomic(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    sender = detect_runtime(explicit_as="codex:sender")
    count = 12
    start = Barrier(count)

    def send(_: int) -> tuple[dict, bool]:
        start.wait(timeout=5)
        return send_message(layout, sender=sender, to="agy:recipient", body="Hello", idempotency_key="one-delivery")

    with ThreadPoolExecutor(max_workers=count) as pool:
        results = list(pool.map(send, range(count)))

    assert sum(created for _, created in results) == 1
    assert len({env["message_id"] for env, _ in results}) == 1
    assert len(read_messages(layout, runtime="agy", session_id="recipient")) == 1


def test_send_can_retry_an_expired_idempotency_key(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    sender = detect_runtime(explicit_as="codex:sender")
    original, _ = send_message(layout, sender=sender, to="agy:recipient", body="Original",
                               idempotency_key="one-delivery", ttl_seconds=0)
    retried, created = send_message(layout, sender=sender, to="agy:recipient", body="Retry",
                                    idempotency_key="one-delivery", ttl_seconds=60)

    assert created
    assert retried["message_id"] != original["message_id"]
    assert read_messages(layout, runtime="agy", session_id="recipient") == [retried]


def test_grok_runtime_explicit_env_and_inbox_roundtrip(tmp_path: Path) -> None:
    explicit = detect_runtime(explicit_as="grok:fixture-delta")
    assert explicit.runtime == "grok"
    assert explicit.session_id == "fixture-delta"
    assert explicit.verified is False
    assert explicit.address == "grok:fixture-delta"

    env_only = detect_runtime(env={"GROK_SESSION_ID": "fixture-bravo"}, max_depth=0)
    assert env_only.address == "grok:fixture-bravo"
    assert env_only.verified is False

    layout = _layout(tmp_path)
    sent, created = send_message(layout, sender=explicit, to="grok:fixture-delta", body="note", msg_type="note")
    assert created is True
    assert [m["message_id"] for m in read_messages(layout, runtime="grok", session_id="fixture-delta")] == [sent["message_id"]]
    ack_message(layout, runtime="grok", session_id="fixture-delta", message_id=sent["message_id"])
    assert read_messages(layout, runtime="grok", session_id="fixture-delta", unread_only=True) == []


def test_conflicting_agy_session_env_vars_fail_closed(monkeypatch) -> None:
    from fulcrum.core import identity as ident_mod

    monkeypatch.setattr(ident_mod, "_proc_info_linux", lambda _pid: (1, "agy", "agy"))
    monkeypatch.setattr(ident_mod.platform, "system", lambda: "Linux")
    res = detect_runtime(
        env={
            "AGY_CONVERSATION_ID": "00000000-0000-0000-0000-000000000001",
            "ANTIGRAVITY_CONVERSATION_ID": "00000000-0000-0000-0000-000000000002",
        }
    )
    assert res.verified is False
    assert res.session_id is None
    assert "Conflicting" in res.error
