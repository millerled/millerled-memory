from __future__ import annotations

import json
import time
from pathlib import Path

from core.store import MemoryStore
from .base import CursorTracker, SessionTurn, ingest_turns

_SKIP_PATH_PARTS = ("worktree", "cc-swarm", "appdata-local-temp", "subagent")


def _extract_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                t = str(item.get("text", "")).strip()
                if t and not t.startswith(("<", "[millerled")):
                    parts.append(t)
        return "\n".join(parts)
    return ""


def collect_claude_code(store: MemoryStore, *, root: Path | None = None, max_age_days: int | None = 14) -> dict:
    """增量扫描 Claude Code 本地会话日志（默认 ~/.claude/projects/**/*.jsonl，跳过子代理/worktree 与陈旧历史日志）。"""
    base = (root or (Path.home() / ".claude" / "projects")).expanduser()
    if not base.exists():
        return {"source": "claude-code", "files_scanned": 0, "turns_seen": 0, "accepted": 0}

    cursors = CursorTracker(store)
    turns: list[SessionTurn] = []
    files_scanned = 0
    cutoff_ts = (time.time() - max_age_days * 86400) if max_age_days is not None else None

    for fp in sorted(base.rglob("*.jsonl")):
        rel_low = str(fp.relative_to(base)).lower()
        if any(s in rel_low for s in _SKIP_PATH_PARTS):
            continue
        try:
            if cutoff_ts is not None and fp.stat().st_mtime < cutoff_ts:
                continue
        except OSError:
            continue
        start_line = cursors.get_offset(fp)
        last_line = start_line
        project = fp.parent.name
        session_id = f"cc_{fp.stem}"
        try:
            with fp.open("r", encoding="utf-8", errors="ignore") as f:
                for idx, line in enumerate(f, start=1):
                    if idx <= start_line:
                        continue
                    last_line = idx
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("isSidechain"):
                        continue
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                    role = str(msg.get("role") or obj.get("type") or "").lower()
                    text = _extract_text(msg.get("content", ""))
                    if role == "user" and text.strip():
                        turns.append(
                            SessionTurn(
                                source_agent="claude-code",
                                session_id=session_id,
                                role="user",
                                text=text,
                                ts=str(obj.get("timestamp", "")),
                                project=project,
                            )
                        )
        except OSError:
            continue
        if last_line > start_line:
            cursors.set_offset(fp, last_line)
            files_scanned += 1

    res = ingest_turns(store, turns)
    return {"source": "claude-code", "files_scanned": files_scanned, **res}
