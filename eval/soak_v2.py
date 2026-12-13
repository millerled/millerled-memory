"""Run a bounded, network-free v2 soak against fresh temporary fixture databases."""
import argparse
from collections import defaultdict
from dataclasses import replace
import json
import math
import os
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep

from core.config import MemoryConfig
from core.maintainer import Maintainer
from core.recovery import restore
from core.retrieval import Retriever
from core.store import MemoryStore
from core.write_gate import WriteGate
from sync_vps_memory import daily_snapshot


class Samples:
    def __init__(self):
        self.samples = []
        self.count = 0
        self.rng = random.Random(841)

    def add(self, seconds):
        self.count += 1
        if len(self.samples) < 8192:
            self.samples.append(seconds)
        elif (index := self.rng.randrange(self.count)) < 8192:
            self.samples[index] = seconds

    def summary(self):
        data = sorted(self.samples)
        answer = {"n": self.count, "sampled": len(data)}
        if data:
            for name, pct in (("p50", .50), ("p95", .95), ("p99", .99)):
                answer[name + "_ms"] = round(data[math.ceil(len(data) * pct) - 1] * 1000, 3)
        return answer


def resources():
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w

        class Counters(c.Structure):
            _fields_ = [("size", w.DWORD), ("faults", w.DWORD)] + [
                (key, c.c_size_t) for key in
                ("peak_ws", "ws", "peak_paged", "paged", "peak_nonpaged", "nonpaged",
                 "page_file", "peak_page_file", "private")
            ]

        kernel = c.WinDLL("kernel32", use_last_error=True)
        process = kernel.GetCurrentProcess
        process.restype = w.HANDLE
        handle_count = kernel.GetProcessHandleCount
        handle_count.argtypes = [w.HANDLE, c.POINTER(w.DWORD)]
        memory = c.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
        memory.argtypes = [w.HANDLE, c.POINTER(Counters), w.DWORD]
        item, count = Counters(), w.DWORD()
        item.size = c.sizeof(item)
        handle = process()
        out = {}
        if handle_count(handle, c.byref(count)):
            out["process_handles"] = count.value
        if memory(handle, c.byref(item), item.size):
            out["private_bytes"] = item.private
        return out
    proc = Path("/proc/self")
    if proc.is_dir():
        out = {"process_fds": len(list((proc / "fd").iterdir()))}
        for line in (proc / "status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                out["rss_bytes"] = int(line.split()[1]) * 1024
                break
        return out
    return {}


def run(root, *, seconds, read_rate, write_every, maintain_every):
    data = root / "db"
    cfg = MemoryConfig(data, *(data / (x + ".sqlite") for x in
                               ("main", "staging", "usage", "sessions")), root / "views")
    # Never load a user's config or attach to any pre-existing directory.
    cfg = replace(cfg, vector_enabled=False, rewrite_enabled=False,
                  judge_enabled=False, include_provisional=False)
    store = MemoryStore(cfg)
    gate, reader, maint = WriteGate(store), Retriever(store), Maintainer(store)
    timings = defaultdict(Samples)

    def timed(label, fn, *args, **kwargs):
        start = perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            timings[label].add(perf_counter() - start)

    def propose(project, slot, fact, seq):
        result = gate.propose(kind="workflow", content=fact, entity=project, project=project,
                              source_agent="fixture_writer", session_id=f"write-{seq}",
                              slot_key=slot, explicit_user_intent=True)
        if not result["accepted"]:
            raise RuntimeError(f"Fixture write rejected: {result.get('reason')}")
        return result

    corpus = [(f"sample-{i%4}", f"fixturetag{i:03d}", f"fixturetag{i:03d} requires review window {i+12}")
              for i in range(40)]
    for i, (project, term, fact) in enumerate(corpus):
        propose(project, f"proj.slot_{i:03d}", fact, i)
    seeded = maint.run(force=True)
    if seeded.dry_run or seeded.promoted_count != len(corpus):
        raise RuntimeError("Synthetic seed did not promote every fixture item")

    def measured_resources():
        out = resources()
        out["database_bytes"] = sum(p.stat().st_size for p in data.glob("*.sqlite*"))
        return out

    initial = measured_resources()
    high_water = initial.copy()
    reads, writes, maintains, pending = 0, 0, 0, 0
    latest = {}
    slot_count = math.ceil(maintain_every / write_every) + 1

    def drain(expected):
        receipt = timed("maintenance", maint.run)
        if receipt.dry_run or receipt.promoted_count != expected:
            raise RuntimeError("Synthetic batch not promoted; use fewer writes between maintenance runs")

    start = monotonic()
    deadline = start + seconds
    next_read = start
    next_sample = start + 1
    while (now := monotonic()) < deadline:
        if now < next_read:
            sleep(min(next_read - now, deadline - now))
            continue
        project, term, fact = corpus[reads % len(corpus)]
        results = timed("recall", reader.recall, term, project=project,
                        session_id=f"read-{reads}", agent_id="fixture_reader", top_k=8)
        if not results or results[0]["content"] != fact or any(r["project"] != project for r in results):
            raise RuntimeError("Fixture recall returned an incorrect first record or project")
        reads += 1
        if reads % write_every == 0:
            writes += 1
            idx = writes % slot_count
            term = f"fixturechange{idx:04d}"
            fact = f"{term} revision {writes}"
            timed("write", propose, "rotating", f"proj.rotating_{idx:04d}", fact, reads + len(corpus))
            latest[term] = fact
            pending += 1
        if reads % maintain_every == 0:
            drain(pending)
            pending = 0
            maintains += 1
        now = monotonic()
        next_read = max(next_read + 1 / read_rate, now)
        if now >= next_sample:
            next_sample = now + 1
            for key, val in measured_resources().items():
                high_water[key] = max(val, high_water.get(key, val))
    elapsed = monotonic() - start
    if pending:
        drain(pending)
        maintains += 1
    after = measured_resources()
    for key, val in after.items():
        high_water[key] = max(val, high_water.get(key, val))
    snap = timed("snapshot", daily_snapshot, cfg)
    recovered = root / "recovered"
    integrity = timed("restore", restore, snap, recovered)
    base = recovered / "data"
    recovered_cfg = MemoryConfig(base, *(base / (x + ".sqlite") for x in
                                         ("main", "staging", "usage", "sessions")), recovered / "views")
    restored_reader = Retriever(MemoryStore(recovered_cfg, readonly=True))
    for project, term, fact in corpus:
        hits = restored_reader.recall(term, project=project, session_id="restore-check", agent_id="fixture_reader")
        if not hits or hits[0]["content"] != fact:
            raise RuntimeError("Restored fixture differs from the input")
    for term, fact in latest.items():
        hits = restored_reader.recall(term, project="rotating", session_id="restore-check",
                                      agent_id="fixture_reader")
        matching = [r["content"] for r in hits if r["content"].startswith(term + " ")]
        if matching != [fact]:
            raise RuntimeError("Restored fixture did not retain just the final revision per slot")
    return {"fixture": "v2-synthetic-no-network", "elapsed_seconds": round(elapsed, 3),
            "reads": reads, "writes": writes, "maintenance_runs": maintains,
            "resources": {"initial": initial, "sampled_max": high_water, "before_snapshot": after},
            "latency": {name: entry.summary() for name, entry in timings.items()},
            "restored_records": integrity["active"], "restore_parity": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--reads-per-second", type=float, default=12)
    parser.add_argument("--write-every", type=int, default=40, metavar="READS")
    parser.add_argument("--maintain-every", type=int, default=240, metavar="READS")
    args = parser.parse_args()
    if not (0 < args.seconds <= 259200 and 0 < args.reads_per_second <= 500
            and args.write_every > 0 and args.maintain_every > 0):
        parser.error("Use 0 < seconds <= 259200, 0 < reads-per-second <= 500 and positive intervals")
    with TemporaryDirectory(prefix="millerled-soak-") as folder:
        result = run(Path(folder), seconds=args.seconds, read_rate=args.reads_per_second,
                     write_every=args.write_every, maintain_every=args.maintain_every)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
