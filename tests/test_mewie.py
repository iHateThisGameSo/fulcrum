import importlib.util
import io
import os
from pathlib import Path
import socket
import threading
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fulcrum import mewie
from fulcrum.bus import MEWIE, Bus, canonical
from fulcrum.broker import Router
from fulcrum.storage import StorageLayout

spec = importlib.util.spec_from_file_location(
    "client", Path(__file__).resolve().parents[1] / "contrib/mewie/client.py")
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)


@pytest.fixture
def pair(tmp_path, monkeypatch):
    bus = Bus(StorageLayout.resolve(home=tmp_path / "broker"))
    bus.change("grok:fixture")
    key = client.local_key(tmp_path / "external", True)
    public = key.public_key().public_bytes_raw().hex()
    bus.enroll_mewie(public)
    assert not (bus.root / public).exists()
    router = Router(bus)
    monkeypatch.setattr(mewie, "credentials", lambda: (os.getuid(), os.getegid()))

    def call(action, *, signer=key, **args):
        a, b = socket.socketpair()
        with a, b:
            def serve():
                with a:
                    mewie.ExternalHandler(a, None, SimpleNamespace(router=router))
            handler = threading.Thread(target=serve)
            handler.start()
            try:
                return client.exchange(b, signer, dict(action=action, **args))
            finally:
                b.close()
                handler.join(6)
                assert not handler.is_alive()
    return router, call


def test_exchange_and_receipts(pair):
    router, call = pair
    bus = router.bus
    peer = "grok:fixture"
    assert call("bind") == {"bound": MEWIE}
    assert call("peers") == [peer, MEWIE]
    ping = call("send", to=peer, body="ping", correlation="roundtrip")
    mid = ping["delivered"][peer]
    assert bus.read(peer)[0]["message_id"] == mid
    bus.read(peer, ack=mid)
    assert call("ack-receipt", recipient=peer, id=mid)["receipt"]["sender"] == MEWIE
    pong = bus.send(peer, MEWIE, "pong", "roundtrip", hop=2, in_reply_to=mid)
    message, = call("read")
    assert message["body"] == "pong" and message["in_reply_to"] == mid
    assert message["correlation_id"] == "roundtrip"
    reply = call("reply", id=pong["delivered"][MEWIE], body="received")
    assert reply["hop"] == 3 and reply["correlation"] == "roundtrip"
    assert call("reply", id=message["message_id"], body="received")["duplicate"]
    call("ack", id=message["message_id"])
    assert call("read") == []
    assert bus.acknowledgment(peer, MEWIE, message["message_id"])
    own = call("send", to=MEWIE, body="local")["delivered"][MEWIE]
    assert call("read")[0]["message_id"] == own
    assert call("ack", id=own) == {"acked": own}
    assert call("read") == []


def test_refuse_bad_identity_and_routes(pair, monkeypatch):
    router, call = pair
    with pytest.raises(ValueError):
        call("peers", signer=Ed25519PrivateKey.generate())
    with pytest.raises(ValueError):
        router.bus.change(MEWIE)
    with pytest.raises(ValueError):
        router.bus.enroll_mewie("ab" * 32)
    with pytest.raises(ValueError):
        canonical("muse:other")
    with pytest.raises(ValueError):
        router.route(MEWIE, dict(action="peers"))
    with pytest.raises(ValueError):
        call("send", to="all", body="no")
    with pytest.raises(ValueError):
        call("wake-retry")
    with pytest.raises(ValueError):
        call("send", to=MEWIE, body="no", hop=1)
    with monkeypatch.context() as patch:
        patch.setattr(mewie, "credentials", lambda: (os.getuid(), os.getegid() + 1))
        with pytest.raises((ValueError, OSError)):
            call("peers")
    router.bus.change_manually(MEWIE, True)
    with pytest.raises(ValueError):
        call("peers")


def test_limits(pair):
    _, call = pair
    for i in range(4):
        assert call("send", to=MEWIE, body="ok", correlation="cap")["hop"] == i + 1
    with pytest.raises(ValueError):
        call("send", to=MEWIE, body="over", correlation="cap")
    for i in range(20):
        call("send", to=MEWIE, body="ok")
    with pytest.raises(ValueError):
        call("send", to=MEWIE, body="over")


def test_private_storage(tmp_path):
    root = tmp_path / "local"
    key = client.local_key(root, True)
    assert client.local_key(root, True).public_key() == key.public_key()
    path = root / "mewie.ed25519"
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    with pytest.raises(ValueError):
        client.local_key(root)


def test_bad_frame_signature(pair):
    router, call = pair
    with pytest.raises(ValueError):
        client.check_frame({"type": "unknown"}, {}, "")
    with pytest.raises(InvalidSignature):
        mewie.RemoteSigner(SimpleNamespace(
            wfile=io.BytesIO(),
            rfile=io.BytesIO(b'{"proof":"00"}\n')
        ), router.bus.peers()[MEWIE]).sign(b"{}")


def test_restricted_arguments(pair):
    _, call = pair
    with pytest.raises(ValueError):
        call("read", history="false")
    with pytest.raises(ValueError):
        call("bind", address="codex:other")
    with pytest.raises(ValueError):
        call("send", to=MEWIE, body="hello", wake=False)


def test_wrong_uid(pair, monkeypatch):
    _, call = pair
    monkeypatch.setattr(mewie, "credentials", lambda: (os.getuid() + 1, os.getegid()))
    with pytest.raises((ValueError, OSError)):
        call("bind")


def test_listener_permissions_and_native_exchange(pair, monkeypatch, tmp_path):
    router, _ = pair
    folder = tmp_path / "restricted"
    folder.mkdir()
    path = folder / "m.sock"
    monkeypatch.setattr(mewie, "SOCKET", path)
    with pytest.raises(ValueError):
        mewie.start_listener(router)
    folder.chmod(0o2710)
    listener = mewie.start_listener(router)
    try:
        assert path.stat().st_mode & 0o777 == 0o660
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(str(path))
            key = client.local_key(tmp_path / "external")
            assert client.exchange(sock, key, {"action": "bind"}) == {"bound": MEWIE}
    finally:
        listener.shutdown()
        listener.server_close()


def test_acceptance_correlation(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "accept", Path(__file__).resolve().parents[1] / "contrib/mewie/accept.py")
    accept = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(accept)
    state = tmp_path / "accept.json"
    state.write_text('{"ping":"request","correlation":"first","peer":"grok:fixture"}')
    pong = {"message_id": "answer", "from": {"address": "grok:fixture"}, "to": MEWIE,
            "correlation_id": "other", "in_reply_to": "request", "body": "pong"}
    monkeypatch.setattr(accept, "run", lambda *args: [pong])
    with pytest.raises(SystemExit):
        accept.main(state, "verify")
    with pytest.raises(SystemExit):
        accept.main(state, "ping")


@pytest.mark.parametrize("runtime", ["codex", "agy", "grok"])
def test_client_protocol(tmp_path, monkeypatch, runtime):
    """Exercise the selected client request code against an isolated candidate broker."""
    import json
    import subprocess
    import sys
    from fulcrum import broker

    legacy = os.environ.get("FULCRUM_TEST_LEGACY_SRC")
    source = Path(legacy) if legacy else Path(__file__).resolve().parents[1] / "src"
    assert (source / "fulcrum/broker.py").is_file()
    bus = Bus(StorageLayout.resolve(home=tmp_path, state_dir=tmp_path / "state"))
    key = client.local_key(tmp_path / "external", True)
    bus.enroll_mewie(key.public_key().public_bytes_raw().hex())
    address = runtime + ":fixture"
    bus.change(address)
    router = Router(bus)
    # No process discovery, active accounts, production sockets or notification adapters.
    monkeypatch.setattr(broker, "runtime_of", lambda pid: runtime)
    monkeypatch.setattr(mewie, "credentials", lambda: (os.getuid(), os.getegid()))
    with broker.Server(str(bus.root / "broker.sock"), broker.Handler) as server:
        server.router = router
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            def request(action, **fields):
                code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from fulcrum.bus import Bus, StorageLayout, parse_address
from fulcrum.broker import request
root = Path(sys.argv[2])
bus = Bus(StorageLayout.resolve(home=root, state_dir=root / "state"))
print(json.dumps(request(bus, sys.argv[3], json.loads(sys.argv[4]))))
"""
                if runtime == "grok":
                    fields["binding"] = "7" * 64
                return json.loads(subprocess.check_output([
                    sys.executable, "-IB", "-c", code, str(source), str(tmp_path), address,
                    json.dumps(dict(action=action, **fields))]))
            if runtime == "grok":
                request("bind")
            first = request("send", to=MEWIE, body="direct", wake=True, ttl=600, correlation=None)
            assert MEWIE in first["delivered"]
            folder = tmp_path / "sg"
            folder.mkdir()
            folder.chmod(0o2710)
            path = folder / "m.sock"
            monkeypatch.setattr(mewie, "SOCKET", path)
            listener = mewie.start_listener(router)
            try:
                def external(action, **fields):
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.connect(str(path))
                        return client.exchange(sock, key, dict(action=action, **fields))
                assert external("read")[0]["message_id"] == first["delivered"][MEWIE]
                second = external("send", to=address, body="question")
                question, = request("read")
                assert question["message_id"] == second["delivered"][address]
                reply = request("reply", id=question["message_id"], body="answer", wake=True, ttl=600)
                assert reply["correlation"] == second["correlation"]
                assert any(m.get("in_reply_to") == question["message_id"]
                           and m["message_id"] == reply["delivered"][MEWIE] for m in external("read"))
            finally:
                listener.shutdown()
                listener.server_close()
        finally:
            server.shutdown()
            worker.join()


def test_no_ping_without_active_listener(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "accept", Path(__file__).resolve().parents[1] / "contrib/mewie/accept.py")
    accept = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(accept)
    calls = []
    monkeypatch.setattr(accept.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(accept.subprocess, "check_output", lambda args: b"123")
    monkeypatch.setattr(accept.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=os.getegid()))
    monkeypatch.setattr(accept, "SOCKET", tmp_path / "probe.sock")

    def stale(*args):
        calls.append(args)
        return dict(bound=MEWIE, pid=124, uid=os.getuid())

    monkeypatch.setattr(accept, "run", stale)
    state = tmp_path / "record.json"
    with pytest.raises(FileNotFoundError):
        accept.main(state, "ping")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(accept.SOCKET))
        accept.SOCKET.chmod(0o660)
        with pytest.raises(SystemExit):
            accept.main(state, "ping")
    assert calls == [("probe",)] and not state.exists()
