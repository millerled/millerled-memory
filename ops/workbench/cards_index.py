# -*- coding: utf-8 -*-
"""事实卡索引：把 cards/ 下的卡聚成一张「按需加载」的索引。

形态对齐 skill：
  索引 = 名字 + 一句话描述 + 何时该取这张卡（frontmatter: description / when）
  正文 = 卡片文件本身，agent 需要时再读，不占常驻上下文。

产出：Vault/30-长期记忆/索引.md
校验：缺 description 的卡只列名字并标 ⚠️，不猜内容。
"""
from __future__ import annotations

import io
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

VAULT = Path(os.environ["USERPROFILE"]) / "Nutstore" / "1" / "我的坚果云" / "Obsidian Vault"
CARDS = VAULT / "30-长期记忆" / "cards"
INDEX = VAULT / "30-长期记忆" / "索引.md"
TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TZ)

KIND_LABEL = {"person-card": "人物", "project-card": "项目", "topic-card": "主题", "system-card": "系统"}


def frontmatter(text: str) -> dict:
    if not text.startswith("---"):
        return {}
    body = text.split("---", 2)
    if len(body) < 3:
        return {}
    fm = {}
    key = None
    for line in body[1].splitlines():
        m = re.match(r"^(\w+):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            fm[key] = val
        elif line.strip().startswith("- ") and key:
            fm.setdefault(key + "_list", []).append(line.strip()[2:])
    return fm


_DIR_TYPE = {"person": "person-card", "project": "project-card", "topic": "topic-card"}


def _type_from_dir(p: Path) -> str:
    """卡没写 type 时按目录判——生成器早先没写这个字段，索引就整批落到 unknown。"""
    for part in reversed(p.relative_to(CARDS).parts[:-1]):
        if part in _DIR_TYPE:
            return _DIR_TYPE[part]
    return "unknown"


def scan():
    rows = []
    for p in sorted(CARDS.rglob("*.md")):
        t = p.read_text(encoding="utf-8", errors="ignore")
        fm = frontmatter(t)
        rows.append({
            "path": p,
            "rel": p.relative_to(CARDS).as_posix(),
            "title": (re.search(r"(?m)^#\s+(.+)$", t).group(1).strip() if re.search(r"(?m)^#\s+(.+)$", t) else p.stem),
            "type": fm.get("type") or _type_from_dir(p),
            "desc": fm.get("description", ""),
            "when": fm.get("when", ""),
            "confidence": fm.get("confidence", ""),
            "status": fm.get("status", ""),
            "locked": fm.get("locked", ""),
            "updated": fm.get("updated", ""),
            "chars": len(t),
        })
    return rows


def build(rows) -> str:
    lines = [f"# 事实卡索引",
             "",
             f"> 自动生成于 {NOW:%Y-%m-%d %H:%M}｜共 {len(rows)} 张卡",
             "> 用法：先在索引里找名字 → 需要细节时再打开卡片（渐进式披露，别一次全读）。",
             ""]
    by_type = {}
    for r in rows:
        by_type.setdefault(r["type"], []).append(r)
    for typ in ("person-card", "project-card", "topic-card", "system-card", "unknown"):
        group = by_type.get(typ)
        if not group:
            continue
        lines.append(f"## {KIND_LABEL.get(typ, typ)}（{len(group)}）")
        lines.append("")
        lines.append("| 卡片 | 一句话 | 何时取 | 置信 | 更新 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for r in group:
            name = f"[[{r['rel']}|{r['title']}]]"
            desc = r["desc"] or "⚠️ 缺 description"
            when = r["when"] or "—"
            lines.append(f"| {name} | {desc} | {when} | {r['confidence'] or '—'} | {r['updated'] or '—'} |")
        lines.append("")
    missing = [r for r in rows if not r["desc"]]
    if missing:
        lines.append(f"> ⚠️ {len(missing)} 张卡缺 `description`，索引里只有名字："
                     + "、".join(r["title"] for r in missing[:8]))
        lines.append("")
    lines.append("## 约定")
    lines.append("")
    lines.append("- **进度分层**：索引 → 卡片（≤800 字）→ 子卡 → 原文坐标。不要跳级。")
    lines.append("- **`locked: true`** 的卡，自动化不得修改；要改由人在文件里摘锁。")
    lines.append("- **时间线** 用 `@effective[YYYY-MM-DD,..)` 标注从何时起算数；没有原文日期就不写。")
    lines.append("- **不需要人工确认**：同一件事 1 条记录支持=待观察，≥2 条=已复现，"
                 "≥3 条且跨 ≥14 天=已坐实，被后来相反说法推翻的自动标「已被推翻」。")
    lines.append("- **状态是算出来的**：证据一变就重算，谁都不用签字。")
    return "\n".join(lines) + "\n"


def main() -> int:
    if not CARDS.is_dir():
        print(f"没有 cards 目录: {CARDS}")
        return 2
    rows = scan()
    out = build(rows)
    INDEX.write_text(out, encoding="utf-8")
    print(f"索引 → {INDEX}")
    print(f"卡片 {len(rows)} 张；缺 description {sum(1 for r in rows if not r['desc'])} 张")
    for r in rows:
        print(f"  [{r['type']:12s}] {r['title'][:16]:16s} {r['chars']:4d} 字  {r['desc'][:40]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
