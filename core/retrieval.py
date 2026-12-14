from __future__ import annotations

import re
from heapq import nlargest
from operator import itemgetter
from contextvars import ContextVar
from contextlib import closing
import sqlite3
from threading import RLock
from datetime import datetime, timezone
from .sources import verify_local
from .embeddings import LocalEmbedder, cosine_similarity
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


def _scope(project, kinds, prefix=""):
    clause, args = "", []
    if project:
        clause += f" AND {prefix}project=?"
        args.append(project)
    if kinds:
        clause += f" AND {prefix}kind IN (" + ",".join("?" for _ in kinds) + ")"
        args.extend(sorted(kinds))
    return clause, args


def _escape_like(text):
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _fill_context(direct, related, top_k):
    """Entity neighbors are supporting context, not independent evidence for this query."""
    if not direct or len(direct) >= top_k:
        return direct[:top_k]
    seen = {row["id"] for row in direct}
    # Common terms can have BM25 scores near zero. Keep the public scores ordered too.
    ceiling = round(direct[-1]["score"] * 0.45, 8)
    for row in related:
        if row["id"] not in seen:
            seen.add(row["id"])
            direct.append({**row, "score": min(row["score"], ceiling)})
            if len(direct) == top_k:
                break
    return direct


_GRAPH_FIELDS = "id,kind,entity,project,title,content,evidence_quote,source_path,observed_at,status,tier"


def _literal_rows(conn, text, project, limit, fields):
    scope, args = _scope(project, ())
    pattern = "%" + _escape_like(text) + "%"
    return [dict(r) for r in conn.execute(f"""
        SELECT {fields} FROM records WHERE valid_to IS NULL AND status='active'
        AND (content LIKE ? ESCAPE '!' OR evidence_quote LIKE ? ESCAPE '!') {scope}
        ORDER BY observed_at DESC, rowid LIMIT ?
    """, (pattern, pattern, *args, limit))]


class Retriever:
    def __init__(self, store: MemoryStore, embedder: LocalEmbedder | None = None, rewriter: QueryRewriter | None = None):
        self.store = store
        self.embedder = embedder or LocalEmbedder(
            enabled=store.cfg.vector_enabled,
            model_name=store.cfg.vector_model_name,
            query_prefix=store.cfg.vector_query_prefix,
        )
        self._vec_lock = RLock()
        self._vec_cache_ver = None
        self._vec_cache_rows = []
        self._vec_cache_np = None
        self.rewriter = rewriter or QueryRewriter(
            enabled=store.cfg.rewrite_enabled,
            base_url=store.cfg.rewrite_base_url,
            api_key_env=store.cfg.rewrite_api_key_env,
            api_key_file=store.cfg.rewrite_api_key_file,
            fallback=store.cfg.rewrite_fallback,
            model=store.cfg.rewrite_model,
            timeout_sec=store.cfg.rewrite_timeout_sec,
            max_rewrites=store.cfg.rewrite_max_queries,
        )
        self._rewrites = ContextVar("rewritten_queries", default=())

    @property
    def last_rewritten_queries(self):
        return list(self._rewrites.get())

    def get_handoff(self, project: str) -> dict | None:
        proj = (project or "").strip()
        if not proj:
            return None
        with closing(self.store.connect_staging_ro()) as sconn:
            row = sconn.execute(
                "SELECT project, content, updated_at, version FROM handoffs WHERE project = ?",
                (proj,),
            ).fetchone()
        if row:
            return dict(row)
        with closing(self.store.connect_main_ro()) as conn:
            row = conn.execute(
                "SELECT project, content, updated_at, version FROM handoffs WHERE project = ?",
                (proj,),
            ).fetchone()
        return dict(row) if row else None

    def _load_vec_cache(self, conn, dimension=None) -> None:
        stat = self.store.cfg.main_db.stat()
        try:
            revision = conn.execute("SELECT rev FROM record_revision WHERE id=1").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            revision = object()  # A freshly pulled v2.6 mirror has no revision triggers.
        ver = (stat.st_ino, stat.st_mtime_ns, revision, dimension)
        if ver == self._vec_cache_ver:
            return
        where = " FROM records WHERE tier IN ('hot','warm') AND valid_to IS NULL AND status='active'"
        if dimension is None:
            where += " AND length(embedding)>0 AND length(embedding)%4=0"
            args = ()
            count, low, high = conn.execute(
                "SELECT count(*),min(length(embedding)),max(length(embedding))" + where).fetchone()
        else:
            where += " AND length(embedding)=?"
            low = high = 4 * dimension
            args = (low,)
            count = conn.execute("SELECT count(*)" + where, args).fetchone()[0]
        matrix = None
        if count and low == high:
            try:
                import numpy as np
                matrix = np.empty((count, low // 4), dtype=np.float32)
            except ImportError:
                pass
        parsed = []
        order = " ORDER BY rowid" if dimension is not None else " ORDER BY length(embedding),rowid"
        rows = conn.execute("SELECT id,kind,project,tier,embedding" + where + order, args)
        for i, (rid, kind, project, tier, blob) in enumerate(rows):
            meta = {"id": rid, "kind": kind, "project": project, "tier": tier}
            if matrix is None:
                parsed.append((meta, memoryview(blob).cast("f")))
            else:
                matrix[i] = np.frombuffer(blob, dtype=np.float32)
                parsed.append((meta, None))
        if matrix is not None:
            for i in range(0, count, 32):
                batch = matrix[i:i+32]
                norms = np.linalg.norm(batch, axis=1, keepdims=True)
                norms[norms == 0] = 1
                batch /= norms
        self._vec_cache_rows, self._vec_cache_np, self._vec_cache_ver = parsed, matrix, ver

    def _similarities(self, conn, query):
        with self._vec_lock:
            self._load_vec_cache(conn, len(query))
            rows, matrix = self._vec_cache_rows, self._vec_cache_np
        if matrix is None:
            return ((row, cosine_similarity(query, vec)) for row, vec in rows)
        import numpy as np
        q = np.asarray(query, dtype=np.float32)
        norm = np.linalg.norm(q)
        if not norm or matrix.shape[1] != q.size:
            return ()
        return zip((row for row, _ in rows), (matrix @ (q / norm)).tolist())

    def _expand_entity_hop(self, conn, seed_items: list[dict], *, allowed_tiers: tuple[str, ...], rrf_k: int, project="", kinds=()) -> list[dict]:
        """实体一跳扩展（Entity-Hop）：沿命中记录的 entity 捞出关联热/温层记录，增强跨会话多跳召回。"""
        seed_entities = [it["entity"] for it in seed_items[:3] if it.get("entity")]
        if not seed_entities:
            return []
        ep = ",".join("?" for _ in seed_entities)
        tp = ",".join("?" for _ in allowed_tiers)
        scope, args = _scope(project, kinds)
        rows = conn.execute(
            f"""
            SELECT id, kind, entity, project, title, content, evidence_quote,
                   source_path, observed_at, last_confirmed_at, status, freshness_score, tier, meta_json
            FROM records
            WHERE entity IN ({ep}) AND tier IN ({tp}) AND valid_to IS NULL AND status = 'active' {scope}
            ORDER BY freshness_score DESC, rowid
            LIMIT 6
            """,
            [*seed_entities, *allowed_tiers, *args],
        ).fetchall()
        extra: list[dict] = []
        for idx_h, r in enumerate(rows, start=1):
            hop_score = round((0.45 / (rrf_k + idx_h)) * float(r["freshness_score"]), 6)
            extra.append({**dict(r), "score": hop_score, "provisional": False, "entity_hop": True})
        return extra

    def _known_entities_hint(self, project="") -> list[str]:
        with closing(self.store.connect_main_ro()) as conn:
            rows = conn.execute(
                "SELECT DISTINCT entity FROM records WHERE valid_to IS NULL AND status='active' AND entity != '' "
                "AND (?='' OR project=?) LIMIT 25", (project or "", project or "")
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
        log_usage: bool = True,
    ) -> list[dict]:
        self._rewrites.set(())
        first_hits = self._recall_single(
            query, top_k=top_k, include_warm=include_warm, project=project, min_vec_sim=min_vec_sim, kinds=kinds
        )
        final_hits = first_hits

        # 按需触发 DeepSearch 改写：仅在首轮命中数低于阈值且 rewriter 可用时执行
        if self.rewriter.available and len(first_hits) < self.store.cfg.rewrite_min_hits:
            sub_queries = self.rewriter.rewrite(query, known_entities=self._known_entities_hint(project))
            if sub_queries:
                self._rewrites.set(tuple(sub_queries))
                rrf_k = max(1, int(self.store.cfg.rrf_k))
                # A record can be a neighbor in one pass and a direct hit in another.
                # Repeated neighborhood votes must not raise its direct rank.
                merged: dict[tuple[bool, str], dict] = {}
                rrf_scores: dict[tuple[bool, str], float] = {}

                all_passes = [first_hits] + [
                    self._recall_single(
                        sq, top_k=top_k, include_warm=include_warm, project=project, min_vec_sim=min_vec_sim, kinds=kinds
                    )
                    for sq in sub_queries
                ]
                for pass_items in all_passes:
                    for rank_idx, item in enumerate(pass_items, start=1):
                        key = (bool(item.get("entity_hop")), item["id"])
                        merged.setdefault(key, item)
                        fresh = float(item.get("freshness_score", 1.0))
                        rrf_scores[key] = rrf_scores.get(key, 0.0) + fresh / (rrf_k + rank_idx)

                direct, related = [], []
                for key, score in sorted(rrf_scores.items(), key=itemgetter(1), reverse=True):
                    target = related if key[0] else direct
                    target.append({**merged[key], "score": round(score, 6)})
                final_hits = _fill_context(direct, related, top_k)

        if log_usage:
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

        # Keep the cap on distinct clues. Repeated text otherwise discards later clues.
        unique_q = list(dict.fromkeys(q_tokens))[:16]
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

        with closing(self.store.connect_main_ro()) as conn:
            conn.execute("BEGIN")
            # 1) 第 1 路：FTS5 BM25 词法召回
            sql = f"""
                SELECT r.id, r.kind, r.entity, r.project, r.title, r.content, r.tokens,
                       r.evidence_quote, r.source_path, r.observed_at, r.last_confirmed_at,
                       r.status, r.freshness_score, r.tier, r.meta_json, bm25(records_fts) AS bm25_rank
                FROM records_fts f
                JOIN records r ON r.id = f.id
                WHERE records_fts MATCH ? AND r.tier IN ({placeholders}) AND r.valid_to IS NULL AND r.status='active'
            """
            scope, args = _scope(proj_filter, kind_filter, "r.")
            sql += scope + " ORDER BY bm25_rank ASC LIMIT ?"
            params = [fts_query, *allowed_tiers, *args, top_k * 3]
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

            # A title can be absent from the original FTS tokens, especially after v1 import.
            phrase = query.strip()
            # Avoid promoting generic single-word topics over better contextual hits.
            prefix = len(phrase) >= 5
            if len(phrase) >= 4:
                escaped = _escape_like(phrase)
                title_clause = "r.title LIKE ? ESCAPE '!'" if prefix else "r.title = ? COLLATE NOCASE"
                title_param = escaped + "%" if prefix else phrase
                direct = conn.execute(f"""
                    SELECT r.id,r.kind,r.entity,r.project,r.title,r.content,r.evidence_quote,
                           r.source_path,r.observed_at,r.last_confirmed_at,r.status,
                           r.freshness_score,r.tier,r.meta_json
                    FROM records r WHERE {title_clause} AND r.valid_to IS NULL AND r.status='active' AND r.tier IN ({placeholders}) {scope}
                    ORDER BY (r.title=? COLLATE NOCASE) DESC, r.freshness_score DESC, r.rowid LIMIT ?
                """, [title_param, *allowed_tiers, *args, phrase, top_k*3])
                english_term = bool(fts_ranks and phrase.isalnum() and phrase.isascii())
                for row in direct:
                    rid = row["id"]
                    exact = row["title"].casefold() == phrase.casefold()
                    if not exact and english_term:
                        following = row["title"][len(phrase):len(phrase)+1]
                        if not (following.isascii() and following.isalnum()):
                            continue
                    item = candidates.setdefault(rid, dict(row, lex_score=0., vec_score=0., provisional=False))
                    item["_title_weight"] = 1.0 if exact else 0.55
                    fts_ranks.setdefault(rid, len(fts_ranks)+1)

            # 2) 第 2 路（可选）：本地 CPU 向量语义召回（修订号缓存 + NumPy 矩阵点乘）
            if self.embedder.available:
                q_vec = self.embedder.embed_one(query, is_query=True)
                if q_vec:
                    eff_min = float(self.store.cfg.vector_min_sim) if min_vec_sim == 0.58 else float(min_vec_sim)
                    fb_min = float(self.store.cfg.vector_fallback_sim)
                    scores = ((sim, row["id"]) for row, sim in self._similarities(conn, q_vec)
                              if sim >= fb_min and row["tier"] in allowed_tiers
                              and (not proj_filter or row["project"] == proj_filter)
                              and (not kind_filter or row["kind"].lower() in kind_filter))
                    scores = nlargest(max(2, top_k * 3), scores, key=itemgetter(0))
                    ranked = {rid: sim for sim, rid in scores[:top_k * 3] if sim >= eff_min}
                    if not ranked and scores and proj_filter:
                        best, rid = scores[0]
                        if best - (scores[1][0] if len(scores) > 1 else 0) >= 0.05:
                            ranked[rid] = best
                    if ranked:
                        marks = ",".join("?" for _ in ranked)
                        scope, args = _scope(proj_filter, kind_filter)
                        rows = conn.execute(f"""
                            SELECT id, kind, entity, project, title, content, evidence_quote, source_path,
                                   observed_at, last_confirmed_at, status, freshness_score, tier, meta_json
                            FROM records WHERE id IN ({marks}) AND valid_to IS NULL AND status='active'
                                AND tier IN ({placeholders}) {scope}
                        """, [*ranked, *allowed_tiers, *args])
                        current = {r["id"]: dict(r) for r in rows}
                        for rid, sim in ranked.items():
                            if rid in current:
                                vec_ranks[rid] = len(vec_ranks) + 1
                                candidates.setdefault(rid, dict(current[rid], lex_score=0., provisional=False))["vec_score"] = sim

            results = self._rank(candidates, fts_ranks, vec_ranks, ascii_terms, query, err_intent, rrf_k)
            use_rrf = bool(vec_ranks)

            if self.store.cfg.include_provisional:
                self._append_provisional(results, q_tokens, proj_filter, kind_filter, query, err_intent,
                                         use_rrf, rrf_k, top_k)

            results.sort(key=itemgetter("score"), reverse=True)
            if not results or len(results) >= top_k:
                return results[:top_k]
            related = self._expand_entity_hop(conn, results, allowed_tiers=allowed_tiers,
                                              rrf_k=rrf_k, project=proj_filter, kinds=kind_filter)
            return _fill_context(results, related, top_k)

    @staticmethod
    def _rank(candidates, fts_ranks, vec_ranks, ascii_terms, query, err_intent, rrf_k):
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
            if weight := item.pop("_title_weight", 0):
                final_score += weight * fresh * (2.6 / rrf_k if use_rrf else 1.0)
            if item.get("kind") == "lesson" and (err_intent or sig_hits > 0):
                final_score *= 1.35
            rec_out = {**item, "score": round(final_score, 6), "signature_hits": sig_hits}
            if item.get("kind") == "lesson":
                parsed_lesson = parse_lesson_meta(item.get("meta_json"))
                if parsed_lesson:
                    rec_out["lesson"] = parsed_lesson
            results.append(rec_out)
        return results

    def _append_provisional(self, results, q_tokens, proj_filter, kind_filter, query, err_intent, use_rrf, rrf_k, limit):
        q_set = set(q_tokens)

        def matches(rows):
            for p in rows:
                p_set = set(p["tokens"].split())
                overlap = len(q_set & p_set) / max(1, len(q_set))
                p_meta = p["meta_json"] if "meta_json" in p.keys() else ""
                sig_hits = match_error_signatures(query, p_meta) if p["kind"] == "lesson" else 0
                if overlap >= 0.25 or sig_hits > 0:
                    prov_score = (1.0 / (rrf_k + 2) * 0.85) if use_rrf else ((overlap + 0.25 * sig_hits) * 0.85)
                    if p["kind"] == "lesson" and (err_intent or sig_hits > 0):
                        prov_score *= 1.35
                    yield round(prov_score, 6), p, p_meta, sig_hits

        with closing(self.store.connect_staging_ro()) as sconn:
            psql = "SELECT * FROM proposals WHERE route_tier = 'T1_PROVISIONAL' AND (expires_at IS NULL OR expires_at > ?)"
            scope, args = _scope(proj_filter, kind_filter)
            psql += scope
            pparams = [datetime.now(timezone.utc).isoformat(), *args]
            best = nlargest(limit, matches(sconn.execute(psql, pparams)), key=itemgetter(0))
        for score, p, p_meta, sig_hits in best:
            prov_item = {
                "id": p["id"], "kind": p["kind"], "entity": p["entity"],
                "project": p["project"] or "", "title": p["content"][:32],
                "content": p["content"], "evidence_quote": p["evidence_quote"],
                "source_path": "session://" + p["session_id"] if p["session_id"].startswith(("cc_", "codex_")) else "",
                "observed_at": p["created_at"][:10],
                "status": "provisional", "freshness_score": 0.85,
                "tier": "hot", "score": score, "provisional": True,
                "meta_json": p_meta, "signature_hits": sig_hits,
            }
            if p["kind"] == "lesson":
                parsed_lesson = parse_lesson_meta(p_meta)
                if parsed_lesson:
                    prov_item["lesson"] = parsed_lesson
            results.append(prov_item)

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
        scope, args = _scope(proj_filter, ())
        with closing(self.store.connect_main_ro()) as conn:
            conn.execute("BEGIN")
            # Unlinked aliases can identify a visible person. A foreign or retired link cannot bridge scopes.
            paths = conn.execute(f"""
                WITH RECURSIVE visible(id) AS (
                    SELECT DISTINCT entity_id FROM record_entities JOIN records ON record_id=records.id
                    WHERE valid_to IS NULL AND status='active' {scope}
                ), eligible(id) AS (
                    SELECT id FROM visible UNION
                    SELECT id FROM entities e WHERE NOT EXISTS
                        (SELECT 1 FROM record_entities WHERE entity_id=e.id)
                ), edges(src,dst) AS (
                    SELECT from_id,to_id FROM aliases UNION ALL SELECT to_id,from_id FROM aliases
                ), walk(seed,id,depth,exact) AS (
                    SELECT id,id,0,label=? FROM entities WHERE type='person' AND id IN eligible
                        AND label LIKE ? ESCAPE '!'
                    UNION
                    SELECT seed,dst,depth+1,exact FROM walk JOIN edges ON src=walk.id
                    WHERE depth<2 AND dst IN eligible
                ), hits AS (SELECT DISTINCT seed,exact FROM walk WHERE id IN visible)
                SELECT seed,id FROM walk WHERE seed IN
                    (SELECT seed FROM hits WHERE exact=(SELECT max(exact) FROM hits))
            """, (*args, name, "%" + _escape_like(name) + "%")).fetchall()
            seeds = {row[0] for row in paths}
            expanded = {row[1] for row in paths}

            def linked(ids, count):
                if not ids or count <= 0:
                    return []
                marks = ",".join("?" for _ in ids)
                return [dict(r) for r in conn.execute(f"""
                    SELECT {_GRAPH_FIELDS} FROM records WHERE valid_to IS NULL AND status='active' {scope}
                    AND id IN (SELECT record_id FROM record_entities WHERE entity_id IN ({marks}))
                    ORDER BY observed_at DESC, rowid LIMIT ?
                """, (*args, *ids, count))]

            def neighbors(rows):
                if not rows:
                    return set()
                marks = ",".join("?" for _ in rows)
                return {r[0] for r in conn.execute(
                    f"SELECT DISTINCT entity_id FROM record_entities WHERE record_id IN ({marks})",
                    [r["id"] for r in rows])}

            def entities_for(keys):
                if not keys:
                    return []
                marks = ",".join("?" for _ in keys)
                return [dict(r) for r in conn.execute(
                    f"SELECT id,label,type FROM entities WHERE id IN ({marks}) ORDER BY id", tuple(keys))]

            records = linked(expanded, limit) or _literal_rows(conn, name, proj_filter, limit, _GRAPH_FIELDS)
            ids = set(expanded)
            if hops >= 1:
                ids.update(neighbors(records))
            if hops >= 2 and len(records) < limit:
                # Only people can form the second hop. Shared generic tags are not relationships.
                people = {r["id"] for r in entities_for(ids - expanded) if r["type"] == "person"}
                seen = {r["id"] for r in records}
                extra = [r for r in linked(people, limit) if r["id"] not in seen][:limit-len(records)]
                records.extend(extra)
                ids.update(neighbors(extra))
            entities = entities_for(ids)
        return {"person": name, "seed_ids": sorted(seeds), "entities": entities, "records": records}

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

        if search_mode == "literal":
            with closing(self.store.connect_main_ro()) as conn:
                rows = _literal_rows(conn, q, proj_filter, limit,
                                     "id,kind,project,title,content,evidence_quote,source_path,"
                                     "evidence_start,evidence_end,observed_at,status")
        else:
            rows = self._recall_single(q, project=proj_filter, top_k=limit, include_warm=True)

        for row in rows:
            row["source_verified"] = None
        verify_local(rows, self.store.cfg, stored_paths=True)
        return {"query": q, "search_mode": search_mode, "count": len(rows), "matches": rows}

    def _log_usage(self, items: list[dict], *, agent_id: str, session_id: str) -> None:
        if not items or self.store.readonly:
            return
        now = datetime.now(timezone.utc).isoformat()
        self.store.record_usage([(now, session_id, agent_id, it["id"], "recalled", rank, it["score"])
                                 for rank, it in enumerate(items, 1)])
