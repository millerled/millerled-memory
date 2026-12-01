# -*- coding: utf-8 -*-
"""把已有记录的正文过一遍去语气词。

只动 payload 里的 `statement` 与由它派生的 `title`；
`evidence[].quote` 是原文证据，一个字节都不改——所以清理之后仍然能逐字回溯。

用法：
    python clean_records.py            # dry-run
    python clean_records.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path(os.environ["LOCALAPPDATA"]) / "hermes"
HUB = HOME / "memory-hub"
DB = HUB / "memory.sqlite"
sys.path.insert(0, str(HUB))

from memory_semantics import source_excerpt_title, statement_grounded, strip_filler  # noqa: E402


def provider(name="magpie-server"):
    import yaml
    cfg = yaml.safe_load(open(HOME / "config.yaml", encoding="utf-8"))
    p = (cfg.get("providers") or {}).get(name) or {}
    if not p.get("base_url"):
        for c in cfg.get("custom_providers") or []:
            if c.get("name") == name:
                p = c
                break
    return p.get("base_url"), p.get("api_key"), (p.get("models") or ["auto/deepseek-v4.1-flash"])[0]


REWRITE_PROMPT = """把这段语音转写整理成通顺的中文。

只做三件事：去掉语气词和口误、补上标点、把断句连成完整句子。

硬约束（违反会导致结果被丢弃）：
1. 除了删掉语气词，**不要改动任何一个原有的字**。识别错的字、看不懂的词，原样留着。
   不要把「营运」改成「运动」，不要把「一律图书馆」改成「一律去图书馆」，不要补主语。
2. 不许增加原文没有的事实、数字、人名或评价。
3. 不许改变主语、限定条件和时态。

只输出整理后的一段纯文本，一行，不要解释、不要加引号。"""


def _backup_db(prefix: str, keep: int = 5) -> Path:
    bak = DB.with_name(f"memory.sqlite.bak-{prefix}-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(DB, bak)
    existing = sorted(DB.parent.glob(f"memory.sqlite.bak-{prefix}-*"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in existing[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass
    return bak


def is_wall(text: str) -> bool:
    """无标点的长段：>150 字且每百字标点少于 1.2 个。"""
    if len(text) < 150:
        return False
    punct = len(re.findall(r"[，。！？、；：,!?;:]", text))
    return punct / max(1, len(text)) * 100 < 1.2


def rewrite(base, key, model, text):
    body = {"model": model,
            "messages": [{"role": "system", "content": REWRITE_PROMPT},
                         {"role": "user", "content": text}],
            "temperature": 0.2, "max_tokens": 800}
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read().decode("utf-8"))
    return (data["choices"][0]["message"]["content"] or "").strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--show", type=int, default=8)
    ap.add_argument("--rewrite", action="store_true",
                    help="对无标点长段调模型重写成通顺句子（校验不过就保留原文）")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = con.execute("select id, payload from records").fetchall()
    print(f"记录 {len(rows)} 条")

    changed = []
    saved = 0
    for r in rows:
        try:
            d = json.loads(r["payload"] or "{}")
        except Exception:
            continue
        st = d.get("statement") or ""
        if not st:
            continue
        clean = strip_filler(st)
        if clean == st:
            continue
        saved += max(0, len(st) - len(clean))
        changed.append((r["id"], d, st, clean))

    print(f"需要清理 {len(changed)} 条，预计少 {saved} 字"
          f"（平均 {saved / max(1, len(changed)):.1f} 字/条）")
    for rid, d, old, new in changed[: args.show]:
        print(f"\n  {rid[:8]}")
        print(f"    旧: {old[:120]}")
        print(f"    新: {new[:120]}")

    if args.rewrite:
        base, key, model = provider()
        if not base:
            print("找不到 magpie-server 配置")
            con.close()
            return
        walls = []
        for r2 in con.execute("select id, payload from records"):
            try:
                d2 = json.loads(r2["payload"] or "{}")
            except Exception:
                continue
            st2 = d2.get("statement") or ""
            if is_wall(st2):
                walls.append((r2["id"], d2, st2))
        print(f"\n无标点长段 {len(walls)} 条，用 {base} 重写")
        if not walls:
            print("\n重写 0 条，校验不过 0 条")
            con.close()
            return
        if not args.apply:
            print("(dry-run) 加 --apply 才写回")
            con.close()
            return
        con.close()
        bak2 = _backup_db("before-rewrite")
        print(f"备份 → {bak2.name}")
        con = sqlite3.connect(DB)
        con.row_factory = sqlite3.Row
        occ = 0
        rejected = 0
        for rid, d, st in walls:
            ev = d.get("evidence") or []
            quote = (ev[0].get("quote") if ev else "") or ""
            unit = ""
            if ev and ev[0].get("unit_id"):
                row = con.execute("select content from units where id=?", (ev[0]["unit_id"],)).fetchone()
                unit = (row["content"] if row else "") or ""
            try:
                new = rewrite(base, key, model, st)
            except Exception as exc:
                print(f"  {rid[:8]} 调用失败：{exc}")
                continue
            new = strip_filler(new.splitlines()[0] if new else "")
            if not new or not statement_grounded(new, [quote or st], unit, 0.75):
                rejected += 1
                print(f"  {rid[:8]} 校验不过，保留原文")
                continue
            d["statement"] = new
            title, truncated = source_excerpt_title(new)
            d["title"] = title
            d["title_truncated"] = truncated
            d["rewritten_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            con.execute("update records set payload=? where id=?",
                        (json.dumps(d, ensure_ascii=False), rid))
            con.commit()
            occ += 1
            print(f"  {rid[:8]} → {new[:60]}")
        print(f"\n重写 {occ} 条，校验不过 {rejected} 条")
        con.close()
        return

    if not args.apply:
        print("\n(dry-run) 加 --apply 才执行")
        con.close()
        return

    if not changed:
        con.close()
        print("清理完成 0 条，少 0 字")
        return

    con.close()
    bak = _backup_db("before-filler-clean")
    print(f"\n备份 → {bak.name}")

    con = sqlite3.connect(DB)
    cur = con.cursor()
    for rid, d, old, new in changed:
        d["statement"] = new
        title, truncated = source_excerpt_title(new)
        d["title"] = title
        d["title_truncated"] = truncated
        d["filler_cleaned_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        cur.execute("update records set payload=? where id=?", (json.dumps(d, ensure_ascii=False), rid))
    con.commit()
    con.close()
    print(f"清理完成 {len(changed)} 条，少 {saved} 字")


if __name__ == "__main__":
    main()
