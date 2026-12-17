"""Conversational handoff resolution through the core, CLI, and MCP."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fulcrum.cli import main
from fulcrum.core.handoff import create_handoff, resolve_handoff, resume_handoff
from fulcrum.mcp.server import handle_request
from fulcrum.storage import StorageLayout


def test_resolves_numeric_id_and_portuguese_request(tmp_path: Path) -> None:
    layout = StorageLayout.resolve(home=tmp_path)
    for number in range(1, 12):
        create_handoff(layout, f"Fixture {number}", status="done")
    create_handoff(layout, "Integração do test-host")

    for reference in ("H-012", "12", "h12", "H 12", "continua H 12", "Continue h-012!"):
        assert resolve_handoff(layout, reference) == {"status": "resolved", "id": "H-012"}
    for reference in ("H-000", "H 13", "-12", "H_12"):
        assert resolve_handoff(layout, reference)["status"] == "not_found"
    assert resolve_handoff(layout, "H-001")["id"] == "H-001"


def test_topics_prefer_exact_open_title_and_never_guess_between_matches(tmp_path: Path) -> None:
    layout = StorageLayout.resolve(home=tmp_path)
    exact = create_handoff(layout, "Migração Café")
    another = create_handoff(layout, "Migração Café em produção")
    create_handoff(layout, "Migração Café em homologação", status="done")
    create_handoff(layout, "Cafeteria")

    assert resolve_handoff(layout, "Continua o handoff de MIGRACAO CAFE!")["id"] == exact["id"]
    assert resolve_handoff(layout, "retoma o handoff sobre produção")["id"] == another["id"]
    ambiguous = resume_handoff(layout, "continua o handoff de café", target="agy")
    assert not ambiguous["ok"] and not ambiguous["launched"]
    assert "packet" not in ambiguous
    assert ambiguous["status"] == "ambiguous"
    assert [candidate["id"] for candidate in ambiguous["candidates"]] == [exact["id"], another["id"]]
    assert resolve_handoff(layout, "continua o handoff de homologação")["status"] == "not_found"
    assert resolve_handoff(layout, "continua o handoff")["status"] == "ambiguous"


def test_resume_suggests_checkpoints_and_does_not_write_state(tmp_path: Path) -> None:
    layout = StorageLayout.resolve(home=tmp_path)
    record = create_handoff(layout, "Reusable handoff")
    create_handoff(layout, "Archived", status="cancelled")
    index = layout.handoffs_dir / "index.json"
    index.unlink()
    path = Path(record["_file"])
    before = path.read_bytes()

    result = resume_handoff(layout, "continua o handoff")
    assert result["id"] == record["id"]
    assert "suggest updating this handoff" in result["packet"]
    assert "Wait for the user to request any update" in result["packet"]
    assert not index.exists()
    assert path.read_bytes() == before


def test_cli_accepts_unquoted_id_words_and_returns_ambiguity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    layout = StorageLayout.resolve(home=tmp_path)
    monkeypatch.setenv("FULCRUM_HOME", str(layout.home))
    monkeypatch.setenv("FULCRUM_STATE_DIR", str(layout.state_dir))
    monkeypatch.setenv("FULCRUM_CONFIG_DIR", str(layout.config_dir))
    create_handoff(layout, "Revisão da planilha mensal")
    create_handoff(layout, "Revisão da planilha trimestral")

    assert main(["handoff", "resume", "continua", "H", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == "H-001"
    assert main(["handoff", "resolve", "continua o handoff de planilha trimestral"]) == 0
    assert capsys.readouterr().out == "H-002\n"
    assert main(["handoff", "resume", "continua o handoff de planilha", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ambiguous"
    assert [item["id"] for item in data["candidates"]] == ["H-001", "H-002"]


def test_mcp_resolves_references_and_returns_candidates(tmp_path: Path) -> None:
    layout = StorageLayout.resolve(home=tmp_path)
    create_handoff(layout, "Avaliação do cadastro")
    create_handoff(layout, "Publicação do cadastro")

    def call(name: str, **arguments: object) -> dict:
        response = handle_request(layout, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        assert response is not None
        assert not response["result"]["isError"]
        return json.loads(response["result"]["content"][0]["text"])

    numeric = call("handoff_resume", id="continua H 1", include_learnings=False)
    topic = call("handoff_resume", id="continua o handoff de avaliacao", include_learnings=False)
    assert numeric == topic
    assert numeric["id"] == "H-001"
    assert call("handoff_resolve", reference="publicação")["id"] == "H-002"
    ambiguous = call("handoff_resume", id="continua o handoff de cadastro")
    assert ambiguous["status"] == "ambiguous"
    assert len(ambiguous["candidates"]) == 2
    assert "packet" not in ambiguous
    assert call("handoff_resume", id="continua H 99")["status"] == "not_found"


def test_cli_double_dash_mcp_none_and_clipboard_id(tmp_path: Path, monkeypatch) -> None:
    layout = StorageLayout.resolve(home=tmp_path)
    create_handoff(layout, "Sole open task")

    monkeypatch.setenv("FULCRUM_HOME", str(tmp_path))
    monkeypatch.delenv("FULCRUM_STATE_DIR", raising=False)
    monkeypatch.delenv("FULCRUM_CONFIG_DIR", raising=False)
    assert main(["handoff", "resolve", "--", "-12"]) == 1

    resumed_none = handle_request(
        layout,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "handoff_resume", "arguments": {"id": None}}},
    )
    assert json.loads(resumed_none["result"]["content"][0]["text"])["id"] == "H-001"

    resolved_none = handle_request(
        layout,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "handoff_resolve", "arguments": {"reference": None}}},
    )
    assert json.loads(resolved_none["result"]["content"][0]["text"]) == {"status": "resolved", "id": "H-001"}

    clip = resume_handoff(layout, "Sole open task", target="clipboard", dry_run=True)
    assert clip["ok"] is True and clip["id"] == "H-001"
