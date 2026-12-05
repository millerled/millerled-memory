from __future__ import annotations
import os
from datetime import datetime, timezone
from pathlib import Path
from .store import MemoryStore


def _atomic_write(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)


def _format_bullets(rows: list[dict], *, show_meta: bool = False) -> str:
    if not rows:
        return "- （暂无记录）\n"
    lines: list[str] = []
    for r in rows:
        prefix = f"**[{r['entity']}]** " if r.get("entity") else ""
        meta = f" _(score={r['freshness_score']:.2f}, src={r['source_agent']})_" if show_meta else ""
        lines.append(f"- {prefix}{r['content']}{meta}")
    return "\n".join(lines) + "\n"


class ViewCompiler:
    """将结构化 SQLite 编译为跨 Agent 通用的 SOUL.md / USER.md / MEMORY.md / REVIEW_QUEUE.md 只读视图。"""

    def __init__(self, store: MemoryStore):
        self.store = store

    def compile_all(self) -> dict[str, Path]:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with self.store.connect_main_ro() as mconn:
            hot_rows = [
                dict(r)
                for r in mconn.execute(
                    """
                    SELECT * FROM records
                    WHERE valid_to IS NULL AND status = 'active' AND tier = 'hot'
                    ORDER BY pinned DESC, freshness_score DESC, created_at DESC
                    """
                ).fetchall()
            ]
        with self.store.connect_staging() as sconn:
            review_rows = [
                dict(p)
                for p in sconn.execute(
                    "SELECT * FROM proposals WHERE route_tier = 'T3_REVIEW' ORDER BY mention_count DESC, created_at DESC"
                ).fetchall()
            ]

        by_kind: dict[str, list[dict]] = {}
        for r in hot_rows:
            by_kind.setdefault(r["kind"], []).append(r)

        header = f"<!-- Auto-compiled by millerled-memory at {now_str}. Read-only view; do not hand-edit. -->\n\n"
        soul_md = (
            header + "# SOUL — 核心原则与安全红线\n\n"
            + "## 硬性约束 (Constraints)\n" + _format_bullets(by_kind.get("constraint", []))
            + "\n## 长期规则 (Rules)\n" + _format_bullets(by_kind.get("rule", []))
        )
        user_md = (
            header + "# USER — 个人画像与工作偏好\n\n"
            + "## 偏好 (Preferences)\n" + _format_bullets(by_kind.get("preference", []))
            + "\n## 固定工作流 (Workflows)\n" + _format_bullets(by_kind.get("workflow", []))
            + "\n## 关键人物与关系 (Relations)\n" + _format_bullets(by_kind.get("relation", []))
        )
        memory_md = (
            header + "# MEMORY — 活跃长期记忆（热层）\n\n"
            + "## 关键决策 (Decisions)\n" + _format_bullets(by_kind.get("decision", []), show_meta=True)
            + "\n## 重要事件 (Events)\n" + _format_bullets(by_kind.get("event", []), show_meta=True)
            + "\n## 当前状态 (Active Status)\n" + _format_bullets(by_kind.get("status", []), show_meta=True)
        )
        review_lines = [header + "# REVIEW QUEUE — 待人工确认提案\n"]
        if not review_rows:
            review_lines.append("- （当前无待审阅冲突或低置信提案）\n")
        else:
            for p in review_rows:
                review_lines.append(
                    f"- [ ] `{p['id']}` ({p['kind']} / {p['source_agent']} / 提及 {p['mention_count']} 次): "
                    f"{p['content']}  \n  > 证据摘录：{p['evidence_quote'] or '无'}"
                )
        review_md = "\n".join(review_lines) + "\n"

        outputs = {
            "SOUL.md": soul_md,
            "USER.md": user_md,
            "MEMORY.md": memory_md,
            "REVIEW_QUEUE.md": review_md,
        }

        written: dict[str, Path] = {}
        target_dirs = [self.store.cfg.export_dir]
        if self.store.cfg.obsidian_vault:
            target_dirs.append(self.store.cfg.obsidian_vault / "millerled-memory-views")

        for base_dir in target_dirs:
            for fname, text in outputs.items():
                dest = base_dir / fname
                _atomic_write(dest, text)
                written.setdefault(fname, dest)

        return written
