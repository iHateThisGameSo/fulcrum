"""Tests for the zero-dependency stdio MCP server (JSONL and Content-Length framing)."""

from __future__ import annotations

import io
import json
from pathlib import Path

from fulcrum.core.policy import init_workspace
from fulcrum.mcp.server import handle_request, render_mcp_client_config, serve_stdio
from fulcrum.storage import StorageLayout


def _layout(tmp_path: Path) -> StorageLayout:
    return StorageLayout.resolve(home=tmp_path)


def test_mcp_initialize_tools_list_and_end_to_end_calls(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    init_workspace(layout, run_probe=False)

    init_resp = handle_request(layout, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "fulcrum"

    list_resp = handle_request(layout, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert list_resp is not None
    tools_by_name = {tool["name"]: tool for tool in list_resp["result"]["tools"]}
    tool_names = set(tools_by_name)
    for name in ("handoff_resolve", "handoff_resume"):
        assert tools_by_name[name]["annotations"] == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    assert {"policy_read", "doctor_run", "handoff_new", "handoff_resume", "lock_acquire", "lock_release", "inbox_send", "inbox_read", "inbox_ack"} <= tool_names

    # policy_read
    pol_resp = handle_request(
        layout,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "policy_read", "arguments": {}}},
    )
    assert pol_resp is not None
    pol_payload = json.loads(pol_resp["result"]["content"][0]["text"])
    assert pol_payload["policy_exists"] is True
    assert "Global Agent Policy" in pol_payload["policy"]

    # handoff_new + handoff_resume
    h_new = handle_request(
        layout,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "handoff_new", "arguments": {"title": "GUI handoff", "goal": "Continue in Claude Desktop"}},
        },
    )
    h_data = json.loads(h_new["result"]["content"][0]["text"])
    assert h_data["id"] == "H-001"

    h_res = handle_request(
        layout,
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "handoff_resume", "arguments": {"id": "H-001"}}},
    )
    assert "GUI handoff" in json.loads(h_res["result"]["content"][0]["text"])["packet"]

    # lock_acquire + lock_release
    target = tmp_path / "doc.md"
    target.write_text("hi\n", encoding="utf-8")
    l_acq = handle_request(
        layout,
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "lock_acquire", "arguments": {"path": str(target), "reason": "mcp edit"}},
        },
    )
    assert json.loads(l_acq["result"]["content"][0]["text"])["ok"] is True

    l_rel = handle_request(
        layout,
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "lock_release", "arguments": {"path": str(target)}}},
    )
    assert json.loads(l_rel["result"]["content"][0]["text"])["ok"] is True

    # inbox_send + inbox_read + inbox_ack
    s_resp = handle_request(
        layout,
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "inbox_send",
                "arguments": {"to": "claude:desk-1", "from_address": "chatgpt:web-1", "body": "Ready"},
            },
        },
    )
    msg_id = json.loads(s_resp["result"]["content"][0]["text"])["envelope"]["message_id"]

    r_resp = handle_request(
        layout,
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "inbox_read", "arguments": {"session": "claude:desk-1"}}},
    )
    assert len(json.loads(r_resp["result"]["content"][0]["text"])["messages"]) == 1

    a_resp = handle_request(
        layout,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "inbox_ack", "arguments": {"session": "claude:desk-1", "message_id": msg_id}},
        },
    )
    assert json.loads(a_resp["result"]["content"][0]["text"])["acked"] is True


def test_serve_stdio_supports_jsonl_and_content_length_framing(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    # 1. Newline-delimited JSON
    inp = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    out = io.BytesIO()
    assert serve_stdio(layout, in_stream=inp, out_stream=out) == 0
    lines = out.getvalue().decode("utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"jsonrpc": "2.0", "id": 1, "result": {}}

    # 2. Content-Length framed JSON-RPC
    body = b'{"jsonrpc":"2.0","id":2,"method":"ping"}'
    framed_in = io.BytesIO(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    framed_out = io.BytesIO()
    assert serve_stdio(layout, in_stream=framed_in, out_stream=framed_out) == 0
    raw = framed_out.getvalue().decode("utf-8")
    assert raw.startswith("Content-Length:")
    _, json_part = raw.split("\r\n\r\n", 1)
    assert json.loads(json_part)["id"] == 2


def test_render_mcp_client_config() -> None:
    json_cfg = json.loads(render_mcp_client_config("json"))
    assert "fulcrum" in json_cfg["mcpServers"]
    assert json_cfg["mcpServers"]["fulcrum"]["args"] == ["mcp", "serve"]

    codex_cfg = render_mcp_client_config("codex")
    assert "[mcp_servers.fulcrum]" in codex_cfg
    assert 'args = ["mcp", "serve"]' in codex_cfg
