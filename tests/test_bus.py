import json
import subprocess
import sys
import pytest
from fulcrum import bus
from fulcrum.core.identity import RuntimeIdentity
from fulcrum.storage import StorageLayout

A, B, C = "codex:one", "grok:two", "agy:three"


@pytest.fixture
def network(tmp_path):
    instance = bus.Bus(StorageLayout.resolve(home=tmp_path))
    for name in (A, B, C):
        instance.change(name)
    return instance


def test_fanout_and_reply(network):
    info = network.send(A, "all", "hello")
    assert set(info["delivered"]) == {B, C}
    assert network.read(A) == []
    (item,) = network.read(B)
    assert item["delegated_authority"] is False
    network.send(B, A, "reply", item["correlation_id"])
    assert network.read(A)[0]["correlation_id"] == info["correlation"]
    network.read(B, ack=item["message_id"])
    assert not network.read(B)
    assert network.read(B, history=True) == [item]


def test_denied(network):
    with pytest.raises(ValueError):
        network.send("grok:new", A, "test")
    with pytest.raises(ValueError):
        network.send(A, "grok:new", "test")
    with pytest.raises(ValueError):
        network.read("grok:new")
    network.send(A, B, "test")
    network.change(A, True)
    assert not network.read(B)
    network.change(A)
    assert not network.read(B)


def test_tamper_and_ttl(network, monkeypatch):
    network.send(A, C, "hello")
    (path,) = (network.layout.inbox_dir / "agy" / "three").glob("*.json")
    item = json.loads(path.read_text())
    item["body"] = "different"
    path.write_text(json.dumps(item))
    assert not network.read(C)
    network.send(B, C, "short", ttl=1)
    now = bus.time.time()
    monkeypatch.setattr(bus.time, "time", lambda: now + 5)
    assert not network.read(C)


def test_identity():
    host = RuntimeIdentity("test", "grok", None, False, True)
    with pytest.raises(ValueError):
        bus.identify(host, B)
    assert bus.identify(RuntimeIdentity("test", "grok", "two", False, True), B) == B
    with pytest.raises(ValueError):
        bus.identify(host, A)
    with pytest.raises(ValueError):
        bus.identify(RuntimeIdentity("test", "codex", "one", True), "codex:other")
    with pytest.raises(ValueError):
        bus.identify(RuntimeIdentity("test", "grok", "two", False), B)


def test_first_confirmation(network, monkeypatch):
    monkeypatch.setenv("FULCRUM_STATE_DIR", str(network.layout.state_dir))
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setattr(sys, "argv", ["bus", "enroll", "grok:new"])

    def cancel(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "zenity")

    monkeypatch.setattr(bus.subprocess, "run", cancel)
    with pytest.raises(subprocess.CalledProcessError):
        bus.main()
    assert "grok:new" not in network.peers()
    monkeypatch.setattr(bus.subprocess, "run", lambda *a, **kw: None)
    bus.main()
    assert "grok:new" in network.peers()


@pytest.mark.parametrize(
    "runtime, event_field, id_field",
    [("codex", "hook_event_name", "session_id"), ("agy", "hookEventName", "conversationId")],
)
def test_native_session_start_uses_event_and_rejects_mismatched_identity(runtime, event_field, id_field):
    session = "00000000-0000-0000-0000-000000000001"
    event = {event_field: "SessionStart", id_field: session}
    original = RuntimeIdentity("local", runtime, session, True, pid=123)
    assert bus.startup_address(original, event) == f"{runtime}:{session}"
    mismatch = RuntimeIdentity("local", runtime, "another-session", True, pid=123)
    with pytest.raises(ValueError, match="mismatch"):
        bus.startup_address(mismatch, event)
    with pytest.raises(ValueError, match="Invalid"):
        bus.startup_address(original, dict(event, **{id_field: "untrusted-id"}))
    missing_native_id = RuntimeIdentity("local", runtime, None, False, pid=123)
    with pytest.raises(ValueError, match="identity"):
        bus.startup_address(missing_native_id, event)
    forged = RuntimeIdentity("local", runtime, None, False)
    with pytest.raises(ValueError, match="native"):
        bus.startup_address(forged, event)


def test_start_enrollment_confirms_once_and_preserves_revocation(network, monkeypatch):
    prompts = []
    monkeypatch.setattr(bus, "confirm", prompts.append)
    first = "codex:00000000-0000-0000-0000-000000000001"
    second = "codex:00000000-0000-0000-0000-000000000002"
    third = "codex:00000000-0000-0000-0000-000000000003"
    assert network.register_session_start(first)["status"] == "enrolled"
    first_key = network.peers()[first]
    assert network.register_session_start(first)["status"] == "already-enrolled"
    assert network.peers()[first] == first_key
    assert network.register_session_start(second)["status"] == "enrolled"
    network.change_manually(first, remove=True)
    assert network.register_session_start(first)["status"] == "revoked"
    assert first not in network.peers()
    network.set_session_approval("codex", False)
    assert network.register_session_start(third)["status"] == "not-approved"
    assert len(prompts) == 1


def test_denied_runtime_does_not_prompt_on_each_start(network, monkeypatch):
    prompts = []

    def deny(prompt):
        prompts.append(prompt)
        raise subprocess.CalledProcessError(1, "zenity")

    monkeypatch.setattr(bus, "confirm", deny)
    for i in range(2):
        addr = f"agy:00000000-0000-0000-0000-{i:012d}"
        assert network.register_session_start(addr)["status"] == "not-approved"
        assert addr not in network.peers()
    assert len(prompts) == 1


def test_approval_timeout_stays_pending_without_repeated_dialogs(network, monkeypatch):
    prompts = []

    def timeout(prompt):
        prompts.append(prompt)
        raise subprocess.CalledProcessError(5, "zenity")

    monkeypatch.setattr(bus, "confirm", timeout)
    address = "codex:00000000-0000-0000-0000-000000000001"
    assert network.register_session_start(address)["status"] == "approval-pending"
    assert network.register_session_start(address)["status"] == "approval-pending"
    assert address not in network.peers()
    assert len(prompts) == 1


def test_headless_approval_can_be_retried_in_a_graphical_session(network, monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    address = "codex:00000000-0000-0000-0000-000000000001"
    assert network.register_session_start(address)["status"] == "approval-unavailable"
    assert "codex" not in network.session_policy()["runtimes"]
    monkeypatch.setattr(bus, "confirm", lambda _: None)
    assert network.register_session_start(address)["status"] == "enrolled"


def test_revoking_unknown_address_leaves_policy_unchanged(network):
    before = network.session_policy()
    with pytest.raises(ValueError, match="not enrolled"):
        network.change_manually("codex:unknown", remove=True)
    assert network.session_policy() == before



def test_revoked_session_stays_revoked_when_approval_policy_is_lost(network, monkeypatch):
    address = "codex:00000000-0000-0000-0000-000000000001"
    network.change(address)
    before = network.peers()[address]
    network.set_session_approval("codex", True)
    network.change_manually(address, remove=True)
    (network.root / "session-policy.json").unlink()
    network.set_session_approval("codex", True)
    monkeypatch.setattr(bus, "confirm", lambda *_: pytest.fail("prompted for revoked address"))
    assert network.register_session_start(address)["status"] == "revoked"
    assert address not in network.peers()
    network.change_manually(address, remove=False)
    assert network.peers()[address] != before


def test_interrupted_revocation_invalidates_registry_entry(network, monkeypatch):
    original = network.change

    def interrupt(*args, **kwargs):
        raise OSError("simulated failure after recording revocation")

    monkeypatch.setattr(network, "change", interrupt)
    with pytest.raises(OSError):
        network.change_manually(A, remove=True)
    assert A in network.read_registry()
    assert A not in network.peers()
    monkeypatch.setattr(network, "change", original)
    network.change_manually(A, remove=False)
    assert A in network.peers()

@pytest.mark.parametrize("runtime", ["codex", "agy"])
def test_verified_hook_notifies_once_and_requires_a_live_broker(network, monkeypatch, runtime):
    from fulcrum import broker

    sid = "00000000-0000-0000-0000-000000000011"
    ident = RuntimeIdentity("local", runtime, sid, True, pid=123)
    field, id_field = bus.START_EVENTS[runtime]
    event = {field: "SessionStart", id_field: sid, "lastUserInput": "private content"}
    network.set_session_approval(runtime, True)
    latest = network.root / ("last-start-" + runtime + ".json")

    def unavailable(*args):
        raise ConnectionError("not running")

    monkeypatch.setattr(broker, "request", unavailable)
    with pytest.raises(ConnectionError):
        bus.start_hook(network, ident, event, runtime)
    assert json.loads(latest.read_text())["status"] == "broker-unconfirmed"
    monkeypatch.setattr(broker, "request", lambda b, addr, cmd: broker.Router(b).route(addr, cmd))
    response = bus.start_hook(network, ident, event, runtime)
    if runtime == "codex":
        assert response["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        context = response["hookSpecificOutput"]["additionalContext"]
    else:
        context = response["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "registration verified" in context and "wake has not been tested" in context
    assert "private content" not in context + latest.read_text()
    assert json.loads(latest.read_text())["status"] == "connected"
    assert bus.start_hook(network, ident, event, runtime) == {}
    network.change_manually(ident.address, remove=True)
    assert bus.start_hook(network, ident, event, runtime) == {}
    assert json.loads(latest.read_text())["status"] == "revoked"
    network.change_manually(ident.address, remove=False)
    assert bus.start_hook(network, ident, event, runtime) == response


def test_start_hook_rejects_wrong_runtime_without_registration(network, monkeypatch):
    monkeypatch.setattr(bus, "confirm", lambda *_: pytest.fail("unexpected authorization"))
    ident = RuntimeIdentity("local", "codex", "one", True, pid=123)
    with pytest.raises(ValueError, match="runtime"):
        bus.start_hook(network, ident, {}, "agy")
    assert json.loads((network.root / "last-start-agy.json").read_text())["status"] == "identity-unverified"

def test_runtime_status_separates_approval_and_startup(network):
    before = bus.runtime_status(network, "agy")
    assert before["last_start"] is None and before["automatic_enrollment"] == "unconfigured"
    network.set_session_approval("agy", None)
    pending = bus.runtime_status(network, "agy")
    assert pending["resume"] == "fulcrum-bus runtime-approval agy allow"
    assert pending["automatic_enrollment"] == "pending"
    network.set_session_approval("agy", False)
    assert bus.runtime_status(network, "agy")["automatic_enrollment"] == "denied"
    network.set_session_approval("agy", True)
    approved = bus.runtime_status(network, "agy")
    assert approved["automatic_enrollment"] == "allowed" and approved["last_start"] is None
    assert "resume" not in approved and bus.runtime_status(network, "codex")["automatic_enrollment"] == "unconfigured"


@pytest.mark.parametrize("sid, reason", [
    (None, "session-id-missing"),
    ("other", "session-id-mismatch"),
])
def test_startup_diagnostics_do_not_expose_identity_or_hook_data(network, sid, reason):
    event = {"session_id": "00000000-0000-0000-0000-000000000025", "hook_event_name": "SessionStart",
             "cwd": "/private", "input": "private text"}
    ident = RuntimeIdentity("local", "codex", sid, bool(sid), pid=123)
    with pytest.raises(ValueError):
        bus.start_hook(network, ident, event, "codex")
    result = bus.runtime_status(network, "codex")
    assert result["last_start"]["reason"] == reason
    assert set(result["last_start"]) == {"at", "status", "reason"}
    assert "private" not in json.dumps(result) and event["session_id"] not in json.dumps(result)


def test_codex_native_hook_can_use_exact_process_owned_rollout_only(monkeypatch):
    sid = "00000000-0000-0000-0000-000000000055"
    event = {"hook_event_name": "SessionStart", "session_id": sid}
    calls = []
    monkeypatch.setattr(bus, "codex_rollout_matches", lambda pid, value: calls.append((pid, value)) or True)
    ident = RuntimeIdentity("local", "codex", None, False, pid=222, error="No session ID env var set for codex")
    assert bus.startup_address(ident, event) == f"codex:{sid}"
    for rejected in (
        RuntimeIdentity("local", "codex", "another", True, pid=222),
        RuntimeIdentity("local", "codex", None, False, pid=222, error="Invalid session ID"),
        RuntimeIdentity("local", "codex", None, False, True, pid=222, error=ident.error),
    ):
        with pytest.raises(ValueError):
            bus.startup_address(rejected, event)
    assert calls == [(222, sid)]
    monkeypatch.setattr(bus, "codex_rollout_matches", lambda *_: False)
    with pytest.raises(ValueError):
        bus.startup_address(ident, event)


def test_rollout_proof_requires_single_matching_open_file(tmp_path):
    sid = "00000000-0000-0000-0000-000000000055"
    root = tmp_path / "sessions"
    root.mkdir()
    descriptors = tmp_path / "fd"
    descriptors.mkdir()
    path = root / f"rollout-time-{sid}.jsonl"
    path.touch()
    assert not bus.single_open_rollout(descriptors, root, sid)
    (descriptors / "3").symlink_to(path)
    assert bus.single_open_rollout(descriptors, root, sid)
    assert not bus.single_open_rollout(descriptors, root, "unrelated")
    (descriptors / "4").symlink_to(root / "rollout-time-other.jsonl")
    assert not bus.single_open_rollout(descriptors, root, sid)


def test_revoke_unlinks_private_key_and_prevalidates_before_confirm(network, monkeypatch):
    peer = "codex:00000000-0000-0000-0000-000000000099"
    network.change(peer)
    key_path = network.root / network.peers()[peer]
    assert key_path.exists()
    network.change_manually(peer, True)
    assert not key_path.exists()

    monkeypatch.setattr(bus, "confirm", lambda _p: pytest.fail("confirm should not be called"))
    for argv in (["bus", "enroll", "muse:mewie"], ["bus", "revoke", "codex:00000000-0000-0000-0000-000000000098"]):
        monkeypatch.setattr(bus.sys, "argv", argv)
        with pytest.raises(ValueError):
            bus.main()


def test_read_pagination_limit_after_and_validation(network):
    alice = "codex:00000000-0000-0000-0000-0000000000a1"
    bob = "codex:00000000-0000-0000-0000-0000000000b2"
    network.change(alice)
    network.change(bob)
    ids = []
    for i in range(5):
        sent = network.send(alice, bob, f"msg-{i}", correlation="00000000-0000-0000-0000-0000000000c3")
        ids.append(sent["delivered"][bob])

    page1 = network.read(bob, limit=2)
    assert [m["message_id"] for m in page1] == ids[:2]

    page2 = network.read(bob, limit=2, after=page1[-1]["message_id"])
    assert [m["message_id"] for m in page2] == ids[2:4]

    # Acknowledge page1; unread pagination using the acked cursor still resumes strictly after it.
    for msg in page1:
        assert network.read(bob, ack=msg["message_id"]) == {"acked": msg["message_id"]}
    page2_after_ack = network.read(bob, limit=2, after=page1[-1]["message_id"])
    assert [m["message_id"] for m in page2_after_ack] == ids[2:4]

    page3 = network.read(bob, history=True, limit=2, after=page2[-1]["message_id"])
    assert [m["message_id"] for m in page3] == ids[4:]
    assert network.read(bob, history=True, limit=2, after=page3[-1]["message_id"]) == []

    for bad_limit in (0, -3, True, "2"):
        with pytest.raises(ValueError, match="limit"):
            network.read(bob, limit=bad_limit)
    with pytest.raises(ValueError, match="after"):
        network.read(bob, after="not-a-uuid")
    with pytest.raises(ValueError, match="cursor"):
        network.read(bob, after="00000000-0000-4000-8000-999999999999")


def test_read_pagination_tiebreak_expired_cursor_broker_and_cli(network, monkeypatch, capsys):
    from fulcrum import broker

    alice = "codex:00000000-0000-0000-0000-0000000000c1"
    bob = "codex:00000000-0000-0000-0000-0000000000d2"
    network.change(alice)
    network.change(bob)
    corr = "00000000-0000-0000-0000-0000000000e3"
    m1 = network.send(alice, bob, "first", correlation=corr, ttl=5)["delivered"][bob]
    m2 = network.send(alice, bob, "second", correlation=corr, ttl=600)["delivered"][bob]
    m3 = network.send(alice, bob, "third", correlation=corr, ttl=600)["delivered"][bob]

    # Force identical created_at_epoch on m2 and m3 to verify deterministic message_id tie-breaking.
    box = network.layout.inbox_dir / "codex" / "00000000-0000-0000-0000-0000000000d2"
    shared_ts = 1700000000.0
    for mid, exp in ((m2, 9999999999.0), (m3, 9999999999.0)):
        raw = bus.json.loads((box / f"{mid}.json").read_text())
        raw["created_at_epoch"] = shared_ts
        raw["expires_at_epoch"] = exp
        payload = {k: v for k, v in raw.items() if k not in ("signature", "acked", "acked_at")}
        raw["signature"] = network.authenticate(alice).sign(bus.encode(payload)).hex()
        (box / f"{mid}.json").write_text(bus.json.dumps(raw))
    raw1 = bus.json.loads((box / f"{m1}.json").read_text())
    raw1["created_at_epoch"] = shared_ts - 10.0
    raw1["expires_at_epoch"] = 1.0  # already expired cursor
    payload1 = {k: v for k, v in raw1.items() if k not in ("signature", "acked", "acked_at")}
    raw1["signature"] = network.authenticate(alice).sign(bus.encode(payload1)).hex()
    (box / f"{m1}.json").write_text(bus.json.dumps(raw1))

    # Expired cursor m1 still yields m2 and m3 ordered deterministically by message_id.
    ordered_pair = sorted([m2, m3])
    router = broker.Router(network)
    page_a = router.route(bob, {"action": "read", "limit": 1, "after": m1})
    assert [m["message_id"] for m in page_a] == [ordered_pair[0]]
    page_b = router.route(bob, {"action": "read", "limit": 2, "after": ordered_pair[0]})
    assert [m["message_id"] for m in page_b] == [ordered_pair[1]]

    # Strict Router validation rejects non-bool history and unexpected keys.
    with pytest.raises(ValueError, match="boolean"):
        router.route(bob, {"action": "read", "history": "false"})
    with pytest.raises(ValueError, match="Unsupported"):
        router.route(bob, {"action": "read", "extra": 1})

    # Exercise bus.main() CLI flags --limit / --after.
    from fulcrum.core.identity import RuntimeIdentity

    monkeypatch.setattr(bus, "StorageLayout", type("_L", (), {"resolve": staticmethod(lambda: network.layout)}))
    monkeypatch.setattr(bus, "detect_runtime", lambda: RuntimeIdentity("local", "codex", bob.split(":")[1], True))
    monkeypatch.setattr(broker, "request", lambda b, addr, cmd: router.route(addr, cmd))
    monkeypatch.setattr(bus.sys, "argv", ["bus", "read", "--limit", "1", "--after", m1])
    bus.main()
    cli_out = bus.json.loads(capsys.readouterr().out)
    assert [m["message_id"] for m in cli_out] == [ordered_pair[0]]
