from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from .embeddings import LocalEmbedder, cosine_similarity, unpack_vector
from .lessons import is_error_like_query, match_error_signatures, parse_lesson_meta
from .query_rewriter import QueryRewriter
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
    def __init__(self, store: MemoryStore, embedder: LocalEmbedder | None = None, rewriter: QueryRewriter | None = None):
        self.store = store
        self.embedder = embedder or LocalEmbedder(
            enabled=store.cfg.vector_enabled,
            model_name=store.cfg.vector_model_name,
            query_prefix=store.cfg.vector_query_prefix,
        )
        self._vec_cache_ver: int = -1
        self._vec_cache_rows: list[tuple[dict, list[float]]] = []
        self._vec_cache_np = None
        self.rewriter = rewriter or QueryRewriter(
            enabled=store.cfg.rewrite_enabled,
            base_url=store.cfg.rewrite_base_url,
            api_key_env=store.cfg.rewrite_api_key_env,
            model=store.cfg.rewrite_model,
            timeout_sec=store.cfg.rewrite_timeout_sec,
            max_rewrites=store.cfg.rewrite_max_queries,
        )
        self.last_rewritten_queries: list[str] = []

    def get_handoff(self, project: str) -> dict | None:
        proj = (project or "").strip()
        if not proj:
            return None
        with self.store.connect_staging() as sconn:
            row = sconn.execute(
                "SELECT project, content, updated_at, version FROM handoffs WHERE project = ?",
                (proj,),
            ).fetchone()
        if row:
            return dict(row)
        with self.store.connect_main_ro() as conn:
            row = conn.execute(
                "SELECT project, content, updated_at, version FROM handoffs WHERE project = ?",
                (proj,),
            ).fetchone()
        return dict(row) if row else None

    def _load_vec_cache(self, conn) -> None:
        ver = int(conn.execute("PRAGMA data_version").fetchone()[0])
        if ver == self._vec_cache_ver:
            return
        rows = conn.execute(
            """
            SELECT id, kind, entity, project, title, content,
                   evidence_quote, source_path, observed_at, last_confirmed_at,
                   status, freshness_score, tier, meta_json, embedding
            FROM records
            WHERE tier IN ('hot', 'warm') AND valid_to IS NULL AND embedding IS NOT NULL
            """
        ).fetchall()
        parsed: list[tuple[dict, list[float]]] = []
        for r in rows:
            vec = unpack_vector(r["embedding"])
            if vec:
                rd = dict(r)
                rd.pop("embedding", None)
                parsed.append((rd, vec))
        self._vec_cache_rows = parsed
        self._vec_cache_ver = ver
        self._vec_cache_np = None
        if parsed:
            try:
                import numpy as np  # type: ignore
                mat = np.asarray([v for _, v in parsed], dtype=np.float32)
                norms = np.linalg.norm(mat, axis=1, keepdims=True)
                norms[norms == 0] = 1.0
                self._vec_cache_np = mat / norms
            except Exception:
                self._vec_cache_np = None

    def _expand_entity_hop(self, conn, seed_items: list[dict], *, allowed_tiers: tuple[str, ...], rrf_k: int) -> list[dict]:
        """实体一跳扩展（Entity-Hop）：沿命中记录的 entity 捞出关联热/温层记录，增强跨会话多跳召回。"""
        seed_ids = {it["id"] for it in seed_items}
        seed_entities = [it["entity"] for it in seed_items[:3] if it.get("entity")]
        if not seed_entities:
            return []
        ep = ",".join("?" for _ in seed_entities)
        tp = ",".join("?" for _ in allowed_tiers)
        rows = conn.execute(
            f"""
            SELECT id, kind, entity, project, title, content, evidence_quote,
                   source_path, observed_at, last_confirmed_at, status, freshness_score, tier, meta_json
            FROM records
            WHERE entity IN ({ep}) AND tier IN ({tp}) AND valid_to IS NULL AND status = 'active'
            ORDER BY freshness_score DESC
            LIMIT 6
            """,
            (*seed_entities, *allowed_tiers),
        ).fetchall()
        extra: list[dict] = []
        for idx_h, r in enumerate(rows, start=1):
            if r["id"] in seed_ids:
                continue
            hop_score = round((0.45 / (rrf_k + idx_h)) * float(r["freshness_score"]), 6)
            extra.append({**dict(r), "score": hop_score, "provisional": False, "entity_hop": True})
        return extra

    def _known_entities_hint(self) -> list[str]:
        with self.store.connect_main_ro() as conn:
            rows = conn.execute(
                "SELECT DISTINCT entity FROM records WHERE valid_to IS NULL AND entity != '' LIMIT 25"
            ).fetchall()
        return [r["entity"] for r in rows]

    def recall(
        self,
        query: str,
        *,
        agent_id: str,
        session_id: str,
        top_k: int = 8,
        include_warm: bool = False,
        project: str = "",
        min_vec_sim: float = 0.58,
        kinds: list[str] | None = None,
    ) -> list[dict]:
        self.last_rewritten_queries = []
        first_hits = self._recall_single(
            query, top_k=top_k, include_warm=include_warm, project=project, min_vec_sim=min_vec_sim, kinds=kinds
        )
        final_hits = first_hits

        # 按需触发 DeepSearch 改写：仅在首轮命中数低于阈值且 rewriter 可用时执行
        if self.rewriter.available and len(first_hits) < self.store.cfg.rewrite_min_hits:
            sub_queries = self.rewriter.rewrite(query, known_entities=self._known_entities_hint())
            if sub_queries:
                self.last_rewritten_queries = sub_queries
                rrf_k = max(1, int(self.store.cfg.rrf_k))
                merged: dict[str, dict] = {}
                rrf_scores: dict[str, float] = {}

                all_passes = [first_hits] + [
                    self._recall_single(
                        sq, top_k=top_k, include_warm=include_warm, project=project, min_vec_sim=min_vec_sim, kinds=kinds
                    )
                    for sq in sub_queries
                ]
                for pass_items in all_passes:
                    for rank_idx, item in enumerate(pass_items, start=1):
                        rid = item["id"]
                        merged.setdefault(rid, item)
                        fresh = float(item.get("freshness_score", 1.0))
                        rrf_scores[rid] = rrf_scores.get(rid, 0.0) + (1.0 / (rrf_k + rank_idx)) * fresh

                final_hits = [
                    {**merged[rid], "score": round(sc, 6)}
                    for rid, sc in sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)[:top_k]
                ]

        self._log_usage(final_hits, agent_id=agent_id, session_id=session_id)
        return final_hits

    def _recall_single(
        self,
        query: str,
        *,
        project: str | None = None,
        agent_id: str = "unknown-agent",
        session_id: str = "default",
        top_k: int = 8,
        include_warm: bool = False,
        min_vec_sim: float = 0.56,
        kinds: list[str] | None = None,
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
        kind_filter = {k.strip().lower() for k in (kinds or []) if k and k.strip()}
        err_intent = is_error_like_query(query)

        candidates: dict[str, dict] = {}
        fts_ranks: dict[str, int] = {}
        vec_ranks: dict[str, int] = {}

        with self.store.connect_main_ro() as conn:
            # 1) 第 1 路：FTS5 BM25 词法召回
            sql = f"""
                SELECT r.id, r.kind, r.entity, r.project, r.title, r.content, r.tokens,
                       r.evidence_quote, r.source_path, r.observed_at, r.last_confirmed_at,
                       r.status, r.freshness_score, r.tier, r.meta_json, bm25(records_fts) AS bm25_rank
                FROM records_fts f
                JOIN records r ON r.id = f.id
                WHERE records_fts MATCH ? AND r.tier IN ({placeholders}) AND r.valid_to IS NULL
            """
            params: list = [fts_query, *allowed_tiers]
            if proj_filter:
                sql += " AND r.project = ?"
                params.append(proj_filter)
            if kind_filter:
                kp = ",".join("?" for _ in kind_filter)
                sql += f" AND r.kind IN ({kp})"
                params.extend(sorted(kind_filter))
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

            # 2) 第 2 路（可选）：本地 CPU 向量语义召回（data_version 缓存 + NumPy 矩阵点乘）
            if self.embedder.available:
                q_vec = self.embedder.embed_one(query, is_query=True)
                if q_vec:
                    self._load_vec_cache(conn)
                    eff_min = float(self.store.cfg.vector_min_sim) if min_vec_sim == 0.58 else float(min_vec_sim)
                    fb_min = float(self.store.cfg.vector_fallback_sim)
                    tier_set = set(allowed_tiers)
                    scored_all: list[tuple[float, dict]] = []
                    if self._vec_cache_np is not None and self._vec_cache_rows:
                        import numpy as np  # type: ignore
                        qv = np.asarray(q_vec, dtype=np.float32)
                        qn = float(np.linalg.norm(qv))
                        if qn > 0:
                            sims = self._vec_cache_np @ (qv / qn)
                            for (rdict, _), sim_val in zip(self._vec_cache_rows, sims.tolist()):
                                if rdict["tier"] not in tier_set:
                                    continue
                                if proj_filter and rdict.get("project") != proj_filter:
                                    continue
                                if kind_filter and (rdict.get("kind") or "").lower() not in kind_filter:
                                    continue
                                if sim_val >= fb_min:
                                    scored_all.append((float(sim_val), dict(rdict)))
                    else:
                        for rdict, r_vec in self._vec_cache_rows:
                            if rdict["tier"] not in tier_set:
                                continue
                            if proj_filter and rdict.get("project") != proj_filter:
                                continue
                            if kind_filter and (rdict.get("kind") or "").lower() not in kind_filter:
                                continue
                            sim = cosine_similarity(q_vec, r_vec)
                            if sim >= fb_min:
                                scored_all.append((sim, dict(rdict)))
                    scored_all.sort(key=lambda x: x[0], reverse=True)
                    scored_vec: list[tuple[float, dict]] = []
                    for idx_v, (sim, rdict) in enumerate(scored_all):
                        if sim >= eff_min:
                            scored_vec.append((sim, rdict))
                        elif proj_filter and idx_v == 0 and sim >= fb_min:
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
            sig_hits = match_error_signatures(query, item.get("meta_json")) if item.get("kind") == "lesson" else 0
            if use_rrf:
                rrf = 0.0
                if rid in fts_ranks:
                    rrf += 1.6 / (rrf_k + fts_ranks[rid])
                if rid in vec_ranks:
                    rrf += 1.0 / (rrf_k + vec_ranks[rid])
                rrf += 0.008 * exact_hits
                if sig_hits:
                    rrf += 0.012 * sig_hits
                final_score = rrf * fresh
            else:
                final_score = (float(item["lex_score"]) + 0.15 * exact_hits + 0.25 * sig_hits) * fresh
            if item.get("kind") == "lesson" and (err_intent or sig_hits > 0):
                final_score *= 1.35
            rec_out = {**item, "score": round(final_score, 6), "signature_hits": sig_hits}
            if item.get("kind") == "lesson":
                parsed_lesson = parse_lesson_meta(item.get("meta_json"))
                if parsed_lesson:
                    rec_out["lesson"] = parsed_lesson
            results.append(rec_out)

        # 4) 联合读取 T1 即时生效提案（带 [provisional] 标签）
        if self.store.cfg.include_provisional:
            q_set = set(q_tokens)
            with self.store.connect_staging() as sconn:
                psql = "SELECT * FROM proposals WHERE route_tier = 'T1_PROVISIONAL'"
                pparams: list = []
                if proj_filter:
                    psql += " AND project = ?"
                    pparams.append(proj_filter)
                if kind_filter:
                    kp = ",".join("?" for _ in kind_filter)
                    psql += f" AND kind IN ({kp})"
                    pparams.extend(sorted(kind_filter))
                for p in sconn.execute(psql, pparams).fetchall():
                    p_set = set(p["tokens"].split())
                    overlap = len(q_set & p_set) / max(1, len(q_set))
                    p_meta = p["meta_json"] if "meta_json" in p.keys() else ""
                    sig_hits = match_error_signatures(query, p_meta) if p["kind"] == "lesson" else 0
                    if overlap >= 0.25 or sig_hits > 0:
                        prov_score = (1.0 / (rrf_k + 2) * 0.85) if use_rrf else ((overlap + 0.25 * sig_hits) * 0.85)
                        if p["kind"] == "lesson" and (err_intent or sig_hits > 0):
                            prov_score *= 1.35
                        prov_item = {
                            "id": p["id"], "kind": p["kind"], "entity": p["entity"],
                            "project": p["project"] or "", "title": p["content"][:32],
                            "content": p["content"], "evidence_quote": p["evidence_quote"],
                            "source_path": "", "observed_at": p["created_at"][:10],
                            "status": "provisional", "freshness_score": 0.85,
                            "tier": "hot", "score": round(prov_score, 6), "provisional": True,
                            "meta_json": p_meta, "signature_hits": sig_hits,
                        }
                        if p["kind"] == "lesson":
                            parsed_lesson = parse_lesson_meta(p_meta)
                            if parsed_lesson:
                                prov_item["lesson"] = parsed_lesson
                        results.append(prov_item)

        results.sort(key=lambda x: x["score"], reverse=True)
        if results:
            with self.store.connect_main_ro() as hconn:
                hop_items = self._expand_entity_hop(hconn, results[:3], allowed_tiers=allowed_tiers, rrf_k=rrf_k)
            if hop_items:
                if kind_filter:
                    hop_items = [it for it in hop_items if (it.get("kind") or "").lower() in kind_filter]
                results.extend(hop_items)
                results.sort(key=lambda x: x["score"], reverse=True)
        top_items = results[:top_k]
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
