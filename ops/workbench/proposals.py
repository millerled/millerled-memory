# -*- coding: utf-8 -*-
"""多 agent 写入口：只投提案，不直接改卡片。

为什么不是「开放一个写接口」
--------------------------
卡片是整卡重建的。两个 agent 同时改，后写的覆盖前写的，而且没人知道谁改的。
所以多 agent 的前置条件不是接口，是三件事：

    归属     这条是谁说的？人的决定和 agent 的推断，可信度天差地别
    仲裁     谁能改？答案是：谁都不能直接改，只能投提案，由生成器折叠
    作用域   给谁看？微信/日记派生的东西不能漏进共享上下文

做法照抄已经被证明幂等的 `tasks.py inbox.jsonl`：只追加、每行一个事件、
按 id 去重。生成器（promote.py --rebuild）把提案折进去，卡片永远只有一个写者。

事件格式（一行一个 JSON）
    {"id": "...", "op": "propose", "subject": "person:郭安皓", "claim": "...",
     "type": "fact|preference|rule|decision|relation", "durability": "durable|episodic",
     "confidence": 0.0-1.0, "evidence": "原文依据，必填", "date": "2026-11-04",
     "author": "claude-code", "author_kind": "agent|human|external", "scope": "private|shared",
     "at": "2026-11-04T21:00:00"}
    {"id": "...", "op": "retract", "at": "..."}

用法
    python proposals.py add --subject "person:郭安皓" --claim "..." --evidence "..." \
        --author claude-code --author-kind agent
    python proposals.py list
    python proposals.py retract <id>
    python proposals.py validate        # 校验整个文件，报坏行
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

APP = Path(r"D:\ai-product\workbench")
FILE = APP / "proposals.jsonl"

VALID_TYPES = {"fact", "preference", "rule", "decision", "relation"}
VALID_KINDS = {"agent", "human", "external"}
VALID_SCOPES = {"private", "shared"}


def load():
    """折叠成当前状态：id → 提案（被 retract 的剔除）。"""
    out = {}
    if not FILE.is_file():
        return out
    for n, line in enumerate(FILE.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        pid = ev.get("id")
        if not pid:
            continue
        if ev.get("op") == "retract":
            out.pop(pid, None)
        else:
            out[pid] = ev
    return out


def validate_item(d):
    errs = []
    if not (d.get("claim") or "").strip():
        errs.append("claim 不能为空")
    if not (d.get("evidence") or "").strip():
        errs.append("evidence 必填——没有依据的主张不许进提案池")
    if d.get("type") not in VALID_TYPES:
        errs.append(f"type 必须是 {sorted(VALID_TYPES)}")
    if d.get("author_kind") not in VALID_KINDS:
        errs.append(f"author_kind 必须是 {sorted(VALID_KINDS)}")
    if d.get("scope") not in VALID_SCOPES:
        errs.append(f"scope 必须是 {sorted(VALID_SCOPES)}")
    if not (d.get("author") or "").strip():
        errs.append("author 必填")
    try:
        c = float(d.get("confidence", 0.6))
        if not 0 <= c <= 1:
            errs.append("confidence 要在 0..1")
    except Exception:
        errs.append("confidence 不是数字")
    return errs


def cmd_add(args):
    d = {"id": args.id or uuid.uuid4().hex[:12], "op": "propose",
         "subject": args.subject, "claim": args.claim.strip(),
         "type": args.type, "durability": args.durability,
         "confidence": args.confidence, "evidence": args.evidence.strip(),
         "date": args.date or time.strftime("%Y-%m-%d"),
         "author": args.author, "author_kind": args.author_kind,
         "scope": args.scope, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    errs = validate_item(d)
    if errs:
        print("拒绝写入：")
        for e in errs:
            print("  -", e)
        return 1
    if d["id"] in load():
        print(f"提案 {d['id']} 已存在，跳过（幂等）")
        return 0
    APP.mkdir(parents=True, exist_ok=True)
    with FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(d, ensure_ascii=False) + "\n")
    print(f"已收提案 {d['id']}（{d['author']}/{d['author_kind']}，scope={d['scope']}）")
    return 0


def cmd_list(args):
    items = load()
    if not items:
        print("没有提案。")
        return 0
    print(f"{len(items)} 条提案：")
    for pid, d in items.items():
        print(f"  {pid}  [{d['author_kind']}:{d['author']}·{d['scope']}] {d['subject']}")
        print(f"      {d['claim'][:70]}")
    return 0


def cmd_retract(args):
    items = load()
    if args.id not in items:
        print(f"没有 {args.id}")
        return 1
    with FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": args.id, "op": "retract",
                            "at": time.strftime("%Y-%m-%dT%H:%M:%S")}, ensure_ascii=False) + "\n")
    print(f"已撤回 {args.id}")
    return 0


def cmd_validate(args):
    bad = 0
    total = 0
    for n, line in enumerate((FILE.read_text(encoding="utf-8").splitlines()
                              if FILE.is_file() else []), 1):
        line = line.strip()
        if not line:
            continue
        total += 1
        try:
            d = json.loads(line)
        except Exception as exc:
            print(f"  第 {n} 行 JSON 坏：{exc}")
            bad += 1
            continue
        if d.get("op") == "retract":
            continue
        errs = validate_item(d)
        if errs:
            print(f"  第 {n} 行（{d.get('id')}）：{'；'.join(errs)}")
            bad += 1
    print(f"共 {total} 行，问题 {bad} 行")
    return 0 if bad == 0 else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--id")
    a.add_argument("--subject", required=True, help="led / person:名字 / project:名字 / env")
    a.add_argument("--claim", required=True)
    a.add_argument("--evidence", required=True)
    a.add_argument("--type", default="fact", choices=sorted(VALID_TYPES))
    a.add_argument("--durability", default="durable", choices=("durable", "episodic"))
    a.add_argument("--confidence", type=float, default=0.6)
    a.add_argument("--date")
    a.add_argument("--author", required=True)
    a.add_argument("--author-kind", default="agent", choices=sorted(VALID_KINDS))
    a.add_argument("--scope", default="private", choices=sorted(VALID_SCOPES))
    a.set_defaults(func=cmd_add)
    l = sub.add_parser("list")
    l.set_defaults(func=cmd_list)
    r = sub.add_parser("retract")
    r.add_argument("id")
    r.set_defaults(func=cmd_retract)
    v = sub.add_parser("validate")
    v.set_defaults(func=cmd_validate)
    args = ap.parse_args()
    sys.exit(args.func(args) or 0)


if __name__ == "__main__":
    main()
