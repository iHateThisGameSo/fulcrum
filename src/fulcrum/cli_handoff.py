"""Handoff CLI parser and subcommand handlers split cleanly from fulcrum.cli."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fulcrum.core.handoff import (
    VALID_STATUSES,
    create_handoff,
    get_handoff,
    list_handoffs,
    resolve_handoff,
    resume_handoff,
    update_handoff,
)
from fulcrum.core.identity import detect_runtime
from fulcrum.core.lock import BUSY, OK, USAGE_ERROR
from fulcrum.storage import StorageLayout


def _emit(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))


def _print_handoff_message(result: dict[str, Any]) -> None:
    if result.get("message"):
        print(result["message"], file=sys.stderr)
    for candidate in result.get("candidates", []):
        print(f"  {candidate['id']} {candidate['title']}", file=sys.stderr)


def register_handoff_parser(subparsers: Any) -> None:
    """Register `fulcrum handoff` subcommands."""
    p_ho = subparsers.add_parser("handoff", help="Create, update, inspect, and resume cross-provider handoffs.")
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


def cmd_handoff(args: argparse.Namespace, layout: StorageLayout) -> int:
    """Execute `fulcrum handoff` subcommands."""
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
