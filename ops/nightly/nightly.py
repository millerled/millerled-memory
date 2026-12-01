# -*- coding: utf-8 -*-
"""夜间维护链：一步步跑，每步留回执。

原来是一个 .cmd 串 6 条命令，任何一步失败都只是继续跑下一条，最后 exit 0。
于是「跑过了」和「跑成了」分不开——上一次巡检报告说每日入口 8.5 天没成功，
但日志里没有任何东西能指出是哪一步断的。

这个编排器只做三件事：
1. 按顺序跑每一步，记 exit code、耗时、stdout 尾巴；
2. 有步骤失败不中断整条链（后面的步骤可能独立有效），但回执里标红；
3. 落一份 nightly-receipt.json，人能一眼看出今晚哪里断了。

另外带一个调度器体检：hermes 内置 cron 里有几个作业长期 error 却没人发现。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ["LOCALAPPDATA"]) / "hermes"
PY = HOME / "hermes-agent" / "venv" / "Scripts" / "python.exe"
DIR = Path(r"D:\deepseekharness\hermes-memory-review")
APP = Path(r"D:\ai-product\workbench")
LOGS = HOME / "logs"
RECEIPT = LOGS / "nightly-receipt.json"
LOCK = LOGS / "nightly.lock"
ACTIVE_RECEIPT = LOGS / "nightly-progress.json"

sys.path.insert(0, str(HOME / "scripts"))
from memory_io import BusyError, FileLock, atomic_json, read_json

# 收割容量：6 批/轮，最多 8 轮，受 30 分钟预算约束；剩余量低于 20 万字符就不再开新一轮。
# 实测（2026-11-05 11:25）24 批只处理了 0.49M 字符 —— 批大小受会话边界限制，
# 平均约 2 万字符/批，不是标称的 6 万。所以 8 轮 ≈ 0.96M/夜，按实测均值算。
HARVEST_ROUNDS = 8
HARVEST_BATCHES = 6
HARVEST_BUDGET_S = 1800
HARVEST_STOP_CHARS = 200_000

# 子进程一律 UTF-8：计划任务启动时的控制台代码页与手动运行不同，
# 子脚本只要打印一个 ✅ 就会在 GBK 管道上崩掉（patrol、token-stats 都踩过）。
CHILD_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def force_utf8():
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


class Progress:
    def __init__(self):
        previous = read_json(ACTIVE_RECEIPT, {})
        self.receipt = {"status": "running", "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "pid": os.getpid(), "steps": [], "active_step": None}
        if previous.get("status") == "running":
            self.receipt["previous_interrupted"] = {
                key: previous.get(key) for key in ("started", "pid", "active_step")
            }
        self.save()

    def save(self):
        atomic_json(ACTIVE_RECEIPT, self.receipt)

    def run(self, name, argv, **kwargs):
        self.receipt["active_step"] = name
        self.save()
        result = step(name, argv, **kwargs)
        self.receipt["steps"].append(result)
        self.receipt["active_step"] = None
        self.save()
        return result

    def skip(self, prerequisite, *names):
        self.receipt.setdefault("skipped_steps", {}).update(dict.fromkeys(names, prerequisite))
        self.save()


def step(name, argv, timeout=3600, optional=False, cwd=None, statuses=None, env=None):
    t0 = time.time()
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", cwd=cwd, env=CHILD_ENV if env is None else env)
        rc, out, err = p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        rc, out, err = -9, "", f"timeout after {timeout}s"
    except Exception as exc:
        rc, out, err = -1, "", repr(exc)
    tail = (out.strip().splitlines() or [""])[-1] if out.strip() else (err.strip().splitlines() or [""])[-1]
    receipt = {"step": name, "argv": " ".join(str(a) for a in argv), "rc": rc,
            "seconds": round(time.time() - t0, 1), "optional": optional,
            "tail": tail[:300], "stderr_tail": (err.strip().splitlines() or [""])[-1][:300] if err.strip() else ""}
    if statuses and rc == 0:
        value = {}
        try:
            value = json.loads(tail)
            status = value["status"]
        except (ValueError, TypeError, KeyError):
            status = "unrecognized_receipt"
        receipt["result_status"] = status
        if status not in statuses:
            receipt["rc"] = 3
        elif name.startswith("harvest"):
            completed = value.get("completed_batches")
            if type(completed) is int and completed >= 0:
                receipt["completed_batches"] = completed
            if value.get("reason") == "pending_semantic_plan":
                receipt["result_reason"] = "pending_semantic_plan"
    return receipt


def cron_health():
    """读 hermes 内置 cron 的作业状态，把长期 error 的挑出来。"""
    p = HOME / "cron" / "jobs.json"
    if not p.is_file():
        return {"jobs": 0, "failing": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"jobs": 0, "error": repr(exc)}
    jobs = data.get("jobs") if isinstance(data, dict) else data
    jobs = jobs or []
    # 停用的作业会保留停用前最后一次的 last_status，不该继续算「失败」
    failing = [{"name": j.get("name"), "id": j.get("id"),
                "status": j.get("last_status"),
                "error": (j.get("last_error") or "")[:200]}
               for j in jobs if j.get("enabled") and j.get("last_status") == "error"]
    disabled = [j.get("name") for j in jobs if not j.get("enabled")]
    return {"jobs": len(jobs), "enabled": sum(1 for j in jobs if j.get("enabled")),
            "failing": failing, "disabled": disabled}


def harvest_queue_status():
    """Read both eligible source text and the persisted queue from the harvester."""
    p = subprocess.run([PY, HOME / "scripts" / "auto_harvest_memory.py",
                        "--status", "--max-chars", "60000", "--row-limit", "400", "--skip-semantic"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180, env=CHILD_ENV)
    line = (p.stdout or "").strip().splitlines()
    if p.returncode or not line:
        raise ValueError("收割器 --status 失败")
    value = json.loads(line[-1])
    fields = ("pending_chars", "resumable_batches")
    if (not isinstance(value, dict) or value.get("status") != "ok"
            or any(type(value.get(field)) is not int or value[field] < 0 for field in fields)):
        raise ValueError("收割器 --status 缺少有效的积压字符数或待续批次数")
    return {field: value[field] for field in fields}


def main():
    force_utf8()
    LOGS.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(LOCK, timeout=0):
            return run()
    except BusyError:
        print("跳过：另一条夜间链正在运行")
        return 3


def run():
    progress = Progress()
    steps = progress.receipt["steps"]
    harvest_queue = {"status": "unknown"}

    # 1 收割：云端 magpie，脚本自带可达性探测与幂等水位
    # 每轮最多 6 批。有进展的未完成批次继续处理，始终受轮数和时间限制。
    # 本轮已完成时，只有新积压超过阈值才追下一轮。
    harvester = [PY, HOME / "scripts" / "auto_harvest_memory.py", "--max-chars", "60000",
                 "--row-limit", "400", "--skip-semantic", "--max-batches"]
    budget_end = time.monotonic() + HARVEST_BUDGET_S
    for rnd in range(1, HARVEST_ROUNDS + 1):
        name = "harvest" if rnd == 1 else f"harvest-{rnd}"
        cur = progress.run(name, harvester + [str(HARVEST_BATCHES)], optional=True,
                           timeout=max(1, budget_end - time.monotonic()), statuses={"ok", "pending"})
        if cur["rc"] != 0:
            # 提炼模型的单次调用有 180s 超时，偶发超时会把整轮判失败；
            # 进度按批落盘，少批量重跑一次是安全的。
            if time.monotonic() >= budget_end:
                break
            retry = progress.run(name + "-retry", harvester + ["3"], optional=True,
                                 timeout=max(1, budget_end - time.monotonic()), statuses={"ok", "pending"})
            if retry["rc"] != 0:
                break
            cur["recovered_by"] = name + "-retry"
            progress.save()
            cur = retry
        try:
            queue_status = harvest_queue_status()
        except Exception as exc:
            harvest_queue = {"status": "unavailable", "error_type": type(exc).__name__}
            break
        remaining, resumable = queue_status["pending_chars"], queue_status["resumable_batches"]
        pending = bool(remaining or resumable)
        harvest_queue = {"status": "pending" if pending else "drained", "pending_chars": remaining,
                         "resumable_batches": resumable}
        if cur["result_status"] == "pending":
            reason = cur.get("result_reason")
            if reason or not cur.get("completed_batches"):
                harvest_queue.update(status="pending", stop_reason=reason or "no_batch_progress")
                break
        elif not resumable and remaining <= HARVEST_STOP_CHARS:
            break
        if not pending or time.monotonic() >= budget_end:
            break
    # 1b 去语气词：把新记录的正文清成书面句子（幂等，已清的不会再动）
    progress.run("clean-records", [PY, DIR / "clean_records.py", "--apply"], optional=True)
    # 1c 无标点长段交给模型重写（校验不过会自动保留原文）
    progress.run("rewrite-walls", [PY, DIR / "clean_records.py", "--rewrite", "--apply"],
                      timeout=3600, optional=True)
    # 1d 知识阶段：把 日记 / 微信 / 工作记录 里新增的素材解析成 units 与记录。
    #    这一步以前只由 daily_memory.py 全量跑，nightly 里缺了它 —— 于是收割写出的笔记
    #    与记录层之间没有管道，记录数会长期停在原地。--skip-harvest 只跑知识阶段。
    progress.run("knowledge", [PY, HOME / "scripts" / "daily_memory.py",
                                    "--skip-harvest", "--skip-semantic", "--hub-batches", "4", "--force"],
                      timeout=3600, optional=True, statuses={"ok", "already_completed_today"})
    # 2 合账：收别家 agent 写的任务
    progress.run("tasks-ingest", [PY, APP / "tasks.py", "ingest"])
    workbench_env = {**CHILD_ENV, "MILLER_WORKBENCH_AS_OF": datetime.now(timezone.utc).isoformat()}
    # 4 记录分档（确定性，不花钱）
    progress.run("promote-plan", [PY, APP / "promote.py", "--plan"], env=workbench_env)
    # 5 引句 → 主张（只跑还没判过的，云 magpie）
    progress.run("promote-extract", [PY, APP / "promote.py", "--extract"], timeout=5400, optional=True,
                 env=workbench_env)
    # 同轮先算衰减，再渲染主张，最后索引落盘后的卡片。
    decay = progress.run("decay", [PY, APP / "decay.py", "--apply"], optional=True, env=workbench_env)
    if decay["rc"] != 0:
        progress.skip("decay", "promote-apply", "cards-index")
    else:
        rendered = progress.run("promote-apply", [PY, APP / "promote.py", "--apply"], env=workbench_env)
        if rendered["rc"] != 0:
            progress.skip("promote-apply", "cards-index")
        else:
            progress.run("cards-index", [PY, APP / "cards_index.py"])
    # 6c 常驻层账本：同步身份、日期、类型、寿命
    progress.run("ledger-sync", [PY, HOME / "memory-hub" / "memory_entry_ledger.py",
                                      "sync", "--apply"], optional=True)
    # mem0 已于 2026-11-04 停用：只写不读（memory.provider 为空），数据留在 mem0_qdrant/
    # 8 skill 体积体检（只报告，不动内容）
    progress.run("skill-slim", [PY, DIR / "skill_slim.py"], optional=True)
    # 9 记忆体检
    progress.run("patrol", [PY, DIR / "hermes_mem_doctor.py", "patrol", "--during-nightly"], optional=True)
    # 8b token 看板：纯本地核算 + 定点刷新 Obsidian（不调模型、不发邮件）。
    #    日报 cron 依赖的「网关层真源」是 WorkBuddy/CPA，两者已停用；客户端层仍然完整，
    #    所以看板继续按客户端层刷新，口径变化在笔记里注明。
    progress.run("token-stats", [PY, HOME / "scripts" / "agent_token_stats.py",
                                      "--sync-obsidian"],
                      timeout=1800, optional=True, cwd=str(HOME / "scripts"))
    # 9b 不变量：固定断言，critical 破了整条链判失败
    progress.run("invariants", [PY, DIR / "invariants.py"])
    # 10 工作台重建
    progress.run("collect", [PY, APP / "collect.py"])
    progress.run("workbench", [PY, DIR / "workbench.py"], optional=True)

    receipt = progress.receipt
    receipt.update({
        "finished": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "steps": steps,
        "failed": [s["step"] for s in steps if s["rc"] != 0 and not s["optional"]],
        "failed_optional": [s["step"] for s in steps
                            if s["rc"] != 0 and s["optional"] and not s.get("recovered_by")],
        "cron": cron_health(),
        "harvest_queue": harvest_queue,
    })
    receipt["status"] = (
        "failed" if receipt["failed"] else
        "degraded" if receipt["failed_optional"] or harvest_queue["status"] in {"unknown", "unavailable"}
        else "backlog" if harvest_queue["status"] == "pending" else "ok"
    )
    atomic_json(RECEIPT, receipt)
    progress.save()

    lines = [f"# 夜间维护 {receipt['started']}", ""]
    for s in steps:
        if s.get("recovered_by"):
            mark = "OK*"
        else:
            mark = "OK " if s["rc"] == 0 else ("WARN" if s["optional"] else "FAIL")
        note = f"  ← 由 {s['recovered_by']} 补回" if s.get("recovered_by") else ""
        lines.append(f"{mark} {s['step']:<16} rc={s['rc']:<3} {s['seconds']:>6.1f}s  {s['tail'][:120]}{note}")
    lines.extend(f"SKIP {name:<16} 前置步骤失败：{reason}"
                 for name, reason in receipt.get("skipped_steps", {}).items())
    lines += ["", f"状态：{receipt['status']}；收割队列：{harvest_queue}", f"失败：{receipt['failed'] or '无'}", f"可选步骤失败：{receipt['failed_optional'] or '无'}"]
    c = receipt["cron"]
    lines.append(f"内置 cron：{c.get('enabled', 0)}/{c.get('jobs', 0)} 启用，"
                 f"失败 {len(c.get('failing', []))} 个"
                 + (f"，已停用 {len(c.get('disabled') or [])} 个" if c.get("disabled") else ""))
    for f in c.get("failing", []):
        lines.append(f"  - {f['name']}（{f['id']}）：{(f['error'] or f['status'])[:100]}")

    text = "\n".join(lines)
    print(text)
    log = LOGS / "nightly.log"
    if log.is_file() and log.stat().st_size > 2 * 1024 * 1024:
        log.replace(log.with_suffix(".log.1"))  # 只留一份旧的，不无限长大
    with log.open("a", encoding="utf-8") as fh:
        fh.write("\n" + text + "\n")
    return {"failed": 1, "degraded": 2}.get(receipt["status"], 0)


if __name__ == "__main__":
    sys.exit(main())
