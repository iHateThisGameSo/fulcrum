import json
from dataclasses import replace

import pytest

from fulcrum import broker, bus, desktop
from fulcrum.core import identity
from fulcrum.core.identity import RuntimeIdentity
from fulcrum.storage import StorageLayout


SID = "00000000-0000-0000-0000-000000000011"
OTHER = "00000000-0000-0000-0000-000000000012"
HOOK = RuntimeIdentity("local", "codex", None, False, pid=123, error="No session ID env var set for codex")
TERMINAL = RuntimeIdentity("local", "codex", SID, True, pid=123)
EVENT = {"hook_event_name": "SessionStart", "session_id": SID}


@pytest.fixture
def network(tmp_path, monkeypatch):
    network = bus.Bus(StorageLayout.resolve(home=tmp_path))
    network.set_session_approval("codex", True)
    monkeypatch.setattr(bus, "confirm", lambda *_: pytest.fail("unexpected prompt"))
    monkeypatch.setattr(bus, "codex_rollout_matches", lambda *_: False)
    monkeypatch.setattr(bus, "desktop_instance", lambda pid: f"desktop-{pid}")
    monkeypatch.setattr(broker, "request", lambda b, addr, cmd: broker.Router(b).route(addr, cmd))
    return network


def test_deferred_start_is_per_terminal_and_one_time(network):
    for sid in (SID, OTHER):
        context = bus.start_hook(network, HOOK, dict(EVENT, session_id=sid), "codex")
        assert "confirm-start" in context["hookSpecificOutput"]["additionalContext"]
        assert sid not in json.dumps(context) + (network.root / "pending-desktop.json").read_text()
    assert not network.peers()
    assert bus.runtime_status(network, "codex")["last_start"]["status"] == "awaiting-terminal"
    assert bus.confirm_desktop_start(network, TERMINAL) == {"status": "connected", "first_notice": True}
    assert list(network.peers()) == [TERMINAL.address]
    with pytest.raises(ValueError, match="matching"):
        bus.confirm_desktop_start(network, TERMINAL)
    bus.start_hook(network, HOOK, EVENT)
    assert not bus.confirm_desktop_start(network, TERMINAL)["first_notice"]
    assert bus.confirm_desktop_start(network, replace(TERMINAL, session_id=OTHER))["first_notice"]


@pytest.mark.parametrize("change", [
    {"runtime": "agy"}, {"verified": False}, {"shared_host": True}, {"pid": 99}, {"session_id": OTHER}
])
def test_other_terminals_cannot_claim_pending_event(network, change):
    bus.start_hook(network, HOOK, EVENT)
    with pytest.raises(ValueError):
        bus.confirm_desktop_start(network, replace(TERMINAL, **change))
    assert not network.peers()


def test_pending_event_expires_and_revocation_wins(network, monkeypatch):
    bus.start_hook(network, HOOK, EVENT)
    now = desktop.time.time()
    monkeypatch.setattr(desktop.time, "time", lambda: now + desktop.MAX_AGE + 1)
    with pytest.raises(ValueError, match="matching"):
        bus.confirm_desktop_start(network, TERMINAL)
    bus.start_hook(network, HOOK, EVENT)
    network.change(TERMINAL.address)
    network.change_manually(TERMINAL.address, remove=True)
    with pytest.raises(ValueError):
        bus.confirm_desktop_start(network, TERMINAL)
    assert not network.peers()
    assert bus.start_hook(network, HOOK, EVENT) == {}


def test_failed_broker_confirmation_can_resume(network, monkeypatch):
    bus.start_hook(network, HOOK, EVENT)
    with monkeypatch.context() as local:
        local.setattr(broker, "request", lambda *_: [])
        with pytest.raises(ValueError, match="broker"):
            bus.confirm_desktop_start(network, TERMINAL)
    assert bus.confirm_desktop_start(network, TERMINAL)["first_notice"]


def test_conflicting_ids_are_never_used(monkeypatch):
    monkeypatch.setattr(identity, "_proc_info_linux", lambda pid: (1, "codex", "codex"))
    monkeypatch.setattr(identity.platform, "system", lambda: "Linux")
    result = identity.detect_runtime(env={"CODEX_SESSION_ID": SID, "CODEX_THREAD_ID": OTHER})
    assert not result.verified and result.session_id is None and "Conflicting" in result.error


def test_unknown_desktop_binary_is_rejected():
    assert desktop.desktop_instance(1) is None
    assert desktop.desktop_instance(desktop.os.getpid()) is None


def test_denied_runtime_never_prompts_or_registers(network):
    network.set_session_approval("codex", False)
    assert bus.start_hook(network, HOOK, EVENT) == {}
    assert not (network.root / "pending-desktop.json").exists()
    assert not network.peers()


def test_policy_change_prevents_pending_enrollment(network):
    bus.start_hook(network, HOOK, EVENT)
    network.set_session_approval("codex", False)
    with pytest.raises(ValueError, match="not approved"):
        bus.confirm_desktop_start(network, TERMINAL)
    assert not network.peers()


@pytest.mark.parametrize("bad_event", [[], None, "ok"])
def test_non_dict_session_start_event_records_invalid_event(network, bad_event):
    with pytest.raises(ValueError, match="Invalid native SessionStart event"):
        bus.start_hook(network, HOOK, bad_event, "codex")
    assert bus.runtime_status(network, "codex")["last_start"]["reason"] == "invalid-event"
