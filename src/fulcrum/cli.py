"""Unified command-line interface for Fulcrum."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fulcrum import __version__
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
from fulcrum.storage import StorageLayout


def _emit(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))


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
                {
                    "ok": res.ok,
                    "message": res.message,
                    "lock": res.lock,
                    "conflicts": res.conflicts,
                },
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

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if "--" in raw_argv:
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
        "lock": _cmd_lock,
    }
    handler = dispatch.get(args.command)
    if handler is None:
        return USAGE_ERROR
    return handler(args, layout)


if __name__ == "__main__":
    raise SystemExit(main())
