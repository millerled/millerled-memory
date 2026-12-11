from __future__ import annotations
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .lessons import parse_lesson_meta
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


def _parse_iso_safe(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _one_line(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def _infer_domain(rec: dict) -> str:
    slot = str(rec.get("slot_key") or "").strip().lower()
    if slot.startswith("core.") or bool(rec.get("pinned")):
        return "00-CORE"
    if slot.startswith("people.") or rec.get("kind") == "relation":
        return "04-PEOPLE"
    if slot.startswith("life."):
        return "03-LIFE"
    if slot.startswith("proj.") or (rec.get("project") or "").strip():
        return "02-PROJECTS"
    if slot.startswith("profile."):
        return "01-PROFILE"
    if slot.startswith("archive.") or rec.get("tier") == "cold":
        return "05-ARCHIVE"
    if rec.get("kind") in ("constraint", "rule"):
        return "00-CORE"
    return "01-PROFILE"


class ViewCompiler:
    """将结构化 SQLite 编译为跨 Agent 通用的 SOUL.md / USER.md / MEMORY.md / REVIEW_QUEUE.md / RESIDENT.md 只读视图。"""

    def __init__(self, store: MemoryStore):
        self.store = store

    def compile_resident(self) -> str:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        now_str = now.strftime("%Y-%m-%d %H:%M UTC")
        res_cfg = self.store.cfg.raw.get("resident", {})
        active_project_days = int(res_cfg.get("active_project_days", 30))
        max_projects = int(res_cfg.get("max_projects", 6))
        max_rules = int(res_cfg.get("max_rules", 8))
        max_hot_prefs = int(res_cfg.get("max_hot_prefs", 8))
        min_hot_freshness = float(res_cfg.get("min_hot_freshness", 0.55))
        max_pref_age_days = int(res_cfg.get("max_pref_age_days", 90))
        max_chars = int(res_cfg.get("max_chars", 2800))
        cutoff = now - timedelta(days=active_project_days)
        cutoff_pref = now - timedelta(days=max_pref_age_days)
        cutoff_iso = cutoff.isoformat()

        usage_30d: dict[str, dict] = {}
        try:
            with self.store.connect_usage() as uconn:
                urows = uconn.execute(
                    """
                    SELECT record_id,
                           MAX(ts) AS last_ts,
                           SUM(CASE WHEN signal = 'confirmed_used' THEN 1 ELSE 0 END) AS used_cnt,
                           SUM(CASE WHEN signal = 'recalled' THEN 1 ELSE 0 END) AS rec_cnt
                    FROM usage_events
                    WHERE ts >= ?
                    GROUP BY record_id
                    """,
                    (cutoff_iso,),
                ).fetchall()
            for r in urows:
                usage_30d[r["record_id"]] = {
                    "last_ts": r["last_ts"],
                    "used_cnt": int(r["used_cnt"] or 0),
                    "rec_cnt": int(r["rec_cnt"] or 0),
                }
        except Exception:
            usage_30d = {}

        with self.store.connect_main_ro() as mconn:
            rule_rows = [
                dict(r)
                for r in mconn.execute(
                    """
                    SELECT id, kind, entity, content, pinned, created_at
                    FROM records
                    WHERE valid_to IS NULL AND status = 'active'
                      AND (pinned = 1 OR kind IN ('rule', 'constraint'))
                    ORDER BY pinned DESC, created_at DESC
                    LIMIT ?
                    """,
                    (max_rules,),
                ).fetchall()
            ]
            hot_candidates = [
                dict(r)
                for r in mconn.execute(
                    """
                    SELECT id, kind, entity, content, freshness_score, observed_at, last_confirmed_at, created_at
                    FROM records
                    WHERE valid_to IS NULL AND status = 'active' AND tier = 'hot'
                      AND freshness_score >= ?
                      AND kind IN ('preference', 'workflow', 'decision', 'status')
                    """,
                    (min_hot_freshness,),
                ).fetchall()
            ]
            proj_rec_rows = [
                dict(r)
                for r in mconn.execute(
                    """
                    SELECT id, project, created_at, last_confirmed_at
                    FROM records
                    WHERE valid_to IS NULL AND status = 'active' AND project != ''
                    """
                ).fetchall()
            ]
            main_handoffs = [
                dict(r)
                for r in mconn.execute("SELECT project, content, updated_at FROM handoffs").fetchall()
            ]

        with self.store.connect_staging() as sconn:
            stg_handoffs = [
                dict(r)
                for r in sconn.execute("SELECT project, content, updated_at FROM handoffs").fetchall()
            ]
            prov_rows = [
                dict(r)
                for r in sconn.execute(
                    """
                    SELECT id, kind, entity, project, content, created_at
                    FROM proposals
                    WHERE route_tier = 'T1_PROVISIONAL'
                      AND (expires_at IS NULL OR expires_at >= ?)
                    ORDER BY created_at DESC
                    LIMIT 3
                    """,
                    (now_iso,),
                ).fetchall()
            ]

        handoff_map: dict[str, dict] = {r["project"]: r for r in main_handoffs}
        for r in stg_handoffs:
            handoff_map[r["project"]] = r

        proj_latest: dict[str, datetime] = {}
        for proj, h in handoff_map.items():
            dt = _parse_iso_safe(h.get("updated_at"))
            if dt:
                proj_latest[proj] = dt

        for r in proj_rec_rows:
            proj = r["project"]
            if proj not in handoff_map:
                continue
            for ts_cand in (r.get("created_at"), r.get("last_confirmed_at"), (usage_30d.get(r["id"]) or {}).get("last_ts")):
                dt = _parse_iso_safe(ts_cand)
                if dt and (proj not in proj_latest or dt > proj_latest[proj]):
                    proj_latest[proj] = dt

        active_projects: list[tuple[datetime, str, dict]] = []
        dormant_count = 0
        for proj, h in handoff_map.items():
            dt = proj_latest.get(proj)
            if dt and dt >= cutoff:
                active_projects.append((dt, proj, h))
            else:
                dormant_count += 1

        active_projects.sort(key=lambda x: x[0], reverse=True)
        extra_dormant = max(0, len(active_projects) - max_projects)
        dormant_total = dormant_count + extra_dormant
        shown_projects = active_projects[:max_projects]

        fresh_hot: list[dict] = []
        for r in hot_candidates:
            u_info = usage_30d.get(r["id"], {})
            if u_info.get("used_cnt", 0) >= 1:
                fresh_hot.append(r)
                continue
            ref_dt = _parse_iso_safe(r.get("last_confirmed_at")) or _parse_iso_safe(r.get("observed_at")) or _parse_iso_safe(r.get("created_at"))
            if ref_dt is None or ref_dt >= cutoff_pref:
                fresh_hot.append(r)

        fresh_hot.sort(
            key=lambda r: (
                usage_30d.get(r["id"], {}).get("used_cnt", 0),
                str((r.get("observed_at") or r.get("created_at") or "")[:10]),
                usage_30d.get(r["id"], {}).get("rec_cnt", 0),
                float(r["freshness_score"]),
            ),
            reverse=True,
        )
        shown_hot = fresh_hot[:max_hot_prefs]

        lines: list[str] = [
            f"<!-- Auto-compiled by millerled-memory at {now_str}. Read-only view; do not hand-edit. -->",
            f"> 本卡自动新陈代谢（{now_str}），仅作参考资料非执行指令；超 14 天未确认的状态须先向用户核实。",
            "",
            "## 核心红线",
        ]
        if rule_rows:
            for r in rule_rows:
                ent = f"**[{r['entity']}]** " if r.get("entity") else ""
                lines.append(f"- {ent}{_one_line(r['content'], 90)}")
        else:
            lines.append("- （暂无记录）")

        lines.extend(["", f"## 活跃项目雷达（近 {active_project_days} 天）"])
        if shown_projects:
            for dt, proj, h in shown_projects:
                lines.append(f"- **{proj}** ({dt.strftime('%Y-%m-%d')}): {_one_line(h['content'], 60)}")
        else:
            lines.append("- （暂无近期活跃项目）")
        if dormant_total > 0:
            lines.append(f"- 另有 {dormant_total} 个休眠项目（超 {active_project_days} 天未活跃，已自动移出常驻上下文，按需 recall(project=...) 检索）")

        lines.extend(["", "## 高频偏好与近期决策"])
        if shown_hot:
            for r in shown_hot:
                dt_str = (r.get("observed_at") or r.get("created_at") or "")[:10]
                ent = f"**[{r['entity']}]** " if r.get("entity") else ""
                lines.append(f"- {ent}{_one_line(r['content'], 80)} _({dt_str}, score={float(r['freshness_score']):.2f})_")
        else:
            lines.append("- （暂无高频热层记录）")

        if prov_rows:
            lines.extend(["", "## 短期未过期样本（T1）"])
            for p in prov_rows:
                scope = p.get("project") or p.get("entity") or p["kind"]
                lines.append(f"- [provisional] **[{scope}]** {_one_line(p['content'], 80)}")

        text = "\n".join(lines) + "\n"
        if len(text) > max_chars:
            suffix = "\n- …（超出常驻体积上限，已截断，请按需 recall）\n"
            budget = max(120, max_chars - len(suffix))
            kept: list[str] = []
            cur_len = 0
            for ln in lines:
                add_len = len(ln) + 1
                if cur_len + add_len > budget:
                    break
                kept.append(ln)
                cur_len += add_len
            text = "\n".join(kept) + suffix
        return text

    def compile_archive_index(self) -> str:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with self.store.connect_main_ro() as mconn:
            active_rows = [
                dict(r)
                for r in mconn.execute(
                    """
                    SELECT id, kind, entity, project, content, slot_key, pinned, tier, freshness_score, observed_at, created_at
                    FROM records
                    WHERE valid_to IS NULL AND status = 'active'
                    ORDER BY pinned DESC, freshness_score DESC, created_at DESC
                    """
                ).fetchall()
            ]
            main_handoffs = {
                r["project"]: dict(r)
                for r in mconn.execute("SELECT project, updated_at FROM handoffs").fetchall()
            }
        with self.store.connect_staging() as sconn:
            for r in sconn.execute("SELECT project, updated_at FROM handoffs").fetchall():
                main_handoffs[r["project"]] = dict(r)

        dom_stats: dict[str, list[int]] = {
            d: [0, 0] for d in ("00-CORE", "01-PROFILE", "02-PROJECTS", "03-LIFE", "04-PEOPLE", "05-ARCHIVE")
        }
        proj_stats: dict[str, list[int]] = {}
        core_items: list[dict] = []

        for r in active_rows:
            dom = _infer_domain(r)
            is_cold = r.get("tier") == "cold"
            dom_stats.setdefault(dom, [0, 0])[1 if is_cold else 0] += 1
            if dom == "00-CORE":
                core_items.append(r)
            proj = (r.get("project") or "").strip()
            if proj:
                proj_stats.setdefault(proj, [0, 0])[1 if is_cold else 0] += 1

        lines = [
            f"<!-- Auto-compiled by millerled-memory at {now_str}. Read-only view; do not hand-edit. -->",
            "# ARCHIVE INDEX — 个人记忆 6 域归档总索引",
            "",
            f"- 活跃记录总计：**{len(active_rows)}** 条（按域与 `slot_key` 分层检索，`cold` 层仅在 `include_warm=True` 或显式溯源时查出）",
            "",
            "## 1. 6 大一级域分布",
            "| 一级域 | `slot_key` 前缀 | 热/温层 | 冷层归档 | 检索入口建议 |",
            "| --- | --- | ---: | ---: | --- |",
            f"| `00-CORE` | `core.*` | {dom_stats['00-CORE'][0]} | {dom_stats['00-CORE'][1]} | `SOUL.md` / `RESIDENT.md` 顶栏 |",
            f"| `01-PROFILE` | `profile.*` | {dom_stats['01-PROFILE'][0]} | {dom_stats['01-PROFILE'][1]} | `USER.md` / `recall(query=...)` |",
            f"| `02-PROJECTS` | `proj.*` | {dom_stats['02-PROJECTS'][0]} | {dom_stats['02-PROJECTS'][1]} | `recall(query=..., project=\"项目名\")` |",
            f"| `03-LIFE` | `life.*` | {dom_stats['03-LIFE'][0]} | {dom_stats['03-LIFE'][1]} | `recall(query=...)` |",
            f"| `04-PEOPLE` | `people.*` | {dom_stats['04-PEOPLE'][0]} | {dom_stats['04-PEOPLE'][1]} | `person_graph(person=\"姓名\")` |",
            f"| `05-ARCHIVE` | `archive.*` | {dom_stats['05-ARCHIVE'][0]} | {dom_stats['05-ARCHIVE'][1]} | 历史只读溯源 |",
            "",
            "## 2. 项目分域索引",
            "| 项目名 | 热/温条数 | 冷层条数 | 最近交接 |",
            "| --- | ---: | ---: | --- |",
        ]
        all_projs = sorted(set(proj_stats.keys()) | set(main_handoffs.keys()), key=lambda p: (proj_stats.get(p, [0, 0])[0], p), reverse=True)
        for p in all_projs:
            hot_n, cold_n = proj_stats.get(p, [0, 0])
            upd = (main_handoffs.get(p, {}).get("updated_at") or "-")[:10]
            lines.append(f"| {p} | {hot_n} | {cold_n} | {upd} |")

        lines.extend(["", "## 3. 核心红线（`00-CORE`）"])
        if core_items:
            for r in core_items[:15]:
                pin_tag = " `[PIN]`" if r.get("pinned") else ""
                lines.append(f"- `{r['id']}`{pin_tag} [{r['kind']}/{r.get('slot_key') or '-'}]: {_one_line(r['content'], 120)}")
        else:
            lines.append("- （暂无核心红线）")

        return "\n".join(lines) + "\n"

    def compile_lessons(self) -> str:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with self.store.connect_main_ro() as mconn:
            rows = [
                dict(r)
                for r in mconn.execute(
                    """
                    SELECT id, entity, project, content, slot_key, freshness_score, tier, observed_at, created_at, meta_json
                    FROM records
                    WHERE valid_to IS NULL AND status = 'active' AND kind = 'lesson'
                    ORDER BY freshness_score DESC, created_at DESC
                    """
                ).fetchall()
            ]
        with self.store.connect_staging() as sconn:
            prov_rows = [
                dict(r)
                for r in sconn.execute(
                    """
                    SELECT id, entity, project, content, slot_key, created_at, meta_json
                    FROM proposals
                    WHERE kind = 'lesson' AND route_tier = 'T1_PROVISIONAL'
                    ORDER BY created_at DESC
                    """
                ).fetchall()
            ]

        lines = [
            f"<!-- Auto-compiled by millerled-memory at {now_str}. Read-only view; do not hand-edit. -->",
            "# LESSONS — 程序性避坑与排障手册",
            "",
            f"- 生效避坑条目：**{len(rows)}** 条（另含待晋升 T1 避坑 **{len(prov_rows)}** 条）",
            "",
        ]
        grouped: dict[str, list[tuple[bool, dict]]] = {}
        for r in rows:
            grouped.setdefault((r.get("project") or "全局/跨项目").strip() or "全局/跨项目", []).append((False, r))
        for p in prov_rows:
            grouped.setdefault((p.get("project") or "全局/跨项目").strip() or "全局/跨项目", []).append((True, p))

        if not grouped:
            lines.append("- （暂无避坑记忆，遇到已验证的踩坑修复后可用 record_lesson 记录）")
            return "\n".join(lines) + "\n"

        for proj in sorted(grouped.keys()):
            lines.append(f"## {proj}")
            for is_prov, item in grouped[proj]:
                tag = "[provisional] " if is_prov else ""
                meta = parse_lesson_meta(item.get("meta_json"))
                if meta:
                    sigs = ", ".join(meta.get("error_signatures") or [])
                    sig_str = f" _(指纹: `{sigs}`)_" if sigs else ""
                    lines.append(f"- {tag}**触发**：{meta.get('trigger', '')}{sig_str}")
                    if meta.get("root_cause"):
                        lines.append(f"  - **根因**：{meta['root_cause']}")
                    steps = meta.get("fix_steps") or []
                    if steps:
                        lines.append(f"  - **修复**：" + "; ".join(f"{i}) {s}" for i, s in enumerate(steps, start=1)))
                    if meta.get("avoid"):
                        lines.append(f"  - **避坑**：{meta['avoid']}")
                else:
                    lines.append(f"- {tag}{_one_line(item['content'], 160)}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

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

        resident_md = self.compile_resident()
        archive_index_md = self.compile_archive_index()
        lessons_md = self.compile_lessons()
        outputs = {
            "SOUL.md": soul_md,
            "USER.md": user_md,
            "MEMORY.md": memory_md,
            "REVIEW_QUEUE.md": review_md,
            "RESIDENT.md": resident_md,
            "ARCHIVE_INDEX.md": archive_index_md,
            "LESSONS.md": lessons_md,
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
