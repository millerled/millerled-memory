"""Timing of measured recall and acknowledgement through in-process MCP, using only fake data."""
import argparse
import asyncio
import json
import math
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from core.config import MemoryConfig
from core.quality import report
from memory_mcp_v2 import create_server_v2


async def run(n):
    with TemporaryDirectory(prefix="task-feedback-bench-") as folder:
        root = Path(folder)
        config = root / "memory.yaml"
        config.write_text(json.dumps({"storage": {"data_dir": (root / "data").as_posix(),
                                                   "export_dir": (root / "views").as_posix()}}), encoding="utf-8")
        server = create_server_v2(config, default_agent="local-bench")

        async def call(name, args):
            start = perf_counter()
            result = await server.call_tool(name, args)
            elapsed = (perf_counter() - start) * 1000
            if result.is_error:
                raise RuntimeError(f"{name} failed")
            return result.structured_content, elapsed

        query = "构建产物验收"
        seed, _ = await call("propose_memory", dict(kind="rule", content=query + "须校验散列", project="SYNTHETIC"))
        assert seed["accepted"]
        times = {"legacy_recall_ms": [], "measured_recall_ms": [], "feedback_write_ms": []}
        for i in range(n + 5):
            scope = dict(project="SYNTHETIC", task_id=f"bench-{i}", session_id=f"trial-{i}")
            base = dict(project=scope["project"], session_id=scope["session_id"])
            # Interleave and alternate ordering instead of comparing separately warmed runs.
            inputs = [(scope, "measured_recall_ms"), (base, "legacy_recall_ms")]
            if i % 2:
                inputs.reverse()
            for args, key in inputs:
                recalled, elapsed = await call("recall", dict(query=query, **args))
                assert [r["id"] for r in recalled["items"]] == [seed["id"]]
                if i >= 5:
                    times[key].append(elapsed)
            ack, elapsed = await call("ack_memory", dict(record_ids=[seed["id"]], outcome="helpful",
                evidence_kind="verified_task_result", evidence_ref=f"trial-{i}", **scope))
            assert ack["newly_recorded"] == 1
            if i >= 5:
                times["feedback_write_ms"].append(elapsed)
        outcomes = [month["task_feedback"] for month in report(MemoryConfig.load(config)).values()]
        assert all(sum(outcome[key] for outcome in outcomes) == n + 5 for key in ("known", "exposed"))
        return {name: dict(p50=round(median(values), 3), p95=round(sorted(values)[math.ceil(n * .95) - 1], 3))
                for name, values in times.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.samples <= 10000:
        parser.error("samples must be 1..10000")
    print(json.dumps({"samples": args.samples, **asyncio.run(run(args.samples))}))
