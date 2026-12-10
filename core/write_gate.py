from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from .retrieval import tokenize_bilingual
from .store import MemoryStore
from .tombstone import TombstoneLedger

try:
    from memory_sensitive import contains_credential as _contains_credential
except ImportError:
    def _contains_credential(text: str) -> bool:
        low = text.lower()
        return any(k in low for k in ("sk-", "ghp_", "bearer ", "-----begin private key", "api_key=", "password="))


_EXTRA_CRED_RE = re.compile(r"(?:sk-[a-z0-9_-]{8,}|ghp_[a-z0-9]{10,}|bearer\s+[a-z0-9._-]{10,}|-----begin private key|password=)", re.I)


def has_credential(text: str) -> bool:
    if not text:
        return False
    if _contains_credential(text):
        return True
    return bool(_EXTRA_CRED_RE.search(text))


class WriteGate:
    def __init__(self, store: MemoryStore):
        self.store = store
        self.tombstones = TombstoneLedger(store)

    def propose(
        self,
        *,
        kind: str,
        content: str,
        source_agent: str,
        session_id: str,
        entity: str = "",
        evidence_quote: str = "",
        explicit_user_intent: bool = False,
        confidence: float = 0.75,
        override_tombstone: bool = False,
        project: str = "",
        slot_key: str = "",
    ) -> dict:
        # 闸门 1：明文凭证硬拦截
        if has_credential(content) or has_credential(evidence_quote):
            return {"accepted": False, "reason": "blocked_credential"}

        # 闸门 1.5：显式删除账本防复活拦截
        if not override_tombstone:
            tomb = self.tombstones.match(kind=kind, entity=entity, content=content)
            if tomb:
                return {"accepted": False, "reason": "blocked_tombstone", "tombstone_id": tomb["id"], "match_type": tomb["match_type"]}

        norm = " ".join(content.strip().lower().split())
        chash = hashlib.sha256(f"{kind}|{project.lower()}|{entity.lower()}|{norm}".encode("utf-8")).hexdigest()[:24]
        now = datetime.now(timezone.utc)

        with self.store.connect_staging() as conn:
            existing = conn.execute(
                "SELECT id, mention_count, distinct_agents, route_tier FROM proposals WHERE content_hash = ?",
                (chash,),
            ).fetchone()

            # 闸门 2：去重合并 + 跨 Agent 共识升级（2 个不同 Agent 提议自动升 T1）
            if existing:
                agents = sorted(set(json.loads(existing["distinct_agents"])) | {source_agent})
                new_tier = existing["route_tier"]
                if len(agents) >= 2 and new_tier == "T2_NIGHTLY":
                    new_tier = "T1_PROVISIONAL"
                conn.execute(
                    "UPDATE proposals SET mention_count = mention_count + 1, distinct_agents = ?, route_tier = ? WHERE id = ?",
                    (json.dumps(agents), new_tier, existing["id"]),
                )
                return {"accepted": True, "id": existing["id"], "route_tier": new_tier, "merged": True}

            # 闸门 3：T1 / T2 / T3 分级路由
            if kind in ("rule", "constraint", "handoff") or explicit_user_intent:
                route_tier = "T1_PROVISIONAL"
            elif kind in ("relation", "preference") and confidence < 0.85:
                route_tier = "T3_REVIEW"
            else:
                route_tier = "T2_NIGHTLY"

            pid = f"prop_{uuid.uuid4().hex[:12]}"
            expires = (now + timedelta(days=7)).isoformat() if route_tier == "T1_PROVISIONAL" else None
            toks = tokenize_bilingual(f"{project} {entity} {content}")
            conn.execute(
                """
                INSERT INTO proposals
                (id, content_hash, kind, entity, content, tokens, evidence_quote,
                 source_agent, session_id, confidence, route_tier, distinct_agents, created_at, expires_at,
                 project, slot_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid, chash, kind, entity, content.strip(), toks,
                    evidence_quote.strip(), source_agent, session_id, confidence,
                    route_tier, json.dumps([source_agent]), now.isoformat(), expires,
                    project.strip(), slot_key.strip().lower(),
                ),
            )
            return {"accepted": True, "id": pid, "route_tier": route_tier, "merged": False}
