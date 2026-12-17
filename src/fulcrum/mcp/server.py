"""Zero-dependency stdio MCP server (JSON-RPC 2.0) for Fulcrum.

Exposes the exact same core primitives (`policy`, `doctor`/`heal`, `handoff`,
`lock`, `inbox`) to GUI clients (Claude Desktop, Codex Desktop, Antigravity,
ChatGPT Desktop) without requiring bash access.

Supports both newline-delimited JSON-RPC (MCP 2024-11-05+ stdio) and
`Content-Length` LSP-style framed stdio messages.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from typing import Any, BinaryIO

from fulcrum import __version__
from fulcrum.core.handoff import (
    create_handoff,
    get_handoff,
    list_handoffs,
    resolve_handoff,
    resume_handoff,
    update_handoff,
)
from fulcrum.core.identity import detect_runtime, parse_address
from fulcrum.core.inbox import ack_message, read_messages, send_message
from fulcrum.core.lock import acquire_lock, list_active_locks, release_lock
from fulcrum.core.policy import diagnose, heal
from fulcrum.storage import StorageLayout

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "policy_read",
        "description": "Read the single global AGENTS.md policy and shared AGENTS_LEARNINGS.md pitfalls.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_learnings": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "doctor_run",
        "description": "Run Fulcrum diagnostics and optionally self-heal drifted bridges, permissions, and stale locks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "heal": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "handoff_list",
        "description": "List cross-provider handoffs (optionally only open ones).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "open_only": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "handoff_show",
        "description": "Show full details of a handoff by ID (e.g. H-001).",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "handoff_new",
        "description": "Create a new durable cross-provider handoff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "goal": {"type": "string", "default": ""},
                "next_step": {"type": "string", "default": ""},
                "repo": {"type": "string"},
                "runtime": {"type": "string", "default": "mcp"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "handoff_update",
        "description": "Update an existing handoff's status, next step, decisions, blockers, or work log.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "status": {"type": "string"},
                "goal": {"type": "string"},
                "next_step": {"type": "string"},
                "add_decision": {"type": "string"},
                "add_blocker": {"type": "string"},
                "clear_blockers": {"type": "boolean", "default": False},
                "note": {"type": "string"},
                "runtime": {"type": "string"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "handoff_resolve",
        "description": "Find a Fulcrum handoff by ID or open topic. Pass the user's reference verbatim. "
                       "If ambiguous, ask the user to pick a returned ID.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"reference": {"type": "string", "description": "A handoff ID, topic, or natural request."}},
        },
    },
    {
        "name": "handoff_resume",
        "description": "Use when the user asks to continue a Fulcrum handoff, such as 'continua H 12' or "
                       "'continua o handoff de [assunto]'. Pass the request verbatim and ask the user if ambiguous. "
                       "Resuming is read-only. Suggest an update only at a significant checkpoint.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Handoff ID, topic, or natural request. Omit for the sole open handoff."},
                "include_learnings": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "lock_status",
        "description": "Inspect active scope locks (optionally filtered to paths overlapping `path`).",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
        },
    },
    {
        "name": "lock_acquire",
        "description": "Acquire an advisory flock scope lock bound to this MCP server process.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "reason": {"type": "string"},
                "wait_seconds": {"type": "number", "default": 0},
                "session": {"type": "string"},
            },
            "required": ["path", "reason"],
        },
    },
    {
        "name": "lock_release",
        "description": "Release a previously acquired scope lock.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["path"],
        },
    },
    {
        "name": "inbox_send",
        "description": "Send a durable JSON message to another agent session (`<runtime>:<session_id>`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "body": {},
                "from_address": {"type": "string"},
                "msg_type": {"type": "string", "default": "message"},
                "correlation_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["to", "body"],
        },
    },
    {
        "name": "inbox_read",
        "description": "Read durable messages for a session (`<runtime>:<session_id>`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "unread_only": {"type": "boolean", "default": True},
            },
            "required": ["session"],
        },
    },
    {
        "name": "inbox_ack",
        "description": "Acknowledge a message in a session's inbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "message_id": {"type": "string"},
            },
            "required": ["session", "message_id"],
        },
    },
]


def call_tool(layout: StorageLayout, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an MCP tool invocation to `fulcrum.core` and return a JSON-serializable dict."""
    args = arguments or {}

    if name == "policy_read":
        policy = (
            layout.policy_file.read_text(encoding="utf-8", errors="replace")
            if layout.policy_file.exists()
            else ""
        )
        learnings = ""
        if args.get("include_learnings", True) and layout.learnings_file.exists():
            learnings = layout.learnings_file.read_text(encoding="utf-8", errors="replace")
        return {
            "policy_path": str(layout.policy_file),
            "policy_exists": layout.policy_file.exists(),
            "policy": policy,
            "learnings_path": str(layout.learnings_file),
            "learnings": learnings,
        }

    if name == "doctor_run":
        if args.get("heal"):
            return heal(layout, dry_run=bool(args.get("dry_run", False)), run_probe=False)
        return diagnose(layout, run_probe=False)

    if name == "handoff_list":
        return {"handoffs": list_handoffs(layout, open_only=bool(args.get("open_only", True)))}

    if name == "handoff_show":
        item = get_handoff(layout, str(args["id"]))
        if item is None:
            raise KeyError(f"Handoff not found: {args['id']}")
        return item

    if name == "handoff_new":
        return create_handoff(
            layout,
            str(args["title"]),
            goal=str(args.get("goal", "")),
            next_step=str(args.get("next_step", "")),
            repo=args.get("repo"),
            runtime=str(args.get("runtime", "mcp")),
        )

    if name == "handoff_update":
        return update_handoff(
            layout,
            str(args["id"]),
            status=args.get("status"),
            goal=args.get("goal"),
            next_step=args.get("next_step"),
            add_decision=args.get("add_decision"),
            add_blocker=args.get("add_blocker"),
            clear_blockers=bool(args.get("clear_blockers", False)),
            note=args.get("note"),
            runtime=args.get("runtime"),
        )

    if name == "handoff_resolve":
        return resolve_handoff(layout, str(args.get("reference") or ""))

    if name == "handoff_resume":
        result = resume_handoff(
            layout,
            str(args.get("id") or ""),
            include_learnings=bool(args.get("include_learnings", True)),
        )
        if result["ok"]:
            return {"id": result["id"], "packet": result["packet"]}
        return result

    if name == "lock_status":
        return {"locks": list_active_locks(layout, scope_filter=args.get("path"))}

    if name == "lock_acquire":
        res = acquire_lock(
            layout,
            str(args["path"]),
            reason=str(args["reason"]),
            wait_seconds=float(args.get("wait_seconds", 0.0)),
            owner_pid=os.getpid(),
            session_id=args.get("session"),
        )
        return {"ok": res.ok, "message": res.message, "lock": res.lock, "conflicts": res.conflicts}

    if name == "lock_release":
        res = release_lock(
            layout,
            str(args["path"]),
            force=bool(args.get("force", False)),
            owner_pid=os.getpid(),
        )
        return {"ok": res.ok, "message": res.message, "lock": res.lock}

    if name == "inbox_send":
        sender = detect_runtime(explicit_as=args.get("from_address"))
        env, created = send_message(
            layout,
            sender=sender,
            to=str(args["to"]),
            body=args["body"],
            msg_type=str(args.get("msg_type", "message")),
            correlation_id=args.get("correlation_id"),
            idempotency_key=args.get("idempotency_key"),
        )
        return {"created": created, "envelope": env}

    if name == "inbox_read":
        rt, sid = parse_address(str(args["session"]))
        msgs = read_messages(
            layout,
            runtime=rt,
            session_id=sid,
            unread_only=bool(args.get("unread_only", True)),
        )
        return {"session": f"{rt}:{sid}", "messages": msgs}

    if name == "inbox_ack":
        rt, sid = parse_address(str(args["session"]))
        env = ack_message(layout, runtime=rt, session_id=sid, message_id=str(args["message_id"]))
        return {"acked": True, "envelope": env}

    raise KeyError(f"Unknown tool: {name}")


def handle_request(layout: StorageLayout, request: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 message and return the response (or None for notifications)."""
    method = request.get("method")
    req_id = request.get("id")
    params = request.get("params") or {}

    # Notifications have no `id` and expect no reply.
    if req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fulcrum", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            payload = call_tool(layout, tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, indent=2, sort_keys=True)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


MAX_HEADER_LINE_BYTES = 8192
MAX_HEADER_LINES = 64
MAX_TOTAL_HEADER_BYTES = 32768
MAX_FRAME_BYTES = 16 * 1024 * 1024


class _FramingParseError(ValueError):
    def __init__(self, message: str, framing: str, *, fatal: bool = False) -> None:
        super().__init__(message)
        self.framing = framing
        self.fatal = fatal


def _drain_line(stream: BinaryIO, max_bytes: int = MAX_FRAME_BYTES) -> bool:
    """Discard remaining bytes of an oversized line up to newline or EOF."""
    drained = 0
    while drained < max_bytes:
        chunk = stream.readline(min(65536, max_bytes - drained))
        if not chunk or chunk.endswith(b"\n"):
            return True
        drained += len(chunk)
    return False


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message (auto-detecting Content-Length framing vs newline JSON)."""
    line = stream.readline(MAX_HEADER_LINE_BYTES + 1)
    if not line:
        return None, "jsonl"
    is_content_length = line.lstrip().lower().startswith(b"content-length:")
    if len(line) > MAX_HEADER_LINE_BYTES:
        if is_content_length:
            raise _FramingParseError(
                "Header line exceeds maximum allowed size",
                "framed",
                fatal=True,
            )
        drained = True if line.endswith(b"\n") else _drain_line(stream)
        raise _FramingParseError(
            "Message line exceeds maximum allowed size",
            "jsonl",
            fatal=not drained,
        )
    stripped = line.strip()
    if not stripped:
        return {}, "jsonl"

    if is_content_length:
        raw_len = stripped.split(b":", 1)[1].strip()
        header_lines = 1
        total_header_bytes = len(line)
        while True:
            hdr = stream.readline(MAX_HEADER_LINE_BYTES + 1)
            if not hdr:
                raise _FramingParseError("Truncated frame headers at EOF", "framed", fatal=True)
            if hdr in (b"\r\n", b"\n"):
                break
            if len(hdr) > MAX_HEADER_LINE_BYTES:
                raise _FramingParseError(
                    "Header line exceeds maximum allowed size",
                    "framed",
                    fatal=True,
                )
            header_lines += 1
            total_header_bytes += len(hdr)
            if header_lines > MAX_HEADER_LINES or total_header_bytes > MAX_TOTAL_HEADER_BYTES:
                raise _FramingParseError(
                    "Frame headers exceed maximum count or size",
                    "framed",
                    fatal=True,
                )
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise _FramingParseError(
                f"Invalid Content-Length header: {exc}",
                "framed",
                fatal=True,
            ) from exc
        if length < 0 or length > MAX_FRAME_BYTES:
            raise _FramingParseError(
                f"Invalid Content-Length {length} (must be 0..{MAX_FRAME_BYTES})",
                "framed",
                fatal=True,
            )
        body = stream.read(length)
        if len(body) != length:
            raise _FramingParseError(
                f"Truncated frame body: expected {length} bytes, got {len(body)}",
                "framed",
                fatal=True,
            )
        try:
            return json.loads(body.decode("utf-8")), "framed"
        except ValueError as exc:
            raise _FramingParseError(str(exc), "framed") from exc

    try:
        return json.loads(stripped.decode("utf-8")), "jsonl"
    except ValueError as exc:
        raise _FramingParseError(str(exc), "jsonl") from exc


def _write_message(stream: BinaryIO, response: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(response, separators=(",", ":")).encode("utf-8")
    if framing == "framed":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(
    layout: StorageLayout,
    *,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> int:
    """Run the Fulcrum MCP server loop over stdio until EOF."""
    inp = sys.stdin.buffer if in_stream is None else in_stream
    out = sys.stdout.buffer if out_stream is None else out_stream

    while True:
        try:
            msg, framing = _read_message(inp)
        except ValueError as exc:
            err_framing = exc.framing if isinstance(exc, _FramingParseError) else "jsonl"
            fatal = exc.fatal if isinstance(exc, _FramingParseError) else False
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            _write_message(out, err, err_framing)
            if fatal:
                break
            continue

        if msg is None:
            break
        if not msg:
            continue

        response = handle_request(layout, msg)
        if response is not None:
            _write_message(out, response, framing)
    return 0


def render_mcp_client_config(client: str = "json") -> str:
    """Render ready-to-paste MCP server config for JSON-based or TOML-based clients."""
    fulcrum_bin = shutil.which("fulcrum") or "fulcrum"
    if client.lower() == "codex":
        return (
            "[mcp_servers.fulcrum]\n"
            f'command = "{fulcrum_bin}"\n'
            'args = ["mcp", "serve"]\n'
        )
    snippet = {
        "mcpServers": {
            "fulcrum": {
                "command": fulcrum_bin,
                "args": ["mcp", "serve"],
            }
        }
    }
    return json.dumps(snippet, indent=2) + "\n"
