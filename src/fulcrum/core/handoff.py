"""Cross-provider handoffs and resume packets (CLI + GUI).

Keeps work continuity out of private vendor chat memory. Each handoff is stored
as a human-readable Markdown file with embedded JSON metadata, backed by a
self-healing `index.json`. `resume` builds a compact context packet for any
GUI (prompt/clipboard) or launches a target CLI (`claude`, `codex`, `gemini`, `agy`).
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import Any

from fulcrum.core.adapters import load_probe_cache, probe_all_runtimes
from fulcrum.storage import StorageLayout, write_private_text

VALID_STATUSES = ("draft", "ready", "in-progress", "blocked", "done", "cancelled")
OPEN_STATUSES = {"draft", "ready", "in-progress", "blocked"}
META_START = "<!-- fulcrum:handoff-meta"
META_END = "-->"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:48] or "task"


def _clean_git_env() -> dict[str, str]:
    """Strip inherited GIT_* variables so subprocess git calls target the requested repo."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_")
    }


def inspect_git_repo(repo_path: str | Path | None) -> dict[str, Any]:
    """Read fresh Git metadata (root, branch, full 40-hex HEAD SHA, dirty count)."""
    if not repo_path:
        return {}
    path = Path(repo_path).expanduser().resolve()
    if not path.exists():
        return {"repo": str(path)}

    env = _clean_git_env()
    try:
        top = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
            env=env,
        )
        if top.returncode != 0:
            return {"repo": str(path)}
        root = top.stdout.strip()
        head = subprocess.run(
            ["git", "-C", root, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
            env=env,
        )
        branch = subprocess.run(
            ["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
            env=env,
        )
        status = subprocess.run(
            ["git", "-C", root, "status", "--short"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
            env=env,
        )
        dirty_lines = [line for line in status.stdout.splitlines() if line.strip()]
        return {
            "repo": root,
            "branch": branch.stdout.strip() if branch.returncode == 0 else "",
            "head_sha": head.stdout.strip() if head.returncode == 0 else "",
            "dirty_files": dirty_lines[:20],
        }
    except (OSError, subprocess.TimeoutExpired):
        return {"repo": str(path)}


def _render_handoff_md(meta: dict[str, Any]) -> str:
    meta_json = json.dumps(meta, indent=2, sort_keys=True)
    decisions_md = "\n".join(f"- {d}" for d in meta.get("decisions", [])) or "- (none recorded)"
    blockers_md = "\n".join(f"- {b}" for b in meta.get("blockers", [])) or "- (none)"
    notes_md = "\n".join(f"- [{n['ts']}] ({n.get('runtime', 'unknown')}) {n['text']}" for n in meta.get("notes", [])) or "- (none)"
    git_info = meta.get("git") or {}
    dirty = "\n".join(f"  - `{f}`" for f in git_info.get("dirty_files", [])) or "  - clean"

    return (
        f"{META_START}\n{meta_json}\n{META_END}\n\n"
        f"# {meta['id']}: {meta['title']}\n\n"
        f"- **Status:** `{meta['status']}`\n"
        f"- **Updated:** `{meta['updated_at']}`\n"
        f"- **Last runtime:** `{meta.get('last_runtime', 'unknown')}`\n"
        f"- **Repository:** `{git_info.get('repo', '')}`\n"
        f"- **Branch / HEAD:** `{git_info.get('branch', '')}` @ `{git_info.get('head_sha', '')}`\n\n"
        f"## Goal\n\n{meta.get('goal') or '(not specified)'}\n\n"
        f"## Next Step\n\n{meta.get('next_step') or '(not specified)'}\n\n"
        f"## Decisions\n\n{decisions_md}\n\n"
        f"## Blockers\n\n{blockers_md}\n\n"
        f"## Working Tree Snapshot\n\n{dirty}\n\n"
        f"## Work Log\n\n{notes_md}\n"
    )


def _parse_handoff_file(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if META_START not in text:
        return None
    start = text.index(META_START) + len(META_START)
    end = re.search(rf"^{re.escape(META_END)}[ \t]*$", text[start:], re.MULTILINE)
    if end is None:
        return None
    try:
        meta = json.loads(text[start : start + end.start()].strip())
        if isinstance(meta, dict) and meta.get("id"):
            meta["_file"] = str(path)
            return meta
    except ValueError:
        return None
    return None


def rebuild_index(layout: StorageLayout) -> dict[str, Any]:
    """Self-healing index rebuild: scan all `H-*.md` files in `handoffs_dir`."""
    with layout.transaction(layout.handoffs_dir):
        return _rebuild_index(layout)


def _scan_handoffs(layout: StorageLayout) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    max_num = 0
    for path in sorted(layout.handoffs_dir.glob("H-*.md")):
        # Reserve IDs of unreadable files too, so a new handoff cannot reuse one.
        match = re.match(r"^H-(\d+)-", path.name)
        if match:
            max_num = max(max_num, int(match.group(1)))
        meta = _parse_handoff_file(path)
        if not meta:
            continue
        items.append(
            {
                "id": meta["id"],
                "title": meta.get("title", ""),
                "status": meta.get("status", "draft"),
                "updated_at": meta.get("updated_at", ""),
                "last_runtime": meta.get("last_runtime", "unknown"),
                "file": path.name,
            }
        )
    return {"schema_version": 1, "next_number": max_num + 1, "items": items}


def _rebuild_index(layout: StorageLayout) -> dict[str, Any]:
    index = _scan_handoffs(layout)
    idx_path = layout.handoffs_dir / "index.json"
    encoded = json.dumps(index, indent=2, sort_keys=True) + "\n"
    try:
        if idx_path.stat().st_mode & 0o777 == 0o600 and idx_path.read_text(encoding="utf-8") == encoded:
            return index
    except (OSError, ValueError):
        pass
    write_private_text(idx_path, encoded)
    return index


def create_handoff(
    layout: StorageLayout,
    title: str,
    *,
    goal: str = "",
    next_step: str = "",
    repo: str | Path | None = None,
    decisions: list[str] | None = None,
    blockers: list[str] | None = None,
    runtime: str = "unknown",
    status: str = "ready",
) -> dict[str, Any]:
    """Create a new durable handoff file and update the index."""
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status {status!r}; expected one of {VALID_STATUSES}")
    git_meta = inspect_git_repo(repo) if repo else {}
    with layout.transaction(layout.handoffs_dir):
        idx = _rebuild_index(layout)
        num = int(idx.get("next_number", 1))
        hid = f"H-{num:03d}"
        filename = f"{hid}-{_slugify(title)}.md"
        file_path = layout.handoffs_dir / filename

        now = _now_iso()
        meta: dict[str, Any] = {
            "id": hid,
            "title": title.strip(),
            "status": status,
            "created_at": now,
            "updated_at": now,
            "last_runtime": runtime,
            "goal": goal.strip(),
            "next_step": next_step.strip(),
            "decisions": list(decisions or []),
            "blockers": list(blockers or []),
            "git": git_meta,
            "notes": [],
        }
        write_private_text(file_path, _render_handoff_md(meta))
        _rebuild_index(layout)
        meta["_file"] = str(file_path)
        return meta


def get_handoff(layout: StorageLayout, handoff_id: str) -> dict[str, Any] | None:
    """Load a handoff by ID (case-insensitive, e.g. `H-001` or `h-001`)."""
    target_id = handoff_id.strip().upper()
    if not re.fullmatch(r"H-[0-9]+", target_id) or not layout.handoffs_dir.exists():
        return None
    for path in sorted(layout.handoffs_dir.glob(f"{target_id}-*.md")):
        meta = _parse_handoff_file(path)
        if meta and str(meta.get("id", "")).upper() == target_id:
            return meta
    return None


def list_handoffs(layout: StorageLayout, *, open_only: bool = False) -> list[dict[str, Any]]:
    idx = rebuild_index(layout)
    items = list(idx.get("items", []))
    if open_only:
        items = [i for i in items if i.get("status") in OPEN_STATUSES]
    return items


_CONTINUE_PREFIX = re.compile(r"^(?:continua|continue|continuar|retoma|retome|retomar|resume)(?: |$)")
_HANDOFF_PREFIX = re.compile(r"^(?:(?:o|um|the|a) )?handoff(?: |$)(?:(?:de|do|da|sobre|of|on|about)(?: |$))?")
_HANDOFF_NUMBER = re.compile(r"(?:h[ -]?)?([0-9]+)")


def _normalize_reference(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    unaccented = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(unaccented.split())


def resolve_handoff(layout: StorageLayout, reference: str = "") -> dict[str, Any]:
    """Resolve an ID or find an open handoff by title without writing state."""
    query = _normalize_reference(reference).strip(' ?!.“”"')
    query = _CONTINUE_PREFIX.sub("", query, count=1)
    query = _HANDOFF_PREFIX.sub("", query, count=1).strip(' “ ”"')
    number = _HANDOFF_NUMBER.fullmatch(query)
    if number:
        digits = number.group(1).lstrip("0")
        if digits:
            handoff_id = f"H-{digits.zfill(3)}"
            if get_handoff(layout, handoff_id) is not None:
                return {"status": "resolved", "id": handoff_id}
        return {"status": "not_found", "message": f"No handoff with reference {reference!r}."}

    candidates = [item for item in _scan_handoffs(layout)["items"] if item["status"] in OPEN_STATUSES]
    if query:
        titles = [(item, _normalize_reference(item["title"])) for item in candidates]
        exact = [item for item, title in titles if title == query]
        pattern = re.compile(rf"(?<!\w){re.escape(query)}(?!\w)")
        candidates = exact or [item for item, title in titles if pattern.search(title)]

    if len(candidates) == 1:
        return {"status": "resolved", "id": candidates[0]["id"]}
    if not candidates:
        message = f"No open handoff matches {reference!r}." if query else "No open handoffs."
        return {"status": "not_found", "message": message}
    return {
        "status": "ambiguous",
        "message": "Several open handoffs match. Choose one by ID.",
        "candidates": [{key: item[key] for key in ("id", "title", "status")} for item in candidates],
    }


def update_handoff(
    layout: StorageLayout,
    handoff_id: str,
    *,
    status: str | None = None,
    goal: str | None = None,
    next_step: str | None = None,
    add_decision: str | None = None,
    add_blocker: str | None = None,
    clear_blockers: bool = False,
    note: str | None = None,
    runtime: str | None = None,
    refresh_git: bool = True,
) -> dict[str, Any]:
    """Update an existing handoff atomically."""
    with layout.transaction(layout.handoffs_dir):
        meta = get_handoff(layout, handoff_id)
        if meta is None:
            raise KeyError(f"Handoff not found: {handoff_id}")
        file_path = Path(meta.pop("_file"))

        if status is not None:
            if status not in VALID_STATUSES:
                raise ValueError(f"Invalid status {status!r}; expected one of {VALID_STATUSES}")
            meta["status"] = status
        if goal is not None:
            meta["goal"] = goal.strip()
        if next_step is not None:
            meta["next_step"] = next_step.strip()
        if add_decision:
            meta.setdefault("decisions", []).append(add_decision.strip())
        if clear_blockers:
            meta["blockers"] = []
        if add_blocker:
            meta.setdefault("blockers", []).append(add_blocker.strip())
        if runtime:
            meta["last_runtime"] = runtime
        if note:
            meta.setdefault("notes", []).append(
                {"ts": _now_iso(), "runtime": runtime or meta.get("last_runtime", "unknown"), "text": note.strip()}
            )
        if refresh_git and (meta.get("git") or {}).get("repo"):
            meta["git"] = inspect_git_repo(meta["git"]["repo"])

        meta["updated_at"] = _now_iso()
        write_private_text(file_path, _render_handoff_md(meta))
        _rebuild_index(layout)
        meta["_file"] = str(file_path)
        return meta


def build_resume_packet(
    layout: StorageLayout,
    handoff_id: str,
    *,
    include_learnings: bool = True,
) -> str:
    """Build a compact, provider-agnostic resume prompt packet."""
    meta = get_handoff(layout, handoff_id)
    if meta is None:
        raise KeyError(f"Handoff not found: {handoff_id}")

    git_saved = meta.get("git") or {}
    git_drift = ""
    if git_saved.get("repo"):
        live = inspect_git_repo(git_saved["repo"])
        if live.get("head_sha") and git_saved.get("head_sha") and live["head_sha"] != git_saved["head_sha"]:
            git_drift = f"\n- **Warning (HEAD drifted):** saved `{git_saved['head_sha']}` -> live `{live['head_sha']}`"

    decisions = "\n".join(f"- {d}" for d in meta.get("decisions", [])) or "- (none)"
    blockers = "\n".join(f"- {b}" for b in meta.get("blockers", [])) or "- (none)"

    parts = [
        f"# Resume Handoff {meta['id']}: {meta['title']}",
        "",
        f"Before acting, read `{layout.policy_file}` (global policy) and any repository `AGENTS.md`.",
        f"- **Status:** `{meta['status']}` (last runtime: `{meta.get('last_runtime', 'unknown')}`)",
        f"- **Handoff file:** `{meta.get('_file', '')}`",
    ]
    if git_saved.get("repo"):
        parts.append(
            f"- **Repo:** `{git_saved['repo']}` (branch `{git_saved.get('branch', '')}`, HEAD `{git_saved.get('head_sha', '')}`){git_drift}"
        )
    parts.extend(
        [
            "",
            "## Goal",
            meta.get("goal") or "(not specified)",
            "",
            "## Next Concrete Step",
            meta.get("next_step") or "(not specified)",
            "",
            "## Key Decisions",
            decisions,
            "",
            "## Blockers",
            blockers,
        ]
    )

    if include_learnings and layout.learnings_file.exists():
        bullets = [
            line.strip()
            for line in layout.learnings_file.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.lstrip().startswith("- **")
        ]
        if bullets:
            parts.extend(["", "## Active Host Pitfalls (`AGENTS_LEARNINGS.md`)", *bullets[:5]])

    parts.extend(
        [
            "",
            "At a significant checkpoint, suggest updating this handoff with the outcome, evidence, and next step.",
            "Suggest a checkpoint for a verified result, decision, blocker, or transfer. Wait for the user to request any update.",
        ]
    )
    return "\n".join(parts) + "\n"


def _copy_to_clipboard(text: str) -> tuple[bool, str]:
    candidates: list[list[str]] = (
        [["pbcopy"]]
        if platform.system() == "Darwin"
        else [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    )
    for cmd in candidates:
        if shutil.which(cmd[0]):
            try:
                proc = subprocess.run(cmd, input=text, text=True, timeout=3.0, check=False)
                if proc.returncode == 0:
                    return True, f"Copied resume packet to clipboard via {cmd[0]}."
            except (OSError, subprocess.TimeoutExpired):
                continue
    return False, "No clipboard utility found; printed packet to stdout instead."


def resume_handoff(
    layout: StorageLayout,
    handoff_id: str,
    *,
    target: str = "prompt",
    dry_run: bool = False,
    include_learnings: bool = True,
) -> dict[str, Any]:
    """Resolve a handoff and resume it via prompt, clipboard, or an agent CLI."""
    tgt = target.strip().lower()
    resolution = resolve_handoff(layout, handoff_id)
    if resolution["status"] != "resolved":
        return {"ok": False, "target": tgt, "launched": False, **resolution}

    resolved_id = resolution["id"]
    packet = build_resume_packet(layout, resolved_id, include_learnings=include_learnings)
    if tgt == "prompt":
        return {"ok": True, "id": resolved_id, "target": "prompt", "packet": packet, "launched": False}

    if tgt == "clipboard":
        if dry_run:
            return {"ok": True, "id": resolved_id, "target": "clipboard", "packet": packet, "launched": False, "message": "Dry-run: would copy to clipboard."}
        copied, msg = _copy_to_clipboard(packet)
        return {"ok": True, "id": resolved_id, "target": "clipboard", "copied": copied, "message": msg, "packet": packet, "launched": False}

    # CLI target: use cached probe (self-heal by probing if missing)
    probe = load_probe_cache(layout) or probe_all_runtimes(layout, write_cache=True)
    adapter_map = {"claude": "claude-code", "codex": "codex", "gemini": "gemini-cli", "agy": "agy"}
    adapter_id = adapter_map.get(tgt)
    if not adapter_id:
        raise ValueError(f"Unsupported resume target: {target!r}")

    rt_info = (probe.get("runtimes") or {}).get(adapter_id) or {}
    if not rt_info.get("installed") or not rt_info.get("path"):
        return {
            "ok": False,
            "id": resolved_id,
            "target": tgt,
            "launched": False,
            "degraded_to_prompt": True,
            "packet": packet,
            "message": f"CLI for {tgt} not found in PATH; degraded to prompt packet. Run `fulcrum heal` after installing.",
        }

    binary = rt_info["path"]
    cmd = [binary, packet]
    if dry_run:
        return {"ok": True, "id": resolved_id, "target": tgt, "launched": False, "command": [binary, "<resume-packet>"], "packet": packet}

    proc = subprocess.run(cmd, check=False)
    return {"ok": proc.returncode == 0, "id": resolved_id, "target": tgt, "launched": True, "exit_code": proc.returncode}
