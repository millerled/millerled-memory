"""Synthetic v2 regression replay; run from the checkout with python -m eval.bench_v2_sessions."""
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import gc
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.config import MemoryConfig
from core.maintainer import Maintainer
from core.retrieval import Retriever
from core.store import MemoryStore
from core.write_gate import WriteGate


class Clock(datetime):
    day = 0

    @classmethod
    def now(cls, tz=None):
        instant = datetime(2025, 1, 1, 10, tzinfo=timezone.utc) + timedelta(days=cls.day)
        return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)


def replay(cfg):
    counts = Counter()
    projects = [f"team{i}" for i in range(8)]
    for day in (0, 105, 210, 315, 420):
        Clock.day = day
        store = MemoryStore(cfg)
        gate = WriteGate(store)
        expected = {}
        for i, project in enumerate(projects):
            # Distinct slots in different sessions; one changes, one should age into warm.
            backup = f"归档到 bucket{i}，夜间备份保留{3+i+day//105}天"
            release = f"周{i%5+1}下午是固定发布窗口"
            expected[project] = (backup, release)
            for slot, text in (("retention", backup), ("schedule", release)):
                if day and slot == "schedule":
                    continue
                result = gate.propose(kind="workflow", content=text, entity="service", project=project,
                                      slot_key=f"proj.{slot}", explicit_user_intent=True,
                                      source_agent="writer", session_id=f"cc_{project}_{day}_{slot}")
                if not result["accepted"]:
                    raise RuntimeError("Synthetic proposal rejected")
        receipt = Maintainer(store).run()
        if receipt.dry_run or receipt.promoted_count != len(projects) * (1 if day else 2):
            raise RuntimeError("Incomplete synthetic batch")

        # Reopen after promotion. Answers are authored facts, not titles picked from search results.
        reader = Retriever(MemoryStore(cfg))
        for i, (project, (backup, release)) in enumerate(expected.items()):
            for query, answer in (("备份保留多久", backup), ("发布窗口是什么时候", release),
                                  (f"bucket{i} 存几天", backup), ("请问消防演练地点", None)):
                rows = reader.recall(query, project=project, agent_id="reader",
                                     session_id=f"codex_{project}_{day}", top_k=8, include_warm=True)
                contents = [r["content"] for r in rows]
                counts["foreign"] += sum(r["project"] != project for r in rows)
                counts["superseded"] += sum(c not in (backup, release) for c in contents)
                counts["duplicates"] += len(rows) - len({r["id"] for r in rows})
                if answer:
                    counts["positive"] += 1
                    counts["top1"] += int(contents[:1] == [answer])
                    counts["top8"] += int(answer in contents)
                    counts["both_slots"] += int(backup in contents and release in contents)
                else:
                    counts["negative"] += 1
                    counts["false_hits"] += int(bool(rows))
            if day == 420:
                # The unchanged workflow is now warm; hot-only must exclude it even as context.
                hot = reader.recall("备份保留多久", project=project, agent_id="reader",
                                    session_id=f"hot_{project}", include_warm=False)
                counts["hot_only"] += 1
                counts["hot_correct"] += int([r["content"] for r in hot] == [backup])
    return dict(counts)


def main():
    with TemporaryDirectory() as folder, ExitStack() as stack:
        root = Path(folder)
        cfg = MemoryConfig(root, root / "main.sqlite", root / "staging.sqlite", root / "usage.sqlite",
                           root / "sessions.sqlite", root / "views")
        for module in ("write_gate", "maintainer", "retrieval"):
            stack.enter_context(patch(f"core.{module}.datetime", Clock))
        print(json.dumps(replay(cfg), sort_keys=True))
        gc.collect()  # Older checkouts can hold SQLite handles until GC on Windows.


if __name__ == "__main__":
    main()
