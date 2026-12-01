# -*- coding: utf-8 -*-
"""降级式衰减：让记忆会过期，但先降级、再回收，绝不直接删。

第一性原理
----------
「无效过期」其实是五类完全不同的东西，混在一起就永远只能靠猜：

    ① 被推翻      同一主语出现更晚、极性相反的相似主张     → promote.py 已处理（superseded）
    ② 载体消失    项目结项、人已不在生活里                → subjects.json 的 state
    ③ 按类型半衰  状态类短、特质类长                     → HALF_LIFE
    ④ 长期零引用  没人再取它                             → 需要查询日志（暂未接，见文末）
    ⑤ 永远不可验证 单源 + 无日期                         → 沉底

本工具处理 ②③⑤，并把结果写成 `decay.json` 交给 promote.py 的渲染层执行。
这样「什么时候降级」和「怎么画卡」是两件事，各自可测。

为什么是降级不是删
------------------
直接删记忆是不可逆的赌博。所以状态往下走，正文移进「沉底」段：
还查得到、还带依据，但不再占据主张区。真正回收要等它连续几轮都沉底。

用法
    python decay.py                 # 报告
    python decay.py --apply         # 写 decay.json（再由 promote.py --rebuild 生效）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date
from pathlib import Path

APP = Path(r"D:\ai-product\workbench")
DECAY = APP / "decay.json"
SUBJECTS = APP / "subjects.json"

# 主张类型的半衰期（天）。None = 不过期。
# rule / preference / relation 是稳定的：说错一次就是事故，不该因为时间过去就自动失效。
HALF_LIFE = {
    "rule": None,
    "preference": None,
    "relation": None,
    "fact": 365,
    "decision": 180,
    "workflow": 365,
}
# 沉底还要再等这么久（= 半衰期的倍数），避免刚降一级就被埋掉
SINK_FACTOR = 2


HUB = Path(os.environ["LOCALAPPDATA"]) / "hermes" / "memory-hub"
REF_WINDOW_DAYS = 180   # 多少天内被取过算「还在用」

def load_refs():
    """引用计数：只有拉取层能测到，注入层（MEMORY/USER 整块进 prompt）测不到。
    返回 (refs, trustworthy, cold_days)。日志未满 GRACE_DAYS 时零引用不可信。"""
    try:
        sys.path.insert(0, str(HUB))
        import memory_refs
        return memory_refs.load(), memory_refs.is_trustworthy()[0], memory_refs.cold_start_days()
    except Exception as exc:
        return {}, False, None


def _refs_in_window(refs, ids):
    cutoff = date.today().toordinal() - REF_WINDOW_DAYS
    n = 0
    for rid in ids:
        st = refs.get(rid)
        if not st or not st.get("last"):
            continue
        try:
            if date.fromisoformat(st["last"][:10]).toordinal() >= cutoff:
                n += st["count"]
        except Exception:
            continue
    return n


def load_subjects():
    if not SUBJECTS.is_file():
        return {}
    try:
        return json.loads(SUBJECTS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _days_since(d):
    if not d:
        return None
    try:
        return (date.today() - date.fromisoformat(d[:10])).days
    except Exception:
        return None


def decide(subj_state, half, age, state, ref_count, refs_ok, cold_days):
    """纯判断：给定证据状态，返回 (action, reason)。

    单独抽出来是为了能测——埋在数据库循环里的判断只能靠「造数据碰运气」验证。
    action: None（不动） / "demote"（降一级） / "sink"（沉底）
    """
    stale_refs = bool(refs_ok and half and ref_count == 0 and age is not None and age > half)

    if subj_state != "active":
        return "sink", f"载体已停用（{subj_state}）"
    if stale_refs and state == "observed":
        return "sink", f"已 {age} 天、近窗零引用（引用日志已 {cold_days} 天）"
    if stale_refs:
        return "demote", f"零引用降一级（已 {age} 天无新证据、无检索）"
    if half is None:
        return None, None
    if age is None:
        return None, None
    if age > half * SINK_FACTOR:
        return "sink", f"已 {age} 天无新证据（半衰期 {half} 天）"
    if age > half and state in ("settled", "corroborated"):
        return "demote", f"已 {age} 天无新证据，降一级"
    return None, None


def plan_decay():
    """读 promote 的旁路库，算出每条主张该降到哪一级。"""
    sys.path.insert(0, str(APP))
    import promote as P

    recs = P.load_records()
    side = P.open_side()
    groups = {}
    for c, record in P.current_claims(side, recs):
        subj = P.normalize_subject(c.get("subject"))
        gate = 0.55 if subj.startswith("person:") else 0.7
        if (c.get("confidence") or 0) < gate or c.get("durability") != "durable":
            continue
        groups.setdefault(subj, []).append((c, record))
    side.close()

    subjects = load_subjects()
    refs, refs_ok, cold_days = load_refs()
    out = []
    for subj, claims in groups.items():
        subj_state = (subjects.get(subj) or {}).get("state", "active")
        for cl in P.cluster_claims(claims):
            ctype = cl["items"][0][0].get("type") or "fact"
            half = HALF_LIFE.get(ctype, 365)
            last = max([d for d in cl["days"] if d], default="")
            age = _days_since(last)
            reason = None
            target = None

            ids = [r.get("id") for _c, r in cl["items"] if r.get("id")]
            ref_count = _refs_in_window(refs, ids)
            target, reason = decide(subj_state, half, age, cl["state"],
                                    ref_count, refs_ok, cold_days)

            if target:
                out.append({"subject": subj, "claim": cl["head"], "type": ctype,
                            "state": cl["state"], "support": cl["support"],
                            "last_seen": last, "age_days": age, "refs": ref_count,
                            "action": target, "reason": reason})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    items = plan_decay()
    sink = [x for x in items if x["action"] == "sink"]
    demote = [x for x in items if x["action"] == "demote"]

    _refs, _ok, _cold = load_refs()
    print(f"引用日志：活 {_cold if _cold is not None else '—'} 天，"
          f"零引用{'可用于判断' if _ok else '暂不可判定（冷启动中）'}")
    print(f"主张总数里需要处置：沉底 {len(sink)} 条、降级 {len(demote)} 条")
    for label, group in (("沉底", sink), ("降级", demote)):
        if not group:
            continue
        print(f"\n{label}：")
        for x in group[:15]:
            print(f"  [{x['type']}·{x['age_days']}天·{x['state']}] {x['subject']}: {x['claim'][:46]}")
            print(f"      {x['reason']}")

    if not items:
        print("\n没有需要衰减的主张（半衰期都还没到）。")

    if args.apply:
        APP.mkdir(parents=True, exist_ok=True)
        payload = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "half_life": HALF_LIFE, "items": items}
        DECAY.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n已写 {DECAY.name}（{len(items)} 条）；跑 promote.py --rebuild 生效")
    else:
        print("\n(dry-run) 加 --apply 才写 decay.json")


if __name__ == "__main__":
    main()
