#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""hermes_mem_doctor — read-only diagnostics + consolidation proposals for Hermes memory.

Subcommands
-----------
  audit    常驻记忆/MEMORY.md 与 USER.md 的容量、重复簇、超限预警；知识网络与笔记产出质量；
           并（可选）用本机缓存的 bge-small-zh 做语义近重复。
  compact  生成条目级合并补丁（dry-run，永不写 MEMORY.md/USER.md），输出可直接交给
           memory 工具的 old_text/new_text 对。
  patrol   一屏巡检：调度是否停摆、候选是否堰塞、常驻记忆是否触顶、笔记是否断更。

设计约束
--------
* 只读：除 --out 指定的报告文件外不改任何东西。
* 无网络：语义重复只用本机已有 fastembed 缓存；缺失时自动退化为字面相似。
* 退出码：0 正常；1 发现需要人处理的问题（patrol 用）。

用法
----
  python hermes_mem_doctor.py audit
  python hermes_mem_doctor.py audit --semantic
  python hermes_mem_doctor.py compact --min-sim 0.86 --out patch.md
  python hermes_mem_doctor.py patrol
"""
from __future__ import annotations

import argparse
import io
import itertools
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path(os.environ.get("HERMES_HOME") or (Path(os.environ["LOCALAPPDATA"]) / "hermes"))
MEM_DIR = HOME / "memories"
HUB_DB = HOME / "memory-hub" / "memory.sqlite"
DAILY = HOME / "memory" / "daily_status.json"
LAST_RUN = HOME / "memory-hub" / "last-run.json"
HARVEST = HOME / "memory" / "harvest_state.json"
NIGHTLY = HOME / "logs" / "nightly-receipt.json"
NIGHTLY_PROGRESS = HOME / "logs" / "nightly-progress.json"
PROMOTE = Path(r"D:\ai-product\workbench\promote.sqlite")
VAULT_DIR = Path(os.environ.get("HERMES_VAULT") or
                 (Path(os.environ["USERPROFILE"]) / "Nutstore" / "1" / "我的坚果云" /
                  "Obsidian Vault" / "个人知识网络"))

# 常驻记忆的字符上限来自 config.yaml: memory.memory_char_limit / user_char_limit
DEFAULT_LIMIT = 7500
TZ = timezone(timedelta(hours=8))


# --------------------------------------------------------------------------- io
def read_entries(name: str) -> list[str]:
    p = MEM_DIR / name
    if not p.is_file():
        return []
    text = io.open(p, encoding="utf-8").read()
    return [e.strip() for e in text.split("\n§\n") if e.strip()]


def config_limits() -> tuple[int, int]:
    """Best-effort read of memory limits from config.yaml (no PyYAML dependency)."""
    mem = usr = DEFAULT_LIMIT
    p = HOME / "config.yaml"
    if not p.is_file():
        return mem, usr
    block = False
    for line in io.open(p, encoding="utf-8", errors="ignore"):
        if re.match(r"^memory:\s*$", line):
            block = True
            continue
        if block:
            if not line.startswith((" ", "\t")):
                block = False
                continue
            m = re.match(r"\s+memory_char_limit:\s*(\d+)", line)
            if m:
                mem = int(m.group(1))
            m = re.match(r"\s+user_char_limit:\s*(\d+)", line)
            if m:
                usr = int(m.group(1))
    return mem, usr


def resident_chars(entries: list[str]) -> int:
    """Characters the block actually occupies on disk, delimiters included."""
    return sum(len(e) for e in entries) + 3 * max(0, len(entries) - 1)


# ------------------------------------------------------------------- similarity
def _norm(s: str) -> str:
    return "".join(ch for ch in s if not ch.isspace())


def jaccard(a: str, b: str, n: int = 3) -> float:
    A = {_norm(a)[i:i + n] for i in range(max(0, len(_norm(a)) - n + 1))}
    B = {_norm(b)[i:i + n] for i in range(max(0, len(_norm(b)) - n + 1))}
    return len(A & B) / max(1, len(A | B))


def embed_all(texts: list[str]) -> list[list[float]] | None:
    """Offline-only embeddings from the model the memory system already caches."""
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    try:
        from fastembed import TextEmbedding  # type: ignore
        model = TextEmbedding(
            model_name="BAAI/bge-small-zh-v1.5",
            cache_dir=str(HOME / "cache" / "fastembed_cache"),
        )
        return [list(map(float, v)) for v in model.embed(texts)]
    except Exception as exc:  # pragma: no cover - depends on host cache
        print(f"[warn] 语义相似不可用（{type(exc).__name__}），退回字面相似", file=sys.stderr)
        return None


def cosine(u: list[float], v: list[float]) -> float:
    return sum(a * b for a, b in zip(u, v))


def clusters(labels: list[str], sim: list[list[float]], threshold: float) -> list[list[int]]:
    """Greedy union-find over near-duplicate pairs."""
    parent = list(range(len(labels)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i, j in itertools.combinations(range(len(labels)), 2):
        if sim[i][j] >= threshold:
            union(i, j)
    groups: dict[int, list[int]] = {}
    for i in range(len(labels)):
        groups.setdefault(find(i), []).append(i)
    return [g for g in groups.values() if len(g) > 1]


# ------------------------------------------------------------------------ audit
def cmd_audit(args) -> int:
    mem_limit, user_limit = config_limits()
    mem = read_entries("MEMORY.md")
    user = read_entries("USER.md")
    lines: list[str] = []
    out = lines.append

    out("# Hermes 常驻记忆体检\n")
    out(f"生成时间：{datetime.now(TZ).isoformat(timespec='seconds')}　HOME=`{HOME}`\n")

    out("## 1. 容量与触顶\n")
    out("| 文件 | 条目 | 字符 | 上限 | 余量 | 状态 |")
    out("| --- | ---: | ---: | ---: | ---: | --- |")
    for name, ents, limit in (("MEMORY.md", mem, mem_limit), ("USER.md", user, user_limit)):
        chars = resident_chars(ents)
        head = limit - chars
        state = "❌ 已超出，写入会被拒" if head < 0 else ("⚠️ 余量 <5%，实质饱和" if head < limit * 0.05 else "ok")
        out(f"| {name} | {len(ents)} | {chars} | {limit} | {head:+d} | {state} |")
    out("")

    # --- duplicates
    labels = [f"MEMORY[{i}]" for i in range(len(mem))] + [f"USER[{i}]" for i in range(len(user))]
    texts = mem + user
    lexical = [[jaccard(a, b) for b in texts] for a in texts]
    vecs = embed_all(texts) if args.semantic and texts else None
    if vecs:
        sim = [[cosine(a, b) for b in vecs] for a in vecs]
        mode = f"语义（bge-small-zh，阈值 {args.min_sim}）"
        threshold = args.min_sim
    else:
        sim = lexical
        mode = "字面 3-gram Jaccard（阈值 0.42）"
        threshold = 0.42

    groups = clusters(texts, sim, threshold)
    out(f"## 2. 近重复簇（{mode}）\n")
    if not groups:
        out("未发现重复簇。\n")
    else:
        out(f"共 {len(groups)} 簇、涉及 {sum(len(g) for g in groups)} 条：\n")
        for gi, g in enumerate(sorted(groups, key=len, reverse=True), 1):
            best = max(
                (sim[a][b], a, b) for a, b in itertools.combinations(g, 2)
            )
            out(f"**簇 {gi}**（{len(g)} 条，最高相似 {best[0]:.3f} {labels[best[1]]}↔{labels[best[2]]}）")
            for i in g:
                out(f"- `{labels[i]}` {texts[i][:110]}")
            out("")

    # --- topic concentration (cheap proxy: shared rare tokens)
    out("## 3. 主题集中度（前 8 个重复关键词覆盖的条目数）\n")
    stop = set("的 了 是 在 和 与 或 把 被 这 那 就 也 都 要 用 到 从 对 为 上 下 中 里 一个 我们 你 我 他".split())
    freq: dict[str, int] = {}
    for t in texts:
        for w in set(re.findall(r"[A-Za-z][A-Za-z0-9_.\-]{2,}|[\u4e00-\u9fa5]{2,4}", t)):
            if w in stop:
                continue
            freq[w] = freq.get(w, 0) + 1
    heavy = [(w, c) for w, c in freq.items() if c >= 3]
    for w, c in sorted(heavy, key=lambda x: -x[1])[:8]:
        out(f"- `{w}` 出现在 {c} 条记忆里")
    out("")

    # --- knowledge hub
    out("## 4. 知识网络（memory-hub）\n")
    if HUB_DB.is_file():
        con = sqlite3.connect("file:" + str(HUB_DB).replace("\\", "/") + "?mode=ro", uri=True, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            st = con.execute("select status,count(*) n from records group by status").fetchall()
            src = con.execute("select count(*) n from sources where present=1").fetchone()["n"]
            units = con.execute("select count(*) n from units").fetchone()["n"]
            last = con.execute("select max(recorded_at) m from records").fetchone()["m"]
            noocc = con.execute("select sum(occurred_at is null) a,count(*) n from records").fetchone()
            out(f"- 来源 {src} 个 / 单位 {units} 个 / 记录 {sum(r['n'] for r in st)} 条")
            out(f"- 状态：" + "，".join(f"{r['status']}={r['n']}" for r in st))
            out(f"- 最后入库：{last or '无'}")
            out(f"- 发生时间缺失：{noocc['a']}/{noocc['n']}（{100*noocc['a']/max(1,noocc['n']):.0f}%）")
        finally:
            con.close()
    else:
        out("- 未找到 memory.sqlite")
    out("")

    # --- published notes
    out("## 5. Obsidian 生成层\n")
    if VAULT_DIR.is_dir():
        n = bad = nulld = 0
        worst: list[tuple[int, str]] = []
        for root, _dirs, files in os.walk(VAULT_DIR):
            for f in files:
                if not f.endswith(".md"):
                    continue
                try:
                    t = io.open(os.path.join(root, f), encoding="utf-8").read()
                except Exception:
                    continue
                n += 1
                m = re.search(r"(?m)^# (.+)$", t)
                title = m.group(1).strip() if m else ""
                if title[:1] in ",，。、;；:：-*#>|`\"'":
                    bad += 1
                if re.search(r"(?m)^occurred_at:\s*(null|)\s*$", t):
                    nulld += 1
                worst.append((len(title), title))
        out(f"- 笔记 {n} 篇；标题以标点/列表符开头 {bad} 篇（{100*bad/max(1,n):.0f}%）")
        out(f"- occurred_at 为空 {nulld} 篇（{100*nulld/max(1,n):.0f}%）")
        out(f"- 最长标题 {max(worst)[0] if worst else 0} 字（硬截断 32 字上限）")
    else:
        out("- 未找到 Vault 输出目录")
    out("")

    report = "\n".join(lines)
    print(report)
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"\n[已写入 {args.out}]", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------- compact
def clause_cover(anchor: str, other: str, n: int = 8) -> list[str]:
    """Return clauses of `other` whose n-grams are not covered by `anchor`."""
    A = _norm(anchor)
    grams_a = {A[i:i + n] for i in range(max(0, len(A) - n + 1))}
    pieces = [p.strip() for p in re.split(r"[；;。\n]", other) if p.strip()]
    missing = []
    for p in pieces:
        P = _norm(p)
        grams = {P[i:i + n] for i in range(max(0, len(P) - n + 1))}
        if not grams:
            continue
        ratio = len(grams & grams_a) / len(grams)
        if ratio < 0.55:
            missing.append(p)
    return missing


def cmd_compact(args) -> int:
    mem = read_entries("MEMORY.md")
    user = read_entries("USER.md")
    texts = mem + user
    vecs = embed_all(texts)
    if vecs:
        sim = [[cosine(a, b) for b in vecs] for a in vecs]
        mode, thr = "语义", args.min_sim
    else:
        sim = [[jaccard(a, b) for b in texts] for a in texts]
        mode, thr = "字面", 0.42
    groups = clusters(texts, sim, thr)

    lines = ["# 常驻记忆合并候选（dry-run，未写入任何文件）\n",
             f"模式：{mode}　阈值：{thr}　簇数：{len(groups)}\n",
             "> 本工具**不自动生成合并文本**。实测这些簇是“同一实体被多次独立追加”，"
             "机器拼接只会变得更长（下面给出每条独有信息，供人或 agent 重写）。"
             "正确操作是“一实体一条目 + 长尾入 Vault”，不是字符串合并。\n"]
    for gi, g in enumerate(sorted(groups, key=len, reverse=True), 1):
        anchor_i = max(g, key=lambda i: len(texts[i]))
        anchor = texts[anchor_i]
        lines.append(f"## 簇 {gi}｜{len(g)} 条｜锚点 `MEMORY[{anchor_i}]`\n")
        for i in g:
            role = "锚点（保留位）" if i == anchor_i else "待并"
            lines.append(f"- `{role}` MEMORY[{i}]（{len(texts[i])} 字）：{texts[i][:150]}")
        lines.append("\n**锚点没有、其余条目独有的信息**（重写时二选一：并入锚点条目，或搬进 Vault 主题笔记）：")
        seen: list[str] = []
        for i in g:
            if i == anchor_i:
                continue
            for clause in clause_cover(anchor, texts[i]):
                if not any(jaccard(clause, s) > 0.6 for s in seen):
                    seen.append(clause)
                    lines.append(f"- （来自 MEMORY[{i}]）{clause}")
        if not seen:
            lines.append("- （无：这些条目表达同一事实的不同措辞，可直接删除冗余项）")
        gain = sum(len(texts[i]) for i in g) - len(anchor)
        lines.append(f"\n**收益上限**：{gain} 字（其余 {len(g)-1} 条全部删除、锚点不再增长时的节省量）。\n")
    report = "\n".join(lines)
    print(report)
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"[已写入 {args.out}]", file=sys.stderr)
    return 0


# ----------------------------------------------------------------------- patrol
def _age_hours(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return (datetime.now(TZ) - dt).total_seconds() / 3600
    except Exception:
        return None


def cmd_patrol(args) -> int:
    problems: list[str] = []
    notes: list[str] = []
    mem_limit, user_limit = config_limits()
    mem_chars = resident_chars(read_entries("MEMORY.md"))
    user_chars = resident_chars(read_entries("USER.md"))

    if mem_chars >= mem_limit * 0.995:
        problems.append(f"MEMORY.md 实质触顶 {mem_chars}/{mem_limit}（余量 {mem_limit - mem_chars} 字）")
    if user_chars >= user_limit * 0.95:
        problems.append(f"USER.md 接近上限 {user_chars}/{user_limit}")

    # 「每日入口」现在是 nightly.py，不是旧的 daily_memory.py；回执里 finished 才是真的跑完时间
    entry_at, entry_src = None, ""
    if not args.during_nightly and NIGHTLY.is_file():
        try:
            r = json.loads(NIGHTLY.read_text(encoding="utf-8"))
            entry_at, entry_src = r.get("finished"), "nightly"
            if r.get("failed"):
                problems.append(f"夜间链失败步骤：{', '.join(r['failed'])}")
            if r.get("failed_optional"):
                problems.append(f"夜间链降级步骤：{', '.join(r['failed_optional'])}")
            if r.get("status") == "degraded" and not r.get("failed_optional"):
                problems.append("夜间链降级：未能核对收割积压")
            if r.get("status") == "backlog":
                notes.append(f"本轮后仍待收割 {r['harvest_queue']['pending_chars']} 字")
        except Exception:
            problems.append("夜间回执无法读取")
    if not args.during_nightly and NIGHTLY_PROGRESS.is_file():
        try:
            progress = json.loads(NIGHTLY_PROGRESS.read_text(encoding="utf-8"))
            if progress.get("status") == "running":
                notes.append(f"另有未结算的夜间任务，最近步骤：{progress.get('active_step') or '准备中'}")
        except (OSError, ValueError):
            problems.append("夜间进度回执无法读取")
    if not args.during_nightly and entry_at is None and DAILY.is_file():
        try:
            d = json.loads(DAILY.read_text(encoding="utf-8"))
            entry_at, entry_src = d.get("finished_at"), "daily"
        except Exception:
            pass
    age = _age_hours(entry_at)
    if age is not None and age > 48:
        problems.append(f"每日入口（{entry_src}）最近完成回执距今 {age/24:.1f} 天（{entry_at}）")

    # 待确认 = 「需要人拍板」的三类里、客观陈述的那部分。
    # status 自 2026-11-03 起只剩 source / confirmed；candidate 是旧标签，不再使用。
    # 真实积压看 promoter 的分档结果：hub 的 status 只是「有没有复核过」，
    # 记录被归一化成主张之后 status 仍是 source，拿它当积压会一直报警。
    pending, total, promoted = 0, 0, 0
    if HUB_DB.is_file():
        try:
            con = sqlite3.connect("file:" + str(HUB_DB).replace("\\", "/") + "?mode=ro",
                                  uri=True, timeout=10)
            total = con.execute("select count(*) from records").fetchone()[0]
            con.close()
        except Exception:
            pass
    if PROMOTE.is_file():
        try:
            con = sqlite3.connect("file:" + str(PROMOTE).replace("\\", "/") + "?mode=ro",
                                  uri=True, timeout=10)
            pending = con.execute(
                "select count(*) from triage where bin='candidate' and claim_state='pending'"
            ).fetchone()[0]
            promoted = con.execute(
                "select count(*) from triage where claim_state='done'").fetchone()[0]
            con.close()
            if pending >= 80:
                problems.append(f"待归一化积压 {pending} 条（已归一化 {promoted}）/ 全库 {total} 条")
        except Exception:
            pass

    try:
        sys.path.insert(0, str(HOME / "scripts"))
        from auto_harvest_memory import Harvester
        backlog = Harvester(HOME, semantic=False).status()
        notes.append(
            f"会话水位后有 {backlog['pending_messages']} 条消息、{backlog['pending_chars']} 字，"
            f"其中子会话 {backlog['child_messages_skipped']} 条；"
            f"已保存的待续批次 {backlog['resumable_batches']} 批"
        )
    except Exception as exc:
        problems.append(f"收割积压无法核对（{type(exc).__name__}）")

    stamp = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    if problems:
        print(f"⚠️ Hermes 记忆巡检 {stamp}")
        for p in problems:
            print(f" - {p}")
        print(f" 常驻：MEMORY {mem_chars}/{mem_limit}、USER {user_chars}/{user_limit}；待归一化 {pending}")
        return 1
    age_txt = f"{age/24:.2f} 天" if age is not None else "未知"
    nightly_state = "夜间链运行中" if args.during_nightly else f"最新完成回执距今 {age_txt}"
    print(f"✅ Hermes 记忆巡检 {stamp}：常驻 {mem_chars + user_chars} 字未触顶，"
          f"{nightly_state}，待归一化 {pending}。")
    for n in notes:
        print(f" · {n}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("audit", help="容量/重复/产出质量体检")
    a.add_argument("--semantic", action="store_true", help="用本机缓存 bge 模型做语义近重复")
    a.add_argument("--min-sim", type=float, default=0.86)
    a.add_argument("--out", help="把 markdown 报告写到该路径")
    a.set_defaults(func=cmd_audit)

    c = sub.add_parser("compact", help="生成条目级合并补丁（dry-run）")
    c.add_argument("--min-sim", type=float, default=0.86)
    c.add_argument("--out")
    c.set_defaults(func=cmd_compact)

    p = sub.add_parser("patrol", help="一屏巡检，供 cron 使用")
    p.add_argument("--during-nightly", action="store_true", help="夜间链内部巡检，完成状态由编排器结算")
    p.set_defaults(func=cmd_patrol)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
