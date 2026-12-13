from __future__ import annotations

from contextlib import nullcontext
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from .lessons import (
    build_lesson_content,
    build_lesson_meta_json,
    build_lesson_payload,
    default_lesson_slot_key,
)
from .retrieval import tokenize_bilingual
from .store import MemoryStore
from .tombstone import TombstoneLedger, compute_content_hash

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
        meta_json: str = "",
        transaction=None,
    ) -> dict:
        # 闸门 1：明文凭证硬拦截
        if has_credential(content) or has_credential(evidence_quote) or has_credential(meta_json):
            return {"accepted": False, "reason": "blocked_credential"}

        chash = compute_content_hash(kind, entity, content, project)
        now = datetime.now(timezone.utc)

        with (nullcontext(transaction) if transaction is not None else self.store.connect_staging()) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            # 闸门 1.5：显式删除账本防复活拦截
            if not override_tombstone:
                tomb = self.tombstones.match(kind=kind, entity=entity, content=content, transaction=conn)
                if tomb:
                    return {"accepted": False, "reason": "blocked_tombstone", "tombstone_id": tomb["id"], "match_type": tomb["match_type"]}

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
                    "UPDATE proposals SET mention_count = mention_count + 1, distinct_agents = ?, route_tier = ?, expires_at=COALESCE(expires_at, ?) WHERE id = ?",
                    (json.dumps(agents), new_tier, (now + timedelta(days=7)).isoformat()
                     if new_tier == "T1_PROVISIONAL" else None, existing["id"]),
                )
                return {"accepted": True, "id": existing["id"], "route_tier": new_tier, "merged": True}

            # 闸门 3：T1 / T2 / T3 分级路由（高置信已验证避坑 lesson 即时生效）
            if kind in ("rule", "constraint", "handoff") or explicit_user_intent or (kind == "lesson" and confidence >= 0.85):
                route_tier = "T1_PROVISIONAL"
            elif kind in ("relation", "preference") and confidence < 0.85:
                route_tier = "T3_REVIEW"
            else:
                route_tier = "T2_NIGHTLY"

            pid = f"prop_{uuid.uuid4().hex[:12]}"
            expires = (now + timedelta(days=7)).isoformat() if route_tier == "T1_PROVISIONAL" else None
            extra_toks = ""
            if meta_json:
                try:
                    md = json.loads(meta_json)
                    if isinstance(md, dict):
                        extra_toks = " ".join(str(x) for x in (md.get("error_signatures") or []))
                except Exception:
                    pass
            toks = tokenize_bilingual(f"{project} {entity} {content} {extra_toks}")
            conn.execute(
                """
                INSERT INTO proposals
                (id, content_hash, kind, entity, content, tokens, evidence_quote,
                 source_agent, session_id, confidence, route_tier, distinct_agents, created_at, expires_at,
                 project, slot_key, meta_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid, chash, kind, entity, content.strip(), toks,
                    evidence_quote.strip(), source_agent, session_id, confidence,
                    route_tier, json.dumps([source_agent]), now.isoformat(), expires,
                    project.strip(), slot_key.strip().lower(), meta_json.strip(),
                ),
            )
            return {"accepted": True, "id": pid, "route_tier": route_tier, "merged": False}

    def propose_lesson(
        self,
        *,
        trigger: str,
        root_cause: str,
        fix_steps: str | list[str],
        source_agent: str,
        session_id: str,
        avoid: str = "",
        error_signatures: list[str] | None = None,
        scope: str = "",
        project: str = "",
        entity: str = "",
        slot_key: str = "",
        evidence_quote: str = "",
        confidence: float = 0.88,
        explicit_user_intent: bool = True,
        override_tombstone: bool = False,
    ) -> dict:
        payload = build_lesson_payload(
            trigger=trigger,
            root_cause=root_cause,
            fix_steps=fix_steps,
            avoid=avoid,
            error_signatures=error_signatures,
            scope=scope,
        )
        content = build_lesson_content(payload)
        meta_json = build_lesson_meta_json(payload)
        eff_slot = slot_key.strip().lower() if slot_key.strip() else default_lesson_slot_key(project, trigger, entity)
        res = self.propose(
            kind="lesson",
            content=content,
            source_agent=source_agent,
            session_id=session_id,
            entity=entity or scope,
            evidence_quote=evidence_quote,
            explicit_user_intent=explicit_user_intent,
            confidence=confidence,
            override_tombstone=override_tombstone,
            project=project,
            slot_key=eff_slot,
            meta_json=meta_json,
        )
        if res.get("accepted"):
            res["slot_key"] = eff_slot
            res["error_signatures"] = payload["error_signatures"]
        return res
