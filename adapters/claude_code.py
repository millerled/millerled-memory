from __future__ import annotations

from pathlib import Path

from core.store import MemoryStore
from .base import collect_logs, SessionTurn, ingest_turns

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
    return collect_logs(store, base, "claude-code", _SKIP_PATH_PARTS, max_age_days, _parse, ingest_turns)


def _parse(obj, path):
    if obj.get("isSidechain"):
        return
    msg = obj["message"] if isinstance(obj.get("message"), dict) else obj
    role = str(msg.get("role") or obj.get("type") or "").lower()
    text = _extract_text(msg.get("content", ""))
    if role == "user" and text.strip():
        return SessionTurn("claude-code", f"cc_{path.stem}", role, text, str(obj.get("timestamp", "")), path.parent.name)
