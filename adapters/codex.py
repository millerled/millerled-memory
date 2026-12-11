from __future__ import annotations

import json
import time
from pathlib import Path

from core.store import MemoryStore
from .base import CursorTracker, SessionTurn, ingest_turns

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
    if not base.exists():
        return {"source": "codex", "files_scanned": 0, "turns_seen": 0, "accepted": 0}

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
        session_id = f"codex_{fp.stem}"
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
                    cwd_str = str(obj.get("cwd", "")).lower()
                    if any(s in cwd_str for s in _SKIP_PATH_PARTS):
                        continue
                    role, text = _extract_codex_text(obj)
                    if role == "user" and text.strip():
                        turns.append(
                            SessionTurn(
                                source_agent="codex",
                                session_id=session_id,
                                role="user",
                                text=text,
                                ts=str(obj.get("timestamp", "")),
                                project=str(obj.get("cwd", "")).split("/")[-1].split("\\")[-1],
                            )
                        )
        except OSError:
            continue
        if last_line > start_line:
            cursors.set_offset(fp, last_line)
            files_scanned += 1

    res = ingest_turns(store, turns)
    return {"source": "codex", "files_scanned": files_scanned, **res}
