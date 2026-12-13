from __future__ import annotations

import hashlib
import re
import json
import time
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from core.store import MemoryStore, db_session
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
                    "entity": turn.project if len(turn.project) <= 40 and not re.match(r"^[a-zA-Z]--", turn.project) else "",
                    "explicit_user_intent": explicit,
                    "confidence": conf,
                })
                break
    return proposals


class CursorTracker:
    """记录已采集 JSONL 文件的行偏移，支持增量断点续采。"""

    def __init__(self, store: MemoryStore):
        self.store = store
        with db_session(store.connect_staging) as conn:
            conn.executescript(CURSOR_SCHEMA)
        store._ensure_columns(store.cfg.staging_db, "ingest_cursors",
                              {"byte_offset": "INTEGER", "file_id": "TEXT", "tail": "BLOB"})

    def get_offset(self, path: Path) -> int:
        key = str(path.resolve())
        with db_session(self.store.connect_staging) as conn:
            row = conn.execute("SELECT last_line FROM ingest_cursors WHERE source_path = ?", (key,)).fetchone()
        return int(row["last_line"]) if row else 0

    def set_offset(self, path: Path, line_no: int) -> None:
        key = str(path.resolve())
        now = datetime.now(timezone.utc).isoformat()
        with db_session(self.store.connect_staging) as conn:
            conn.execute(
                """
                INSERT INTO ingest_cursors (source_path, last_line, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source_path) DO UPDATE SET last_line = excluded.last_line, updated_at = excluded.updated_at, byte_offset=NULL
                """,
                (key, int(line_no), now),
            )


def ingest_turns(store: MemoryStore, turns: Iterable[SessionTurn], *, transaction=None, gate=None) -> dict:
    """将标准 SessionTurn 流蒸馏后喂入 WriteGate（自动经过凭证拦截 + 墓碑防复活）。"""
    gate = gate or WriteGate(store)
    stats = {"turns_seen": 0, "candidates": 0, "accepted": 0, "blocked_credential": 0, "blocked_tombstone": 0}
    for turn in turns:
        stats["turns_seen"] += 1
        for cand in distill_turn(turn):
            stats["candidates"] += 1
            res = gate.propose(
                kind=cand["kind"],
                content=cand["content"],
                entity=cand["entity"],
                project=turn.project,
                transaction=transaction,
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


def _boundary(stream, pos):
    # Detect truncate-and-rewrite without persisting raw session fragments.
    stream.seek(max(0, pos - 64))
    return hashlib.blake2s(stream.read(min(pos, 64)), digest_size=16).digest()


def collect_logs(store, base, source, skip, max_age_days, parse, ingest):
    """Advance the cursor in the same transaction as each batch of proposals."""
    CursorTracker(store)
    gate = WriteGate(store)
    totals = ingest_turns(store, [], gate=gate)
    scanned = 0
    cutoff = time.time() - max_age_days * 86400 if max_age_days is not None else None
    for path in sorted(base.rglob("*.jsonl")):
        if any(part in str(path.relative_to(base)).lower() for part in skip):
            continue
        try:
            if cutoff is not None and path.stat().st_mtime < cutoff:
                continue
            stream = path.open("rb")
        except OSError:
            continue
        key = str(path.resolve())
        with stream, db_session(store.connect_staging) as conn:
            stat = os.fstat(stream.fileno())
            identity = f"{stat.st_dev}:{stat.st_ino}"
            row = conn.execute("SELECT * FROM ingest_cursors WHERE source_path=?", (key,)).fetchone()
            line = row["last_line"] if row else 0
            pos = row["byte_offset"] if row else 0
            if pos is None:
                # Migrate the historical line cursor once.
                for _ in range(line):
                    if not stream.readline():
                        line = 0
                        stream.seek(0)
                        break
            elif pos:
                if row["file_id"] != identity or pos > stat.st_size or _boundary(stream, pos) != row["tail"]:
                    line = 0
                    stream.seek(0)
            expected = (row["last_line"], row["byte_offset"], row["updated_at"]) if row else None
            first = True
            while True:
                turns = []
                before = stream.tell()
                for _ in range(256):
                    raw = stream.readline()
                    if not raw:
                        break
                    try:
                        obj = json.loads(raw)
                    except (ValueError, UnicodeError):
                        if not raw.endswith(b"\n"):
                            stream.seek(-len(raw), 1)
                            break
                        obj = None
                    line += 1
                    if isinstance(obj, dict):
                        turn = parse(obj, path)
                        if turn:
                            turns.append(turn)
                end = stream.tell()
                if end == before and (not row or pos is not None):
                    break
                tail = _boundary(stream, end)
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT last_line,byte_offset,updated_at FROM ingest_cursors WHERE source_path=?", (key,)).fetchone()
                if (tuple(current) if current else None) != expected:
                    break
                result = ingest(store, turns, transaction=conn, gate=gate)
                stamp = datetime.now(timezone.utc).isoformat()
                conn.execute("""INSERT OR REPLACE INTO ingest_cursors
                    (source_path,last_line,updated_at,byte_offset,file_id,tail) VALUES (?,?,?,?,?,?)""",
                    (key, line, stamp, end, identity, tail))
                conn.commit()
                for name, count in result.items():
                    totals[name] += count
                if first and end > before:
                    scanned += 1
                expected = (line, end, stamp)
                first, pos = False, end
                if end == before:
                    break
    return {"source": source, "files_scanned": scanned, **totals}
