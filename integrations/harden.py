"""Generate reviewed Session Bridge adapter updates from the installed source."""

from pathlib import Path
import sys

root = Path(sys.argv[1])
side = (root / "sidecar_server.py").read_text()
side = (
    side[: side.index('        if self.path.startswith("/agy/sessions")')]
    + """        self._send_json(403, {"ok": False, "error": "Use authenticated fulcrum-bus peers"})

    def do_POST(self) -> None:
        if self.path != "/agy/send":
            self._send_json(403, {"ok": False, "error": "Peer operation denied"})
            return
        try:
            from sidecar_gate import notification
            args=notification(self.connection, self._read_json())
        except (ValueError, TypeError, OSError, subprocess.SubprocessError, ImportError):
            self._send_json(403, {"ok": False, "error": "Broker notification required"})
            return
        result=_run_agentapi(args)
        self._send_json(200 if result.get("ok") else 502, {"ok":bool(result.get("ok"))})


"""
    + side[side.index("class UnixHTTPServer") :]
)
side = (
    side[: side.index("def _list_agy_conversations")]
    + side[side.index("def _run_agentapi") :]
)
mcp = (root / "mcp_server.py").read_text()
mcp = (
    mcp[: mcp.index("def _list_codex_sessions")]
    + mcp[mcp.index("def _bridge_status") :]
)
mcp = (
    mcp[: mcp.index('    elif name == "list_peer_sessions":')]
    + """    elif name in ("list_peer_sessions", "send_to_codex", "send_to_agy"):
        # A shared stdio daemon cannot prove which conversation submitted a tool call.
        res = {"ok": False, "error": "Use fulcrum-bus peers or fulcrum-bus send in the authenticated session shell. Shared MCP cannot assert identity."}
"""
    + mcp[
        mcp.index("    else:\n        return {", mcp.index("def _handle_tool_call")) :
    ]
)
mcp = (
    mcp[: mcp.index("TOOLS = [")]
    + """TOOLS = [
    {"name": "bridge_status", "description": "Check the local notification adapter. For authenticated messaging use fulcrum-bus in a session shell.", "inputSchema":{"type":"object","properties":{}}}
]


"""
    + mcp[mcp.index("def _handle_tool_call") :]
)
for name, content in [("mcp_server.py", mcp), ("sidecar_server.py", side)]:
    compile(content, name, "exec")
    (Path(sys.argv[2]) / name).write_text(content)
