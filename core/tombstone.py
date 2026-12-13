from __future__ import annotations

from contextlib import closing, nullcontext
import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .retrieval import tokenize_bilingual
from .store import MemoryStore

TOMBSTONE_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_audit (event TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tombstones (
    id TEXT PRIMARY KEY,
    record_id TEXT DEFAULT '',
    content_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    entity TEXT DEFAULT '',
    content TEXT NOT NULL,
    tokens TEXT NOT NULL,
    reason TEXT DEFAULT '',
    deleted_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_tombstones_record ON tombstones(record_id, active);
CREATE INDEX IF NOT EXISTS idx_tombstones_hash ON tombstones(content_hash, active);
CREATE INDEX IF NOT EXISTS idx_tombstones_kind_ent ON tombstones(kind, entity, active);
"""


def compute_content_hash(kind: str, entity: str, content: str, project: str | None = None) -> str:
    norm = " ".join(content.strip().lower().split())
    scope = "" if project is None else project.strip().lower() + "|"
    return hashlib.sha256(f"{kind}|{scope}{entity.strip().lower()}|{norm}".encode("utf-8")).hexdigest()[:24]


def _jaccard(tokens_a: str, tokens_b: str) -> float:
    sa, sb = set(tokens_a.split()), set(tokens_b.split())
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


class TombstoneLedger:
    """
    显式删除账本（防僵尸记忆复活）。
    - 存储于 staging.sqlite（保持 MCP 对 main.sqlite 只读），同时追加镜像至 data_dir/tombstones.jsonl。
    - 在 WriteGate、Maintainer、migrate_v1_to_v2 三个入口拦截精确或高相似已删记忆。
    """

    def __init__(self, store: MemoryStore, *, jaccard_threshold: float = 0.65):
        self.store = store
        self.jaccard_threshold = float(jaccard_threshold)
        self.jsonl_path: Path = store.cfg.data_dir / "tombstones.jsonl"
        with closing(self.store.connect_staging()) as conn:
            conn.executescript(TOMBSTONE_SCHEMA)
            if conn.execute("SELECT 1 FROM pending_audit LIMIT 1").fetchone():
                self._flush_audit()

    @staticmethod
    def _queue(conn, event):
        conn.execute("INSERT INTO pending_audit VALUES (?)", (json.dumps(event, ensure_ascii=False),))

    def _flush_audit(self):
        # Serialize publishers and retry after a crash between file replacement and commit.
        with closing(self.store.connect_staging()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            pending = [r[0] for r in db.execute("SELECT event FROM pending_audit ORDER BY rowid")]
            if not pending:
                return
            missing = set(pending)
            path = self.jsonl_path
            with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
                target = Path(tmp) / path.name
                with target.open("w", encoding="utf-8", newline="\n") as out:
                    if path.exists():
                        with path.open(encoding="utf-8-sig") as old:
                            for line in old:
                                line = line.rstrip("\n")
                                missing.discard(line)
                                out.write(line + "\n")
                    for line in pending:
                        if line in missing:
                            out.write(line + "\n")
                    out.flush()
                    os.fsync(out.fileno())
                target.replace(path)
            db.execute("DELETE FROM pending_audit")

    @staticmethod
    def _purge_pending(conn, kind, digest):
        # Global tombstones also cover project-scoped and legacy proposal hashes.
        rows = conn.execute("SELECT id,entity,content FROM proposals WHERE kind=?", (kind,)).fetchall()
        conn.executemany("DELETE FROM proposals WHERE id=?", [
            (r["id"],) for r in rows if compute_content_hash(kind, r["entity"] or "", r["content"]) == digest
        ])

    def forget_record(self, record_id: str, *, reason: str = "") -> dict:
        """删除主库中的指定记录、清理 FTS5 索引、写入墓碑账本并清理同类暂存提案。"""
        rid = record_id.strip()
        now_iso = datetime.now(timezone.utc).isoformat()

        self._flush_audit()
        with closing(self.store.connect_staging()) as sconn, sconn:
            # One transaction rolls back both changes on SQL errors. WAL is not power-loss atomic across files.
            sconn.execute("ATTACH DATABASE ? AS facts", (str(self.store.cfg.main_db),))
            sconn.execute("BEGIN IMMEDIATE")
            row = sconn.execute(
                "SELECT kind,entity,content,tokens FROM facts.records WHERE id=?", (rid,)
            ).fetchone()
            if not row:
                return {"ok": False, "reason": "record_not_found", "record_id": rid}
            prior = sconn.execute("SELECT id,content_hash FROM tombstones WHERE record_id=? AND active=1", (rid,)).fetchone()
            kind, entity, content, tokens = row["kind"], row["entity"] or "", row["content"], row["tokens"]
            chash = compute_content_hash(kind, entity, content)
            tid = f"tomb_{uuid.uuid4().hex[:12]}"
            sconn.execute("UPDATE facts.records SET status='deleted',valid_to=COALESCE(valid_to,?),tier='cold' WHERE id=?",
                          (now_iso, rid))
            sconn.execute("DELETE FROM facts.records_fts WHERE id=?", (rid,))
            self._purge_pending(sconn, kind, chash)
            if prior:
                return {"ok": True, "tombstone_id": prior["id"], "record_id": rid, "content_hash": prior["content_hash"]}
            sconn.execute(
                """
                INSERT INTO tombstones
                (id, record_id, content_hash, kind, entity, content, tokens, reason, deleted_at, active)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (tid, rid, chash, kind, entity, content, tokens, reason.strip(), now_iso),
            )

            self._queue(sconn, {
                "action": "forget", "tombstone_id": tid, "record_id": rid,
                "kind": kind, "entity": entity, "content_hash": chash,
                "reason": reason.strip(), "ts": now_iso,
            })
        self._flush_audit()
        return {"ok": True, "tombstone_id": tid, "record_id": rid, "content_hash": chash}

    def add_pattern(self, *, kind: str, content: str, entity: str = "", reason: str = "") -> dict:
        """直接登记一条封杀模式（即使当前尚未入主库，也可防止旧快照/蒸馏复活）。"""
        now_iso = datetime.now(timezone.utc).isoformat()
        chash = compute_content_hash(kind, entity, content)
        tokens = tokenize_bilingual(content)
        tid = f"tomb_{uuid.uuid4().hex[:12]}"

        with closing(self.store.connect_staging()) as sconn, sconn:
            sconn.execute(
                """
                INSERT INTO tombstones
                (id, record_id, content_hash, kind, entity, content, tokens, reason, deleted_at, active)
                VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (tid, chash, kind, entity.strip(), content.strip(), tokens, reason.strip(), now_iso),
            )
            self._purge_pending(sconn, kind, chash)

            self._queue(sconn, {
                "action": "block_pattern", "tombstone_id": tid, "kind": kind,
                "entity": entity.strip(), "content_hash": chash, "reason": reason.strip(), "ts": now_iso,
            })
        self._flush_audit()
        return {"ok": True, "tombstone_id": tid, "content_hash": chash}

    def match(
        self,
        *,
        kind: str,
        entity: str,
        content: str,
        tokens: str | None = None,
        record_id: str = "",
        transaction=None,
    ) -> dict | None:
        """检查候选记忆是否命中活跃墓碑（精确哈希 / record_id / 同类高相似）。"""
        chash = compute_content_hash(kind, entity, content)
        cand_tokens = tokens if tokens is not None else tokenize_bilingual(content)
        ent_low = (entity or "").strip().lower()

        with (nullcontext(transaction) if transaction is not None else self.store.connect_staging()) as sconn:
            exact = sconn.execute(
                "SELECT id, record_id, kind, entity, reason, deleted_at FROM tombstones WHERE active = 1 AND (content_hash = ? OR (record_id != '' AND record_id = ?)) LIMIT 1",
                (chash, record_id),
            ).fetchone()
            if exact:
                return {**dict(exact), "match_type": "exact"}

            rows = sconn.execute(
                "SELECT id, record_id, kind, entity, tokens, reason, deleted_at FROM tombstones WHERE active = 1 AND kind = ?",
                (kind,),
            )
            for r in rows:
                t_ent = (r["entity"] or "").strip().lower()
                if t_ent and ent_low and t_ent != ent_low:
                    continue
                if _jaccard(r["tokens"], cand_tokens) >= self.jaccard_threshold:
                    return {
                        "id": r["id"], "record_id": r["record_id"], "kind": r["kind"],
                        "entity": r["entity"], "reason": r["reason"], "deleted_at": r["deleted_at"],
                        "match_type": "similar",
                    }
        return None

    def restore(self, tombstone_id: str) -> bool:
        """解除某条墓碑封杀（软恢复，保留审计历史）。"""
        tid = tombstone_id.strip()
        with closing(self.store.connect_staging()) as sconn, sconn:
            cur = sconn.execute("UPDATE tombstones SET active = 0 WHERE id = ? AND active = 1", (tid,))
            changed = cur.rowcount > 0
            if changed:
                self._queue(sconn, {
                    "action": "restore", "tombstone_id": tid,
                    "ts": datetime.now(timezone.utc).isoformat(),
                })
        self._flush_audit()
        return changed

    def list_active(self) -> list[dict]:
        with closing(self.store.connect_staging()) as sconn, sconn:
            rows = sconn.execute(
                "SELECT id, record_id, kind, entity, content, reason, deleted_at FROM tombstones WHERE active = 1 ORDER BY deleted_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]
