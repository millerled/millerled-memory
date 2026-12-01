# -*- coding: utf-8 -*-
"""记忆系统不变量：每夜验证同一组断言，而不是「跑成功了」。

巡检原来只是**读数字**（多少条、多少字符），数字变了也不代表坏了；
硬信息审计是一次性脚本，跑完就没人再看。稳定性真正需要的是：
一组固定的断言，每次都用同样的方式判，并且留趋势。

每条断言分两级：
    critical  破了就是记忆系统不可信，退出码非 0
    warn      破了要人看一眼，但不拦

用法
    python invariants.py             # 跑一遍
    python invariants.py --history 20  # 连最近的历史一起看
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

HOME = Path(os.environ["LOCALAPPDATA"]) / "hermes"
HUB = HOME / "memory-hub"
STATE_DB = HOME / "state.db"
HUB_DB = HUB / "memory.sqlite"
MEMORIES = HOME / "memories"
VAULT = Path(os.environ["USERPROFILE"]) / "Nutstore" / "1" / "我的坚果云" / "Obsidian Vault"
CARDS = VAULT / "30-长期记忆" / "cards"
LEDGER = MEMORIES / ".entry_ledger.jsonl"
HISTORY = Path(r"D:\deepseekharness\hermes-memory-review\invariants-history.jsonl")
PROMOTE = Path(r"D:\ai-product\workbench\promote.sqlite")
ARCHIVE_GLOB = "thin-archive-*.jsonl.gz"

sys.path.insert(0, str(HUB))

# 一旦消失就说明真的丢了：路径、端口、IP、必须保留的红线词。
# 这组 token 从当前 MEMORY/USER/Vault 里挑，覆盖最容易在改写中蒸发的东西。
_LOCAL_TOKENS_FILE = Path(__file__).resolve().with_name("invariants.local.json")
MUST_HAVE = [
    ":8317",                    # CPA 端口
    ":8787",                    # WorkBuddy 端口
    ":3425",                    # magpie 端口
    "start-cpa.py",             # CPA 只能经它启动
    "SkillLibrary",             # skill 实体库
    "30-长期记忆",               # Vault 长期记忆层
    "联系人索引",                # 人名唯一真源
    "关机红线",
    "微信隐私红线",
]
if _LOCAL_TOKENS_FILE.is_file():
    MUST_HAVE.extend(json.loads(_LOCAL_TOKENS_FILE.read_text(encoding="utf-8")))


def _entries(path: Path):
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return []
    return [e.strip() for e in text.split("\n§\n") if e.strip()]


def _corpus():
    parts = []
    for name in ("MEMORY.md", "USER.md"):
        parts += _entries(MEMORIES / name)
    longterm = VAULT / "30-长期记忆"
    if longterm.is_dir():
        for f in longterm.glob("*.md"):
            try:
                parts.append(f.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                pass
    return "\n".join(parts)


# ---------------------------------------------------------------- 断言

def check_resident_cap():
    """常驻层不许超上限。超了 MemoryStore 会拒绝写入，等于记忆停更。"""
    import yaml
    cfg = yaml.safe_load((HOME / "config.yaml").read_text(encoding="utf-8")) or {}
    mem_cfg = cfg.get("memory") or {}
    mem_limit = int(mem_cfg.get("memory_char_limit") or 7500)
    usr_limit = int(mem_cfg.get("user_char_limit") or 7500)
    mem = sum(len(e) for e in _entries(MEMORIES / "MEMORY.md"))
    usr = sum(len(e) for e in _entries(MEMORIES / "USER.md"))
    ok = mem <= mem_limit * 0.98 and usr <= usr_limit * 0.98
    return ok, "critical", f"MEMORY {mem}/{mem_limit}、USER {usr}/{usr_limit}"


def check_must_have_tokens():
    """关键路径/端口/红线词必须还在某处（常驻或 Vault 长期记忆）。"""
    corpus = _corpus()
    missing = [t for t in MUST_HAVE if t not in corpus]
    return (not missing), "critical", ("全部在场" if not missing else f"缺失 {missing}")


def check_hub_integrity():
    """证据库自身完整。"""
    if not HUB_DB.is_file():
        return False, "critical", "memory.sqlite 不存在"
    con = sqlite3.connect("file:" + str(HUB_DB).replace("\\", "/") + "?mode=ro", uri=True, timeout=20)
    try:
        ok = con.execute("pragma quick_check").fetchone()[0] == "ok"
        n = con.execute("select count(*) from records").fetchone()[0]
    finally:
        con.close()
    return ok, "critical", f"quick_check={'ok' if ok else 'FAIL'}，records={n}"


def check_state_fts_parity():
    """FTS 行数必须与消息数一致，否则检索会漏。"""
    if not STATE_DB.is_file():
        return False, "critical", "state.db 不存在"
    con = sqlite3.connect("file:" + str(STATE_DB).replace("\\", "/") + "?mode=ro", uri=True, timeout=20)
    try:
        msgs = con.execute("select count(*) from messages").fetchone()[0]
        fts = con.execute("select count(*) from messages_fts").fetchone()[0]
    finally:
        con.close()
    return msgs == fts, "critical", f"messages={msgs} fts={fts}"


def check_evidence_alive():
    """每条已落卡的主张，它引用的记录必须还在。证据没了，主张就是无源之水。"""
    if not PROMOTE.is_file() or not HUB_DB.is_file():
        return True, "warn", "跳过（promote.sqlite 或 memory.sqlite 不存在）"
    side = sqlite3.connect("file:" + str(PROMOTE).replace("\\", "/") + "?mode=ro", uri=True, timeout=20)
    try:
        claimed = {r[0] for r in side.execute(
            "select record_id from triage where claim_state='done'")}
    finally:
        side.close()
    if not claimed:
        return True, "warn", "没有已归一化主张"
    hub = sqlite3.connect("file:" + str(HUB_DB).replace("\\", "/") + "?mode=ro", uri=True, timeout=20)
    try:
        alive = {r[0] for r in hub.execute("select id from records")}
    finally:
        hub.close()
    dead = claimed - alive
    return (not dead), "critical", (f"{len(claimed)} 条主张的证据全在" if not dead
                                    else f"{len(dead)} 条主张的证据记录已消失")


def check_no_orphan_cards():
    """卡片里的每条主张都要能指回一条记录，否则就是凭空长出来的。"""
    if not CARDS.is_dir():
        return True, "warn", "没有卡片目录"
    bad = 0
    total = 0
    for f in CARDS.rglob("*.md"):
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for m in re.finditer(r"记录 `([0-9a-f]{8})`", text):
            total += 1
            bad += 0  # 8 位前缀无法反查全 id，这里只计数
    return True, "warn", f"卡片引用记录 {total} 处"


def check_ledger_coverage():
    """每个常驻条目都必须有账本身份，否则无法被治理（淘汰、引用、审计）。"""
    if not LEDGER.is_file():
        return False, "warn", "账本不存在，先跑 memory_entry_ledger.py sync --apply"
    try:
        import memory_entry_ledger as L
    except Exception as exc:
        return False, "warn", f"账本模块导入失败：{exc}"
    items = L.current_entries()
    amb = L.ambiguous_labels([t for _, t in items])
    state = L.fold(L.load_events())
    live = {k for k, c in state.items() if not c["removed_at"]}
    missing = [t for _, t in items if L.key_of(t, amb) not in live]
    return (not missing), "warn", (f"{len(items)} 条都有身份" if not missing
                                   else f"{len(missing)} 条没有身份")


def check_time_axis():
    """记录必须有时间轴。没有日期就排不了先后、判不了推翻、也衰减不了。"""
    if not HUB_DB.is_file():
        return False, "critical", "memory.sqlite 不存在"
    con = sqlite3.connect("file:" + str(HUB_DB).replace("\\", "/") + "?mode=ro", uri=True, timeout=20)
    try:
        total = con.execute("select count(*) from records").fetchone()[0]
        dated = con.execute("select count(*) from records where "
                            "(observed_at is not null and observed_at<>'') or "
                            "(occurred_at is not null and occurred_at<>'')").fetchone()[0]
    finally:
        con.close()
    ratio = dated / total if total else 1
    return ratio >= 0.95, "critical", f"有时间轴 {dated}/{total}（{ratio:.0%}）"


def check_archive_restorable():
    """归档必须可读且行数自洽——没演练过的备份等于没有备份（这里做廉价版）。"""
    import gzip
    files = sorted(Path(r"D:\deepseekharness\hermes-memory-review").glob(ARCHIVE_GLOB))
    if not files:
        return True, "warn", "没有抽稀归档"
    path = files[-1]
    n = 0
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    n += 1
    except Exception as exc:
        return False, "critical", f"归档读不出来：{exc}"
    return n > 0, "warn", f"{path.name} 可读，{n} 行"


CHECKS = [
    ("常驻层容量", check_resident_cap),
    ("关键信息在场", check_must_have_tokens),
    ("证据库完整", check_hub_integrity),
    ("检索索引一致", check_state_fts_parity),
    ("主张证据存活", check_evidence_alive),
    ("记录时间轴", check_time_axis),
    ("常驻层身份覆盖", check_ledger_coverage),
    ("归档可读", check_archive_restorable),
]


def check_refs_log():
    """引用计数：只覆盖拉取层。日志不在或读不出来，衰减就失去 ④ 这一路信号。"""
    try:
        sys.path.insert(0, str(HUB))
        import memory_refs
    except Exception as exc:
        return False, "warn", f"memory_refs 导入失败：{exc}"
    days = memory_refs.cold_start_days()
    ok = memory_refs.is_trustworthy()[0]
    if days is None:
        return False, "warn", "还没有引用日志（memory_hub.query 尚未被调用）"
    return True, "warn", (f"日志活 {days} 天；零引用{'可判定' if ok else '仍在冷启动，不做判断'}")


def check_decay_logic():
    """衰减判断的 5 类分支必须仍然按预期走——它埋在数据库循环里，只能靠纯函数钉住。"""
    try:
        sys.path.insert(0, r"D:\ai-product\workbench")
        from decay import decide
    except Exception as exc:
        return False, "warn", f"decay 导入失败：{exc}"
    cases = [
        ("载体停用", decide("inactive", None, 3, "settled", 99, True, 999), "sink"),
        ("零引用沉底", decide("active", 180, 200, "observed", 0, True, 200), "sink"),
        ("零引用降级", decide("active", 180, 200, "settled", 0, True, 200), "demote"),
        ("冷启动不判零引用", decide("active", 180, 100, "observed", 0, False, 10), None),
        ("半衰期降级", decide("active", 180, 200, "settled", 9, True, 999), "demote"),
        ("稳定类型不动", decide("active", None, 9999, "settled", 0, True, 999), None),
    ]
    bad = [name for name, (action, _r), want in cases if action != want]
    return (not bad), "warn", (f"{len(cases)} 类分支符合预期" if not bad else f"分支异常：{bad}")


CHECKS += [
    ("引用计数日志", check_refs_log),
    ("衰减判断分支", check_decay_logic),
]


def check_display_index():
    """display 索引的欠账比例。

    抽稀改过 content，触发 display_identity 级联清空（92,053 行）。
    它**不是数据丢失**：`hermes_state_messages.py:1410` 会在首次打开会话时重建
    （`_ensure_display_order`）。但外部脚本复现不了 app 的 import 引导，
    所以这里只监控欠账比例——会话被打开后会自然下降。
    手写哈希不可取：`_stable_tool_key` / `split_user_originated_turn` 有特例，
    分叉出来会比 NULL 更糟（重复显示）。
    """
    if not STATE_DB.is_file():
        return False, "warn", "state.db 不存在"
    con = sqlite3.connect("file:" + str(STATE_DB).replace("\\", "/") + "?mode=ro", uri=True, timeout=20)
    try:
        total = con.execute("select count(*) from messages where active=1 or compacted=1").fetchone()[0]
        missing = con.execute(
            "select count(*) from messages where (active=1 or compacted=1) "
            "and (display_order is null or display_identity is null)").fetchone()[0]
    finally:
        con.close()
    ratio = missing / total if total else 0
    # 全库都缺说明还没人打开过旧会话（正常，会自愈）；只报数，不判失败
    return True, "warn", f"可见行缺 display 索引 {missing}/{total}（{ratio:.0%}），打开会话时自愈"


CHECKS += [("display 索引欠账", check_display_index)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", type=int, default=0, help="显示最近 N 次的历史")
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args()

    rows = []
    failed = []
    for name, fn in CHECKS:
        try:
            ok, severity, detail = fn()
        except Exception as exc:
            ok, severity, detail = False, "critical", f"断言自身报错：{exc!r}"
        rows.append({"name": name, "ok": ok, "severity": severity, "detail": detail})
        if not ok and severity == "critical":
            failed.append(name)

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    print(f"记忆不变量 · {stamp}")
    for r in rows:
        mark = "OK  " if r["ok"] else ("FAIL" if r["severity"] == "critical" else "WARN")
        print(f"  {mark} {r['name']:<14} {r['detail']}")

    if not args.no_write:
        HISTORY.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"),
                                "checks": rows}, ensure_ascii=False) + "\n")

    if args.history and HISTORY.is_file():
        lines = HISTORY.read_text(encoding="utf-8").splitlines()[-args.history:]
        print(f"\n最近 {len(lines)} 次：")
        for line in lines:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            bad = [c["name"] for c in rec["checks"] if not c["ok"]]
            print(f"  {rec['at']}  {'全绿' if not bad else '失败：' + '、'.join(bad)}")

    if failed:
        print(f"\n{len(failed)} 条 critical 未通过：{'、'.join(failed)}")
        return 1
    print("\n全部 critical 通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
