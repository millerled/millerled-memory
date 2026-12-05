from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from .embeddings import LocalEmbedder, cosine_similarity, unpack_vector
from .store import MemoryStore

_EN = re.compile(r"[a-z0-9_]+")
_ZH = re.compile(r"[\u3400-\u9fff]+")
_ZH_FILLER = re.compile(
    r"(帮我回忆|帮我查一下|麻烦帮我查一下|请问|告诉我|是什么来着|是什么|用什么|怎么走|什么时候|有什么|有哪些|在哪里|在哪|找谁|怎么|吗|呢|啊|的|了)"
)
_EN_STOPWORDS = {
    "what", "when", "where", "who", "whom", "whose", "which", "why", "how",
    "did", "do", "does", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "will", "would", "could", "should", "can", "may", "might",
    "the", "a", "an", "and", "or", "but", "if", "in", "on", "at", "to", "for", "of",
    "with", "by", "from", "about", "as", "into", "that", "this", "these", "those",
    "it", "its", "they", "them", "their", "he", "she", "his", "her", "you", "your",
    "we", "our", "i", "my", "me",
}


def question_anchor(text: str) -> str:
    cleaned = _ZH_FILLER.sub(" ", text)
    return cleaned.strip() or text


def tokenize_bilingual(text: str, *, drop_en_stopwords: bool = False) -> str:
    """英文词（可选过滤停用词）+ 中文 2-gram，零外部依赖适配 SQLite FTS5。"""
    low = text.lower()
    en = [w for w in _EN.findall(low) if (not drop_en_stopwords or (w not in _EN_STOPWORDS and len(w) > 1))]
    zh: list[str] = []
    for seg in _ZH.findall(low):
        if len(seg) == 1:
            zh.append(seg)
        else:
            zh.extend(seg[i : i + 2] for i in range(len(seg) - 1))
    return " ".join(en + zh)


class Retriever:
    def __init__(self, store: MemoryStore, embedder: LocalEmbedder | None = None):
        self.store = store
        self.embedder = embedder or LocalEmbedder(
            enabled=store.cfg.vector_enabled,
            model_name=store.cfg.vector_model_name,
        )

    def get_handoff(self, project: str) -> dict | None:
        proj = (project or "").strip()
        if not proj:
            return None
        with self.store.connect_main_ro() as conn:
            row = conn.execute(
                "SELECT project, content, updated_at, version FROM handoffs WHERE project = ?",
                (proj,),
            ).fetchone()
        return dict(row) if row else None

    def recall(
        self,
        query: str,
        *,
        project: str | None = None,
        agent_id: str = "unknown-agent",
        session_id: str = "default",
        top_k: int = 8,
        include_warm: bool = False,
        min_vec_sim: float = 0.56,
    ) -> list[dict]:
        q_tokens = tokenize_bilingual(question_anchor(query), drop_en_stopwords=True).split()
        if not q_tokens:
            q_tokens = tokenize_bilingual(query, drop_en_stopwords=False).split()
        if not q_tokens:
            return []

        unique_q = list(dict.fromkeys(q_tokens[:16]))
        fts_query = " OR ".join(f'"{t}"' for t in unique_q)
        allowed_tiers = ("hot", "warm") if include_warm else ("hot",)
        placeholders = ",".join("?" for _ in allowed_tiers)
        rrf_k = max(1, int(self.store.cfg.rrf_k))
        proj_filter = (project or "").strip()

        candidates: dict[str, dict] = {}
        fts_ranks: dict[str, int] = {}
        vec_ranks: dict[str, int] = {}

        with self.store.connect_main_ro() as conn:
            # 1) 第 1 路：FTS5 BM25 词法召回
            sql = f"""
                SELECT r.id, r.kind, r.entity, r.project, r.title, r.content, r.tokens,
                       r.evidence_quote, r.source_path, r.observed_at,
                       r.status, r.freshness_score, r.tier, bm25(records_fts) AS bm25_rank
                FROM records_fts f
                JOIN records r ON r.id = f.id
                WHERE records_fts MATCH ? AND r.tier IN ({placeholders}) AND r.valid_to IS NULL
            """
            params: list = [fts_query, *allowed_tiers]
            if proj_filter:
                sql += " AND r.project = ?"
                params.append(proj_filter)
            sql += " ORDER BY bm25_rank ASC LIMIT ?"
            params.append(top_k * 3)

            rows = conn.execute(sql, params).fetchall()
            q_set = set(unique_q)
            ascii_terms = [w for w in _EN.findall(query.lower()) if len(w) >= 3 and w not in _EN_STOPWORDS]
            for rank_idx, r in enumerate(rows, start=1):
                rid = r["id"]
                doc_set = set((r["tokens"] or "").split())
                overlap_cnt = len(q_set & doc_set)
                hay_low = f"{r['title'] or ''} {r['content']}".lower()
                has_exact_ascii = any(w in hay_low for w in ascii_terms)
                # 防止单字/低覆盖巧合命中：>=3词查询需命中 >=2 个 token 且覆盖率 >= 0.22（稀有英文词精确命中除外）
                if len(q_set) >= 3 and not has_exact_ascii and (overlap_cnt < 2 or (overlap_cnt / len(q_set)) < 0.22):
                    continue
                fts_ranks[rid] = len(fts_ranks) + 1
                mag = abs(float(r["bm25_rank"]))
                lex_score = mag / (1.0 + mag)
                d = dict(r)
                d.pop("tokens", None)
                candidates[rid] = {
                    **d,
                    "lex_score": lex_score,
                    "vec_score": 0.0,
                    "provisional": False,
                }

            # 2) 第 2 路（可选）：本地 CPU 向量语义召回
            if self.embedder.available:
                q_vec = self.embedder.embed_one(query)
                if q_vec:
                    vsql = f"""
                        SELECT id, kind, entity, project, title, content,
                               evidence_quote, source_path, observed_at,
                               status, freshness_score, tier, embedding
                        FROM records
                        WHERE tier IN ({placeholders}) AND valid_to IS NULL AND embedding IS NOT NULL
                    """
                    vparams: list = [*allowed_tiers]
                    if proj_filter:
                        vsql += " AND project = ?"
                        vparams.append(proj_filter)
                    vrows = conn.execute(vsql, vparams).fetchall()
                    scored_all: list[tuple[float, dict]] = []
                    for r in vrows:
                        r_vec = unpack_vector(r["embedding"])
                        if r_vec:
                            sim = cosine_similarity(q_vec, r_vec)
                            if sim >= 0.52:
                                scored_all.append((sim, dict(r)))
                    scored_all.sort(key=lambda x: x[0], reverse=True)
                    scored_vec: list[tuple[float, dict]] = []
                    for idx_v, (sim, rdict) in enumerate(scored_all):
                        if sim >= min_vec_sim:
                            scored_vec.append((sim, rdict))
                        elif proj_filter and idx_v == 0 and sim >= 0.52:
                            second_sim = scored_all[1][0] if len(scored_all) > 1 else 0.0
                            if (sim - second_sim) >= 0.05:
                                scored_vec.append((sim, rdict))
                    for rank_idx, (sim, rdict) in enumerate(scored_vec[: top_k * 3], start=1):
                        rid = rdict["id"]
                        vec_ranks[rid] = rank_idx
                        if rid not in candidates:
                            rdict.pop("embedding", None)
                            candidates[rid] = {
                                **rdict,
                                "lex_score": 0.0,
                                "vec_score": sim,
                                "provisional": False,
                            }
                        else:
                            candidates[rid]["vec_score"] = sim

        # 3) RRF 融合 + 稀有英文/数字词精确加权
        results: list[dict] = []
        use_rrf = bool(vec_ranks)
        for rid, item in candidates.items():
            fresh = float(item["freshness_score"])
            hay = f"{item.get('title', '')} {item.get('content', '')}".lower()
            exact_hits = sum(1 for w in ascii_terms if w in hay)
            if use_rrf:
                rrf = 0.0
                if rid in fts_ranks:
                    rrf += 1.6 / (rrf_k + fts_ranks[rid])
                if rid in vec_ranks:
                    rrf += 1.0 / (rrf_k + vec_ranks[rid])
                rrf += 0.008 * exact_hits
                final_score = rrf * fresh
            else:
                final_score = (float(item["lex_score"]) + 0.15 * exact_hits) * fresh
            results.append({**item, "score": round(final_score, 6)})

        # 4) 联合读取 T1 即时生效提案（带 [provisional] 标签）
        if self.store.cfg.include_provisional:
            q_set = set(q_tokens)
            with self.store.connect_staging() as sconn:
                psql = "SELECT * FROM proposals WHERE route_tier = 'T1_PROVISIONAL'"
                pparams: list = []
                if proj_filter:
                    psql += " AND project = ?"
                    pparams.append(proj_filter)
                for p in sconn.execute(psql, pparams).fetchall():
                    p_set = set(p["tokens"].split())
                    overlap = len(q_set & p_set) / max(1, len(q_set))
                    if overlap >= 0.25:
                        prov_score = (1.0 / (rrf_k + 2) * 0.85) if use_rrf else (overlap * 0.85)
                        results.append({
                            "id": p["id"], "kind": p["kind"], "entity": p["entity"],
                            "project": p["project"] or "", "title": p["content"][:32],
                            "content": p["content"], "evidence_quote": p["evidence_quote"],
                            "source_path": "", "observed_at": p["created_at"][:10],
                            "status": "provisional", "freshness_score": 0.85,
                            "tier": "hot", "score": round(prov_score, 6), "provisional": True,
                        })

        results.sort(key=lambda x: x["score"], reverse=True)
        top_items = results[:top_k]
        self._log_usage(top_items, agent_id=agent_id, session_id=session_id)
        return top_items

    def person_graph(
        self,
        person: str,
        *,
        project: str | None = None,
        hops: int = 1,
        limit: int = 20,
    ) -> dict:
        name = (person or "").strip()
        if not name:
            return {"person": person, "entities": [], "records": []}
        proj_filter = (project or "").strip()
        with self.store.connect_main_ro() as conn:
            matched = conn.execute(
                "SELECT id, label, type FROM entities WHERE type = 'person' AND label = ?",
                (name,),
            ).fetchall()
            if not matched:
                matched = conn.execute(
                    "SELECT id, label, type FROM entities WHERE type = 'person' AND label LIKE ?",
                    (f"%{name}%",),
                ).fetchall()

            seed_ids = {r["id"] for r in matched}
            # 双向别名展开（from_id <-> to_id）
            expanded = set(seed_ids)
            for _ in range(2):
                if not expanded:
                    break
                ph = ",".join("?" for _ in expanded)
                for row in conn.execute(f"SELECT from_id, to_id FROM aliases WHERE from_id IN ({ph}) OR to_id IN ({ph})", [*expanded, *expanded]):
                    expanded.add(row["from_id"])
                    expanded.add(row["to_id"])

            # 同名 canonical 实体合并查询
            if expanded:
                ph = ",".join("?" for _ in expanded)
                rec_sql = f"""
                    SELECT DISTINCT r.id, r.kind, r.entity, r.project, r.title, r.content,
                           r.evidence_quote, r.source_path, r.observed_at, r.status, r.tier
                    FROM record_entities re
                    JOIN records r ON r.id = re.record_id
                    WHERE re.entity_id IN ({ph}) AND r.valid_to IS NULL
                """
                params: list = [*expanded]
                if proj_filter:
                    rec_sql += " AND r.project = ?"
                    params.append(proj_filter)
                rec_sql += " ORDER BY r.observed_at DESC LIMIT ?"
                params.append(limit)
                rec_rows = [dict(r) for r in conn.execute(rec_sql, params).fetchall()]
            else:
                rec_rows = []

            # 若暂无 record_entities 关联，回退到文本精确包含人名
            if not rec_rows:
                fsql = """
                    SELECT id, kind, entity, project, title, content, evidence_quote,
                           source_path, observed_at, status, tier
                    FROM records
                    WHERE valid_to IS NULL AND (content LIKE ? OR evidence_quote LIKE ?)
                """
                fparams: list = [f"%{name}%", f"%{name}%"]
                if proj_filter:
                    fsql += " AND project = ?"
                    fparams.append(proj_filter)
                fsql += " ORDER BY observed_at DESC LIMIT ?"
                fparams.append(limit)
                rec_rows = [dict(r) for r in conn.execute(fsql, fparams).fetchall()]

            # 1-hop / 2-hop 相邻人物实体
            ent_ids = set(expanded)
            if rec_rows and hops >= 1:
                rph = ",".join("?" for _ in rec_rows)
                for row in conn.execute(f"SELECT DISTINCT entity_id FROM record_entities WHERE record_id IN ({rph})", [r["id"] for r in rec_rows]):
                    ent_ids.add(row["entity_id"])
            entities = []
            if ent_ids:
                eph = ",".join("?" for _ in ent_ids)
                entities = [dict(r) for r in conn.execute(f"SELECT id, label, type FROM entities WHERE id IN ({eph})", list(ent_ids)).fetchall()]

        return {"person": name, "seed_ids": sorted(seed_ids), "entities": entities, "records": rec_rows}

    def search_sources(
        self,
        text: str,
        *,
        project: str | None = None,
        search_mode: str = "literal",
        limit: int = 12,
    ) -> dict:
        q = (text or "").strip()
        if not q:
            return {"query": q, "search_mode": search_mode, "matches": []}
        proj_filter = (project or "").strip()
        matches: list[dict] = []

        with self.store.connect_main_ro() as conn:
            if search_mode == "literal":
                sql = """
                    SELECT id, kind, project, title, content, evidence_quote, source_path,
                           evidence_start, evidence_end, observed_at, status
                    FROM records
                    WHERE valid_to IS NULL AND (evidence_quote LIKE ? OR content LIKE ?)
                """
                params: list = [f"%{q}%", f"%{q}%"]
                if proj_filter:
                    sql += " AND project = ?"
                    params.append(proj_filter)
                sql += " ORDER BY observed_at DESC LIMIT ?"
                params.append(limit)
                rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            else:
                rows = self.recall(q, project=proj_filter or None, top_k=limit, include_warm=True)

        for r in rows:
            sp = r.get("source_path") or ""
            quote = r.get("evidence_quote") or ""
            fresh: bool | None = None
            if sp and quote:
                p = Path(sp)
                if p.is_file():
                    try:
                        txt = p.read_text(encoding="utf-8", errors="ignore")
                        fresh = quote in txt
                    except Exception:
                        fresh = None
            matches.append({**r, "source_verified": fresh})
        return {"query": q, "search_mode": search_mode, "count": len(matches), "matches": matches}

    def _log_usage(self, items: list[dict], *, agent_id: str, session_id: str) -> None:
        if not items:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self.store.connect_usage() as uconn:
            uconn.executemany(
                """
                INSERT OR IGNORE INTO usage_events
                (ts, session_id, agent_id, record_id, signal, rank, score)
                VALUES (?, ?, ?, ?, 'recalled', ?, ?)
                """,
                [(now, session_id, agent_id, it["id"], idx + 1, it["score"]) for idx, it in enumerate(items)],
            )
