import json

import pytest
from cryptography.exceptions import InvalidSignature
from fulcrum.broker import Router, verify
from fulcrum.bus import Bus, StorageLayout, encode, identify
from fulcrum.core.identity import RuntimeIdentity

A, B = "codex:one", "agy:two"
CODEX_SESSION = "codex:00000000-0000-0000-0000-000000000002"


@pytest.fixture
def bus(tmp_path):
    b = Bus(StorageLayout.resolve(home=tmp_path))
    for name in (A, B):
        b.change(name)
    return b


def test_challenge(bus):
    data = dict(address=A, challenge="once", command={"action": "peers"})
    sig = bus.authenticate(A).sign(encode(data)).hex()
    assert verify(bus.peers(), "codex", "once", [data, sig])[0] == A
    with pytest.raises(ValueError):
        verify(bus.peers(), "codex", "again", [data, sig])
    with pytest.raises(ValueError):
        verify(bus.peers(), "agy", "once", [data, sig])
    data["address"] = B
    with pytest.raises(InvalidSignature):
        verify(bus.peers(), "agy", "once", [data, sig])
    assert identify(RuntimeIdentity("host", "agy", "two", False, True), None) == B


@pytest.mark.parametrize("action, attempts", [("read", 2), ("send", 1), ("ack", 1)])
def test_bad_packet_retries_only_a_read_and_only_once(bus, monkeypatch, action, attempts):
    from fulcrum import broker

    calls = []

    def bad_packet(_bus, _address, command):
        calls.append(command["action"])
        raise ValueError("Bad packet")

    monkeypatch.setattr(broker, "_request_once", bad_packet)
    with pytest.raises(ValueError, match="Bad packet"):
        broker.request(bus, A, {"action": action})
    assert calls == [action] * attempts


def test_server_controls(bus):
    router = Router(bus)
    cmd = dict(action="send", to=B, body="hello", correlation="trial")
    for field in ("as_user", "title", "hop", "from", "max_hops", "reply_to"):
        with pytest.raises(ValueError):
            router.route(A, dict(cmd, **{field: True}))
    for n in range(4):
        assert router.route(A, cmd)["hop"] == n + 1
    with pytest.raises(ValueError, match="hop"):
        Router(bus).route(A, cmd)
    assert [m["hop"] for m in bus.read(B)] == [1, 2, 3, 4]
    for i in range(20):
        router.route(A, dict(cmd, correlation=str(i)))
    with pytest.raises(ValueError, match="Rate"):
        router.route(A, dict(cmd, correlation="other"))


@pytest.mark.parametrize("status", ["queue-accepted", "inbox"])
def test_audit_records_direct_wake_dispatch(bus, capsys, status):
    bus.change(CODEX_SESSION)
    router = Router(bus)
    router.wakes.dispatch = lambda *_: "queue-accepted" if status == "queue-accepted" else "rejected"
    receipt = router.route(A, dict(action="send", to=CODEX_SESSION, body="private body", wake=True))
    logs = capsys.readouterr().out.splitlines()
    assert json.loads(logs[-1]) == {
        "event": "wake_dispatch",
        "sender": A,
        "to": CODEX_SESSION,
        "message_id": receipt["delivered"][CODEX_SESSION],
        "correlation": receipt["correlation"],
        "notification": status,
    }
    assert "private body" not in "\n".join(logs)
    assert receipt["notification"] == status


def test_all_direct_hops_wake_even_for_legacy_clients_and_ack_is_terminal(bus):
    bus.change(CODEX_SESSION)
    bus.change(AGY_SESSION)
    calls = []
    sender, target = CODEX_SESSION, AGY_SESSION
    for n, flags in enumerate(({}, {"wake": False}, {"wake": True}, {}), start=1):
        router = Router(bus)
        router.wakes.dispatch = lambda *args: calls.append(args) or "forwarded"
        cmd = dict(action="send", to=target, body="direct", correlation="exchange", **flags)
        result = router.route(sender, cmd)
        mid = result["delivered"][target]
        assert result["notification_policy"] == "wake" and result["notification"] == "forwarded"
        assert bus.read(target)[0]["notification_policy"] == "wake"
        assert calls[-1] == (target, sender, mid)
        router.route(target, dict(action="ack", id=mid))
        router.wakes.recover()
        assert len(calls) == n and not bus.read(target) and not bus.read(sender)
        sender, target = target, sender
    with pytest.raises(ValueError, match="hop"):
        Router(bus).route(sender, dict(cmd, to=target))
    assert len(calls) == 4


@pytest.mark.parametrize("flags", [{}, {"wake": True}, {"wake": False}])
def test_broadcast_and_self_are_queue_only(bus, flags):
    for address in (AGY_SESSION, CODEX_SESSION, "grok:north"):
        bus.change(address)
    router = Router(bus)
    router.wakes.dispatch = lambda *_: pytest.fail("unexpected wake")
    for target in ("all", CODEX_SESSION):
        result = router.route(CODEX_SESSION, dict(action="send", to=target, body="queued", **flags))
        assert result["notification_policy"] == "queue" and "notification" not in result
        expected = set(bus.peers()) - {CODEX_SESSION} if target == "all" else {CODEX_SESSION}
        assert set(result["delivered"]) == expected
        for recipient in expected:
            message, = bus.read(recipient)
            assert message["notification_policy"] == "queue" and "wake_owner" not in message
    router.wakes.recover()


def test_six_synthetic_peers_all_directions(bus):
    """Model the full matrix without sending anything to a live inbox."""
    peers = [A, B, "grok:north", "grok:south", "grok:east", "grok:west"]
    for addr in peers[2:]:
        bus.change(addr)
    router = Router(bus)
    for i, name in enumerate(peers[2:]):
        router.route(name, dict(action="bind", binding=str(i) * 64))
    for sender in peers:
        for recipient in peers:
            if sender == recipient:
                continue
            nonce = sender + "-" + recipient
            cmd = dict(action="send", to=recipient, body="ping")
            if sender.startswith("grok:"):
                cmd["binding"] = str(peers.index(sender) - 2) * 64
            payload = dict(address=sender, challenge=nonce, command=cmd)
            proof = bus.authenticate(sender).sign(encode(payload)).hex()
            verified, command = verify(
                bus.peers(), sender.split(":")[0], nonce, [payload, proof]
            )
            receipt = router.route(verified, command)
            assert set(receipt["delivered"]) == {recipient}
            assert receipt["notification_policy"] == "wake"
    for recipient in peers:
        received = bus.read(recipient)
        assert len(received) == 5
        assert {m["from"]["address"] for m in received} == set(peers) - {recipient}
        assert all(m["transport"] == "broker-v2" and m["hop"] == 1 for m in received)


def test_grok_conversation_pin(bus, monkeypatch):
    from fulcrum.bus import grok_binding

    rt = RuntimeIdentity("host", "grok", None, False, True)
    router = Router(bus)
    a, b = "grok:blue", "grok:red"
    bus.change(a)
    bus.change(b)
    monkeypatch.setenv("CURSOR_CONVERSATION_ID", "first")
    _, digest = grok_binding(bus, rt, a, "bind")
    router.route(a, dict(action="bind", binding=digest))
    monkeypatch.setenv("CURSOR_REQUEST_ID", "different")
    assert grok_binding(bus, rt, None, "read") == (a, digest)
    with pytest.raises(ValueError):
        router.route(b, dict(action="bind", binding=digest))
    with pytest.raises(ValueError):
        router.route(a, dict(action="bind", binding="a" * 64))
    with pytest.raises(ValueError):
        router.route(a, dict(action="read"))
    with pytest.raises(ValueError):
        grok_binding(bus, rt, b, "read")
    bus.change(a, True)
    with pytest.raises(ValueError):
        grok_binding(bus, rt, None, "read")


AGY_SESSION = "agy:00000000-0000-0000-0000-000000000001"


def test_antigravity_wake_recovers_after_restart_and_does_not_resend(bus, monkeypatch):
    import time
    from types import SimpleNamespace
    from fulcrum import wake

    bus.change(AGY_SESSION)
    clock = [time.time()]
    monkeypatch.setattr(wake, "time", SimpleNamespace(time=lambda: clock[0]))
    router = Router(bus)
    calls = []
    outcomes = iter(("unavailable", "forwarded"))

    def dispatch(*args):
        calls.append(args)
        return next(outcomes)

    router.wakes.dispatch = dispatch
    receipt = router.route(A, dict(action="send", to=AGY_SESSION, body="request"))
    mid = receipt["delivered"][AGY_SESSION]
    assert receipt["wake_status"] == "retry"
    recovered = Router(bus)
    recovered.wakes.dispatch = dispatch
    recovered.wakes.recover()
    assert len(calls) == 1
    clock[0] += 16
    recovered.wakes.recover()
    recovered.wakes.recover()
    assert calls == [(AGY_SESSION, A, mid), (AGY_SESSION, A, mid)]
    status = recovered.route(A, dict(action="wake-status", id=mid))
    assert status["status"] == "forwarded" and status["attempts"] == 2
    assert recovered.route(B, dict(action="wake-status", id=mid)) is None
    assert bus.read(AGY_SESSION)[0]["message_id"] == mid


def test_antigravity_restart_does_not_resend_an_uncertain_dispatch(bus):
    bus.change(AGY_SESSION)
    router = Router(bus)

    def interrupted(*args):
        raise RuntimeError("interrupted after claiming the dispatch")

    router.wakes.dispatch = interrupted
    with pytest.raises(RuntimeError):
        router.route(A, dict(action="send", to=AGY_SESSION, body="request"))
    (msg,) = bus.read(AGY_SESSION)
    restarted = Router(bus)
    restarted.wakes.dispatch = lambda *_: pytest.fail("unexpected duplicate dispatch")
    restarted.wakes.recover()
    assert restarted.route(AGY_SESSION, dict(action="wake-status", id=msg["message_id"]))["status"] == "uncertain"


def test_antigravity_recovery_skips_legacy_acknowledged_and_broadcast(bus):
    bus.change(AGY_SESSION)
    router = Router(bus)
    calls = []

    def dispatch(*args):
        calls.append(args)
        return "forwarded"

    router.wakes.dispatch = dispatch
    bus.send(A, AGY_SESSION, "legacy without broker ownership")
    router.route(A, dict(action="send", to="all", body="broadcast"))
    acked = bus.send(A, AGY_SESSION, "already read", broker_wake=True)["delivered"][AGY_SESSION]
    bus.read(AGY_SESSION, ack=acked)
    pending = bus.send(A, AGY_SESSION, "persisted before broker restart", broker_wake=True)["delivered"][AGY_SESSION]
    assert not calls
    router.wakes.recover()
    assert calls == [(AGY_SESSION, A, pending)]


@pytest.mark.parametrize("response, expected", [(200, "forwarded"), (403, "rejected"), (None, "uncertain")])
@pytest.mark.parametrize("cli", [True, False])
def test_antigravity_unix_socket_distinguishes_failure_stages(tmp_path, monkeypatch, response, expected, cli):
    from http.server import BaseHTTPRequestHandler
    from socketserver import UnixStreamServer
    from threading import Thread
    from fulcrum import wake

    socket_path = tmp_path / "wake.sock"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(wake, "BRIDGE", tmp_path / "gui.sock" if cli else socket_path)
    if cli:
        db = tmp_path / ".gemini/antigravity-cli/conversations" / (AGY_SESSION.split(":")[1] + ".db")
        db.parent.mkdir(parents=True)
        db.touch()
        monkeypatch.setenv("FULCRUM_AGY_CLI_SOCKET", str(socket_path))
    mid = "00000000-0000-0000-0000-000000000002"
    assert wake.dispatch_antigravity(AGY_SESSION, A, mid) == "unavailable"
    received = []

    class Adapter(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, json.loads(payload)))
            if response is not None:
                self.send_response(response)
                self.end_headers()

        def log_message(self, *_):
            pass

    with UnixStreamServer(str(socket_path), Adapter) as server:
        server.timeout = 2
        thread = Thread(target=server.handle_request)
        thread.start()
        try:
            assert wake.dispatch_antigravity(AGY_SESSION, A, mid) == expected
        finally:
            thread.join(timeout=3)
    assert received == [("/agy/send", {"to": AGY_SESSION, "sender": A, "id": mid})]



def test_only_sender_can_explicitly_rearm_once_after_confirming_no_forward(bus):
    bus.change(AGY_SESSION)
    router = Router(bus)
    attempts = []

    def dispatch(*args):
        attempts.append(args)
        return "uncertain"

    router.wakes.dispatch = dispatch
    receipt = router.route(A, dict(action="send", to=AGY_SESSION, body="request"))
    mid = receipt["delivered"][AGY_SESSION]
    command = dict(action="wake-retry", id=mid)
    with pytest.raises(ValueError, match="Confirm"):
        router.route(A, command)
    command["confirmed_not_forwarded"] = True
    with pytest.raises(ValueError, match="eligible"):
        router.route(AGY_SESSION, command)
    assert router.route(A, command)["status"] == "retry"
    router.wakes.recover()
    assert attempts == [(AGY_SESSION, A, mid)] * 2
    with pytest.raises(ValueError, match="eligible"):
        router.route(A, command)



def test_acknowledgment_is_signed_and_queryable_only_by_the_message_parties(bus):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    other = "codex:unrelated"
    bus.change(other)
    router = Router(bus)
    sent = router.route(A, dict(action="send", to=B, body="request", wake=False))
    mid = sent["delivered"][B]
    cmd = dict(action="ack-receipt", recipient=B, id=mid)
    assert router.route(A, cmd) is None
    assert router.route(B, dict(action="ack", id=mid)) == {"acked": mid}
    evidence = router.route(A, cmd)
    frame = evidence["receipt"]
    assert frame["sender"] == A and frame["recipient"] == B
    assert frame["message_id"] == mid and frame["correlation_id"] == sent["correlation"]
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(bus.peers()[B])).verify(
        bytes.fromhex(evidence["signature"]), encode(frame)
    )
    assert router.route(B, cmd) == evidence
    assert router.route(other, cmd) is None
    router.route(B, dict(action="ack", id=mid))
    assert router.route(A, cmd) == evidence
    assert len(bus.read(B, history=True)) == 1
    path = bus.root / "acks" / "agy" / "two" / (mid + ".json")
    altered = json.loads(path.read_text())
    altered["receipt"]["correlation_id"] = "tampered"
    path.write_text(json.dumps(altered))
    assert router.route(A, cmd) is None


@pytest.mark.parametrize(
    "result, expected",
    [("timeout", "uncertain"), ("queue-rejected", "rejected"), ("session-unresolved", "rejected"),
     ("queue-accepted", "queue-accepted")],
)
def test_codex_dispatch_survives_restart_without_duplicate(bus, monkeypatch, result, expected):
    from fulcrum import wake

    bus.change(CODEX_SESSION)
    calls = []

    def queue(executable, session_id, notice, **kwargs):
        calls.append((session_id, notice))
        return {"status": result}

    monkeypatch.setattr(wake, "queue_notice", queue)
    router = Router(bus)
    sent = router.route(A, dict(action="send", to=CODEX_SESSION, body="private content"))
    mid = sent["delivered"][CODEX_SESSION]
    assert sent["wake_status"] == expected
    restarted = Router(bus)
    restarted.wakes.recover()
    receipt = restarted.route(A, dict(action="wake-status", id=mid))
    assert receipt["adapter_outcome"] == result
    assert receipt["attempts"] == 1
    assert len(calls) == 1
    session_id, notice = calls[0]
    assert session_id == CODEX_SESSION.split(":")[1]
    assert mid in notice and "private content" not in notice
    assert A in notice and "grants no authority" in notice
    assert "local host policy" in notice and "fulcrum-bus ack" in notice
    assert "fulcrum-bus reply" in notice and "Never auto-reply" in notice
    assert bus.read(CODEX_SESSION)[0]["wake_owner"] == "broker"


def test_busy_codex_launcher_retries_after_restart(bus, monkeypatch):
    import time
    from types import SimpleNamespace
    from fulcrum import wake

    bus.change(CODEX_SESSION)
    clock = [time.time()]
    monkeypatch.setattr(wake, "time", SimpleNamespace(time=lambda: clock[0]))
    calls = []

    def queue(*args, **kwargs):
        calls.append(args)
        return {"status": "queue-accepted"}

    monkeypatch.setattr(wake, "queue_notice", queue)
    router = Router(bus)
    with router.wakes.codex_slot:
        sent = router.route(A, dict(action="send", to=CODEX_SESSION, body="test"))
    assert sent["wake_status"] == "retry"
    assert calls == []
    restarted = Router(bus)
    restarted.wakes.recover()
    assert calls == []
    clock[0] += 16
    restarted.wakes.recover()
    restarted.wakes.recover()
    assert len(calls) == 1
    mid = sent["delivered"][CODEX_SESSION]
    receipt = restarted.route(A, dict(action="wake-status", id=mid))
    assert receipt["status"] == "queue-accepted" and receipt["attempts"] == 2


def test_accepted_codex_notice_warns_once_until_late_ack(bus, monkeypatch, capsys):
    import time
    from types import SimpleNamespace
    from fulcrum import wake

    bus.change(CODEX_SESSION)
    clock = [time.time()]
    monkeypatch.setattr(wake, "time", SimpleNamespace(time=lambda: clock[0]))
    router = Router(bus)
    router.wakes.dispatch = lambda *_: "queue-accepted"
    sent = router.route(A, dict(action="send", to=CODEX_SESSION, body="test"))
    mid = sent["delivered"][CODEX_SESSION]
    command = dict(action="wake-status", id=mid)
    assert not router.route(A, command)["acknowledged"]
    clock[0] += wake.ACK_WARNING_SECONDS + 1
    router.wakes.recover()
    Router(bus).wakes.recover()
    assert capsys.readouterr().out.count("broker_wake_unconfirmed") == 1
    assert router.route(A, command)["unconfirmed_at"] == clock[0]
    router.route(CODEX_SESSION, dict(action="ack", id=mid))
    status = router.route(A, command)
    assert status["acknowledged"] and status["attempts"] == 1
    assert router.route(B, command) is None


def test_receipts_are_bound_to_original_enrollment_after_revocation(bus):
    bus.change(CODEX_SESSION)
    router = Router(bus)
    router.wakes.dispatch = lambda *_: "queue-accepted"
    sent = router.route(A, dict(action="send", to=CODEX_SESSION, body="original"))
    mid = sent["delivered"][CODEX_SESSION]
    ack = dict(action="ack-receipt", recipient=CODEX_SESSION, id=mid)
    status = dict(action="wake-status", id=mid)
    router.route(CODEX_SESSION, dict(action="ack", id=mid))
    receipt = router.route(A, ack)
    assert receipt and router.route(A, status)["acknowledged"]
    bus.change_manually(CODEX_SESSION, remove=True)
    assert router.route(A, ack) == receipt
    assert router.route(A, status)["acknowledged"]
    with pytest.raises(ValueError, match="Revoked"):
        router.route(CODEX_SESSION, status)
    bus.change_manually(CODEX_SESSION, remove=False)
    assert router.route(A, ack) == receipt
    assert router.route(CODEX_SESSION, ack) is None
    assert router.route(CODEX_SESSION, status) is None
    assert not router.route(CODEX_SESSION, dict(action="read", history=True))
    bus.change_manually(A, remove=True)
    bus.change_manually(A, remove=False)
    assert router.route(A, ack) is None
    assert router.route(A, status) is None


def test_tampered_original_cannot_authorize_historical_ack(bus):
    router = Router(bus)
    sent = router.route(A, dict(action="send", to=B, body="test", wake=False))
    mid = sent["delivered"][B]
    router.route(B, dict(action="ack", id=mid))
    cmd = dict(action="ack-receipt", recipient=B, id=mid)
    assert router.route(A, cmd)
    path = bus.layout.inbox_dir / "agy" / "two" / (mid + ".json")
    original = json.loads(path.read_text())
    original["body"] = "tampered"
    path.write_text(json.dumps(original))
    assert router.route(A, cmd) is None

def test_retry_same_reply_wakes_once_even_after_restart_and_ack(bus):
    bus.change(CODEX_SESSION)
    router = Router(bus)
    calls = []
    router.wakes.dispatch = lambda *args: calls.append(args) or "queue-accepted"
    request = router.route(CODEX_SESSION, dict(action="send", to=B, body="question"))
    mid = request["delivered"][B]
    cmd = dict(action="reply", id=mid, body="answer")
    response = router.route(B, cmd)
    reply, = bus.read(CODEX_SESSION)
    assert reply["in_reply_to"] == mid and reply["correlation_id"] == request["correlation"]
    assert reply["notification_policy"] == "wake" and reply["hop"] == 2
    router.route(B, dict(action="ack", id=mid))
    router.route(CODEX_SESSION, dict(action="ack", id=reply["message_id"]))
    restarted = Router(bus)
    restarted.wakes.dispatch = lambda *_: pytest.fail("duplicate wake")
    again = restarted.route(B, cmd)
    assert again["duplicate"] and again["delivered"] == response["delivered"]
    assert len(bus.read(CODEX_SESSION, history=True)) == len(calls) == 1
    assert json.loads(restarted.state.read_text())[request["correlation"]]["hop"] == 2
    with pytest.raises(ValueError, match="different reply"):
        restarted.route(B, dict(cmd, body="replacement"))
    with pytest.raises(ValueError, match="valid direct"):
        restarted.route(A, cmd)


def test_reply_rejects_queue_overrides_expired_and_reenrolled(bus, monkeypatch):
    import time

    router = Router(bus)
    for to in ("all", B):
        queued = router.route(B if to == B else A, dict(action="send", to=to, body="queued"))
        with pytest.raises(ValueError, match="valid direct"):
            router.route(B, dict(action="reply", id=queued["delivered"][B], body="reply"))
    direct = router.route(A, dict(action="send", to=B, body="request", ttl=1))
    cmd = dict(action="reply", id=direct["delivered"][B], body="answer")
    for field in ("to", "correlation", "hop"):
        with pytest.raises(ValueError, match="override"):
            router.route(B, dict(cmd, **{field: "override"}))
    now = time.time()
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: now + 5)
        with pytest.raises(ValueError, match="valid direct"):
            router.route(B, cmd)
    bus.change(B, True)
    bus.change(B)
    with pytest.raises(ValueError, match="valid direct"):
        router.route(B, cmd)


def test_reply_recovered_after_envelope_write_before_routing_state(bus, monkeypatch):
    from fulcrum import broker

    bus.change(CODEX_SESSION)
    router = Router(bus)
    request = router.route(CODEX_SESSION, dict(action="send", to=B, body="question"))
    cmd = dict(action="reply", id=request["delivered"][B], body="answer")
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("interrupted")

        patch.setattr(broker, "write_private_text", fail)
        with pytest.raises(OSError, match="interrupted"):
            router.route(B, cmd)
    restarted = Router(bus)
    calls = []
    restarted.wakes.dispatch = lambda *args: calls.append(args) or "queue-accepted"
    assert restarted.route(B, cmd)["duplicate"]
    restarted.wakes.recover()
    restarted.wakes.recover()
    assert json.loads(restarted.state.read_text())[request["correlation"]]["hop"] == 2
    assert len(calls) == len(bus.read(CODEX_SESSION)) == 1


@pytest.mark.parametrize("target", [CODEX_SESSION, AGY_SESSION])
def test_broker_recovery_requires_signed_receipt_despite_mutable_flags(bus, target):
    bus.change(target)
    runtime, sid = target.split(":")
    mid = bus.send(A, target, "request", hop=1, broker_wake=True)["delivered"][target]
    path = bus.layout.inbox_dir / runtime / sid / (mid + ".json")
    original = json.loads(path.read_text())
    assert original["ack_policy"] == "signed-v1"
    path.write_text(json.dumps(dict(original, acked=True, acked_at="not a receipt")))
    assert [m["message_id"] for m in bus.read(target)] == [mid]
    calls = []
    router = Router(bus)
    router.wakes.dispatch = lambda *args: calls.append(args) or "forwarded"
    router.wakes.recover()
    assert calls == [(target, A, mid)]
    bus.read(target, ack=mid)
    proof = bus.acknowledgment(A, target, mid)
    assert proof["receipt"]["acknowledged_at"] != "not a receipt"
    # Interruption between the durable receipt and the envelope update.
    path.write_text(json.dumps(original))
    assert bus.read(target) == []
    assert len(bus.read(target, history=True)) == 1
    bus.read(target, ack=mid)
    assert bus.acknowledgment(A, target, mid) == proof
    receipt = bus.root / "acks" / runtime / sid / (mid + ".json")
    receipt.write_text(json.dumps(dict(proof, signature="00")))
    assert [m["message_id"] for m in bus.read(target)] == [mid]
    router.wakes.recover()
    assert len(calls) == 1


def test_legacy_ack_does_not_replay_on_upgrade(bus):
    bus.change(CODEX_SESSION)
    mid = bus.send(A, CODEX_SESSION, "legacy", hop=1, broker_wake=True)["delivered"][CODEX_SESSION]
    path = bus.layout.inbox_dir / "codex" / CODEX_SESSION.split(":")[1] / (mid + ".json")
    frame = bus.read(CODEX_SESSION)[0]
    frame.pop("ack_policy")
    sig = bus.authenticate(A).sign(encode(frame)).hex()
    path.write_text(json.dumps(dict(frame, signature=sig, acked=True)))
    assert bus.read(CODEX_SESSION) == []
    assert len(bus.read(CODEX_SESSION, history=True)) == 1
    router = Router(bus)
    router.wakes.dispatch = lambda *_: pytest.fail("legacy delivery replayed")
    router.wakes.recover()


@pytest.mark.parametrize("warning", [True, False])
def test_resume_warning_survives_restart_without_replay(bus, monkeypatch, warning):
    from fulcrum import wake

    bus.change(CODEX_SESSION)
    calls = []

    def queue(*args, **kwargs):
        calls.append(1)
        return {"status": "queue-accepted", "resume_requested": True, "stderr_present": warning}

    monkeypatch.setattr(wake, "queue_notice", queue)
    result = Router(bus).route(A, {"action": "send", "to": CODEX_SESSION, "body": "request"})
    mid = result["delivered"][CODEX_SESSION]
    restarted = Router(bus)
    restarted.wakes.recover()
    receipt = restarted.route(A, {"action": "wake-status", "id": mid})
    assert receipt["resume_requested"] and receipt["stderr_present"] is warning
    assert receipt["status"] == "queue-accepted" and not receipt["acknowledged"]
    assert calls == [1]


def test_large_queue_broadcast_uses_entire_idle_window(bus, monkeypatch):
    from fulcrum import broker

    for i in range(25):
        bus.change(f"codex:peer-{i}")
    router = Router(bus)
    monkeypatch.setattr(router.wakes, "attempt", lambda *_: pytest.fail("unexpected wake"))
    now = broker.time.time()
    monkeypatch.setattr(broker.time, "time", lambda: now)
    broadcast = dict(action="send", to="all", body="queued", wake=True)
    direct = dict(action="send", to=A, body="self")
    router.route(A, direct)
    with pytest.raises(ValueError, match="Rate limit"):
        router.route(A, broadcast)
    now += 61
    result = router.route(A, broadcast)
    assert set(result["delivered"]) == set(bus.peers()) - {A}
    assert len(result["delivered"]) == 26
    for recipient, mid in result["delivered"].items():
        message, = bus.read(recipient)
        assert message["message_id"] == mid
        assert message["notification_policy"] == "queue"
        assert "wake_owner" not in message
    for command in (broadcast, direct):
        with pytest.raises(ValueError, match="Rate limit"):
            router.route(A, command)
    now += 61
    assert router.route(A, direct)["notification_policy"] == "queue"


def test_broker_help_exits_before_opening_state(monkeypatch, capsys):
    from fulcrum import broker

    monkeypatch.setattr(broker.sys, "argv", ["fulcrum-broker", "--help"])
    monkeypatch.setattr(broker, "Bus", lambda *_: pytest.fail("unexpected broker startup"))
    with pytest.raises(SystemExit) as exit_info:
        broker.main()
    assert exit_info.value.code == 0
    assert "Local conversation broker" in capsys.readouterr().out


def test_grok_start_requires_live_original_binding(bus, monkeypatch, capsys):
    from fulcrum import broker, bus as client

    rt = RuntimeIdentity("host", "grok", None, False, True)
    addr = "grok:pilot"
    bus.change(addr)
    router = Router(bus)
    monkeypatch.setattr(client, "detect_runtime", lambda: rt)
    monkeypatch.setattr(client, "Bus", lambda _: bus)
    monkeypatch.setenv("CURSOR_CONVERSATION_ID", "fixture")
    monkeypatch.setattr(broker, "request", lambda _, a, cmd: router.route(a, cmd))
    with pytest.raises(ValueError, match="Unpaired"):
        client.confirm_grok_start(bus, rt)
    monkeypatch.setattr(client.sys, "argv", ["bus", "--session", addr, "bind"])
    client.main()
    assert json.loads(capsys.readouterr().out) == {"status": "connected", "first_notice": True, "bound": addr}
    monkeypatch.setattr(client.sys, "argv", ["bus", "confirm-start"])
    client.main()
    assert json.loads(capsys.readouterr().out) == {"status": "connected", "first_notice": False}
    assert client.runtime_status(bus, "grok")["automatic_enrollment"] == "binding-required"
    monkeypatch.setattr(client.sys, "argv", ["bus", "--session", addr, "confirm-start"])
    with pytest.raises(ValueError, match="cannot select"):
        client.main()
    monkeypatch.setenv("CURSOR_CONVERSATION_ID", "other")
    with pytest.raises(ValueError, match="Unpaired"):
        client.confirm_grok_start(bus, rt)
    monkeypatch.setenv("CURSOR_CONVERSATION_ID", "fixture")
    bus.change_manually(addr, True)
    with pytest.raises(ValueError, match="Unpaired"):
        client.confirm_grok_start(bus, rt)


def test_grok_start_failure_does_not_consume_notice(bus, monkeypatch):
    from fulcrum import broker, bus as client

    rt = RuntimeIdentity("host", "grok", None, False, True)
    addr = "grok:pilot"
    bus.change(addr)
    router = Router(bus)
    monkeypatch.setenv("CURSOR_CONVERSATION_ID", "fixture")
    _, digest = client.grok_binding(bus, rt, addr, "bind")
    router.route(addr, dict(action="bind", binding=digest))
    monkeypatch.setattr(broker, "request", lambda *_: [])
    with pytest.raises(ValueError, match="Unconfirmed"):
        client.confirm_grok_start(bus, rt)
    monkeypatch.setattr(broker, "request", lambda _, a, cmd: router.route(a, cmd))
    assert client.confirm_grok_start(bus, rt)["first_notice"] is True


def test_agy_cli_never_uses_gui_bridge(bus, tmp_path, monkeypatch):
    from fulcrum import wake

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("FULCRUM_AGY_CLI_SOCKET", raising=False)
    monkeypatch.setattr(wake, "BRIDGE", tmp_path / "gui.sock")
    monkeypatch.setattr(wake.http.client, "HTTPConnection", lambda *_a, **_k: pytest.fail("wrong adapter"))
    sid = AGY_SESSION.split(":")[1]
    def conversation(app):
        db = tmp_path / ".gemini" / app / "conversations" / (sid + ".db")
        db.parent.mkdir(parents=True)
        db.touch()
    conversation("antigravity-cli")
    bus.change(AGY_SESSION)
    router = Router(bus)
    sent = router.route(A, dict(action="send", to=AGY_SESSION, body="CLI test"))
    mid = sent["delivered"][AGY_SESSION]
    assert sent["wake_status"] == "rejected"
    assert router.wakes.state()[mid]["adapter_outcome"] == "cli-unconfigured"
    assert bus.read(AGY_SESSION)[0]["message_id"] == mid
    for invalid in ("relative", str(wake.BRIDGE)):
        monkeypatch.setenv("FULCRUM_AGY_CLI_SOCKET", invalid)
        assert wake.dispatch_antigravity(AGY_SESSION, A, mid) == "invalid-socket"
    conversation("antigravity")
    assert wake.dispatch_antigravity(AGY_SESSION, A, mid) == "ambiguous-session"


def test_replaced_identity_cannot_inherit_verified_start(bus):
    from fulcrum.bus import claim_start_notice

    previous = bus.peers()[A]
    bus.change_manually(A, True)
    bus.change_manually(A, False)
    with pytest.raises(ValueError, match="revoked"):
        claim_start_notice(bus, A, previous)
    assert claim_start_notice(bus, A, bus.peers()[A])


def test_heal_preserves_expired_signed_envelopes_receipts_and_reply_uniqueness(tmp_path, monkeypatch):
    import time
    from fulcrum.core.inbox import send_message as send_legacy
    from fulcrum.core.policy import heal

    current_now = 1_800_000_000.0
    monkeypatch.setattr(time, "time", lambda: current_now)

    layout = StorageLayout.resolve(home=tmp_path)
    bus = Bus(layout)
    for addr in (CODEX_SESSION, B):
        bus.change(addr)
    router = Router(bus)
    router.wakes.dispatch = lambda *_: "forwarded"

    m1 = router.route(CODEX_SESSION, dict(action="send", to=B, body="request", ttl=600))
    m1_id = m1["delivered"][B]
    router.route(B, dict(action="ack", id=m1_id))
    r1 = router.route(B, dict(action="reply", id=m1_id, body="first-answer", ttl=10))
    r1_id = r1["delivered"][CODEX_SESSION]

    sender_id = RuntimeIdentity("host", "codex", "00000000-0000-0000-0000-000000000002", False, True)
    leg_short, _ = send_legacy(layout, sender=sender_id, to=B, body="legacy-short", ttl_seconds=10)
    leg_long, _ = send_legacy(layout, sender=sender_id, to=B, body="legacy-long", ttl_seconds=600)

    current_now += 30.0

    def snapshot():
        return {
            p: (p.stat().st_mtime_ns, p.read_bytes())
            for p in sorted(tmp_path.rglob("*"))
            if p.is_file()
        }

    before_dry = snapshot()
    dry = heal(layout, dry_run=True, run_probe=False)
    assert snapshot() == before_dry
    assert {
        "code": "EXPIRED_INBOX",
        "action": "would-prune-expired-messages",
        "count": 1,
        "path": str(layout.inbox_dir),
    } in dry["repairs"]

    real = heal(layout, dry_run=False, run_probe=False)
    assert {
        "code": "EXPIRED_INBOX",
        "action": "pruned-expired-messages",
        "count": 1,
        "path": str(layout.inbox_dir),
    } in real["repairs"]

    b_rt, b_sid = B.split(":", 1)
    c_rt, c_sid = CODEX_SESSION.split(":", 1)
    assert not (layout.inbox_dir / b_rt / b_sid / f"{leg_short['message_id']}.json").exists()
    assert (layout.inbox_dir / b_rt / b_sid / f"{leg_long['message_id']}.json").exists()
    assert (layout.inbox_dir / c_rt / c_sid / f"{r1_id}.json").exists()

    assert bus.read(CODEX_SESSION) == []
    assert bus.read(CODEX_SESSION, history=True) == []
    assert router.route(B, dict(action="reply", id=m1_id, body="first-answer"))["duplicate"] is True
    with pytest.raises(ValueError, match="different reply"):
        router.route(B, dict(action="reply", id=m1_id, body="second-answer"))

    current_now += 1000.0
    real2 = heal(layout, dry_run=False, run_probe=False)
    assert {
        "code": "EXPIRED_INBOX",
        "action": "pruned-expired-messages",
        "count": 1,
        "path": str(layout.inbox_dir),
    } in real2["repairs"]
    assert not (layout.inbox_dir / b_rt / b_sid / f"{leg_long['message_id']}.json").exists()
    assert (layout.inbox_dir / b_rt / b_sid / f"{m1_id}.json").exists()
    assert (layout.inbox_dir / c_rt / c_sid / f"{r1_id}.json").exists()
    assert bus.read(B, history=True) == []
    receipt = bus.acknowledgment(CODEX_SESSION, B, m1_id)
    assert receipt is not None and receipt["receipt"]["message_id"] == m1_id


def test_wake_recover_isolates_missing_peer_key(bus):
    p1 = "agy:00000000-0000-0000-0000-000000000001"
    p2 = "codex:00000000-0000-0000-0000-000000000002"
    for addr in (p1, p2):
        bus.change(addr)
    router = Router(bus)
    calls = []
    router.wakes.dispatch = lambda *args: calls.append(args) or "forwarded"
    sent = bus.send(A, p2, "wake-me", broker_wake=True)
    mid = sent["delivered"][p2]

    (bus.root / bus.peers()[p1]).unlink()
    router.wakes.recover()
    assert calls == [(p2, A, mid)]


def test_ack_rejects_empty_and_none_ids(bus):
    router = Router(bus)
    router.route(A, dict(action="send", to=B, body="hello"))
    for bad in ("", None):
        with pytest.raises(ValueError, match="No valid message matches"):
            router.route(B, dict(action="ack", id=bad))
    with pytest.raises(ValueError, match="No valid message matches"):
        bus.read(B, ack="")


def test_broker_frame_limit_and_node_codex_runtime_detection(bus, monkeypatch):
    import io
    import socket
    from fulcrum import broker

    fake_sock = type(
        "FakeSock",
        (),
        {
            "__enter__": lambda s: s,
            "__exit__": lambda *a: None,
            "settimeout": lambda s, t: None,
            "connect": lambda s, a: None,
            "sendall": lambda s, d: None,
            "makefile": lambda s, m: io.BytesIO(b'{"challenge":"c"}\n' + b"a" * 8388609 + b"\n"),
        },
    )()
    monkeypatch.setattr(socket, "socket", lambda *_a, **_k: fake_sock)
    with pytest.raises(ValueError, match="8 MiB"):
        broker._request_once(bus, A, {"action": "peers"})

    monkeypatch.setattr(
        broker,
        "_proc_info_linux",
        lambda pid: (1, "node", "/usr/bin/node /opt/node_modules/@openai/codex/bin/codex.js"),
    )
    assert broker.runtime_of(4242) == "codex"

    monkeypatch.setattr(
        broker,
        "_proc_info_linux",
        lambda pid: (1, "language_server", "/usr/bin/rust-language-server"),
    )
    with pytest.raises(ValueError, match="No supported runtime"):
        broker.runtime_of(4243)
