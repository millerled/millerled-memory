from __future__ import annotations
import argparse
import json
import sqlite3
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from core.config import MemoryConfig
from core.retrieval import Retriever, tokenize_bilingual
from core.store import MemoryStore


def _make_store(root: Path) -> MemoryStore:
    cfg = MemoryConfig(
        data_dir=root / "data",
        main_db=root / "data/main.sqlite",
        staging_db=root / "data/staging.sqlite",
        usage_db=root / "data/usage.sqlite",
        sessions_db=root / "data/sessions.sqlite",
        export_dir=root / "views",
        include_provisional=False,
    )
    return MemoryStore(cfg)


def _bulk_insert(store: MemoryStore, docs: list[tuple[str, str, str]]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(store.cfg.main_db) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        rows_r, rows_f = [], []
        for doc_id, ent, content in docs:
            toks = tokenize_bilingual(content)
            rows_r.append((doc_id, "event", ent, content, toks, "", "bench", "active", 0, now, None, None, now, None, 1.0, "hot", None))
            rows_f.append((doc_id, toks))
        conn.executemany(
            """
            INSERT OR REPLACE INTO records
            (id, kind, entity, content, tokens, evidence_quote, source_agent,
             status, pinned, valid_from, valid_to, superseded_by, created_at,
             last_confirmed_at, freshness_score, tier, embedding)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows_r,
        )
        conn.executemany("INSERT INTO records_fts (id, tokens) VALUES (?,?)", rows_f)


def eval_locomo(json_path: Path, top_k: int = 10) -> dict:
    samples = json.loads(json_path.read_text(encoding="utf-8"))
    cat_names = {"1": "1-Multi-Hop", "2": "2-Temporal", "3": "3-Open-Domain", "4": "4-Single-Hop", "5": "5-Adversarial"}
    by_cat = defaultdict(lambda: {"n": 0, "r1": 0, "r5": 0, "r10": 0, "mrr": 0.0})
    latencies: list[float] = []

    for sample in samples:
        with tempfile.TemporaryDirectory() as td:
            store = _make_store(Path(td))
            conv = sample.get("conversation", {})
            docs: list[tuple[str, str, str]] = []
            for key, turns in conv.items():
                if not key.startswith("session_") or key.endswith("_date_time") or not isinstance(turns, list):
                    continue
                dt = conv.get(f"{key}_date_time", "")
                for turn in turns:
                    dia_id = str(turn.get("dia_id", "")).strip()
                    text = f"[{dt}] {turn.get('speaker', '')}: {turn.get('text', '')}".strip()
                    if dia_id and text:
                        docs.append((dia_id, key, text))
            _bulk_insert(store, docs)
            retriever = Retriever(store)

            for idx, qa in enumerate(sample.get("qa", [])):
                evidences = {p.strip() for e in qa.get("evidence", []) if isinstance(e, str) for p in e.split(";") if p.strip()}
                if not evidences:
                    continue
                cat = cat_names.get(str(qa.get("category", "unknown")), str(qa.get("category", "unknown")))
                t0 = time.perf_counter()
                hits = retriever.recall(qa["question"], agent_id="locomo", session_id=f"{sample.get('sample_id')}_{idx}", top_k=top_k)
                latencies.append((time.perf_counter() - t0) * 1000.0)
                rank = next((i + 1 for i, h in enumerate(hits) if h["id"] in evidences), None)
                s = by_cat[cat]
                s["n"] += 1
                if rank is not None:
                    if rank <= 1: s["r1"] += 1
                    if rank <= 5: s["r5"] += 1
                    if rank <= 10: s["r10"] += 1
                    s["mrr"] += 1.0 / rank

    return _summarize("LoCoMo (locomo10.json)", by_cat, latencies)


def eval_longmemeval(json_path: Path, top_k: int = 10, limit: int = 0) -> dict:
    items = json.loads(json_path.read_text(encoding="utf-8"))
    if limit > 0:
        items = items[:limit]
    by_cat = defaultdict(lambda: {"n": 0, "r1": 0, "r5": 0, "r10": 0, "mrr": 0.0})
    latencies: list[float] = []

    for idx, item in enumerate(items):
        ans_ids = set(item.get("answer_session_ids", []))
        if not ans_ids:
            continue
        with tempfile.TemporaryDirectory() as td:
            store = _make_store(Path(td))
            docs: list[tuple[str, str, str]] = []
            dates = item.get("haystack_dates", [])
            for s_i, (sid, sess) in enumerate(zip(item.get("haystack_session_ids", []), item.get("haystack_sessions", []))):
                dstr = dates[s_i] if s_i < len(dates) else ""
                merged = f"[{dstr}]\n" + "\n".join(f"{m.get('role', '')}: {m.get('content', '')}" for m in sess)
                docs.append((str(sid), "session", merged))
            _bulk_insert(store, docs)
            retriever = Retriever(store)

            t0 = time.perf_counter()
            hits = retriever.recall(item["question"], agent_id="longmemeval", session_id=f"lme_{idx}", top_k=top_k)
            latencies.append((time.perf_counter() - t0) * 1000.0)
            rank = next((i + 1 for i, h in enumerate(hits) if h["id"] in ans_ids), None)
            cat = str(item.get("question_type", "unknown"))
            s = by_cat[cat]
            s["n"] += 1
            if rank is not None:
                if rank <= 1: s["r1"] += 1
                if rank <= 5: s["r5"] += 1
                if rank <= 10: s["r10"] += 1
                s["mrr"] += 1.0 / rank

    return _summarize("LongMemEval-S", by_cat, latencies)


def _summarize(name: str, by_cat: dict, latencies: list[float]) -> dict:
    total = {"n": 0, "r1": 0, "r5": 0, "r10": 0, "mrr": 0.0}
    breakdown = {}
    for cat, s in sorted(by_cat.items()):
        n = max(1, s["n"])
        breakdown[cat] = {"count": s["n"], "R@1": round(s["r1"]/n, 4), "R@5": round(s["r5"]/n, 4), "R@10": round(s["r10"]/n, 4), "MRR": round(s["mrr"]/n, 4)}
        for k in ("n", "r1", "r5", "r10", "mrr"):
            total[k] += s[k]
    tn = max(1, total["n"])
    latencies.sort()
    p50 = round(latencies[len(latencies) // 2], 2) if latencies else 0.0
    p95 = round(latencies[int(len(latencies) * 0.95)], 2) if latencies else 0.0
    return {
        "benchmark": name,
        "total_questions": total["n"],
        "overall": {"R@1": round(total["r1"]/tn, 4), "R@5": round(total["r5"]/tn, 4), "R@10": round(total["r10"]/tn, 4), "MRR": round(total["mrr"]/tn, 4)},
        "latency_ms": {"p50": p50, "p95": p95},
        "by_category": breakdown,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("suite", choices=["locomo", "longmemeval"])
    p.add_argument("data_path", type=Path)
    p.add_argument("--limit", type=int, default=0)
    args = p.parse_args()
    res = eval_locomo(args.data_path) if args.suite == "locomo" else eval_longmemeval(args.data_path, limit=args.limit)
    print(json.dumps(res, ensure_ascii=False, indent=2))
