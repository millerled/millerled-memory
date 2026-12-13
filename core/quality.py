"""Read-only monthly quality report. Missing denominators stay unknown."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import json
import sqlite3

from .feedback import OUTCOMES
from .store import LEGACY_JUDGE_USAGE

METRICS = ("hit", "misleading", "stale", "cross_project", "handoff_success", "repeat_instruction", "obsolete_workflow")


def report(cfg, labels=None):
    months = defaultdict(dict)
    with closing(sqlite3.connect(cfg.usage_db.as_uri() + "?mode=ro", uri=True)) as db:
        for month, signal, legacy, n in db.execute(
                f"SELECT substr(ts,1,7),signal,({LEGACY_JUDGE_USAGE}),count(*) FROM usage_events GROUP BY 1,2,3"):
            months[month].setdefault("legacy_judge_signals" if legacy else "signals", {})[signal] = n
        for month, verdict, n in db.execute(
                "SELECT substr(judged_at,1,7),verdict,count(*) FROM judge_evaluations GROUP BY 1,2"):
            months[month].setdefault("judge", {})[verdict] = n
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_feedback'").fetchone():
            feedback_months = defaultdict(Counter)
            sources = defaultdict(Counter)
            delays = Counter()
            for month, outcome, evidence, n, delay in db.execute("""
                SELECT substr(exposed_at,1,7),outcome,evidence_kind,count(*),
                       sum(max(0,(julianday(assessed_at)-julianday(exposed_at))*86400))
                FROM task_feedback GROUP BY 1,2,3
            """):
                feedback_months[month][outcome] += n
                if evidence is not None:
                    sources[month][evidence] += n
                delays[month] += delay or 0.0
            for month, verdict in feedback_months.items():
                values = {name: verdict[name] for name in OUTCOMES}
                rated = sum(values.values())
                known = rated - verdict["unknown"]
                months[month]["task_feedback"] = {
                    "exposed": sum(verdict.values()), "unrated": verdict[None], "rated": rated,
                    "known": known, "outcomes": values,
                    "helpful_over_known": values["helpful"] / known if known else None,
                    "misleading_over_known": values["misleading"] / known if known else None,
                    "evidence_sources": dict(sources[month]),
                    "mean_assessment_delay_seconds": round(delays[month] / rated, 3) if rated else None,
                }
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

def audit(cfg, cases=None):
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
        result[name] = _replay(search, (
            (title[:size], row["project"], {row["id"]})
            for row in rows if row["tier"] in ("hot", "warm") and (title := (row["title"] or "").strip())
        ))
    with closing(store.connect_main_ro()) as db:
        people = db.execute("""
            SELECT DISTINCT e.label,r.project FROM entities e
            JOIN record_entities re ON re.entity_id=e.id JOIN records r ON r.id=re.record_id
            WHERE e.type='person' AND r.valid_to IS NULL AND r.status='active'
        """)
        graph = dict(n=0, missing=0, foreign=0, duplicate_queries=0)
        for name, project in people:
            hits = search.person_graph(name, project=project, hops=2)["records"]
            graph["n"] += 1
            graph["missing"] += int(not hits)
            graph["foreign"] += sum(1 for h in hits if project and h["project"] != project)
            graph["duplicate_queries"] += int(len(hits) != len({h["id"] for h in hits}))
        result["people"] = graph
    if cases:
        with cases.open(encoding="utf-8-sig") as stream:
            result["cases"] = _replay(search, _cases(stream))
    return result


def _cases(stream):
    for number, line in enumerate(stream, 1):
        if not line.strip():
            continue
        item = json.loads(line)
        query, project, ids = item.get("query"), item.get("project", ""), item.get("expected_ids")
        if not (isinstance(query, str) and query.strip() and isinstance(project, str)
                and isinstance(ids, list) and all(isinstance(i, str) and i.strip() for i in ids)):
            raise ValueError(f"Invalid audit case at line {number}")
        yield query.strip(), project.strip(), set(ids)


def _replay(search, cases):
    n = first = found = foreign = duplicates = negatives = false_hits = 0
    for query, project, expected in cases:
        hits = search._recall_single(query, project=project, include_warm=True, top_k=8)
        ids = [h["id"] for h in hits]
        if expected:
            n += 1
            first += int(bool(ids) and ids[0] in expected)
            found += int(not expected.isdisjoint(ids))
        else:
            negatives += 1
            false_hits += int(bool(ids))
        foreign += sum(1 for h in hits if project and h["project"] != project)
        duplicates += int(len(ids) != len(set(ids)))
    result = {"n": n, "top1": first, "top8": found, "foreign": foreign, "duplicate_queries": duplicates}
    if negatives:
        result.update(negatives=negatives, false_hits=false_hits)
    return result
