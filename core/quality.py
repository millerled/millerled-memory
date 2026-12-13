"""Read-only monthly quality report. Missing denominators stay unknown."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import json
import sqlite3

METRICS = ("hit", "misleading", "stale", "cross_project", "handoff_success", "repeat_instruction", "obsolete_workflow")


def report(cfg, labels=None):
    months = defaultdict(dict)
    with closing(sqlite3.connect(cfg.usage_db.as_uri() + "?mode=ro", uri=True)) as db:
        for month, signal, n in db.execute(
                "SELECT substr(ts,1,7),signal,count(*) FROM usage_events GROUP BY 1,2"):
            months[month].setdefault("signals", {})[signal] = n
        for month, verdict, n in db.execute(
                "SELECT substr(judged_at,1,7),verdict,count(*) FROM judge_evaluations GROUP BY 1,2"):
            months[month].setdefault("judge", {})[verdict] = n
    counts = defaultdict(Counter)
    if labels:
        with labels.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                month = date.fromisoformat(row["date"]).strftime("%Y-%m")
                months[month].setdefault("samples", 0)
                months[month]["samples"] += 1
                for key in METRICS:
                    value = row.get(key)
                    if value is not None:
                        if type(value) is not bool:
                            raise ValueError(f"{key} must be true, false or null")
                        counts[month, key][value] += 1
    for month, data in months.items():
        data.setdefault("samples", 0)
        data["manual"] = {}
        for key in METRICS:
            c = counts[month, key]
            n = sum(c.values())
            data["manual"][key] = {"n": n, "yes": c[True], "rate": c[True]/n if n else None}
    return dict(sorted(months.items()))

def audit(cfg):
    """Local title lookup and evidence checks. No model calls, signals or raw data in output."""
    from dataclasses import replace
    from .retrieval import Retriever
    from .sources import verify_local
    from .store import MemoryStore

    store = MemoryStore(replace(cfg, vector_enabled=False, rewrite_enabled=False), readonly=True)
    search = Retriever(store)
    with closing(store.connect_main_ro()) as db:
        rows = [dict(r) for r in db.execute("""
            SELECT id, project, title, tier, source_path, evidence_quote FROM records
            WHERE valid_to IS NULL AND status='active' ORDER BY id
        """)]
    verify_local(rows, cfg)
    evidence = Counter({True: 0, False: 0, None: 0})
    evidence.update(r.get("source_verified") for r in rows)
    result = {"active": len(rows), "source": {"verified": evidence[True], "changed": evidence[False],
                                               "unknown": evidence[None]}}
    for name, size in (("title", None), ("prefix", 6)):
        n = first = found = foreign = duplicates = 0
        for row in rows:
            title = (row["title"] or "").strip()
            if row["tier"] not in ("hot", "warm") or not title:
                continue
            hits = search._recall_single(title[:size], project=row["project"], include_warm=True, top_k=8)
            ids = [h["id"] for h in hits]
            n += 1
            first += int(ids[:1] == [row["id"]])
            found += int(row["id"] in ids)
            foreign += sum(1 for h in hits if row["project"] and h["project"] != row["project"])
            duplicates += int(len(ids) != len(set(ids)))
        result[name] = {"n": n, "top1": first, "top8": found, "foreign": foreign, "duplicate_queries": duplicates}
    return result
