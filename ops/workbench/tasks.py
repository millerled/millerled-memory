# -*- coding: utf-8 -*-
"""任务账本：只追加事件，状态靠 fold。

为什么这样做（借自 MCP 官方 memory server 的原子追加 + basic-memory 的时态限定符）：
  * 只追加 → 任何时刻都能回答"这个任务当时是什么状态"，不是覆盖式更新；
  * 每行一个事件 → 别的 agent 可以只写自己那几行，不会互相踩；
  * 结案才写 `done_at` 与 `@effective[...)` → 只有做完的事才允许沉淀成记忆。

事件类型
  add    {id,title,project,source,status,created_at,notes}
  move   {id,to,at,by}
  note   {id,text,at,by}
  close  {id,result,at,by}         # 结案，之后才可沉淀
  reopen {id,reason,at,by}

用法
  python tasks.py add "写事实卡模板" --project 记忆框架 --source manual
  python tasks.py list --status active
  python tasks.py move t-xxx blocked --note "等用户确认 D1"
  python tasks.py close t-xxx --result "已上线，见 commit abc"
  python tasks.py ingest                 # 合并别家 agent 写进 inbox.jsonl 的任务
  python tasks.py export                 # 给工作台用：折叠后的当前状态 JSON
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP = Path(r"D:\ai-product\workbench")
LEDGER = APP / "tasks.jsonl"
INBOX = APP / "inbox.jsonl"
SEEN = APP / "inbox.seen.json"
TZ = timezone(timedelta(hours=8))
NOW = lambda: datetime.now(TZ)
VALID = ("idea", "active", "blocked", "done")


def _atomic_jsonl():
    sys.path.insert(0, str(APP / "lib"))
    import atomic_jsonl
    return atomic_jsonl


def emit(event: dict) -> dict:
    aj = _atomic_jsonl()
    event.setdefault("at", NOW().isoformat(timespec="seconds"))
    aj.append(LEDGER, event)
    return event


def fold() -> dict[str, dict]:
    """把事件流折叠成当前状态。半行/坏行由 atomic_jsonl 计数丢弃。"""
    aj = _atomic_jsonl()
    rows, bad = aj.read(LEDGER)
    tasks: dict[str, dict] = {}
    for e in rows:
        op, tid = e.get("op"), e.get("id")
        if not tid:
            continue
        if op == "add":
            tasks[tid] = {**{k: e.get(k) for k in ("title", "project", "source", "notes")},
                          "status": e.get("status", "idea"), "created_at": e.get("at"),
                          "updated_at": e.get("at"), "events": 1, "history": []}
        elif tid in tasks:
            t = tasks[tid]
            t["events"] += 1
            t["updated_at"] = e.get("at")
            t["history"].append(op)
            if op == "move":
                t["status"] = e.get("to")
                if e.get("note"):
                    t["notes"] = e["note"]
            elif op == "note":
                t["notes"] = e.get("text")
            elif op == "close":
                t["status"] = "done"
                t["result"] = e.get("result")
                t["done_at"] = e.get("at")
            elif op == "reopen":
                t["status"] = "active"
                t.pop("done_at", None)
    return tasks


def age_days(t: dict) -> int:
    try:
        d = datetime.fromisoformat(t["created_at"])
        return (NOW() - d).days
    except Exception:
        return 0


def cmd_add(a) -> int:
    tid = "t-" + NOW().strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:4]
    emit({"op": "add", "id": tid, "title": a.title, "project": a.project,
          "source": a.source, "status": a.status, "notes": a.notes})
    print(tid, a.title)
    return 0


def cmd_move(a) -> int:
    if a.status not in VALID:
        print("status 必须是 " + "/".join(VALID), file=sys.stderr)
        return 2
    emit({"op": "move", "id": a.id, "to": a.status, "note": a.note, "by": a.by})
    print(f"{a.id} → {a.status}")
    return 0


def cmd_close(a) -> int:
    emit({"op": "close", "id": a.id, "result": a.result, "by": a.by})
    print(f"{a.id} 已结案（可以沉淀）")
    return 0


def cmd_note(a) -> int:
    emit({"op": "note", "id": a.id, "text": a.text, "by": a.by})
    print(f"{a.id} 备注已记")
    return 0


def cmd_list(a) -> int:
    tasks = fold()
    rows = [t | {"id": k} for k, t in tasks.items()]
    if a.status:
        rows = [r for r in rows if r["status"] == a.status]
    rows.sort(key=lambda r: (r["status"] != "active", -age_days(r)))
    print(f"{'id':20s} {'状态':8s} {'龄':>4s}  {'项目':10s} 标题")
    for r in rows:
        print(f"{r['id']:20s} {r['status']:8s} {age_days(r):>3d}d  {(r.get('project') or '—')[:10]:10s} {r.get('title','')[:48]}")
    print(f"\n共 {len(rows)} 条")
    return 0


def cmd_ingest(a) -> int:
    """合并 inbox.jsonl：别的 agent 只写这一处，不碰账本本身。"""
    if not INBOX.is_file():
        print("没有 inbox.jsonl")
        return 0
    seen = json.loads(SEEN.read_text(encoding="utf-8")) if SEEN.is_file() else []
    aj = _atomic_jsonl()
    rows, bad = aj.read(INBOX)
    added = 0
    for r in rows:
        key = f"{r.get('source','?')}:{r.get('id','?')}"
        if key in seen:
            continue
        if not r.get("title"):
            continue
        emit({"op": "add", "id": f"ext-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:8]}",
              "title": r["title"], "project": r.get("project"), "source": r.get("source", "ext"),
              "status": r.get("status", "active"), "notes": r.get("notes")})
        seen.append(key)
        added += 1
    SEEN.write_text(json.dumps(seen, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"inbox: 新增 {added} 条（坏行 {bad}）")
    return 0


def cmd_export(a) -> int:
    tasks = fold()
    out = []
    for tid, t in tasks.items():
        out.append({"id": tid, "title": t.get("title"), "project": t.get("project"),
                    "status": t["status"], "source": t.get("source"),
                    "created_at": t.get("created_at"), "updated_at": t.get("updated_at"),
                    "age_days": age_days(t), "notes": t.get("notes"), "result": t.get("result")})
    out.sort(key=lambda r: (r["status"] != "active", -r["age_days"]))
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("add"); p.add_argument("title"); p.add_argument("--project")
    p.add_argument("--source", default="manual"); p.add_argument("--status", default="active")
    p.add_argument("--notes"); p.set_defaults(func=cmd_add)

    p = sub.add_parser("move"); p.add_argument("id"); p.add_argument("status")
    p.add_argument("--note"); p.add_argument("--by", default="agent"); p.set_defaults(func=cmd_move)

    p = sub.add_parser("close"); p.add_argument("id"); p.add_argument("--result", required=True)
    p.add_argument("--by", default="agent"); p.set_defaults(func=cmd_close)

    p = sub.add_parser("note"); p.add_argument("id"); p.add_argument("text")
    p.add_argument("--by", default="agent"); p.set_defaults(func=cmd_note)

    p = sub.add_parser("list"); p.add_argument("--status", choices=VALID); p.set_defaults(func=cmd_list)
    p = sub.add_parser("ingest"); p.set_defaults(func=cmd_ingest)
    p = sub.add_parser("export"); p.set_defaults(func=cmd_export)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
