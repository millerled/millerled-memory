# -*- coding: utf-8 -*-
"""记忆提升器：把 461 条「记录」推过终点线。

为什么以前一直是 0 提升
----------------------
三个原因叠在一起，缺一个都不会卡死：

1. 上游抽出来的不是「事实」，是**逐字转写的口语引句**。带「嗯 / 呃 / 我操 / 一哭一抽」的
   长句没法直接进卡，只能进日记。引句能当证据，不能当知识。
2. 每一条都被要求「人工确认」。461 条不是可复核的量，于是永远没人确认，
   而 `status` 只有 source / confirmed 两个值 —— 没有「这条已经处理完、不用再看」的终点。
   于是积压不是「活没干」，是「没有终点线」。
3. 20 个 memory_*.py 全是只读体检。量体温安全且无法被证伪，下判断会错。
   系统于是积累了仪表盘，没装方向盘。

这一版怎么改
------------
分档是**确定性**的（不花 token，可复现）：先按「谁说 / 什么形状」把 461 条切成
meta / fragment / diary / quotable 四堆。只有 quotable 这一小堆交给模型做「引句 → 主张」
的归一化，产出一张几十行的清单，而不是 461 行的待办。

每一档都有**终点状态**，写进旁路库 promote.sqlite：处理过的记录不会再回到队列。
证据库（memory.sqlite）一个字不改，所以这一步永远不会破坏原文。

用法：
    python promote.py --plan        # 只分档，出报告
    python promote.py --extract     # 对 quotable 调模型抽主张（云 magpie）
    python promote.py --apply       # 主张并进 cards/（每条带依据与置信）
    python promote.py --status      # 看积压还剩多少
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
import uuid
from pathlib import Path

HOME = Path(os.environ["LOCALAPPDATA"]) / "hermes"
HUB = HOME / "memory-hub" / "memory.sqlite"
SIDE = Path(r"D:\ai-product\workbench\promote.sqlite")
VAULT = Path(os.environ["USERPROFILE"]) / "Nutstore" / "1" / "我的坚果云" / "Obsidian Vault"
CARDS = VAULT / "30-长期记忆" / "cards"
OUT = Path(r"D:\deepseekharness\hermes-memory-review")

META_RE = re.compile(
    r"memory-hub|收割|候选|抽稀|工作记录|本次工作|每日任务|每日入口|夜间任务|"
    r"GitHub 观察|部署|迁移|契约|审查|评审|备份|脚本|memory\.sqlite|个人知识网络|"
    r"程序|任务已经注册|已验证：|实现保持|目录继续保留|不自动写入|"
    # 流水自身的调度/批次语言，也是在描述系统而不是描述人
    r"重复调度|待处理进度|阶段失败|批次|水位|幂等|每日流程|待处理片段"
)
FRAG_RE = re.compile(r"^[\s\-•·*]*[^。！？]{0,60}[；;]$")
FILLER_RE = re.compile(r"(嗯|呃|啊|我操|哎呀|就是就是|那个那个)")
FIRST_RE = re.compile(r"^(我|其实我|感觉|今天|昨天|昨晚|今晚|明天|唉)")
CLAIM_RE = re.compile(
    r"必须|不要|禁止|一律|绝不|严禁|只能用|别用|红线|"
    r"偏好|喜欢|不喜欢|习惯|抗拒|讨厌|过敏|作息|口味|"
    r"原则|教训|坑|不要再|下次|以后都"
)

sys.path.insert(0, str(HOME / "memory-hub"))


# ---------------------------------------------------------------- 旁路库

def open_side():
    SIDE.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(SIDE)
    con.execute("""create table if not exists triage(
        record_id text primary key, digest text, kind text, bin text,
        reason text, chars integer, voice text, claim_json text,
        claim_state text, card text, at text)""")
    con.execute("create index if not exists idx_bin on triage(bin)")
    con.commit()
    return con


def digest(s: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", "", s).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 读取

def load_records():
    from memory_hub import MemoryHub
    from memory_freshness import FreshnessChecker

    hub = MemoryHub(HUB.with_name("config.json"), initialize=False)
    checker = FreshnessChecker(hub)
    out = []
    with hub.read_connect() as con:
        for r in con.execute("select * from records where status <> 'superseded'"):
            d = json.loads(r["payload"] or "{}")
            if not checker.verify_record(con, r, d)["current"]:
                continue
            st = (d.get("statement") or "").strip()
            ev = d["evidence"]
            out.append({
                "id": r["id"], "kind": r["kind"], "statement": st,
                "claim_type": d.get("claim_type"), "summary": d.get("summary"),
                "quote": ev[0]["quote"], "project": r["project"],
                "date": (r["occurred_at"] or "")[:10],
                "observed": (r["observed_at"] or "")[:10],
                "recorded": (r["recorded_at"] or "")[:10],
            })
    if checker.audit["budget_exhausted"]:
        raise RuntimeError("卡片来源复核达到读取上限，保留现有卡片")
    if checker.audit["stale_records"]:
        print(f"来源复核排除 {checker.audit['stale_records']} 条失效或无法验证的记录")
    return out


def current_claims(side, records):
    by_id = {record["id"]: record for record in records}
    for rid, claim, checksum in side.execute(
        "select record_id, claim_json, digest from triage "
        "where claim_state='done' and bin='candidate'"
    ):
        record = by_id.get(rid)
        if claim and record and digest(record["statement"]) == checksum:
            yield json.loads(claim), record


# ---------------------------------------------------------------- 分档

def classify(rec):
    """只剔明显无用的；「这句算不算主张」交给模型，不交给正则。

    前面的版本用 `len<25 → 碎片` 把「我现在就想读研」「这学期把复试做好」这类
    短而实的句子错杀掉，而它们恰恰最该进卡。长度不是价值。
    """
    st = rec["statement"]
    if not st:
        return "meta", "空记录", "none"
    if META_RE.search(st):
        return "meta", "记忆系统自身的流程记录，不是关于用户的", "system"
    if len(st) < 12:
        return "fragment", f"只有 {len(st)} 字符，不成句", "none"
    if FRAG_RE.match(st) and "；" in st:
        return "fragment", "以分号结尾的列表碎片，是长句被拆散的一半", "none"
    voice = "diary" if FIRST_RE.match(st) else "third"
    if voice == "diary" and FILLER_RE.search(st) and len(st) > 120:
        return "candidate", "疑为口语转写，交模型判断有无主张", voice
    return "candidate", "待模型判断能否归一化为跨会话主张", voice


# ---------------------------------------------------------------- 模型

def config_provider(name="magpie-server"):
    import yaml
    cfg = yaml.safe_load(open(HOME / "config.yaml", encoding="utf-8"))
    p = (cfg.get("providers") or {}).get(name) or {}
    if not p.get("base_url") or not p.get("api_key"):
        for c in cfg.get("custom_providers") or []:
            if c.get("name") == name:
                p = c
                break
    return p.get("base_url"), p.get("api_key"), (p.get("models") or ["auto/deepseek-v4.1-flash"])[0]


PROMPT = """你是记忆归一化器。下面是从语音日记里抽出来的原句（可能是转写噪音，可能有错别字）。

任务：判断这句话能不能变成一个**跨会话仍然成立的主张**，也就是以后还用得上、且不依赖当时语境。

规则：
- 只输出能从原句直接支撑的内容，不推断、不补全、不美化。
- 情绪、当天发生的事、一次性的打算，都不是主张。
- 主张要写成第三人称的短句，主语用 `led` 或具体人名，不超过 40 字。
- 拿不准就判 null。宁缺勿滥。

输入是 JSON 数组，每项 {"id":..., "text":...}。输出严格 JSON 数组，每项：
{"id":..., "claim": "…或null", "subject": "led|person:<名字>|project:<名字>|env",
 "type": "preference|rule|fact|relation|decision", "durability": "durable|episodic",
 "confidence": 0.0-1.0, "why": "≤20字"}"""


def call_model(base, key, model, items):
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": json.dumps(items, ensure_ascii=False)},
        ],
        "temperature": 0.1,
        "max_tokens": 4000,
    }
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.loads(r.read().decode("utf-8"))
    txt = data["choices"][0]["message"]["content"]
    m = re.search(r"\[.*\]", txt, re.S)
    if not m:
        return []
    return json.loads(m.group(0))


# ---------------------------------------------------------------- 落卡

def normalize_subject(s):
    """`person:led` / `person:用户` / `project:led` 都是 led 自己，不是别人。
    不归一化就会生成 person/led.md、project/led.md 这种杂散卡。"""
    s = (s or "led").strip()
    if ":" in s:
        kind, name = s.split(":", 1)
        if name.strip() in ("led", "用户", "我", "自己", "Led", "LED"):
            return "led"
        return f"{kind}:{name.strip()}"
    return s


def card_path(subject):
    subject = normalize_subject(subject)
    if subject.startswith("person:"):
        return CARDS / "person" / f"{subject.split(':', 1)[1]}.md", "person"
    if subject.startswith("project:"):
        return CARDS / "project" / f"{subject.split(':', 1)[1]}.md", "project"
    if subject == "led":
        return CARDS / "topic" / "个人偏好与规矩.md", "topic"
    return CARDS / "topic" / "环境与工具.md", "topic"


TYPE_ORDER = [("rule", "规矩"), ("preference", "偏好"), ("fact", "事实"),
              ("decision", "决策"), ("relation", "关系")]

# ---------------------------------------------------------------- 自动升降级
#
# 人工确认这条路走不通：461 条没人会去点，而「每条都等人核实」等于永远不算数。
# 所以信任不靠人签字，靠**证据自己长出来**：
#
#   observed      1 条记录支持
#   corroborated  ≥2 条独立记录支持（不同 record id）
#   settled       ≥3 条，且首末记录跨 ≥14 天，且没有被后来的说法推翻
#   superseded    同一主语上出现更晚、且极性相反的相似主张——旧的自动降级
#
# 全程可逆：状态是从证据算出来的，证据一变就重算。没有任何一步需要人点头。

STATE_LABEL = {"observed": "待观察", "corroborated": "多日记录",
               "settled": "多日重复记录", "superseded": "已被推翻"}

# 衰减结论由 decay.py 单独算好（什么时候降级 / 怎么画卡 是两件事，各自可测）
_DECAY_FILE = Path(r"D:\ai-product\workbench\decay.json")
_DEMOTE = {"settled": "corroborated", "corroborated": "observed", "observed": "observed"}


def load_proposals():
    """多 agent 只能投提案，不能直接改卡片。这里把提案折成「伪记录」并入。
    格式与幂等性照抄 tasks.py 的 inbox：只追加、按 id 去重、retract 即撤回。"""
    path = Path(r"D:\\ai-product\\workbench\\proposals.jsonl")
    out = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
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


def load_decay():
    try:
        data = json.loads(_DECAY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for item in data.get("items") or []:
        out[(item.get("subject"), item.get("claim"))] = item.get("action")
    return out


def _claim_chars(text):
    return {c for c in re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text or "")}


def _similarity(a, b):
    ca, cb = _claim_chars(a), _claim_chars(b)
    if not ca or not cb:
        return 0.0
    return len(ca & cb) / len(ca | cb)


_NEG = re.compile(r"不|没|别|拒绝|讨厌|反感|放弃|避免|无需|不要")


def _polarity(text):
    return 1 if _NEG.search(text or "") else 0


def _date_key(rec):
    if (rec.get("id") or "").startswith("prop:"):
        return ""
    candidate = rec.get("observed") or rec.get("date")
    try:
        return datetime.date.fromisoformat(candidate).isoformat()
    except (TypeError, ValueError):
        return ""


def trust_of(days, contradict=False):
    """由证据直接算出状态。

    支持数按**独立观察日**算，不按记录条数算：同一天的日记被拆成两条记录，
    是同一个观察说了两遍，不是两次独立印证。
    （实测 7 个「双支持」簇跨度全是 0 天，也就是全部来自同一天。）
    """
    days = sorted({d for d in days if d})
    if contradict:
        return "superseded"
    n = len(days)
    if n <= 1:
        return "observed"
    try:
        span = (datetime.date.fromisoformat(days[-1]) - datetime.date.fromisoformat(days[0])).days
    except Exception:
        span = 0
    if n >= 3 or (n >= 2 and span >= 14):
        return "settled"
    return "corroborated"


def cluster_claims(claims):
    """Only identical claims accumulate support; similarity flags possible conflicts."""
    by_text = {}
    for c, r in claims:
        text = c.get("claim") or ""
        key = re.sub(r"\s+", "", text).rstrip("。！？.!?")
        proposal = (r.get("id") or "").startswith("prop:")
        cluster = by_text.setdefault((key, proposal), {"head": text, "items": [], "proposal": proposal})
        cluster["items"].append((c, r))
    clusters = list(by_text.values())
    for cl in clusters:
        dates = [d for d in (_date_key(r) for _, r in cl["items"]) if d]
        # 支持数 = 独立观察日数；记录条数单独存，用来暴露「同日重复」
        cl["records"] = len({r.get("id") for _, r in cl["items"]})
        cl["days"] = sorted({d for d in dates if d})
        cl["support"] = len(cl["days"])
        # occurred / 参考日期分开存：算跨度用「有就用，没有退到记录日」，
        # 但显示只能用真正的原文日期——把回填日当发生日是在编时间。
        cl["dates"] = dates
        cl["occurred"] = [r.get("date") for _, r in cl["items"] if r.get("date")]
        cl["observed"] = [r.get("observed") for _, r in cl["items"] if r.get("observed")]
        # 极性相反的簇指向同一主语、且字面高度相似 → 后来者推翻前者
        cl["state"] = trust_of(dates, contradict=False)
    # 字面和否定词只能给出冲突提示，不能自动判定用户改了决定。
    for i, a in enumerate(clusters):
        for b in clusters[i+1:]:
            if a["proposal"] or b["proposal"]:
                continue
            if _similarity(a["head"], b["head"]) >= 0.5 and _polarity(a["head"]) != _polarity(b["head"]):
                a["possible_conflict"] = b["possible_conflict"] = True
    return clusters



LOCKED_SECTION = "## 自动补充（待并入正文）"
MERGED = Path(r"D:\ai-product\workbench\merged_claims.jsonl")


def merged_heads(subject):
    """已人工处理过的主张头（并进正文 / 判为重复 / 沉底），按 subject 取。

    没有这本账就会死循环：人把「自动补充」并进正文并删掉该节，下一夜
    append_to_locked 的幂等只认「文字还在卡里」，原句已不在 → 又补回来。
    """
    if not MERGED.is_file():
        return set()
    keys = {subject, subject.split(":", 1)[-1]}  # 账本记「小卢」，调用方给「person:小卢」
    out = set()
    for line in MERGED.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("subject") in keys:
            out.add((row.get("head") or "")[:20])
    return out


def mark_merged(subject, head, how="正文"):
    row = {"subject": subject, "head": head, "how": how,
           "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    with MERGED.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def append_to_locked(path, subject, claims):
    """锁定卡（locked: true）只追加，不覆盖，也不再另开旁卡。

    以前的做法是「锁了就写 _待并入-xxx.md」，结果是同一个人两张卡，
    索引里出现两个「小卢」。现在统一成一张：人写的部分一个字不动，
    自动化只往末尾的「自动补充」段追加还没出现过的主张。
    """
    text = path.read_text(encoding="utf-8")
    done = merged_heads(subject)
    clusters = cluster_claims(claims)
    lines = []
    for cl in clusters:
        head = cl["head"]
        if not head or head[:20] in text or head[:20] in done:
            continue  # 已经在卡里、或已经人工并进正文了，幂等
        occurred = cl["occurred"][0] if cl["occurred"] else ""
        if occurred:
            when = f"发生 {occurred}"
        elif cl["observed"]:
            when = f"观察 {cl['observed'][0]}"
        else:
            when = "日期缺失"
        snippet = ""
        for _c, r in cl["items"]:
            snippet = (r.get("quote") or r.get("statement") or "").replace("\n", " ")[:60]
            rid = r.get("id") or ""
            if snippet:
                break
        basis = "待核验提案" if cl["proposal"] else (
            f"{STATE_LABEL.get(cl['state'], cl['state'])} · {cl['support']} 个观察日"
        )
        if cl.get("possible_conflict"):
            basis += " · 疑似冲突"
        lines.append(f"- {head}（{basis}）\n"
                     f"  - 依据 {when}：{snippet}…\n"
                     f"  - 记录 `{rid}`")
    if not lines:
        return False
    if LOCKED_SECTION in text:
        text = text.rstrip() + "\n" + "\n".join(lines) + "\n"
    else:
        text = text.rstrip() + "\n\n" + LOCKED_SECTION + "\n\n" + \
            "> 以下是 `promote.py` 从记录自动归一化的主张，已核实过再并进上面的正文，然后删掉本节。\n\n" + \
            "\n".join(lines) + "\n"
    path.write_text(text, encoding="utf-8")
    return True


def render_card(subject, claims):
    """按类型分节重写一张卡。claims 是 [(claim_dict, record_dict)]。"""
    subject = normalize_subject(subject)
    clusters = cluster_claims(claims)

    # 卡的整体状态 = 这张卡上最低一档，避免少数被推翻的主张带高整张卡
    order = ["superseded", "observed", "corroborated", "settled"]
    card_state = min(("observed" if c.get("possible_conflict") else c["state"] for c in clusters),
                     key=order.index)

    decay = load_decay()
    sunk = []
    for cl in clusters:
        action = decay.get((subject, cl["head"]))
        if action == "sink":
            cl["sink"] = True
            sunk.append(cl)
        elif action == "demote" and cl["state"] != "superseded":
            cl["state"] = _DEMOTE.get(cl["state"], cl["state"])
            cl["demoted"] = True

    live = [cl for cl in clusters if cl["state"] != "superseded" and not cl.get("sink") and not cl["proposal"]]
    by_type = {}
    for cl in live:
        for c, r in cl["items"]:
            by_type.setdefault(c.get("type") or "fact", []).append((cl, c, r))

    desc = (live[0]["head"] if live else subject)[:60]
    if subject == "led":
        display = "个人偏好与规矩"
    elif ":" in subject:
        display = subject.split(":", 1)[1]
    else:
        display = subject
    kind = ({"person": "person-card", "project": "project-card"}.get(
        subject.split(":", 1)[0], "topic-card") if ":" in subject else "topic-card")

    # 作用域取最严：只要有一条来自私密材料，整张卡就是 private
    scope = "shared"
    for cl in clusters:
        for c, _r in cl["items"]:
            if (c.get("scope") or "private") == "private":
                scope = "private"
                break
    body = [f"---\ntype: {kind}\ndescription: {desc}\n"
            f"scope: {scope}\n"
            f"when: 需要关于{display}的判断时\n"
            f"confidence: {card_state}\n"
            f"updated: {time.strftime('%Y-%m-%d')}\n"
            f"locked: false\n---\n",
            f"# {display}\n",
            "> 由 `promote.py` 自动归一化。定级记录相同主张出现的不同观察日，仍需结合原文核实。\n"
            "> 缺少观察日时使用明确的发生日期。疑似冲突保留两边供核对。超过半衰期可降级或沉底。\n"]

    for key, label in TYPE_ORDER:
        items = by_type.pop(key, [])
        if not items:
            continue
        body.append(f"\n## {label}\n")
        seen = set()
        for cl, c, r in items:
            head = cl["head"]
            if head in seen:
                continue
            seen.add(head)
            if cl["occurred"]:
                when = f"发生 {cl['occurred'][0]}"
            elif cl["observed"]:
                when = f"观察 {cl['observed'][0]}"
            else:
                when = f"（日期缺失，记录于 {r.get('recorded') or '未知'}）"
            src = (r.get("quote") or "").replace("\n", " ")[:70]
            basis = f"{cl['support']} 个观察日"
            if cl.get("records", cl["support"]) > cl["support"]:
                basis += f" / {cl['records']} 条记录"
            if cl.get("possible_conflict"):
                basis += " · 疑似冲突"
            src_author = ""
            for c, _r in cl["items"]:
                if c.get("author") and c.get("author") not in (None, "hermes"):
                    src_author = f" · 来自 {c['author']}（{c.get('author_kind') or 'agent'}）"
                    break
            body.append(f"- {head}{src_author}\n"
                        f"  - 状态 **{STATE_LABEL.get(cl['state'], cl['state'])}** · {basis}\n"
                        f"  - 依据 {when}：{src}…\n"
                        f"  - 记录 `{r.get('id') or ''}`")
    for key, items in by_type.items():
        body.append(f"\n## {key}\n")
        for cl, c, r in items:
            body.append(f"- {cl['head']}（{STATE_LABEL.get(cl['state'], cl['state'])}）")

    if sunk:
        body.append("\n## 沉底（长期无新证据，保留可追溯）\n")
        for cl in sunk:
            body.append(f"- {cl['head']}（{cl['support']} 个观察日）")
    proposals = [cl for cl in clusters if cl["proposal"]]
    if proposals:
        body.append("\n## 待核验提案\n")
        for cl in proposals:
            author = cl["items"][0][0].get("author") or "来源待核验"
            body.append(f"- {cl['head']}（{author}）")
    dropped = [cl for cl in clusters if cl["state"] == "superseded"]
    if dropped:
        body.append("\n## 已被推翻（保留可追溯）\n")
        for cl in dropped:
            body.append(f"- {cl['head']}")

    body.append(f"\n---\n\n统计：{len(clusters)} 条主张簇 / "
                f"{sum(cl['support'] for cl in clusters)} 个独立观察日 / "
                f"{sum(cl.get('records', 0) for cl in clusters)} 条记录 / "
                f"{len(dropped)} 条被推翻 / {len(sunk)} 条沉底。\n")
    return "\n".join(body) + "\n"


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--extract", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rebuild", action="store_true",
                    help="按当前主张整卡重写（分类型成节），并清掉不再产出的自动卡")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--batch", type=int, default=12)
    ap.add_argument("--min-confidence", type=float, default=0.7)
    ap.add_argument("--min-confidence-person", type=float, default=0.55,
                    help="人物卡的门槛更低：关于身边人的信息是他列的第③类价值，且逐条带待核实")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    side = open_side()
    recs = load_records()

    if args.status or not any([args.plan, args.extract, args.apply, args.rebuild]):
        cur = side.execute("select bin, count(*) from triage group by bin order by 2 desc")
        got = dict(cur.fetchall())
        print(f"记录总数 {len(recs)}")
        for b in ("meta", "fragment", "candidate"):
            print(f"  {b:<10} {got.get(b, 0):>4}")
        done = side.execute("select count(*) from triage where claim_state='done'").fetchone()[0]
        nulls = side.execute("select count(*) from triage where claim_state='null'").fetchone()[0]
        print(f"  已归一化 {done} 条，判定无主张 {nulls} 条")
        print(f"  剩余待抽 {max(0, got.get('candidate', 0) - done - nulls)} 条")
        side.close()
        return

    if args.plan:
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        for r in recs:
            b, why, voice = classify(r)
            side.execute(
                "insert into triage(record_id,digest,kind,bin,reason,chars,voice,claim_state,at) "
                "values(?,?,?,?,?,?,?,?,?) "
                "on conflict(record_id) do update set bin=excluded.bin, reason=excluded.reason, "
                "voice=excluded.voice, chars=excluded.chars, digest=excluded.digest, "
                "claim_json=case when triage.digest<>excluded.digest or triage.bin<>excluded.bin "
                "then NULL else triage.claim_json end, "
                # 改判过档位的记录必须重算终点状态：否则从 diary 改判成 candidate 的行
                # 会带着上一轮的 terminal 被永久跳过（曾漏掉 218 条）。
                "claim_state=case "
                "  when (triage.bin <> excluded.bin or triage.digest<>excluded.digest) "
                "and excluded.bin = 'candidate' then 'pending' "
                "  when triage.bin <> excluded.bin then 'terminal' "
                "  else triage.claim_state end",
                (r["id"], digest(r["statement"]), r["kind"], b, why, len(r["statement"]), voice,
                 "pending" if b == "candidate" else "terminal", now),
            )
        side.commit()
        # 自愈：claim_state 必须跟 bin 一致。改判过档位的行如果留着上一轮的终态，
        # 会被永久跳过（曾漏 218 条），所以每轮都对齐一次。
        side.execute("update triage set claim_state='pending' "
                     "where bin='candidate' and claim_state='terminal'")
        side.execute("update triage set claim_state='terminal' "
                     "where bin<>'candidate' and claim_state='pending'")
        side.commit()
        counts = dict(side.execute("select bin, count(*) from triage group by bin").fetchall())
        lines = ["# 记录分档 · " + time.strftime("%Y-%m-%d %H:%M"), "",
                 "| 档 | 条数 | 含义 | 去向 |", "| --- | ---: | --- | --- |",
                 f"| meta | {counts.get('meta', 0)} | 记忆系统自己的流程记录 | 归档，永不进卡 |",
                 f"| fragment | {counts.get('fragment', 0)} | 不成句或被拆散的碎片 | 归档 |",
                 f"| candidate | {counts.get('candidate', 0)} | 待判断能否归一化为跨会话主张 | 交模型抽主张 |",
                 "", "## 抽样", ""]
        for b in ("meta", "fragment", "candidate"):
            rows = side.execute(
                "select reason, count(*) from triage where bin=? group by reason order by 2 desc",
                (b,)).fetchall()
            lines.append(f"### {b}")
            for reason, n in rows:
                lines.append(f"- {n} 条：{reason}")
            lines.append("")
        (OUT / "promote-plan.md").write_text("\n".join(lines), encoding="utf-8")
        print(json.dumps(counts, ensure_ascii=False))
        print("报告：", OUT / "promote-plan.md")
        side.close()
        return

    if args.extract:
        by_id = {r["id"]: r for r in recs}
        todo = side.execute(
            "select record_id, digest from triage where bin='candidate' and claim_state='pending'",
        ).fetchall()
        todo = [rid for rid, checksum in todo if rid in by_id
                and digest(by_id[rid]["statement"]) == checksum]
        if args.limit:
            todo = todo[:args.limit]
        print(f"待抽 {len(todo)} 条")
        if not todo:
            side.close()
            return 0
        base, key, model = config_provider()
        if not base:
            print("找不到 magpie-server 配置")
            side.close()
            return 1
        n_claims = 0
        incomplete = 0
        for i in range(0, len(todo), args.batch):
            chunk = todo[i:i + args.batch]
            items = [{"id": rid, "text": by_id[rid]["statement"][:600]} for rid in chunk if rid in by_id]
            try:
                res = call_model(base, key, model, items)
                if not isinstance(res, list):
                    raise ValueError("主张输出必须是列表")
            except Exception as exc:
                print(f"  批次 {i} 失败：{type(exc).__name__}")
                incomplete += len(chunk)
                continue
            got = {x.get("id"): x for x in res if isinstance(x, dict)}
            for rid in chunk:
                x = got.get(rid)
                if not x or "claim" not in x or (
                    x["claim"] is not None and not isinstance(x["claim"], str)
                ):
                    incomplete += 1
                    continue
                if not x["claim"]:
                    side.execute("update triage set claim_state='null', claim_json=? where record_id=?",
                                 (json.dumps(x, ensure_ascii=False) if x else None, rid))
                    continue
                side.execute(
                    "update triage set claim_state='done', claim_json=?, "
                    "card=? where record_id=?",
                    (json.dumps(x, ensure_ascii=False), x.get("subject", ""), rid))
                n_claims += 1
            side.commit()
            print(f"  {min(i + args.batch, len(todo))}/{len(todo)} 已处理，主张 {n_claims}")
        print(f"完成：{n_claims} 条有主张，{incomplete} 条未取得有效结果，留待重试")
        side.close()
        return 1 if incomplete else 0

    if args.rebuild or args.apply:
        groups = {}
        for c, record in current_claims(side, recs):
            subj = normalize_subject(c.get("subject"))
            gate = (args.min_confidence_person if subj.startswith("person:")
                    else args.min_confidence)
            if (c.get("confidence") or 0) < gate:
                continue
            if c.get("durability") != "durable":
                continue
            groups.setdefault(subj, []).append((c, record))

        # 并入多 agent 提案：提案自带作者与作用域，不需要再过模型
        for pid, prop in load_proposals().items():
            subj = normalize_subject(prop.get("subject"))
            claim = {"claim": (prop.get("claim") or "").strip(), "subject": subj,
                     "type": prop.get("type") or "fact",
                     "durability": prop.get("durability") or "durable",
                     "confidence": float(prop.get("confidence") or 0.6),
                     "author": prop.get("author"),
                     "author_kind": prop.get("author_kind"),
                     "scope": prop.get("scope") or "private"}
            if not claim["claim"]:
                continue
            rec = {"id": "prop:" + pid, "statement": prop.get("evidence") or "",
                   "date": prop.get("date") or "", "observed": prop.get("date") or "",
                   "recorded": (prop.get("at") or "")[:10],
                   "author": prop.get("author"), "author_kind": prop.get("author_kind")}
            groups.setdefault(subj, []).append((claim, rec))

        wrote = 0
        written_paths = set()
        for subj, claims in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            path, _ = card_path(subj)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and "locked: true" in path.read_text(encoding="utf-8")[:400]:
                # 人写的卡不覆盖：只往「自动补充」段追加还没出现过的主张
                appended = append_to_locked(path, subj, claims)
                written_paths.add(str(path))
                if not appended:
                    print(f"  {subj:<16} 锁定卡已含全部主张，不重复追加")
                continue
            path.write_text(render_card(subj, claims), encoding="utf-8")
            written_paths.add(str(path))
            for c, r in claims:
                side.execute("update triage set card=? where record_id=?", (str(path), r.get("id")))
            wrote += len(claims)
            print(f"  {subj:<16} {len(claims):>3} 条 -> {path.relative_to(CARDS)}")
        side.commit()

        # 清掉不再产出的自动卡（只动带 locked: false 且由本工具生成的）
        # 白名单必须是"实际写过的路径"：锁定的手写卡会被改写到 _待并入-*.md，
        # 若按 card_path 推导就会把它当失效自动卡删掉（已踩过一次）。
        live = written_paths
        for sub in ("person", "project", "topic"):
            d = CARDS / sub
            if not d.is_dir():
                continue
            for f in d.glob("*.md"):
                if str(f) in live:
                    continue
                txt = f.read_text(encoding="utf-8")
                if "由 `promote.py`" in txt and "locked: false" in txt[:400]:
                    archive = CARDS.parent / "cards-archive" / sub
                    archive.mkdir(parents=True, exist_ok=True)
                    f.rename(archive / f"{f.stem}-{uuid.uuid4().hex[:8]}.md")
                    print(f"  归档失效自动卡 {f.relative_to(CARDS)}")
        print(f"\n写入主张 {wrote} 条，覆盖 {len(groups)} 张卡")
        side.close()
        return


if __name__ == "__main__":
    sys.exit(main())
