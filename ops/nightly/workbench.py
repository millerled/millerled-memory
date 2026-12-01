# -*- coding: utf-8 -*-
"""生成「记忆工作台」：一页看清记忆健康、项目状态、待办、人物热度。

输出两份：
  * 工作台.md   —— Obsidian 里可读、可双链
  * 工作台.html —— 浏览器打开，带折叠与配色

数据全部来自现有真源，不臆造：
  memory-hub/memory.sqlite、memories/MEMORY.md|USER.md、memory/*.json、
  state.db（只读计数）、Vault 目录存在性。
"""
import io
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path(os.environ["LOCALAPPDATA"]) / "hermes"
VAULT = Path(os.environ["USERPROFILE"]) / "Nutstore" / "1" / "我的坚果云" / "Obsidian Vault"
OUT_MD = VAULT / "30-长期记忆" / "工作台.md"
OUT_HTML = Path(r"D:\deepseekharness\hermes-memory-review\工作台.html")
TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TZ)

TODO = re.compile(r"明天|后天|下周|今晚|待会|马上|要去|得去|要不要|先看看|准备|安排|抽点时间|问一下|找.{1,4}问|搞定|上传")
DONE = re.compile(r"完成了|搞定了|已经做完|考完了|交上去了|通过了|结束了")


def ro(p):
    return sqlite3.connect("file:" + str(p).replace("\\", "/") + "?mode=ro", uri=True, timeout=15)


def resident(name):
    p = HOME / "memories" / name
    if not p.is_file():
        return 0, 0
    t = io.open(p, encoding="utf-8").read()
    return len(t), len([e for e in t.split("\n§\n") if e.strip()])


def hub_stats():
    db = HOME / "memory-hub" / "memory.sqlite"
    if not db.is_file():
        return {}
    con = ro(db)
    con.row_factory = sqlite3.Row
    s = {}
    s["records"] = con.execute("select count(*) c from records").fetchone()["c"]
    s["confirmed"] = con.execute("select count(*) c from records where status='confirmed'").fetchone()["c"]
    # 真实积压读 promoter 的旁路库：hub 的 status 只表示「复核过没有」，
    # 记录被归一化成主张后 status 仍是 source，拿它当积压会一直显示 124。
    try:
        pc = ro(Path(r"D:\ai-product\workbench\promote.sqlite"))
        s["pending"] = pc.execute(
            "select count(*) c from triage where bin='candidate' and claim_state='pending'"
        ).fetchone()[0]
        s["promoted"] = pc.execute(
            "select count(*) c from triage where claim_state='done'").fetchone()[0]
        pc.close()
    except Exception:
        s["pending"] = None

    s["sources"] = con.execute("select count(*) c from sources where present=1").fetchone()["c"]
    rows = con.execute("select observed_at,kind,payload,status from records").fetchall()
    con.close()
    todos, recent = [], []
    for r in rows:
        p = json.loads(r["payload"] or "{}")
        st = p.get("statement") or ""
        day = (r["observed_at"] or "")[:10]
        if day and TODO.search(st) and not DONE.search(st):
            todos.append({"day": day, "kind": r["kind"], "text": st[:120]})
        if day >= (NOW - timedelta(days=14)).strftime("%Y-%m-%d"):
            recent.append({"day": day, "kind": r["kind"], "text": st[:80]})
    s["todos"] = sorted(todos, key=lambda x: x["day"], reverse=True)[:12]
    s["todo_total"] = len(todos)
    s["recent"] = sorted(recent, key=lambda x: x["day"], reverse=True)[:8]
    return s


def people():
    db = HOME / "memory-hub" / "memory.sqlite"
    if not db.is_file():
        return []
    con = ro(db)
    con.row_factory = sqlite3.Row
    rows = con.execute("select label,count(*) c from entities where type='person' group by label order by c desc limit 8").fetchall()
    con.close()
    return [(r["label"], r["c"]) for r in rows]


def harvest_state():
    s = {}
    for name in ("harvest_state.json",):
        p = HOME / "memory" / name
        if p.is_file():
            s.update(json.loads(p.read_text(encoding="utf-8")))
    d = HOME / "memory" / "daily_status.json"
    if d.is_file():
        st = json.loads(d.read_text(encoding="utf-8"))
        s["last_ok"] = st.get("finished_at")
        s["status"] = st.get("status")
    state_db = HOME / "state.db"
    if state_db.is_file() and s.get("last_msg_id"):
        try:
            con = ro(state_db)
            s["turns_pending"] = con.execute(
                "select count(*) c from messages where id > ? and role='user'",
                (int(s["last_msg_id"]),)).fetchone()[0]
            con.close()
        except Exception:
            pass
    return s


def vault_stats():
    gen = VAULT / "个人知识网络"
    n = len(list(gen.rglob("*.md"))) if gen.is_dir() else 0
    return {"gen_notes": n, "gen_dir": str(gen)}


def build():
    mem_c, mem_e = resident("MEMORY.md")
    usr_c, usr_e = resident("USER.md")
    h = hub_stats()
    hv = harvest_state()
    v = vault_stats()
    ppl = people()

    todos = h.get("todos", [])
    active = todos[:8]                      # 最近提出的 8 条，不再用绝对日期过滤
    stale = todos[8:]
    newest_day = max([t["day"] for t in todos], default="") or "—"
    gap_days = (NOW.date() - datetime.strptime(newest_day, "%Y-%m-%d").date()).days if newest_day != "—" else None

    md = [f"# 记忆工作台\n", f"> 生成于 {NOW:%Y-%m-%d %H:%M}｜自动刷新，不用手改\n"]
    md.append("## 一、记忆健康\n")
    md.append("| 指标 | 值 | 判读 |\n| --- | --- | --- |")
    md.append(f"| 常驻 MEMORY | {mem_c} 字 / {mem_e} 条 | 上限 7500，余量 {7500-mem_c} |")
    md.append(f"| 常驻 USER | {usr_c} 字 / {usr_e} 条 | 上限 7500，余量 {7500-usr_c} |")
    md.append(f"| 知识网络 | {h.get('records',0)} 条（已确认 {h.get('confirmed',0)}） | 待归一化 {h.get('pending',0)} 条 |")
    md.append(f"| 收割水位 | {hv.get('last_msg_id','—')} | 欠 {hv.get('turns_pending','?')} 个用户回合 |")
    md.append(f"| 上次每日成功 | {(hv.get('last_ok') or '—')[:16]} | {hv.get('status','—')} |")
    md.append(f"| 生成笔记 | {v['gen_notes']} 篇 | 人工补充 0 篇（只写不读）|")

    md.append("\n## 二、待办（最近提出）\n")
    if gap_days is not None:
        md.append(f"> 最新一条待办来自 **{gap_days} 天前**（{newest_day}），日记/会话已有一段时间没进新料。\n")
    if active:
        for t in active:
            md.append(f"- `{t['day']}` {t['text']}")
    else:
        md.append("- 没有待办线索")
    if stale:
        md.append(f"\n> 另有 {len(stale)} 条更早的待办线索未结案（多为日记里的\"明天…\"，已过期）。")

    md.append("\n## 三、最近新增记忆（按观察日期）\n")
    for r in h.get("recent", [])[:8]:
        md.append(f"- `{r['day']}` **{r['kind']}** {r['text']}")
    if not h.get("recent"):
        md.append("- 无（近 14 天没有新记录，需要先跑收割）")

    md.append("\n## 四、人物热度（按记录数）\n")
    md.append("、".join(f"{n}({c})" for n, c in ppl) if ppl else "- 无")

    md.append("\n## 五、下一班自动动作（每天 00:00）\n")
    md.append("1. 收割新会话（云端 magpie-server，按会话、幂等）")
    md.append("2. 分诊：合并重复、标记冲突、归档过期待办")
    md.append("3. 重算本页")
    OUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")

    # ---------- HTML ----------
    def esc(s):
        return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

    cards = [
        ("常驻记忆", f"{mem_c}<span class='u'>/7500</span>", f"{mem_e} 条 · 余量 {7500-mem_c}"),
        ("用户画像", f"{usr_c}<span class='u'>/7500</span>", f"{usr_e} 条 · 余量 {7500-usr_c}"),
        ("知识网络", str(h.get("records", 0)), f"已确认 {h.get('confirmed',0)} · 待归一化 {h.get('pending',0)}"),
        ("收割欠账", f"{hv.get('turns_pending','?')}", f"水位 {hv.get('last_msg_id','—')}"),
    ]
    health = "".join(
        f"<div class='card'><div class='k'>{esc(k)}</div><div class='v'>{v_}</div><div class='s'>{esc(s)}</div></div>"
        for k, v_, s in cards)

    todo_html = "".join(
        f"<li><span class='d'>{esc(t['day'][5:])}</span><span class='tag'>{esc(t['kind'])}</span>"
        f"<span class='t'>{esc(t['text'])}</span></li>" for t in active[:8]) or "<li class='muted'>近期无新待办</li>"
    recent_html = "".join(
        f"<li><span class='d'>{esc(r['day'][5:])}</span><span class='tag'>{esc(r['kind'])}</span>"
        f"<span class='t'>{esc(r['text'])}</span></li>" for r in h.get("recent", [])[:8]) or "<li class='muted'>无</li>"
    ppl_html = "".join(f"<span class='pill'>{esc(n)}<b>{c}</b></span>" for n, c in ppl) or "<span class='muted'>无</span>"

    html = f"""<!doctype html><meta charset="utf-8"><title>记忆工作台</title>
<style>
:root{{--bg:#141414;--fg:#e8e6e3;--dim:#8b8b8b;--line:#2a2a2a;--acc:#c8a24a}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.7 "Segoe UI","Microsoft YaHei",sans-serif;padding:28px 32px}}
h1{{font-size:19px;margin:0 0 4px;font-weight:600}}
.sub{{color:var(--dim);font-size:12px;margin-bottom:22px}}
.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:26px}}
.card{{border:1px solid var(--line);border-radius:6px;padding:14px 16px;background:#1a1a1a}}
.k{{color:var(--dim);font-size:12px}}.v{{font-size:26px;font-weight:600;margin:2px 0}}
.u{{font-size:12px;color:var(--dim);font-weight:400}}.s{{color:var(--dim);font-size:12px}}
h2{{font-size:14px;margin:26px 0 10px;color:var(--acc);font-weight:600;letter-spacing:.5px}}
ul{{list-style:none;padding:0;margin:0}}
li{{display:flex;gap:10px;padding:6px 0;border-bottom:1px solid var(--line);align-items:baseline}}
.d{{color:var(--dim);font-size:12px;min-width:44px}}
.tag{{font-size:11px;color:var(--dim);border:1px solid var(--line);border-radius:3px;padding:0 6px}}
.t{{flex:1}}.muted{{color:var(--dim)}}
.pill{{display:inline-block;border:1px solid var(--line);border-radius:12px;padding:3px 10px;margin:0 6px 6px 0;font-size:12px}}
.pill b{{color:var(--acc);margin-left:6px}}
.note{{border-left:2px solid var(--acc);padding:6px 12px;color:var(--dim);font-size:12px;margin-top:10px}}
</style>
<h1>记忆工作台</h1>
<div class="sub">生成于 {NOW:%Y-%m-%d %H:%M}　·　每天 00:00 自动刷新　·　数据源：memory-hub / MEMORY.md / USER.md / harvest_state</div>
<div class="grid">{health}</div>
<h2>待办（最近提出）</h2><ul>{todo_html}</ul>
<div class="note">最新一条来自 {gap_days if gap_days is not None else '—'} 天前（{newest_day}）；另有 {len(stale)} 条更早的未结案，多为日记里的"明天…"，等待归档。</div>
<h2>最近新增记忆</h2><ul>{recent_html}</ul>
<h2>人物热度</h2><div>{ppl_html}</div>
<h2>生成物</h2>
<div class="note">个人知识网络 {v['gen_notes']} 篇，人工补充 0 篇。若要保留，建议改为"按需生成"。</div>
"""
    OUT_HTML.write_text(html, encoding="utf-8")
    print("md   →", OUT_MD)
    print("html →", OUT_HTML)
    print(f"summary: mem={mem_c} usr={usr_c} records={h.get('records')} pending={h.get('pending')} "
          f"todos={h.get('todo_total')} active={len(active)} pending_turns={hv.get('turns_pending')}")


if __name__ == "__main__":
    build()
