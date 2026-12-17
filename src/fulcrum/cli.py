"""Unified command-line interface for Fulcrum."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fulcrum import __version__
from fulcrum.core.handoff import (
    VALID_STATUSES,
    create_handoff,
    get_handoff,
    list_handoffs,
    resolve_handoff,
    resume_handoff,
    update_handoff,
)
from fulcrum.core.identity import detect_runtime, parse_address
from fulcrum.core.inbox import ack_message, read_messages, reply_message, send_message
from fulcrum.core.lock import (
    BUSY,
    OK,
    USAGE_ERROR,
    acquire_lock,
    exec_with_lock,
    list_active_locks,
    release_lock,
)
from fulcrum.core.policy import (
    diagnose,
    heal,
    init_workspace,
    policy_lock,
    policy_status,
    policy_unlock,
    render_gui_bridge,
)
from fulcrum.events import run_cli_events
from fulcrum.mcp.server import render_mcp_client_config, serve_stdio
from fulcrum.storage import StorageLayout


def _emit(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))


def _load_body(raw: str) -> Any:
    if raw == "-":
        text = sys.stdin.read()
    elif raw.startswith("@"):
        text = Path(raw[1:]).expanduser().read_text(encoding="utf-8")
    else:
        return raw
    try:
        return json.loads(text)
    except ValueError:
        return text


def _cmd_init(args: argparse.Namespace, layout: StorageLayout) -> int:
    res = init_workspace(
        layout,
        force=args.force,
        lock_policy=not args.no_lock,
        run_probe=not args.no_probe,
    )
    if args.json:
        _emit(res, as_json=True)
        return OK
    print(f"Initialized Fulcrum in {res['home']} (state: {res['state_dir']})")
    for act in res["actions"]:
        print(f"  [{act['action']}] {act['path']}")
    return OK


def _cmd_doctor(args: argparse.Namespace, layout: StorageLayout) -> int:
    if args.heal:
        return _cmd_heal(args, layout)
    res = diagnose(layout, run_probe=args.probe)
    if args.json:
        _emit(res, as_json=True)
        return OK if res["ok"] else BUSY
    print(f"Fulcrum doctor: {res['status']} (auto-healable: {res['healable_count']})")
    for item in res["findings"]:
        tag = item["severity"].upper().ljust(5)
        print(f"  [{tag}] ({item['component']}) {item['message']}")
        if item.get("hint"):
            print(f"          hint: {item['hint']}")
    return OK if res["ok"] else BUSY


def _cmd_heal(args: argparse.Namespace, layout: StorageLayout) -> int:
    res = heal(layout, dry_run=getattr(args, "dry_run", False), run_probe=not getattr(args, "no_probe", False))
    if args.json:
        _emit(res, as_json=True)
        return OK if res["ok"] else BUSY
    prefix = "DRY-RUN heal" if res["dry_run"] else "Fulcrum heal"
    print(f"{prefix}: {res['status']} ({len(res['repairs'])} action(s))")
    for rep in res["repairs"]:
        print(f"  [{rep['action']}] {rep.get('path', '')} ({rep['code']})")
    for rem in res["remaining_findings"]:
        print(f"  [REMAINING:{rem['severity'].upper()}] ({rem['component']}) {rem['message']}")
    return OK if res["ok"] else BUSY


def _cmd_policy(args: argparse.Namespace, layout: StorageLayout) -> int:
    sub = args.policy_cmd
    if sub == "status":
        res = policy_status(layout)
        if args.json:
            _emit(res, as_json=True)
        else:
            state = "locked" if res.get("locked") else "unlocked"
            print(f"{res['path']}: exists={res['exists']} state={state} lines={res.get('lines', 0)}")
        return OK if res["exists"] else BUSY
    if sub == "lock":
        res = policy_lock(layout, hard=args.hard)
        if args.json:
            _emit(res, as_json=True)
        else:
            print(res["message"])
        return OK if res["ok"] else BUSY
    if sub == "unlock":
        res = policy_unlock(layout, hard=args.hard)
        if args.json:
            _emit(res, as_json=True)
        else:
            print(res["message"])
        return OK if res["ok"] else BUSY
    return USAGE_ERROR


def _cmd_bridge(args: argparse.Namespace, layout: StorageLayout) -> int:
    snippet = render_gui_bridge(layout, client=args.client)
    if args.json:
        _emit({"client": args.client, "snippet": snippet}, as_json=True)
    else:
        print(snippet, end="")
    return OK


def _cmd_identity(args: argparse.Namespace, _layout: StorageLayout) -> int:
    ident = detect_runtime(explicit_as=args.as_address)
    if args.json:
        _emit(ident.to_dict(), as_json=True)
    else:
        print(
            f"runtime={ident.runtime} session_id={ident.session_id or '-'} "
            f"verified={ident.verified} shared_host={ident.shared_host} address={ident.address or '-'}"
        )
    return OK


def _cmd_handoff(args: argparse.Namespace, layout: StorageLayout) -> int:
    sub = args.handoff_cmd
    if sub == "new":
        ident = detect_runtime()
        meta = create_handoff(
            layout,
            args.title,
            goal=args.goal,
            next_step=args.next_step,
            repo=args.repo,
            decisions=args.decision or [],
            blockers=args.blocker or [],
            runtime=args.runtime or ident.runtime,
            status=args.status,
        )
        if args.json:
            _emit(meta, as_json=True)
        else:
            print(f"Created {meta['id']}: {meta['title']} ({meta['_file']})")
        return OK

    if sub == "list":
        items = list_handoffs(layout, open_only=args.open_only)
        if args.json:
            _emit({"handoffs": items}, as_json=True)
            return OK
        if not items:
            print("No handoffs found.")
            return OK
        for item in items:
            print(f"{item['id']} [{item['status']}] ({item.get('last_runtime', 'unknown')}) {item['title']}")
        return OK

    if sub == "show":
        meta = get_handoff(layout, args.id)
        if meta is None:
            print(f"Handoff not found: {args.id}", file=sys.stderr)
            return BUSY
        if args.json:
            _emit(meta, as_json=True)
        else:
            print(Path(meta["_file"]).read_text(encoding="utf-8"))
        return OK

    if sub == "update":
        ident = detect_runtime()
        try:
            meta = update_handoff(
                layout,
                args.id,
                status=args.status,
                goal=args.goal,
                next_step=args.next_step,
                add_decision=args.decision,
                add_blocker=args.blocker,
                clear_blockers=args.clear_blockers,
                note=args.note,
                runtime=args.runtime or (ident.runtime if ident.runtime != "unknown" else None),
            )
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return BUSY
        if args.json:
            _emit(meta, as_json=True)
        else:
            print(f"Updated {meta['id']} [{meta['status']}]")
        return OK

    if sub == "resolve":
        resolution = resolve_handoff(layout, " ".join(args.reference))
        if args.json:
            _emit(resolution, as_json=True)
        elif resolution["status"] == "resolved":
            print(resolution["id"])
        else:
            _print_handoff_message(resolution)
        return OK if resolution["status"] == "resolved" else BUSY

    if sub == "resume":
        target = "clipboard" if args.copy else args.target
        try:
            res = resume_handoff(layout, " ".join(args.reference), target=target, dry_run=args.dry_run)
        except (KeyError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return BUSY
        if args.json:
            _emit(res, as_json=True)
            return OK if res.get("ok") else BUSY
        _print_handoff_message(res)
        if res.get("packet") and not res.get("launched"):
            print(res["packet"], end="")
        return OK if res.get("ok") else BUSY

    return USAGE_ERROR


def _print_handoff_message(result: dict[str, Any]) -> None:
    if result.get("message"):
        print(result["message"], file=sys.stderr)
    for candidate in result.get("candidates", []):
        print(f"  {candidate['id']} {candidate['title']}", file=sys.stderr)


def _resolve_session_box(args: argparse.Namespace) -> tuple[str, str]:
    explicit = getattr(args, "session", None) or getattr(args, "as_address", None)
    if explicit:
        return parse_address(explicit)
    ident = detect_runtime()
    if ident.runtime != "unknown" and ident.session_id:
        return ident.runtime, ident.session_id
    raise ValueError("Cannot resolve session inbox automatically; pass --session <runtime>:<id>.")


def _cmd_inbox(args: argparse.Namespace, layout: StorageLayout) -> int:
    sub = args.inbox_cmd
    try:
        if sub == "send":
            sender = detect_runtime(explicit_as=args.as_address)
            env, created = send_message(
                layout,
                sender=sender,
                to=args.to,
                body=_load_body(args.body),
                msg_type=args.msg_type,
                correlation_id=args.correlation,
                reply_to=args.reply_to,
                idempotency_key=args.idempotency,
                ttl_seconds=args.ttl,
            )
            if args.json:
                _emit({"created": created, "envelope": env}, as_json=True)
            else:
                tag = "sent" if created else "duplicate"
                print(f"{tag} {env['message_id']} to={env['to']} type={env['type']}")
            return OK

        if sub == "read":
            rt, sid = _resolve_session_box(args)
            msgs = read_messages(layout, runtime=rt, session_id=sid, unread_only=args.unread)
            if args.json:
                _emit({"session": f"{rt}:{sid}", "messages": msgs}, as_json=True)
                return OK
            if not msgs:
                print(f"Inbox {rt}:{sid} is empty.")
                return OK
            for m in msgs:
                sender_addr = (m.get("from") or {}).get("address") or "unknown"
                state = "acked" if m.get("acked") else "unread"
                print(f"[{state}] {m['message_id']} from={sender_addr} type={m['type']} body={m['body']}")
            return OK

        if sub == "ack":
            rt, sid = _resolve_session_box(args)
            env = ack_message(layout, runtime=rt, session_id=sid, message_id=args.message_id)
            if args.json:
                _emit({"acked": True, "envelope": env}, as_json=True)
            else:
                print(f"acked {env['message_id']}")
            return OK

        if sub == "reply":
            rt, sid = _resolve_session_box(args)
            sender = detect_runtime(explicit_as=args.as_address or f"{rt}:{sid}")
            env, created = reply_message(
                layout,
                sender=sender,
                runtime=rt,
                session_id=sid,
                message_id=args.message_id,
                body=_load_body(args.body),
                msg_type=args.msg_type,
            )
            if args.json:
                _emit({"created": created, "envelope": env}, as_json=True)
            else:
                print(f"replied {env['message_id']} to={env['to']}")
            return OK
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return BUSY

    return USAGE_ERROR


def _cmd_lock(args: argparse.Namespace, layout: StorageLayout) -> int:
    sub = args.lock_cmd
    if sub == "acquire":
        res = acquire_lock(
            layout,
            args.path,
            reason=args.reason,
            wait_seconds=args.wait,
            owner_pid=args.owner_pid,
            session_id=args.session,
        )
        if args.json:
            _emit(
                {"ok": res.ok, "message": res.message, "lock": res.lock, "conflicts": res.conflicts},
                as_json=True,
            )
        else:
            stream = sys.stdout if res.ok else sys.stderr
            print(res.message, file=stream)
        return res.exit_code

    if sub == "release":
        res = release_lock(layout, args.path, force=args.force, owner_pid=args.owner_pid)
        if args.json:
            _emit({"ok": res.ok, "message": res.message, "lock": res.lock}, as_json=True)
        else:
            stream = sys.stdout if res.ok else sys.stderr
            print(res.message, file=stream)
        return res.exit_code

    if sub == "status":
        locks = list_active_locks(layout, scope_filter=args.path)
        if args.json:
            _emit({"locks": locks}, as_json=True)
            return OK
        if not locks:
            print("No active locks.")
            return OK
        for item in locks:
            print(
                f"LOCKED {item.get('scope')} pid={item.get('owner_pid')} "
                f"session={item.get('session')} reason={item.get('reason')}"
            )
        return OK

    if sub == "exec":
        cmd = list(args.exec_cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        return exec_with_lock(
            layout,
            args.path,
            cmd,
            reason=args.reason,
            wait_seconds=args.wait,
            session_id=args.session,
        )

    return USAGE_ERROR


def _cmd_events(args: argparse.Namespace, layout: StorageLayout) -> int:
    return run_cli_events(args.events_cmd, layout, db_path=args.db)


def _cmd_mcp(args: argparse.Namespace, layout: StorageLayout) -> int:
    if args.mcp_cmd == "serve":
        return serve_stdio(layout)
    if args.mcp_cmd == "config":
        print(render_mcp_client_config(args.client), end="")
        return OK
    return USAGE_ERROR


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fulcrum",
        description="Lightweight, self-healing multi-provider coordination for AI coding agents.",
    )
    parser.add_argument("--version", action="version", version=f"fulcrum {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize global AGENTS.md, learnings, bridges, and runtime probe.")
    p_init.add_argument("--force", action="store_true", help="Back up and replace unmanaged bridge files.")
    p_init.add_argument("--no-lock", action="store_true", help="Do not chmod 444 AGENTS.md after init.")
    p_init.add_argument("--no-probe", action="store_true", help="Skip live CLI probing.")
    p_init.add_argument("--json", action="store_true", help="Emit JSON output.")

    # doctor
    p_doc = sub.add_parser("doctor", help="Diagnose policy, bridges, conflicts, locks, and adapters.")
    p_doc.add_argument("--heal", action="store_true", help="Automatically repair deterministic drift.")
    p_doc.add_argument("--dry-run", action="store_true", help="With --heal, show planned repairs without applying.")
    p_doc.add_argument("--probe", action="store_true", help="Re-probe installed CLI binaries.")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON output.")

    # heal
    p_heal = sub.add_parser("heal", help="Self-heal drifted bridges, permissions, stale locks, and probes.")
    p_heal.add_argument("--dry-run", action="store_true", help="Preview repairs without writing.")
    p_heal.add_argument("--no-probe", action="store_true", help="Skip refreshing runtime CLI probe.")
    p_heal.add_argument("--json", action="store_true", help="Emit JSON output.")

    # policy
    p_pol = sub.add_parser("policy", help="Inspect, lock, or unlock the global AGENTS.md file.")
    pol_sub = p_pol.add_subparsers(dest="policy_cmd", required=True)
    for name, help_text in (
        ("status", "Show status of global AGENTS.md."),
        ("lock", "Protect AGENTS.md against accidental edits."),
        ("unlock", "Make AGENTS.md writable for deliberate user edits."),
    ):
        sp = pol_sub.add_parser(name, help=help_text)
        if name in ("lock", "unlock"):
            sp.add_argument("--hard", action="store_true", help="Also toggle OS immutability (chattr +i / chflags uchg).")
        sp.add_argument("--json", action="store_true", help="Emit JSON output.")

    # bridge
    p_br = sub.add_parser("bridge", help="Print copy-ready instruction snippets for web/desktop GUIs.")
    p_br.add_argument("--gui", dest="client", choices=["all", "claude", "chatgpt", "gemini"], default="all")
    p_br.add_argument("--json", action="store_true", help="Emit JSON output.")

    # identity
    p_id = sub.add_parser("identity", help="Show detected agent runtime and session identity.")
    p_id.add_argument("--as", dest="as_address", default=None, help="Explicit `<runtime>:<session_id>` declaration.")
    p_id.add_argument("--json", action="store_true", help="Emit JSON output.")

    # handoff
    p_ho = sub.add_parser("handoff", help="Create, update, inspect, and resume cross-provider handoffs.")
    ho_sub = p_ho.add_subparsers(dest="handoff_cmd", required=True)

    p_hn = ho_sub.add_parser("new", help="Create a new handoff.")
    p_hn.add_argument("title", help="Short task title.")
    p_hn.add_argument("--goal", default="", help="Task objective.")
    p_hn.add_argument("--next", dest="next_step", default="", help="Next concrete step.")
    p_hn.add_argument("--repo", default=None, help="Optional Git repository path to snapshot.")
    p_hn.add_argument("--decision", action="append", default=[], help="Record a key decision (repeatable).")
    p_hn.add_argument("--blocker", action="append", default=[], help="Record a blocker (repeatable).")
    p_hn.add_argument("--runtime", default=None, help="Explicit runtime label.")
    p_hn.add_argument("--status", choices=VALID_STATUSES, default="ready")
    p_hn.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_hl = ho_sub.add_parser("list", help="List handoffs.")
    p_hl.add_argument("--open", dest="open_only", action="store_true", help="Only show open handoffs.")
    p_hl.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_hs = ho_sub.add_parser("show", help="Show a handoff by ID.")
    p_hs.add_argument("id", help="Handoff ID (e.g. H-001).")
    p_hs.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_hu = ho_sub.add_parser("update", help="Update an existing handoff.")
    p_hu.add_argument("id", help="Handoff ID (e.g. H-001).")
    p_hu.add_argument("--status", choices=VALID_STATUSES, default=None)
    p_hu.add_argument("--goal", default=None)
    p_hu.add_argument("--next", dest="next_step", default=None)
    p_hu.add_argument("--decision", default=None, help="Append a decision.")
    p_hu.add_argument("--blocker", default=None, help="Append a blocker.")
    p_hu.add_argument("--clear-blockers", action="store_true")
    p_hu.add_argument("--note", default=None, help="Append a work-log note.")
    p_hu.add_argument("--runtime", default=None)
    p_hu.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_find = ho_sub.add_parser("resolve", help="Find a handoff by ID, title, or title fragment.")
    p_find.add_argument("reference", nargs="*", help="Handoff reference, e.g. H 12 or a topic.")
    p_find.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_hr = ho_sub.add_parser("resume", help="Resume a handoff by ID or topic, optionally launching a target CLI.")
    p_hr.add_argument("reference", nargs="*", help="Handoff reference or natural request, e.g. 'continua H 12'.")
    p_hr.add_argument("--target", choices=["prompt", "clipboard", "claude", "codex", "gemini", "agy"], default="prompt")
    p_hr.add_argument("--copy", action="store_true", help="Shorthand for --target clipboard.")
    p_hr.add_argument("--dry-run", action="store_true", help="Preview launch without executing.")
    p_hr.add_argument("--json", action="store_true", help="Emit JSON output.")

    # inbox
    p_in = sub.add_parser("inbox", help="Durable file-based cross-agent messaging.")
    in_sub = p_in.add_subparsers(dest="inbox_cmd", required=True)

    p_is = in_sub.add_parser("send", help="Send a message to `<runtime>:<session_id>`.")
    p_is.add_argument("--to", required=True, help="Target address `<runtime>:<session_id>`.")
    p_is.add_argument("--body", required=True, help="Message text, `@file`, or `-` for stdin.")
    p_is.add_argument("--type", dest="msg_type", default="message")
    p_is.add_argument("--as", dest="as_address", default=None, help="Explicit sender `<runtime>:<id>`.")
    p_is.add_argument("--correlation", default=None)
    p_is.add_argument("--reply-to", default=None)
    p_is.add_argument("--idempotency", default=None)
    p_is.add_argument("--ttl", type=int, default=None, help="Optional TTL in seconds.")
    p_is.add_argument("--json", action="store_true")

    p_ir = in_sub.add_parser("read", help="Read messages from a session inbox.")
    p_ir.add_argument("--session", default=None, help="Target session `<runtime>:<id>` (default: detected).")
    p_ir.add_argument("--as", dest="as_address", default=None)
    p_ir.add_argument("--unread", action="store_true", help="Only show unacknowledged messages.")
    p_ir.add_argument("--json", action="store_true")

    p_ia = in_sub.add_parser("ack", help="Acknowledge a message.")
    p_ia.add_argument("message_id")
    p_ia.add_argument("--session", default=None)
    p_ia.add_argument("--as", dest="as_address", default=None)
    p_ia.add_argument("--json", action="store_true")

    p_irep = in_sub.add_parser("reply", help="Reply to a received message.")
    p_irep.add_argument("message_id")
    p_irep.add_argument("--body", required=True)
    p_irep.add_argument("--type", dest="msg_type", default="reply")
    p_irep.add_argument("--session", default=None)
    p_irep.add_argument("--as", dest="as_address", default=None)
    p_irep.add_argument("--json", action="store_true")

    # lock
    p_lock = sub.add_parser("lock", help="Real mutual-exclusion scope locks (flock).")
    lock_sub = p_lock.add_subparsers(dest="lock_cmd", required=True)

    p_acq = lock_sub.add_parser("acquire", help="Acquire a scope lock bound to the caller process.")
    p_acq.add_argument("path", help="File or directory path to lock.")
    p_acq.add_argument("--reason", required=True, help="Short reason describing the write operation.")
    p_acq.add_argument("--wait", type=float, default=0.0, help="Seconds to wait before returning BUSY.")
    p_acq.add_argument("--owner-pid", type=int, default=None, help="Explicit owner PID (default: parent PID).")
    p_acq.add_argument("--session", default=None, help="Optional session identifier.")
    p_acq.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_rel = lock_sub.add_parser("release", help="Release an active scope lock.")
    p_rel.add_argument("path", help="File or directory path to unlock.")
    p_rel.add_argument("--force", action="store_true", help="Release even if held by another PID.")
    p_rel.add_argument("--owner-pid", type=int, default=None, help="Explicit caller owner PID.")
    p_rel.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_st = lock_sub.add_parser("status", help="List active scope locks.")
    p_st.add_argument("path", nargs="?", default=None, help="Optional path filter (shows overlapping locks).")
    p_st.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_ex = lock_sub.add_parser("exec", help="Hold a scope lock while executing a command.")
    p_ex.add_argument("path", help="File or directory path to lock.")
    p_ex.add_argument("--reason", required=True, help="Short reason describing the write operation.")
    p_ex.add_argument("--wait", type=float, default=0.0, help="Seconds to wait before returning BUSY.")
    p_ex.add_argument("--session", default=None, help="Optional session identifier.")
    p_ex.add_argument("exec_cmd", nargs="*", metavar="COMMAND", help="Command to execute (prefix with --).")

    # mcp
    p_mcp = sub.add_parser("mcp", help="Zero-dependency stdio MCP server and client config generator.")
    mcp_sub = p_mcp.add_subparsers(dest="mcp_cmd", required=True)
    mcp_sub.add_parser("serve", help="Run the Fulcrum MCP server over stdio.")
    p_mc = mcp_sub.add_parser("config", help="Print MCP config snippet for GUI/CLI clients.")
    p_mc.add_argument("client", choices=["json", "claude", "chatgpt", "gemini", "agy", "codex"], default="json", nargs="?")

    # events
    p_ev = sub.add_parser("events", help="Inspect v0.3.0 event-driven dispatch metrics and route status.")
    ev_sub = p_ev.add_subparsers(dest="events_cmd", required=True)
    for name in ("dispatch-metrics", "routes"):
        sub_p = ev_sub.add_parser(name)
        sub_p.add_argument("--db", default=None, help="Optional dispatch SQLite DB path.")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if len(raw_argv) >= 2 and raw_argv[0] == "lock" and raw_argv[1] == "exec" and "--" in raw_argv:
        idx = raw_argv.index("--")
        passthrough = raw_argv[idx + 1 :]
        raw_argv = raw_argv[:idx]

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if args.command == "lock" and getattr(args, "lock_cmd", None) == "exec" and passthrough:
        args.exec_cmd = list(getattr(args, "exec_cmd", [])) + passthrough
    layout = StorageLayout.resolve()

    dispatch = {
        "init": _cmd_init,
        "doctor": _cmd_doctor,
        "heal": _cmd_heal,
        "policy": _cmd_policy,
        "bridge": _cmd_bridge,
        "identity": _cmd_identity,
        "handoff": _cmd_handoff,
        "inbox": _cmd_inbox,
        "lock": _cmd_lock,
        "mcp": _cmd_mcp,
        "events": _cmd_events,
    }
    handler = dispatch.get(args.command)
    if handler is None:
        return USAGE_ERROR
    return handler(args, layout)


if __name__ == "__main__":
    raise SystemExit(main())
