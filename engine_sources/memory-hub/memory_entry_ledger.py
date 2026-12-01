# -*- coding: utf-8 -*-
"""常驻层条目账本：给 MEMORY.md / USER.md 的每一条装上身份与寿命。

为什么需要
----------
常驻层是全系统最有影响力的部分（每轮进 prompt），却是最不可治理的：
几十条用 `§` 隔开的裸文本，没有 ID、没有日期、没有来源、没有类型，
所以既无法判它该不该退场，也无法让别的 agent 引用某一条。
而卡片层有 ID、有依据、有状态——主次是颠倒的。

身份怎么定（关键设计）
--------------------
一开始用「全文指纹」当主键，结果一条被改一个字就断了历史，
从备份快照回填时 61 条里只有 1 条能推出真实年龄。

所以改成两级：

    label:<开头标签>   条目开头的「称呼：」「网关：」「身份消歧：」这类标签，
                       是作者给的稳定身份，改写正文不该改变它是哪一条；
    fp:<全文指纹>      没有标签、或者标签在文件里重名时，退回全文指纹。

代价是标签重名会指错，所以重名的标签一律降级到指纹（见 ambiguous_labels）。

事件只追加，视图靠 fold：任何时刻都能回答「这条什么时候进来的、什么时候走的」。

用法
    python memory_entry_ledger.py sync                  # 同步（幂等）
    python memory_entry_ledger.py backfill-history       # 用备份推断 first_seen
    python memory_entry_ledger.py audit                  # 按类型报寿命与过期
    python memory_entry_ledger.py list --source memory
    python memory_entry_ledger.py rebuild                # 身份规则变了时重建账本
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

HOME = Path(os.environ["LOCALAPPDATA"]) / "hermes" if "LOCALAPPDATA" in os.environ else Path.home() / ".hermes"
MEMORIES = HOME / "memories"
LEDGER = MEMORIES / ".entry_ledger.jsonl"

_HEADING = re.compile(r"^【[^】]+】$")
_LABEL = re.compile(r"^([^：:]{1,12})[：:]")
# 「必须」不收：它太常见，一律算红线等于让大半条目永不过期（方向反了）
_REDLINE = re.compile(r"红线|禁止|绝不|严禁|一律|不得")
_ENV = re.compile(r"[A-Za-z]:\\|:\d{4}\b|端口|路径|127\.0\.0\.1|\d{1,3}(?:\.\d{1,3}){3}")
_WORKSTATE = re.compile(r"水位|候选|进度|当前|暂|待确认|欠约|已跑|状态：")
_PREFERENCE = re.compile(r"喜欢|偏好|讨厌|反感|抗拒|习惯|口味|过敏")
# 稳定的身份/硬件事实：不会因为时间过去就变假，给它们设时限只会制造假过期
_STABLE = re.compile(r"称呼|不叫|身份消歧|本机|Predator|显存")
_PROTOCOL = re.compile(r"流程|步骤|顺序|先.{0,8}再|铁律|纪律")
_PROJECT = re.compile(r"项目|PhotoTriage|词境|今日卷|WorkBuddy|magpie|CPA")

# 不过期的类型：说错一次就是事故，或者本来就是稳定特质
TTL = {
    "heading": None,
    "redline": None,
    "preference": None,
    "relation": None,
    "stable": None,
    "env": 180,
    "project": 90,
    "protocol": 365,
    "workstate": 30,
    "fact": 180,
}


# ---------------------------------------------------------------- 身份

def entries(path: Path, *, strict=False):
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        if strict:
            raise
        return []
    return [e.strip() for e in text.split("\n§\n") if e.strip()]


def _label_of(text: str):
    m = _LABEL.match(text.strip())
    if not m:
        return None
    label = re.sub(r"\s+", "", m.group(1))
    return label or None


def ambiguous_labels(texts):
    counts = {}
    for t in texts:
        label = _label_of(t)
        if label:
            counts[label] = counts.get(label, 0) + 1
    return {k for k, v in counts.items() if v > 1}


def key_of(text: str, ambiguous=frozenset()) -> str:
    label = _label_of(text)
    if label and label not in ambiguous:
        return "label:" + hashlib.sha256(label.encode("utf-8")).hexdigest()[:12]
    norm = re.sub(r"\s+", "", text)
    return "fp:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def current_entries(directory=MEMORIES, *, strict=False):
    out = []
    for source, fname in (("memory", "MEMORY.md"), ("user", "USER.md")):
        for text in entries(directory / fname, strict=strict):
            out.append((source, text))
    return out


def classify(text: str) -> str:
    if _HEADING.match(text):
        return "heading"
    if _REDLINE.search(text):
        return "redline"
    if _WORKSTATE.search(text):
        return "workstate"
    if _ENV.search(text):
        return "env"
    if _STABLE.search(text):
        return "stable"
    if _PREFERENCE.search(text):
        return "preference"
    if _PROTOCOL.search(text):
        return "protocol"
    if _PROJECT.search(text):
        return "project"
    return "fact"


# ---------------------------------------------------------------- 事件与视图

def load_events(path=LEDGER, *, strict=False):
    if not path.is_file() and not strict:
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
            if strict and (not isinstance(event, dict) or not isinstance(event.get('key'), str)
                           or event.get('op') not in ('added', 'present', 'removed', 'history')
                           or not isinstance(event.get('at'), str)
                           or (event['op'] == 'history' and not isinstance(event.get('first_seen'), str))):
                raise ValueError('Invalid ledger event')
            out.append(event)
        except Exception:
            if strict:
                raise
            continue
    return out


def fold(events):
    state = {}
    for ev in events:
        k = ev.get("key")
        if not k:
            continue
        cur = state.setdefault(k, {"key": k, "source": ev.get("source"), "kind": ev.get("kind"),
                                   "first_seen": ev.get("at"), "last_seen": None,
                                   "removed_at": None, "head": ev.get("head"),
                                   "estimated": False, "label": ev.get("label")})
        cur["kind"] = ev.get("kind") or cur["kind"]
        cur["head"] = ev.get("head") or cur["head"]
        if ev.get("op") == "removed":
            cur["removed_at"] = ev.get("at")
        elif ev.get("op") == "history":
            # 从备份快照推出来的历史边界：只往早里推，不往后拉
            if ev.get("first_seen") and (not cur["first_seen"] or ev["first_seen"] < cur["first_seen"]):
                cur["first_seen"] = ev["first_seen"]
                cur["estimated"] = True
        else:
            cur["source"] = ev.get("source") or cur["source"]
            cur["last_seen"] = ev.get("at")
            cur["removed_at"] = None
    for cur in state.values():
        ttl = TTL.get(cur["kind"] or "fact")
        cur["ttl_days"] = ttl
        # 年龄看「第一次出现」，不看「今天还在文件里」——
        # 文件里有它只说明没被删，不说明它还是真的。
        if cur["first_seen"]:
            try:
                cur["age_days"] = (date.today() - date.fromisoformat(cur["first_seen"][:10])).days
            except Exception:
                cur["age_days"] = None
        else:
            cur["age_days"] = None
        cur["expired"] = bool(ttl and cur["age_days"] is not None and cur["age_days"] > ttl)
    return state


# ---------------------------------------------------------------- 命令

def cmd_sync(args):
    today = date.today().isoformat()
    items = current_entries()
    amb = ambiguous_labels([t for _, t in items])
    events = load_events()
    state = fold(events)
    new_events, seen = [], set()

    for source, text in items:
        k = key_of(text, amb)
        seen.add(k)
        new_events.append({"op": "added" if k not in state else "present", "key": k,
                           "source": source, "kind": classify(text),
                           "head": re.sub(r"\s+", " ", text)[:34], "at": today,
                           "chars": len(text), "label": _label_of(text)})

    for k, cur in state.items():
        if cur["removed_at"] or k in seen:
            continue
        new_events.append({"op": "removed", "key": k, "source": cur["source"],
                           "kind": cur["kind"], "head": cur["head"], "at": today})

    added = sum(1 for e in new_events if e["op"] == "added")
    removed = sum(1 for e in new_events if e["op"] == "removed")
    print(f"条目 {len(seen)} 条；新增 {added}、消失 {removed}、在场 {len(new_events) - added - removed}")
    if amb:
        print(f"标签重名降级为指纹：{'、'.join(sorted(amb))}")
    if not args.apply:
        print("(dry-run) 加 --apply 才写账本")
        return
    MEMORIES.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as f:
        for ev in new_events:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    print(f"已写入 {LEDGER.name}（{len(new_events)} 行）")


_BAK_DATE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")


def _snapshot_date(path: Path):
    m = _BAK_DATE.search(path.name)
    if m:
        return "-".join(m.groups())
    return datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()


def cmd_backfill(args):
    """用历史备份推断 first_seen：这条至少从哪一天起就在了。"""
    items = current_entries()
    amb = ambiguous_labels([t for _, t in items])
    snaps = []
    for path in sorted(MEMORIES.glob("*")):
        if not path.is_file() or path.name == LEDGER.name or path.suffix == ".lock":
            continue
        if not (path.name.startswith("MEMORY") or path.name.startswith("USER")):
            continue
        day = _snapshot_date(path)
        if not day:
            continue
        keys = {key_of(t, amb) for t in entries(path)}
        if keys:
            snaps.append((day, path.name, keys))
    snaps.sort()
    print("历史快照：")
    for day, name, keys in snaps:
        print(f"  {day}  {name:<46} {len(keys)} 条")

    state = fold(load_events())
    live = {k for k, c in state.items() if not c["removed_at"]}
    events = []
    for k in live:
        for day, _name, keys in snaps:
            if k in keys:
                events.append({"op": "history", "key": k, "first_seen": day,
                               "estimated": True, "at": date.today().isoformat()})
                break
    print("\n可从快照推断 %d 条；其余 %d 条只能从今天起算"
          % (len(events), len(live) - len(events)))
    if not args.apply:
        print("(dry-run) 加 --apply 才写")
        return
    with LEDGER.open("a", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    print("已写入 %d 条历史事件" % len(events))


def cmd_audit(args):
    state = fold(load_events())
    live = [c for c in state.values() if not c["removed_at"]]
    gone = [c for c in state.values() if c["removed_at"]]
    print(f"在场 {len(live)} 条；已消失 {len(gone)} 条\n")

    by_kind = {}
    for c in live:
        by_kind.setdefault(c["kind"] or "fact", []).append(c)
    print(f"{'类型':<12}{'条数':>4}{'TTL':>7}{'最老':>7}  过期")
    for kind in sorted(by_kind, key=lambda k: -len(by_kind[k])):
        rows = by_kind[kind]
        ttl = TTL.get(kind)
        ages = [c["age_days"] for c in rows if c.get("age_days") is not None]
        exp = sum(1 for c in rows if c.get("expired"))
        print(f"{kind:<12}{len(rows):>4}{(str(ttl) if ttl else '—'):>7}"
              f"{(max(ages) if ages else '—'):>7}  {exp if exp else ''}")

    expired = [c for c in live if c.get("expired")]
    if expired:
        print(f"\n过期 {len(expired)} 条（超过该类型寿命，且没被新证据刷新）：")
        for c in sorted(expired, key=lambda x: -(x.get("age_days") or 0)):
            print(f"  [{c['kind']}·{c['ttl_days']}天·已 {c['age_days']} 天] {c['source']}: {c['head']}")
    else:
        print("\n没有过期条目。")

    if gone:
        print(f"\n最近消失的 {min(5, len(gone))} 条（从文件里被删/改写过）：")
        for c in gone[-5:]:
            print(f"  {c['removed_at']}  {c['source']}: {c['head']}")


def cmd_list(args):
    state = fold(load_events())
    rows = [c for c in state.values() if not c["removed_at"]]
    if args.source:
        rows = [c for c in rows if c["source"] == args.source]
    for c in sorted(rows, key=lambda x: (x["source"] or "", x["kind"] or "", x["key"])):
        ttl = str(c["ttl_days"]) if c["ttl_days"] else "—"
        age = str(c["age_days"]) if c.get("age_days") is not None else "—"
        print(f"{c['key']:<20}{c['source']:<7}{c['kind']:<11}{ttl:>5}{age:>5}d  {c['head']}")


def cmd_rebuild(args):
    """身份规则变了：把旧账本归档，按当前规则重建（并保留历史推断）。"""
    if LEDGER.is_file():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = LEDGER.with_name(f"{LEDGER.name}.superseded-{stamp}")
        LEDGER.rename(target)
        print(f"旧账本 → {target.name}")
    print("重建：sync …")
    cmd_sync(argparse.Namespace(apply=True))
    print("重建：backfill-history …")
    cmd_backfill(argparse.Namespace(apply=True))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_sync)
    b = sub.add_parser("backfill-history")
    b.add_argument("--apply", action="store_true")
    b.set_defaults(func=cmd_backfill)
    a = sub.add_parser("audit")
    a.set_defaults(func=cmd_audit)
    l = sub.add_parser("list")
    l.add_argument("--source", choices=("memory", "user"))
    l.set_defaults(func=cmd_list)
    r = sub.add_parser("rebuild")
    r.set_defaults(func=cmd_rebuild)
    args = ap.parse_args()
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
