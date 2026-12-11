from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from core.store import MemoryStore
from core.write_gate import WriteGate

CURSOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_cursors (
    source_path TEXT PRIMARY KEY,
    last_line INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""

_CODE_BLOCK = re.compile(r"```[\s\S]*?```")
_MARKERS: list[tuple[str, re.Pattern[str], bool, float]] = [
    ("constraint", re.compile(r"(严禁|绝对不要|禁止|never\s+run|do\s+not\s+ever)", re.I), True, 0.92),
    ("rule", re.compile(r"(请记住|记住|以后每次|always\s+remember|remember\s+to)", re.I), True, 0.90),
    ("decision", re.compile(r"(最终决定|决定采用|改用|切换到|decided\s+to|switch(?:ed)?\s+to)", re.I), False, 0.85),
    ("workflow", re.compile(r"(工作流|发版流程|每次提交前|workflow|before\s+commit)", re.I), False, 0.82),
    ("preference", re.compile(r"(我偏好|平时习惯|更喜欢|统一使用|i\s+prefer|prefer\s+using)", re.I), False, 0.86),
]


@dataclass(frozen=True)
class SessionTurn:
    source_agent: str
    session_id: str
    role: str
    text: str
    ts: str = ""
    project: str = ""


def distill_turn(turn: SessionTurn) -> list[dict]:
    """零 LLM 确定性规则蒸馏：从用户发言中抽取高确定性候选记忆，自动跳过代码块、注入上下文与纯提问。"""
    if turn.role.lower() != "user":
        return []
    raw_txt = (turn.text or "").strip()
    if not raw_txt or len(raw_txt) > 1500:
        return []
    if raw_txt.startswith(("{", "[", "<", "[millerled", "以下为个人记忆")):
        return []
    cleaned = _CODE_BLOCK.sub(" ", raw_txt).strip()
    if not cleaned or len(cleaned) < 8:
        return []

    proposals: list[dict] = []
    for raw_seg in re.split(r"[。\n；;]+", cleaned):
        seg = raw_seg.strip()
        if len(seg) < 8 or len(seg) > 160:
            continue
        if seg.endswith(("?", "？")):
            continue
        if any(bad in seg for bad in ('":', '\\n', 'shared_context', 'worktree', 'cc-swarm', 'TASK.md', 'smoke.py')):
            continue
        for kind, pat, explicit, conf in _MARKERS:
            if pat.search(seg):
                if kind in ("constraint", "rule") and len(seg) > 90:
                    continue
                proposals.append({
                    "kind": kind,
                    "content": seg,
                    "evidence_quote": seg[:180],
                    "entity": turn.project if len(turn.project) <= 40 and not turn.project.startswith(("C--", "c--", "D--", "d--")) else "",
                    "explicit_user_intent": explicit,
                    "confidence": conf,
                })
                break
    return proposals


class CursorTracker:
    """记录已采集 JSONL 文件的行偏移，支持增量断点续采。"""

    def __init__(self, store: MemoryStore):
        self.store = store
        with store.connect_staging() as conn:
            conn.executescript(CURSOR_SCHEMA)

    def get_offset(self, path: Path) -> int:
        key = str(path.resolve())
        with self.store.connect_staging() as conn:
            row = conn.execute("SELECT last_line FROM ingest_cursors WHERE source_path = ?", (key,)).fetchone()
        return int(row["last_line"]) if row else 0

    def set_offset(self, path: Path, line_no: int) -> None:
        key = str(path.resolve())
        now = datetime.now(timezone.utc).isoformat()
        with self.store.connect_staging() as conn:
            conn.execute(
                """
                INSERT INTO ingest_cursors (source_path, last_line, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source_path) DO UPDATE SET last_line = excluded.last_line, updated_at = excluded.updated_at
                """,
                (key, int(line_no), now),
            )


def ingest_turns(store: MemoryStore, turns: Iterable[SessionTurn]) -> dict:
    """将标准 SessionTurn 流蒸馏后喂入 WriteGate（自动经过凭证拦截 + 墓碑防复活）。"""
    gate = WriteGate(store)
    stats = {"turns_seen": 0, "candidates": 0, "accepted": 0, "blocked_credential": 0, "blocked_tombstone": 0}
    for turn in turns:
        stats["turns_seen"] += 1
        for cand in distill_turn(turn):
            stats["candidates"] += 1
            res = gate.propose(
                kind=cand["kind"],
                content=cand["content"],
                entity=cand["entity"],
                evidence_quote=cand["evidence_quote"],
                source_agent=turn.source_agent,
                session_id=turn.session_id,
                explicit_user_intent=cand["explicit_user_intent"],
                confidence=cand["confidence"],
            )
            if res.get("accepted"):
                stats["accepted"] += 1
            elif res.get("reason") == "blocked_credential":
                stats["blocked_credential"] += 1
            elif res.get("reason") == "blocked_tombstone":
                stats["blocked_tombstone"] += 1
    return stats
