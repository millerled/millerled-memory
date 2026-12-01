# -*- coding: utf-8 -*-
"""个人工作台 · 采集器

把各 agent 的记忆/会话/任务汇总成一个 data.json，再渲染成单文件 app.html。
设计约束：
  * 不常驻、不开端口、不联网；跑完即退。
  * data.json 是对外契约：别的 agent 可以直接读，也可以往「tasks」里写。
  * 每个来源一个 adapter；读不到就标 disconnected，不阻塞其它来源。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP = Path(r"D:\ai-product\workbench")
HOME = Path(os.environ["LOCALAPPDATA"]) / "hermes"
VAULT = Path(os.environ["USERPROFILE"]) / "Nutstore" / "1" / "我的坚果云" / "Obsidian Vault"
USERPROFILE = Path(os.environ["USERPROFILE"])
TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TZ)

TODO = re.compile(r"明天|后天|下周|今晚|待会|马上|要去|得去|要不要|先看看|准备|安排|抽点时间|问一下|找.{1,4}问|搞定|上传")
DONE = re.compile(r"完成了|搞定了|已经做完|考完了|交上去了|通过了|结束了")


def ro(p: Path):
    return sqlite3.connect("file:" + str(p).replace("\\", "/") + "?mode=ro", uri=True, timeout=15)


# --------------------------------------------------------------- adapters
def adapter_hermes() -> dict:
    """Hermes 记忆栈：常驻记忆 + 知识网络 + 收割水位。"""
    out = {"id": "hermes", "name": "Hermes", "status": "ok", "items": []}
    try:
        mem = HOME / "memories" / "MEMORY.md"
        usr = HOME / "memories" / "USER.md"
        for label, p in (("MEMORY.md", mem), ("USER.md", usr)):
            if p.is_file():
                t = p.read_text(encoding="utf-8")
                n = len([e for e in t.split("\n§\n") if e.strip()])
                out["items"].append({"metric": label, "chars": len(t), "entries": n, "limit": 7500})
        db = HOME / "memory-hub" / "memory.sqlite"
        if db.is_file():
            con = ro(db)
            con.row_factory = sqlite3.Row
            out["records"] = con.execute("select count(*) c from records").fetchone()["c"]
            out["confirmed"] = con.execute("select count(*) c from records where status='confirmed'").fetchone()["c"]
            # 真实积压读 promoter 的旁路库：hub 的 status 只表示「复核过没有」，
            # 记录被归一化成主张后 status 仍是 source，拿它当积压会一直显示 124。
            try:
                pc = ro(Path(r"D:\ai-product\workbench\promote.sqlite"))
                out["pending"] = pc.execute(
                    "select count(*) c from triage where bin='candidate' and claim_state='pending'"
                ).fetchone()[0]
                out["promoted"] = pc.execute(
                    "select count(*) c from triage where claim_state='done'").fetchone()[0]
                pc.close()
            except Exception:
                out["pending"] = None

            out["people"] = [{"name": r["label"], "n": r["c"]} for r in con.execute(
                "select label,count(*) c from entities where type='person' group by label order by c desc limit 10")]
            rows = con.execute("select observed_at,kind,payload from records").fetchall()
            con.close()
            todos, recent = [], []
            for r in rows:
                p = json.loads(r["payload"] or "{}")
                st = p.get("statement") or ""
                day = (r["observed_at"] or "")[:10]
                if not day:
                    continue
                if TODO.search(st) and not DONE.search(st):
                    todos.append({"day": day, "kind": r["kind"], "text": st[:140], "src": "hermes"})
                recent.append({"day": day, "kind": r["kind"], "text": st[:90], "src": "hermes"})
            out["todos"] = sorted(todos, key=lambda x: x["day"], reverse=True)
            out["recent"] = sorted(recent, key=lambda x: x["day"], reverse=True)[:10]
        hs = HOME / "memory" / "harvest_state.json"
        if hs.is_file():
            st = json.loads(hs.read_text(encoding="utf-8"))
            out["watermark"] = st.get("last_msg_id")
            sdb = HOME / "state.db"
            if sdb.is_file() and st.get("last_msg_id"):
                con = ro(sdb)
                out["pending_turns"] = con.execute(
                    "select count(*) c from messages where id > ? and role='user'",
                    (int(st["last_msg_id"]),)).fetchone()[0]
                con.close()
    except Exception as exc:
        out["status"] = f"error: {type(exc).__name__}"
    return out


def adapter_vault() -> dict:
    out = {"id": "vault", "name": "Obsidian Vault", "status": "ok", "items": []}
    try:
        if not VAULT.is_dir():
            out["status"] = "disconnected"
            return out
        counts = {}
        for d in VAULT.iterdir():
            if d.is_dir() and not d.name.startswith("."):
                counts[d.name] = sum(1 for _ in d.rglob("*.md"))
        out["items"] = [{"metric": k, "notes": v} for k, v in sorted(counts.items(), key=lambda x: -x[1])[:6]]
        gen = VAULT / "个人知识网络"
        out["generated_notes"] = sum(1 for _ in gen.rglob("*.md")) if gen.is_dir() else 0
    except Exception as exc:
        out["status"] = f"error: {type(exc).__name__}"
    return out


def adapter_claude_code() -> dict:
    out = {"id": "cc", "name": "Claude Code", "status": "disconnected", "items": []}
    try:
        root = USERPROFILE / ".claude" / "projects"
        if root.is_dir():
            sessions = [p for p in root.rglob("*.jsonl")]
            if sessions:
                newest = max(sessions, key=lambda p: p.stat().st_mtime)
                out.update(status="ok", sessions=len(sessions),
                           last_active=datetime.fromtimestamp(newest.stat().st_mtime, TZ).strftime("%Y-%m-%d %H:%M"))
    except Exception as exc:
        out["status"] = f"error: {type(exc).__name__}"
    return out


def adapter_codex() -> dict:
    out = {"id": "codex", "name": "Codex", "status": "disconnected", "items": []}
    try:
        root = USERPROFILE / ".codex" / "sessions"
        if root.is_dir():
            files = [p for p in root.rglob("*") if p.is_file()]
            if files:
                newest = max(files, key=lambda p: p.stat().st_mtime)
                out.update(status="ok", sessions=len(files),
                           last_active=datetime.fromtimestamp(newest.stat().st_mtime, TZ).strftime("%Y-%m-%d %H:%M"))
    except Exception as exc:
        out["status"] = f"error: {type(exc).__name__}"
    return out


def adapter_nightly() -> dict:
    """夜间任务最近一次是否跑过。"""
    out = {"id": "nightly", "name": "夜间任务", "status": "unknown", "items": []}
    log = HOME / "logs" / "nightly.log"
    if log.is_file():
        tail = log.read_text(encoding="utf-8", errors="ignore").splitlines()[-40:]
        marks = [l for l in tail if "nightly done" in l or "nightly start" in l]
        if marks:
            out["status"] = "ok"
            out["last"] = marks[-1].strip()
    return out


def collect() -> dict:
    adapters = [adapter_hermes(), adapter_vault(), adapter_claude_code(), adapter_codex(), adapter_nightly()]
    hermes = adapters[0]
    leads = hermes.get("todos", [])
    # 正式任务来自 tasks.jsonl 账本（只追加事件）；日记里的"明天…"只是线索，不当任务
    try:
        sys.path.insert(0, str(APP))
        import tasks as taskledger
        ledger = taskledger.fold()
        tasks = []
        for tid, t in ledger.items():
            tasks.append({"id": tid, "title": t.get("title"), "project": t.get("project"),
                          "status": t["status"], "source": t.get("source"),
                          "age_days": taskledger.age_days(t), "created_at": t.get("created_at"),
                          "notes": t.get("notes"), "result": t.get("result")})
        tasks.sort(key=lambda r: (r["status"] != "active", -r["age_days"]))
    except Exception as exc:
        tasks = []
        leads = leads
        print(f"[warn] task ledger 不可用: {type(exc).__name__}", file=sys.stderr)
    return {
        "generated_at": NOW.isoformat(timespec="seconds"),
        "sources": adapters,
        "tasks": tasks,
        "leads": leads[:20],
        "recent": hermes.get("recent", []),
        "people": hermes.get("people", []),
        "health": {
            "memory": [i for i in hermes.get("items", []) if i.get("limit")],
            "records": hermes.get("records"),
            "confirmed": hermes.get("confirmed"),
            "pending": hermes.get("pending"),
            "pending_turns": hermes.get("pending_turns"),
            "watermark": hermes.get("watermark"),
            "generated_notes": adapters[1].get("generated_notes"),
        },
    }


# --------------------------------------------------------------- render
TEMPLATE = """<!doctype html><html lang="zh"><meta charset="utf-8">
<title>个人工作台</title>
<style>
:root{--bg:#121212;--panel:#191919;--fg:#e9e6e2;--dim:#8a8a8a;--line:#2b2b2b;--acc:#c9a227;--ok:#5f9e6e;--warn:#c9772b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.65 "Segoe UI","Microsoft YaHei",sans-serif}
header{padding:20px 28px;border-bottom:1px solid var(--line);display:flex;align-items:baseline;gap:14px}
h1{font-size:17px;margin:0;font-weight:600}header .t{color:var(--dim);font-size:12px}
nav{padding:0 28px;border-bottom:1px solid var(--line);display:flex;gap:18px}
nav a{color:var(--dim);text-decoration:none;padding:12px 0;font-size:13px;border-bottom:2px solid transparent}
nav a.on{color:var(--fg);border-color:var(--acc)}
main{padding:24px 28px;max-width:1180px}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.card{border:1px solid var(--line);border-radius:6px;padding:14px 16px;background:var(--panel)}
.card .k{color:var(--dim);font-size:12px}.card .v{font-size:24px;font-weight:600;margin:2px 0}
.card .s{color:var(--dim);font-size:12px}
h2{font-size:13px;color:var(--acc);margin:26px 0 10px;font-weight:600;letter-spacing:.4px}
ul{list-style:none;padding:0;margin:0}li{display:flex;gap:10px;padding:7px 0;border-bottom:1px solid var(--line)}
.d{color:var(--dim);font-size:12px;min-width:46px}.tag{font-size:11px;color:var(--dim);border:1px solid var(--line);border-radius:3px;padding:0 6px}
.pill{display:inline-block;border:1px solid var(--line);border-radius:12px;padding:3px 10px;margin:0 6px 6px 0;font-size:12px}
.pill b{color:var(--acc);margin-left:6px}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid var(--line);padding:7px 8px;text-align:left;font-size:13px}
th{color:var(--dim);font-weight:400;font-size:12px}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:6px}
.ok{background:var(--ok)}.bad{background:var(--warn)}
.muted{color:var(--dim)}
.note{border-left:2px solid var(--acc);padding:6px 12px;color:var(--dim);font-size:12px;margin-top:12px}
section{display:none}section.on{display:block}
</style>
<header><h1>个人工作台</h1><span class="t" id="stamp"></span></header>
<nav>
  <a href="#" data-t="overview" class="on">总览</a><a href="#" data-t="tasks">待办</a>
  <a href="#" data-t="people">人物</a><a href="#" data-t="sources">数据源</a>
</nav>
<main>
<section id="overview" class="on">
  <div class="grid" id="cards"></div>
  <h2>最近新增</h2><ul id="recent"></ul>
  <div class="note" id="note"></div>
</section>
<section id="tasks">
  <h2>任务（账本）</h2><ul id="tasks-list"></ul>
  <div class="note" id="tasks-note"></div>
  <h2>线索（日记里的"明天…"，未成任务）</h2><ul id="leads-list"></ul>
</section>
<section id="people"><h2>人物热度</h2><div id="people-list"></div></section>
<section id="sources"><h2>数据源</h2><table id="src-table"></table></section>
</main>
<script>
const DATA = __DATA__;
const el = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
el('stamp').textContent = '生成于 ' + DATA.generated_at.replace('T',' ');

const h = DATA.health || {};
const cards = [
  ['常驻记忆', (h.memory||[]).find(m=>m.metric==='MEMORY.md')?.chars ?? '—', '上限 7500'],
  ['用户画像', (h.memory||[]).find(m=>m.metric==='USER.md')?.chars ?? '—', '上限 7500'],
  ['知识网络', h.records ?? '—', `已确认 ${h.confirmed ?? 0} · 待归一化 ${h.pending ?? 0}`],
  ['收割欠账', h.pending_turns ?? '—', `水位 ${h.watermark ?? '—'}`],
];
el('cards').innerHTML = cards.map(([k,v,s]) =>
  `<div class="card"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div><div class="s">${esc(s)}</div></div>`).join('');

const li = (r, withSrc=false) =>
  `<li><span class="d">${esc((r.day||'').slice(5))}</span><span class="tag">${esc(r.kind||'')}</span>`
  + `<span>${esc(r.text)}</span>${withSrc && r.src ? `<span class="tag">${esc(r.src)}</span>` : ''}</li>`;

el('recent').innerHTML = (DATA.recent||[]).slice(0,10).map(r => li(r)).join('') || '<li class="muted">无</li>';
const STATUS = {active:'进行中', blocked:'阻塞', idea:'待定', done:'已完成'};
const SCLS = {active:'ok', blocked:'bad', idea:'', done:''};
el('tasks-list').innerHTML = (DATA.tasks||[]).map(t =>
  `<li><span class="dot ${SCLS[t.status]||''}"></span><span class="tag">${STATUS[t.status]||t.status}</span>`
  + `<span>${esc(t.title)}</span><span class="d">${t.project?esc(t.project):''}</span><span class="d">${t.age_days}d</span>`
  + `<span class="tag">${esc(t.source||'')}</span></li>`).join('') || '<li class="muted">账本为空</li>';
el('tasks-note').textContent = `共 ${(DATA.tasks||[]).length} 条；只有「已完成」才允许沉淀成记忆。`;
el('leads-list').innerHTML = (DATA.leads||[]).map(r => li(r, true)).join('') || '<li class="muted">无</li>';
el('people-list').innerHTML = (DATA.people||[]).map(p =>
  `<span class="pill">${esc(p.name)}<b>${p.n}</b></span>`).join('') || '<span class="muted">无</span>';
el('src-table').innerHTML = '<tr><th>来源</th><th>状态</th><th>细节</th></tr>' + (DATA.sources||[]).map(s => {
  const ok = s.status === 'ok';
  const detail = [s.records && `${s.records} 条记录`, s.sessions && `${s.sessions} 会话`,
                  s.generated_notes && `${s.generated_notes} 篇生成笔记`, s.last_active && `最近 ${s.last_active}`,
                  s.last && s.last].filter(Boolean).join(' · ');
  return `<tr><td><span class="dot ${ok?'ok':'bad'}"></span>${esc(s.name)}</td><td>${esc(s.status)}</td><td class="muted">${esc(detail)}</td></tr>`;
}).join('');
if (h.generated_notes) {
  el('note').textContent = `个人知识网络 ${h.generated_notes} 篇，人工补充 0 篇 —— 若要保留，建议改成"按需生成"。`;
}
document.querySelectorAll('nav a').forEach(a => a.onclick = e => {
  e.preventDefault();
  document.querySelectorAll('nav a').forEach(x => x.classList.remove('on'));
  document.querySelectorAll('section').forEach(x => x.classList.remove('on'));
  a.classList.add('on'); el(a.dataset.t).classList.add('on');
});
</script></html>
"""


def main() -> None:
    APP.mkdir(parents=True, exist_ok=True)
    data = collect()
    (APP / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    html = TEMPLATE.replace("__DATA__", json.dumps(data, ensure_ascii=False))
    (APP / "app.html").write_text(html, encoding="utf-8")
    h = data["health"]
    print(f"data.json  → {APP / 'data.json'}")
    print(f"app.html   → {APP / 'app.html'}")
    print(f"sources: " + ", ".join(f"{s['name']}={s['status']}" for s in data["sources"]))
    print(f"memory={h['records']} pending={h['pending']} tasks={len(data['tasks'])} turns={h['pending_turns']}")


if __name__ == "__main__":
    main()
