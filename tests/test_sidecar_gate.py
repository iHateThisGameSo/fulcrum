import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "sidecar_gate", Path(__file__).resolve().parents[1] / "integrations/sidecar_gate.py"
)
sidecar_gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sidecar_gate)


def test_sidecar_gate_validates_strict_uuid_and_configurable_bus_cmd(monkeypatch):
    valid_target = "agy:00000000-0000-0000-0000-000000000001"
    valid_mid = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(sidecar_gate, "credentials", lambda _sock: (4321, os.getuid(), os.getegid()))
    monkeypatch.setattr(sidecar_gate.subprocess, "check_output", lambda *_a, **_k: "4321\n")

    cmd = sidecar_gate.notification(
        SimpleNamespace(),
        {"to": valid_target, "sender": "codex:peer-1", "id": valid_mid},
    )
    assert cmd[0] == "send-message"
    assert "~/.local/bin/fulcrum-bus read" in cmd[3]

    custom = sidecar_gate.notification(
        SimpleNamespace(),
        {"to": valid_target, "sender": "codex:peer-1", "id": valid_mid},
        bus_cmd="/opt/fulcrum/bin/fulcrum-bus",
    )
    assert "/opt/fulcrum/bin/fulcrum-bus read" in custom[3]

    with pytest.raises(ValueError, match="Invalid bus command"):
        sidecar_gate.notification(
            SimpleNamespace(),
            {"to": valid_target, "sender": "codex:peer-1", "id": valid_mid},
            bus_cmd="bad cmd",
        )

    for bad_target in ("agy:" + "-" * 36, "codex:" + valid_mid):
        with pytest.raises(ValueError, match="Invalid identifiers"):
            sidecar_gate.notification(
                SimpleNamespace(),
                {"to": bad_target, "sender": "codex:peer-1", "id": valid_mid},
            )

    with pytest.raises(ValueError, match="Invalid identifiers"):
        sidecar_gate.notification(
            SimpleNamespace(),
            {"to": valid_target, "sender": "codex:peer-1", "id": "-" * 36},
        )

    monkeypatch.setattr(sidecar_gate.subprocess, "check_output", lambda *_a, **_k: "9999\n")
    with pytest.raises(ValueError, match="Broker connection required"):
        sidecar_gate.notification(
            SimpleNamespace(),
            {"to": valid_target, "sender": "codex:peer-1", "id": valid_mid},
        )
