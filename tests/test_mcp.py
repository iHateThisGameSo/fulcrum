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


def _parse_framed_stream(raw: bytes) -> list[dict[str, object]]:
    messages: list[dict[str, object]] = []
    pos = 0
    while pos < len(raw):
        sep = raw.index(b"\r\n\r\n", pos)
        header = raw[pos:sep].decode("ascii")
        assert header.startswith("Content-Length: ")
        length = int(header.split(":", 1)[1].strip())
        start = sep + 4
        body = raw[start : start + length]
        assert len(body) == length
        messages.append(json.loads(body.decode("utf-8")))
        pos = start + length
    return messages


def test_serve_stdio_preserves_framed_errors_and_rejects_invalid_content_length(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    # Malformed JSON in a framed message returns a framed -32700 error, then handles next frame.
    bad_body = b"{bad json"
    good_body = b'{"jsonrpc":"2.0","id":7,"method":"ping"}'
    stream_in = io.BytesIO(
        f"Content-Length: {len(bad_body)}\r\n\r\n".encode("ascii")
        + bad_body
        + f"Content-Length: {len(good_body)}\r\n\r\n".encode("ascii")
        + good_body
    )
    stream_out = io.BytesIO()
    assert serve_stdio(layout, in_stream=stream_in, out_stream=stream_out) == 0
    parsed = _parse_framed_stream(stream_out.getvalue())
    assert len(parsed) == 2
    assert parsed[0]["error"]["code"] == -32700  # type: ignore[index]
    assert parsed[1] == {"jsonrpc": "2.0", "id": 7, "result": {}}

    # Negative and oversized Content-Length fail closed in framed mode and stop stream desync.
    for bad_len in (-5, 10**9):
        bad_in = io.BytesIO(
            f"Content-Length: {bad_len}\r\n\r\n".encode("ascii")
            + b'{"jsonrpc":"2.0","id":99,"method":"ping"}\n'
        )
        bad_out = io.BytesIO()
        assert serve_stdio(layout, in_stream=bad_in, out_stream=bad_out) == 0
        msgs = _parse_framed_stream(bad_out.getvalue())
        assert len(msgs) == 1
        assert msgs[0]["error"]["code"] == -32700  # type: ignore[index]

    # Truncated headers or body at EOF fail closed with a single framed -32700 error.
    for trunc_payload in (b"Content-Length: 0\r\n", b"Content-Length: 50\r\n\r\n{}"):
        trunc_in = io.BytesIO(trunc_payload)
        trunc_out = io.BytesIO()
        assert serve_stdio(layout, in_stream=trunc_in, out_stream=trunc_out) == 0
        trunc_msgs = _parse_framed_stream(trunc_out.getvalue())
        assert len(trunc_msgs) == 1
        assert trunc_msgs[0]["error"]["code"] == -32700  # type: ignore[index]

    # Too many headers fail closed in framed mode.
    many_hdr_in = io.BytesIO(
        b"Content-Length: 2\r\n" + b"X-Pad: a\r\n" * 70 + b"\r\n{}"
    )
    many_hdr_out = io.BytesIO()
    assert serve_stdio(layout, in_stream=many_hdr_in, out_stream=many_hdr_out) == 0
    many_hdr_msgs = _parse_framed_stream(many_hdr_out.getvalue())
    assert len(many_hdr_msgs) == 1
    assert many_hdr_msgs[0]["error"]["code"] == -32700  # type: ignore[index]

    # Oversized Content-Length header line emits a single framed -32700 error and stops.
    big_cl_in = io.BytesIO(b"Content-Length: " + b"9" * 9000 + b"\r\n\r\n{}")
    big_cl_out = io.BytesIO()
    assert serve_stdio(layout, in_stream=big_cl_in, out_stream=big_cl_out) == 0
    big_cl_msgs = _parse_framed_stream(big_cl_out.getvalue())
    assert len(big_cl_msgs) == 1
    assert big_cl_msgs[0]["error"]["code"] == -32700  # type: ignore[index]

    # Oversized JSONL line drains cleanly to emit exactly one -32700 error before next line.
    long_line_in = io.BytesIO(
        b"{" + b"a" * 9000 + b'\n{"jsonrpc":"2.0","id":8,"method":"ping"}\n'
    )
    long_line_out = io.BytesIO()
    assert serve_stdio(layout, in_stream=long_line_in, out_stream=long_line_out) == 0
    err_lines = [
        json.loads(line)
        for line in long_line_out.getvalue().decode("utf-8").splitlines()
        if line
    ]
    assert len(err_lines) == 2
    assert err_lines[0]["error"]["code"] == -32700
    assert "exceeds maximum allowed size" in err_lines[0]["error"]["message"]
    assert err_lines[1] == {"jsonrpc": "2.0", "id": 8, "result": {}}
