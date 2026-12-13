from __future__ import annotations

from pathlib import Path

from core.store import MemoryStore
from .base import collect_logs, SessionTurn, ingest_turns

_SKIP_PATH_PARTS = ("worktree", "cc-swarm", "subagent")


def _extract_codex_text(obj: dict) -> tuple[str, str]:
    # 兼容 Codex rollout JSONL 的多种常见消息结构
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
    role = str(payload.get("role") or obj.get("role") or "").lower()
    content = payload.get("content") or payload.get("text") or obj.get("text") or ""
    if isinstance(content, list):
        parts = [
            str(p.get("text", "")).strip()
            for p in content
            if isinstance(p, dict) and p.get("text") and not str(p.get("text", "")).lstrip().startswith(("<", "[millerled"))
        ]
        text = "\n".join(parts)
    else:
        text = str(content)
    return role, text


def collect_codex(store: MemoryStore, *, root: Path | None = None, max_age_days: int | None = 14) -> dict:
    """增量扫描 Codex 本地会话日志（默认 ~/.codex/sessions/**/*.jsonl，跳过陈旧与工作树噪音）。"""
    base = (root or (Path.home() / ".codex" / "sessions")).expanduser()
    return collect_logs(store, base, "codex", _SKIP_PATH_PARTS, max_age_days, _parse, ingest_turns)


def _parse(obj, path):
    cwd = str(obj.get("cwd") or "")
    if any(part in cwd.lower() for part in _SKIP_PATH_PARTS):
        return
    role, text = _extract_codex_text(obj)
    if role == "user" and text.strip():
        project = cwd.replace(chr(92), "/").rstrip("/").split("/")[-1]
        return SessionTurn("codex", f"codex_{path.stem}", role, text, str(obj.get("timestamp", "")), project)
