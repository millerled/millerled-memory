"""Offline replay of labeled session decisions. Prints aggregate counts only."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import gc
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch


GROUPS = frozenset(("carryover", "revision", "ambiguous", "wrong_scope", "unanswered"))
KINDS = frozenset(("rule", "constraint", "handoff", "decision", "workflow", "preference",
                   "event", "relation", "status", "lesson"))
COUNTS = ("cases", "positives", "available", "top1", "topk", "negatives",
          "false_hits", "obsolete_cases", "obsolete_top1", "obsolete_topk", "foreign", "duplicates")


def _at(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("UTC offset required")
    return dt.astimezone(timezone.utc)


def read_jsonl(path):
    with path.open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError()
                    row["at"] = _at(row["at"])
                except (ValueError, KeyError, TypeError):
                    raise ValueError(f"Invalid JSONL object or timestamp at row {number}") from None
                yield row


def _nonempty(row, names):
    return all(isinstance(row.get(k), str) and row[k].strip() for k in names)


def _label_ids(row, name):
    values = row.get(name, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
        raise ValueError()
    if len(set(values)) != len(values):
        raise ValueError()
    return set(values)


def validate(events, cases):
    by_id = {}
    if not events or not cases:
        raise ValueError("Require at least one source event and one case")
    for i, event in enumerate(events, 1):
        if not _nonempty(event, ("id", "project", "session", "kind", "slot", "content")) or event["id"] in by_id:
            raise ValueError(f"Invalid or duplicate event at row {i}")
        if event["kind"] not in KINDS or ("entity" in event and not isinstance(event["entity"], str)):
            raise ValueError(f"Invalid kind or entity at source row {i}")
        by_id[event["id"]] = event
    source_sessions = {e["session"] for e in events}
    used_cases = set()
    for i, case in enumerate(cases, 1):
        try:
            if not _nonempty(case, ("query", "project", "session", "group")) or case["group"] not in GROUPS:
                raise ValueError()
            if len(case["query"]) > 2000 or type(case.get("include_warm", True)) is not bool:
                raise ValueError()
            key = (case["at"], case["session"], case["project"], case["query"])
            if key in used_cases or case["session"] in source_sessions:
                raise ValueError()
            used_cases.add(key)
            if "expected" not in case:
                raise ValueError()
            expected = _label_ids(case, "expected")
            obsolete = _label_ids(case, "obsolete")
            if expected & obsolete:
                raise ValueError()
            for key in expected | obsolete:
                event = by_id.get(key)
                if not event or event["project"] != case["project"] or event["at"] >= case["at"]:
                    raise ValueError()
        except ValueError:
            raise ValueError(f"Invalid, non-prior, or same-session label at case row {i}") from None


def replay(events, cases, scratch, top_k, embedder=None):
    # Imported here so the same evaluator can exercise an archived checkout.
    from core.config import MemoryConfig
    from core.maintainer import Maintainer
    from core.retrieval import Retriever
    from core.store import MemoryStore
    from core.write_gate import WriteGate

    class Clock(datetime):
        instant = None

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    validate(events, cases)
    source_events = len(events)
    events = iter(sorted(events, key=lambda r: r["at"]))
    incoming = next(events, None)
    groups = {}
    totals = Counter(dict.fromkeys(COUNTS, 0))
    frozen = None
    with TemporaryDirectory(dir=scratch, prefix="memory-replay-") as folder, ExitStack() as stack:
        home = Path(folder)
        cfg = MemoryConfig(home, home / "main.sqlite", home / "staging.sqlite", home / "usage.sqlite",
                           home / "sessions.sqlite", home / "views")
        for module in ("write_gate", "maintainer", "retrieval"):
            stack.enter_context(patch(f"core.{module}.datetime", Clock))
        store = MemoryStore(cfg)
        gate, maintain = WriteGate(store), Maintainer(store, embedder)
        reader = Retriever(MemoryStore(cfg, readonly=True), embedder)
        promoted = {}
        proposals = {}
        try:
            for case in sorted(cases, key=lambda r: r["at"]):
                while incoming and incoming["at"] < case["at"]:
                    Clock.instant = incoming["at"]
                    res = gate.propose(kind=incoming["kind"], project=incoming["project"],
                                       slot_key=incoming["slot"], entity=incoming.get("entity", ""),
                                       content=incoming["content"], evidence_quote=incoming["content"],
                                       source_agent="replay", session_id=incoming["session"],
                                       explicit_user_intent=True)
                    if res.get("accepted"):
                        # The write gate may merge overlapping reports before promotion.
                        proposals.setdefault(res["id"], set()).add(incoming["id"])
                    incoming = next(events, None)
                    if incoming is None or incoming["at"] != Clock.instant:
                        maintain.run(force=True)

                Clock.instant = case["at"]
                if frozen != Clock.instant:
                    maintain.run(force=True)
                    with closing(store.connect_main_ro()) as db:
                        promoted.update((rid, proposals[pid]) for pid, rid in db.execute(
                            "SELECT proposal_id,record_id FROM promotions") if pid in proposals)
                        visible = {rid: tier for rid, tier in db.execute(
                            "SELECT id,tier FROM records WHERE valid_to IS NULL AND status='active'")
                            if rid in promoted}
                    frozen = Clock.instant
                warm = case.get("include_warm", True)
                rows = reader._recall_single(case["query"], project=case["project"], include_warm=warm, top_k=top_k)
                sources = [promoted.get(r["id"], proposals.get(r["id"], ())) for r in rows]
                expected, obsolete = set(case["expected"]), set(case.get("obsolete", []))
                available = ("hot", "warm") if warm else ("hot",)
                m = dict(cases=1, positives=int(bool(expected)), negatives=int(not expected),
                         available=int(any(visible[rid] in available and not expected.isdisjoint(promoted[rid])
                                           for rid in visible)),
                         top1=int(bool(sources) and not expected.isdisjoint(sources[0])),
                         topk=int(any(not expected.isdisjoint(src) for src in sources)),
                         false_hits=int(not expected and bool(rows)), obsolete_cases=int(bool(obsolete)),
                         obsolete_top1=int(bool(sources) and not obsolete.isdisjoint(sources[0])),
                         obsolete_topk=int(any(not obsolete.isdisjoint(src) for src in sources)),
                         foreign=sum(r["project"] != case["project"] for r in rows),
                         duplicates=len(rows) - len({r["id"] for r in rows}))
                totals.update(m)
                groups.setdefault(case["group"], Counter()).update(m)
        finally:
            gc.collect()  # Also permits replaying older versions on Windows.
    return {"top_k": top_k, "events": source_events,
            "promoted_events": sum(len(sources) for sources in promoted.values()), "totals": dict(totals),
            "groups": {name: dict(counts) for name, counts in groups.items()}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True, help="Existing local directory for the isolated replay DBs")
    parser.add_argument("--checkout", type=Path, help="Optional v2 source checkout to compare")
    parser.add_argument("--offline-vector-cache", type=Path,
                        help="Optional existing FastEmbed cache with BAAI/bge-small-zh-v1.5; never download")
    parser.add_argument("--top-k", type=int, default=8, choices=range(1, 21))
    args = parser.parse_args(argv)
    if args.checkout:
        source = args.checkout.resolve()
        if not (source / "core/retrieval.py").is_file():
            parser.error("--checkout is not a v2 source checkout")
        sys.path.insert(0, str(source))
    try:
        events, cases = (list(read_jsonl(path)) for path in (args.events, args.cases))
        validate(events, cases)
    except ValueError as exc:
        parser.error(str(exc))
    except Exception as exc:
        parser.error(f"Cannot read inputs ({type(exc).__name__})")
    try:
        embedder = None
        if args.offline_vector_cache:
            if not args.offline_vector_cache.is_dir():
                parser.error("Offline vector cache does not exist")
            # Never allow model initialization or the benchmark to establish a network connection.
            def no_network(event, _args):
                if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
                    raise RuntimeError("Network disabled for benchmark model")

            sys.addaudithook(no_network)
            from fastembed import TextEmbedding
            from core.embeddings import LocalEmbedder

            model = TextEmbedding(model_name="BAAI/bge-small-zh-v1.5",
                                  cache_dir=str(args.offline_vector_cache.resolve()),
                                  local_files_only=True, threads=1)
            embedder = LocalEmbedder(enabled=True, embed_fn=lambda texts: [v.tolist() for v in model.embed(texts)])
        result = replay(events, cases, args.scratch.resolve(), args.top_k, embedder)
        result["retrieval"] = "lexical+offline_vector" if embedder else "lexical"
        print(json.dumps(result, sort_keys=True))
    except Exception as exc:
        parser.error(f"Replay failed ({type(exc).__name__})")


if __name__ == "__main__":
    main()
