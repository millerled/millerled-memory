# -*- coding: utf-8 -*-
"""skill 瘦身器：找出「只会打补丁、从不减」的那部分体积。

后台自动写手 288 次里 162 次写的是 skill，而 skill 没有字符上限、没有去重、没有过期。
于是它变成只增不减的账本：workbuddy-account-ops 打了 276 次补丁到 100,932 字符，
已经超过 file_read_max_chars=100000 —— 一次读不完，谁也看不全。

本工具只做三类判断，全部先报告、后动手：

1. **段级完全重复**：同一段文字在同一个 skill 里出现多次（补丁时整段贴回去）。
   删除重复段是无损的——第一次出现的那份还在。
2. **日期化流水**：`## 2026-10-xx …` 这种按天记账的小节。它记的是「那天修了什么」，
   不是「这类任务怎么做」。可以整体挪进同目录 `_history.md`，不进加载路径也不丢。
3. **超预算**：> 30 KB 的 SKILL.md 一次读不完。不是内容错，是刻度不够。

默认只报告。`--apply` 只执行 1 和 2 两类无损操作，并且每步先备份。

用法：
    python skill_slim.py                 # 报告
    python skill_slim.py --apply         # 执行无损瘦身
    python skill_slim.py --top 20        # 只看前 N 个
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

HOME = Path(os.environ["LOCALAPPDATA"]) / "hermes"
SKILLS = HOME / "skills"
USAGE = SKILLS / ".usage.json"
OUT = Path(r"D:\deepseekharness\hermes-memory-review")

BUDGET_KB = 30
DATE_HEAD = re.compile(r"^#{2,4}\s*(20\d\d[-/年]\d{1,2}[-/月]\d{1,2}|20\d\d年\d{1,2}月)", re.M)


def load_usage():
    try:
        return json.loads(USAGE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def skill_files():
    out = []
    for p in SKILLS.rglob("SKILL.md"):
        rel = p.relative_to(SKILLS)
        if any(part.startswith(".") for part in rel.parts):
            continue
        out.append(p)
    return out


def paragraphs(text):
    """按空行切块，保留原始顺序。用来找整段重复。"""
    blocks = re.split(r"\n\s*\n", text)
    return [b for b in blocks if b.strip()]


def analyze(path, usage):
    text = path.read_text(encoding="utf-8", errors="ignore")
    rel = path.relative_to(SKILLS).as_posix()
    name = path.parent.name
    u = usage.get(name, {}) or {}
    blocks = paragraphs(text)

    seen = {}
    dup_idx = []
    for i, b in enumerate(blocks):
        key = hashlib.sha256(re.sub(r"\s+", "", b).encode("utf-8")).hexdigest()
        if len(b.strip()) < 40:
            continue
        if key in seen:
            dup_idx.append((i, seen[key], len(b)))
        else:
            seen[key] = i
    dup_chars = sum(n for _, _, n in dup_idx)

    # 日期化流水小节
    date_blocks = []
    for i, b in enumerate(blocks):
        if DATE_HEAD.match(b.strip()):
            date_blocks.append((i, len(b)))
    date_chars = sum(n for _, n in date_blocks)

    return {
        "rel": rel, "name": name, "path": str(path),
        "kb": round(len(text.encode("utf-8")) / 1024, 1),
        "chars": len(text),
        "lines": text.count("\n") + 1,
        "blocks": len(blocks),
        "dup_blocks": len(dup_idx), "dup_chars": dup_chars,
        "date_blocks": len(date_blocks), "date_chars": date_chars,
        "patches": u.get("patch_count") or 0,
        "uses": u.get("use_count") or 0,
        "last_patched": (u.get("last_patched_at") or "")[:10],
        "last_used": (u.get("last_used_at") or "")[:10],
    }


def dup_preview(path):
    text = path.read_text(encoding="utf-8", errors="ignore")
    blocks = paragraphs(text)
    seen, out = {}, []
    for i, b in enumerate(blocks):
        if len(b.strip()) < 40:
            continue
        key = hashlib.sha256(re.sub(r"\s+", "", b).encode("utf-8")).hexdigest()
        if key in seen:
            out.append((i, seen[key], b.strip().replace("\n", " ")[:90]))
        else:
            seen[key] = i
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--index", action="store_true",
                    help="给超预算的 skill 在开头重写一份「速查」目录（只增不改正文）")
    ap.add_argument("--top", type=int, default=0)
    args = ap.parse_args()

    usage = load_usage()
    rows = [analyze(p, usage) for p in skill_files()]
    rows.sort(key=lambda r: -r["kb"])

    total_kb = sum(r["kb"] for r in rows)
    over = [r for r in rows if r["kb"] > BUDGET_KB]
    dup_total = sum(r["dup_chars"] for r in rows)
    date_total = sum(r["date_chars"] for r in rows)

    print(f"SKILL.md {len(rows)} 个，合计 {total_kb / 1024:.2f} MB")
    print(f"超预算（>{BUDGET_KB}KB）：{len(over)} 个，占 {sum(r['kb'] for r in over) / 1024:.2f} MB")
    print(f"整段完全重复：{sum(r['dup_blocks'] for r in rows)} 段 / {dup_total / 1e3:.1f}K 字符")
    print(f"日期化流水小节：{sum(r['date_blocks'] for r in rows)} 段 / {date_total / 1e3:.1f}K 字符")
    print()

    show = rows[: args.top] if args.top else rows[:15]
    print(f"{'KB':>7} {'补丁':>5} {'用':>5} {'重复':>5} {'日期段':>5}  文件")
    for r in show:
        print(f"{r['kb']:>7.1f} {r['patches']:>5} {r['uses']:>5} {r['dup_chars']:>5} "
              f"{r['date_chars']:>5}  {r['rel']}")

    (OUT / "skill-slim-report.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")

    # 重复段预览
    lines = ["# skill 瘦身报告 · " + time.strftime("%Y-%m-%d %H:%M"), "",
             f"- SKILL.md {len(rows)} 个 / {total_kb / 1024:.2f} MB",
             f"- 超 {BUDGET_KB}KB 的 {len(over)} 个",
             f"- 整段重复 {sum(r['dup_blocks'] for r in rows)} 段 / {dup_total / 1e3:.1f}K 字符",
             f"- 日期化流水 {sum(r['date_blocks'] for r in rows)} 段 / {date_total / 1e3:.1f}K 字符",
             "", "## 体积榜", "",
             "| KB | 补丁 | 使用 | 重复段字符 | 日期段字符 | 文件 |",
             "| ---: | ---: | ---: | ---: | ---: | --- |"]
    for r in rows[:25]:
        lines.append(f"| {r['kb']:.1f} | {r['patches']} | {r['uses']} | {r['dup_chars']} | "
                     f"{r['date_chars']} | {r['rel']} |")

    for r in rows[:6]:
        d = dup_preview(Path(r["path"]))
        if not d:
            continue
        lines += ["", f"### 重复段预览 · {r['rel']}", ""]
        for i, first, snippet in d[:6]:
            lines.append(f"- 第 {i + 1} 段重复第 {first + 1} 段：`{snippet}`")

    (OUT / "skill-slim-report.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"\n报告：{OUT / 'skill-slim-report.md'}")

    if args.index:
        stamp_i = time.strftime("%Y%m%d-%H%M%S")
        built = 0
        for r in over:
            p = Path(r["path"])
            # `lib/` 下全是指向 SkillLibrary 本体的 junction，写进去会波及
            # .agents/.codex/.workbuddy 等所有挂载方，所以速查只加在本地 skill 上。
            if r["rel"].startswith("lib/") or p.parent.resolve() != p.parent:
                print(f"  跳过 {r['rel']}（外部库 junction，不改本体）")
                continue
            text = p.read_text(encoding="utf-8")
            heads = []
            for m in re.finditer(r"^(#{2,3})\s+(.+?)\s*$", text, re.M):
                level, title = len(m.group(1)), m.group(2).strip()
                if title.startswith("速查"):
                    continue
                nxt = text[m.end():]
                end = re.search(r"^#{2,3}\s", nxt, re.M)
                size = len(nxt[: end.start()]) if end else len(nxt)
                heads.append((level, title, size))
            if not heads:
                continue
            table = ["## 速查（先看这里）",
                     "",
                     f"> 本文件 {r['kb']:.0f} KB，超过单次读取上限，读不完。先查这张表定位，再读对应小节。",
                     ""]
            for level, title, size in heads:
                indent = "" if level == 2 else "  "
                table.append(f"{indent}- {title} — {size / 1024:.1f} KB")
            table.append("")
            block = "\n".join(table)

            # 去掉旧速查块，插到 frontmatter 之后
            text = re.sub(r"## 速查（先看这里）.*?(?=^## |\Z)", "", text, flags=re.S | re.M)
            m = re.match(r"^---\n.*?\n---\n", text, re.S)
            pos = m.end() if m else 0
            new = text[:pos] + ("\n" if pos else "") + block + "\n" + text[pos:].lstrip("\n")
            if new == text:
                continue
            shutil.copy2(p, p.with_suffix(f".md.bak-index-{stamp_i}"))
            p.write_text(new, encoding="utf-8")
            built += 1
            print(f"  速查 {r['rel']}：{len(heads)} 节")
        print(f"\n重建速查 {built} 个；原件备份为 *.md.bak-index-{stamp_i}")
        return

    if not args.apply:
        print("（报告模式；--apply 执行无损瘦身，--index 生成速查目录）")
        return

    # ---- 无损瘦身：删整段重复 + 抽出日期化流水
    stamp = time.strftime("%Y%m%d-%H%M%S")
    touched = 0
    for r in rows:
        p = Path(r["path"])
        if r["dup_chars"] == 0 and r["date_chars"] == 0:
            continue
        text = p.read_text(encoding="utf-8")
        blocks = paragraphs(text)
        seen, kept, dropped = set(), [], 0
        history = []
        for b in blocks:
            s = b.strip()
            if DATE_HEAD.match(s):
                history.append(s)
                dropped += len(s)
                continue
            key = hashlib.sha256(re.sub(r"\s+", "", b).encode("utf-8")).hexdigest()
            if len(s) >= 40 and key in seen:
                dropped += len(s)
                continue
            if len(s) >= 40:
                seen.add(key)
            kept.append(b)
        if dropped == 0:
            continue
        shutil.copy2(p, p.with_suffix(f".md.bak-slim-{stamp}"))
        p.write_text("\n\n".join(kept).rstrip() + "\n", encoding="utf-8")
        if history:
            hp = p.parent / "_history.md"
            with hp.open("a", encoding="utf-8") as f:
                f.write(f"\n## 从 SKILL.md 抽出 · {stamp}\n\n")
                for h in history:
                    f.write(h + "\n\n")
        touched += 1
        print(f"  瘦身 {r['rel']}：-{dropped} 字符，抽出日期段 {len(history)} 个")

    print(f"\n动了 {touched} 个 skill；原件备份为 *.md.bak-slim-{stamp}")


if __name__ == "__main__":
    main()
