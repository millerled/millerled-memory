from __future__ import annotations
import argparse
import contextlib
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from .compiler import ViewCompiler
from .files import atomic_write
from .config import MemoryConfig
from .maintainer import Maintainer
from .store import MemoryStore, db_session
from .tombstone import TombstoneLedger


@contextlib.contextmanager
def _sync_exclusive_lock(data_dir: Path) -> Iterator[None]:
    """Serialize maintenance/export against concurrent remote snapshot pulls on POSIX."""
    try:
        import fcntl  # type: ignore
    except ImportError:
        yield
        return

    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / ".sync.lock"
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _cmd_maintain(args: argparse.Namespace) -> int:
    cfg = MemoryConfig.load(args.config)
    store = MemoryStore(cfg)
    with _sync_exclusive_lock(cfg.data_dir):
        receipt = Maintainer(store).run(dry_run=args.dry_run, force=args.force)

        exported: dict[str, str] = {}
        if not receipt.dry_run and not args.no_export:
            written = ViewCompiler(store).compile_all()
            exported = {k: str(v) for k, v in written.items()}

    payload = {"receipt": asdict(receipt), "exported_views": exported}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN" if receipt.dry_run else "COMMITTED"
        print(f"[millerled-memory maintain] {mode} @ {receipt.run_at}")
        print(
            f"  active={receipt.total_active_records} | promoted={receipt.promoted_count} "
            f"| parked_conflicts={receipt.parked_conflict_count} | demoted_cold={receipt.demoted_to_cold_count} "
            f"| embeddings={receipt.embeddings_computed}"
        )
        if receipt.negative_flagged_ids:
            print(f"  negative_flagged={', '.join(receipt.negative_flagged_ids)}")
        if receipt.circuit_tripped:
            print(f"  [CIRCUIT TRIPPED] {receipt.trip_reason} — 已自动降级为 dry-run，核查后可用 --force 执行")
        if exported:
            print(f"  views_exported -> {', '.join(exported.keys())}")
    return 2 if receipt.circuit_tripped else 0


def _cmd_export(args: argparse.Namespace) -> int:
    cfg = MemoryConfig.load(args.config)
    store = MemoryStore(cfg)
    with _sync_exclusive_lock(cfg.data_dir):
        written = ViewCompiler(store).compile_all()
    if args.json:
        print(json.dumps({k: str(v) for k, v in written.items()}, ensure_ascii=False, indent=2))
    else:
        print(f"[millerled-memory export] 已编译输出至 {cfg.export_dir}:")
        for name, path in written.items():
            print(f"  - {name}: {path}")
    return 0




def _cmd_review(args: argparse.Namespace) -> int:
    cfg = MemoryConfig.load(args.config)
    store = MemoryStore(cfg)
    action = args.review_action

    if action == "list":
        with contextlib.closing(store.connect_staging_ro()) as sconn:
            rows = [
                dict(r)
                for r in sconn.execute(
                    "SELECT id, kind, entity, content, source_agent, mention_count, created_at "
                    "FROM proposals WHERE route_tier = 'T3_REVIEW' ORDER BY mention_count DESC, created_at DESC"
                ).fetchall()
            ]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        elif not rows:
            print("[millerled-memory review] 当前无待审阅的 T3 提案。")
        else:
            for r in rows:
                print(f"- {r['id']} [{r['kind']}/{r['entity'] or '-'}] ({r['source_agent']}, x{r['mention_count']}): {r['content']}")
        return 0

    pid = (args.proposal_id or "").strip()
    if not pid:
        print("错误：approve / reject 必须指定 proposal_id。", file=sys.stderr)
        return 1

    with db_session(store.connect_staging) as sconn:
        sconn.execute("BEGIN IMMEDIATE")
        row = sconn.execute("SELECT id, route_tier FROM proposals WHERE id = ?", (pid,)).fetchone()
        if not row:
            print(f"未找到提案：{pid}", file=sys.stderr)
            return 1
        if action == "reject":
            sconn.execute("DELETE FROM proposals WHERE id = ?", (pid,))
            print(f"[millerled-memory review] 已驳回并移除提案 {pid}")
            return 0
        # approve -> 升级为 T1_PROVISIONAL，可选立即晋升并重编视图
        sconn.execute("UPDATE proposals SET route_tier = 'T1_PROVISIONAL', expires_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now','+7 days') WHERE id = ?", (pid,))

    if args.promote:
        receipt = Maintainer(store).run(force=False)
        if not receipt.dry_run:
            ViewCompiler(store).compile_all()
        print(f"[millerled-memory review] 已批准并触发晋升 {pid} (promoted={receipt.promoted_count})")
    else:
        print(f"[millerled-memory review] 已批准提案 {pid} -> T1_PROVISIONAL（下次 maintain 正式入主库）")
    return 0




def _cmd_forget(args: argparse.Namespace) -> int:
    cfg = MemoryConfig.load(args.config)
    store = MemoryStore(cfg)
    ledger = TombstoneLedger(store)
    with _sync_exclusive_lock(cfg.data_dir):
        res = ledger.forget_record(args.record_id, reason=args.reason, export_views=not args.no_export)
    if not res.get("ok"):
        print(f"[millerled-memory forget] 失败：{res}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        views = "已跳过视图重编" if args.no_export else "已重编视图"
        print(f"[millerled-memory forget] 已逻辑删除 {res['record_id']} -> 墓碑 {res['tombstone_id']}（{views}）")
    return 0


def _cmd_tombstones(args: argparse.Namespace) -> int:
    cfg = MemoryConfig.load(args.config)
    store = MemoryStore(cfg)
    ledger = TombstoneLedger(store)
    if args.tomb_action == "list":
        rows = ledger.list_active()
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        elif not rows:
            print("[millerled-memory tombstones] 当前无活跃墓碑记录。")
        else:
            for r in rows:
                print(f"- {r['id']} [{r['kind']}/{r['entity'] or '-'}] ({r['deleted_at'][:10]}): {r['content']}  # {r['reason']}")
        return 0
    tid = (args.tombstone_id or "").strip()
    if not tid:
        print("错误：restore 必须指定 tombstone_id。", file=sys.stderr)
        return 1
    ok = ledger.restore(tid)
    print(f"[millerled-memory tombstones] {'已解除封杀' if ok else '未找到活跃墓碑'}：{tid}")
    return 0 if ok else 1


def _cmd_judge(args: argparse.Namespace) -> int:
    from .judge import MemoryJudge
    cfg = MemoryConfig.load(args.config)
    with _sync_exclusive_lock(cfg.data_dir):
        store = MemoryStore(cfg)
        judge = MemoryJudge(store)
        out: dict = {}
        if not args.report_only:
            out["evaluation"] = judge.evaluate_pending(limit=args.limit, dry_run=args.dry_run)
        rep = judge.build_report()
        ev = out.get("evaluation", {})
        if ev.get("shadow_mode"):
            rep["would"] = ev.get("decisions", [])
        from .quality import report
        out["monthly"] = report(cfg)
        out["report"] = rep
        if not args.dry_run and (args.write_report or not args.report_only):
            cfg.export_dir.mkdir(parents=True, exist_ok=True)
            rp = cfg.export_dir / "JUDGE_REPORT.md"
            atomic_write(rp, judge.render_report_markdown(rep))
            out["report_path"] = str(rp)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        ev = out.get("evaluation")
        if ev:
            print(
                f"[millerled-memory judge] traces={ev.get('evaluated_traces', 0)} "
                f"items={ev.get('evaluated_items', 0)} verdicts={ev.get('verdicts', {})} "
                f"suppressed={len(ev.get('newly_suppressed', []))} "
                f"WOULD_suppress={len(ev.get('would_suppress', []))} WOULD_penalize={len(ev.get('would_penalize', []))}"
            )
        def rate(k):
            return f"{rep[k]:.1%}" if rep[k] is not None else "unknown"
        print(
            f"[millerled-memory judge-report] total={rep['total_evaluated']} "
            f"helpful={rate('helpful_rate')} noise={rate('noise_rate')} "
            f"misleading={rate('misleading_rate')} rec_min_score={rep.get('recommended_min_score')}"
        )
    return 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    from adapters.claude_code import collect_claude_code
    from adapters.codex import collect_codex
    cfg = MemoryConfig.load(args.config)
    store = MemoryStore(cfg)
    root_p = Path(args.root) if args.root else None
    results = []
    if args.source in ("claude_code", "all"):
        results.append(collect_claude_code(store, root=root_p if args.source == "claude_code" else None))
    if args.source in ("codex", "all"):
        results.append(collect_codex(store, root=root_p if args.source == "codex" else None))
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for r in results:
            print(f"[millerled-memory ingest:{r['source']}] files={r['files_scanned']} turns={r['turns_seen']} accepted={r['accepted']}")
    return 0


def _cmd_restore(args):
    from .recovery import restore
    print(json.dumps(restore(args.snapshot, args.destination), ensure_ascii=False))
    return 0


def _cmd_audit(args):
    from .quality import audit
    result = audit(MemoryConfig.load(args.config), args.cases)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(any(result[k]["foreign"] or result[k]["duplicate_queries"] for k in ("title", "prefix", "people", "cases") if k in result))


def _cmd_quality(args):
    from .quality import report
    print(json.dumps(report(MemoryConfig.load(args.config), args.labels), ensure_ascii=False, indent=2))
    return 0


def register_core_commands(subparsers: argparse._SubParsersAction) -> None:
    recovery = subparsers.add_parser("restore", help="校验并恢复日快照到新目录，拒绝覆盖")
    recovery.add_argument("snapshot", type=Path)
    recovery.add_argument("destination", type=Path)
    recovery.set_defaults(func=_cmd_restore)

    audit = subparsers.add_parser("audit", help="只读核验本地原文、人物图谱与热温层标题检索，仅输出汇总")
    audit.add_argument("--config", required=True)
    audit.add_argument("--cases", type=Path, help="JSONL query/project/expected_ids")
    audit.set_defaults(func=_cmd_audit)

    quality = subparsers.add_parser("quality", help="按月汇总评审、使用与人工核验结果")
    quality.add_argument("--config")
    quality.add_argument("--labels", type=Path)
    quality.set_defaults(func=_cmd_quality)

    p_maint = subparsers.add_parser("maintain", help="执行夜间闭环维护：衰减沉底、冲突晋升、向量回填、熔断与视图编译")
    p_maint.add_argument("--config", default=None, help="指定 config.yaml 路径")
    p_maint.add_argument("--dry-run", action="store_true", help="仅试算并输出回执，不落盘")
    p_maint.add_argument("--force", action="store_true", help="忽略熔断阈值强制落盘")
    p_maint.add_argument("--no-export", action="store_true", help="仅维护数据库，不重编视图")
    p_maint.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    p_maint.set_defaults(func=_cmd_maintain)

    p_exp = subparsers.add_parser("export", help="立即编译导出 SOUL.md / USER.md / MEMORY.md / REVIEW_QUEUE.md")
    p_exp.add_argument("--config", default=None, help="指定 config.yaml 路径")
    p_exp.add_argument("--json", action="store_true", help="以 JSON 格式输出路径")
    p_exp.set_defaults(func=_cmd_export)

    p_rev = subparsers.add_parser("review", help="审阅 T3 人工确认队列：list / approve / reject")
    p_rev.add_argument("review_action", choices=["list", "approve", "reject"])
    p_rev.add_argument("proposal_id", nargs="?", default=None, help="提案 ID（approve/reject 时必填）")
    p_rev.add_argument("--promote", action="store_true", help="approve 后立即执行 maintain 晋升并重编视图")
    p_rev.add_argument("--config", default=None, help="指定 config.yaml 路径")
    p_rev.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_rev.set_defaults(func=_cmd_review)

    p_fgt = subparsers.add_parser("forget", help="显式遗忘指定记忆并写入防复活墓碑账本")
    p_fgt.add_argument("record_id", help="要逻辑删除的主库 record_id")
    p_fgt.add_argument("--reason", default="", help="删除/废弃原因")
    p_fgt.add_argument("--no-export", action="store_true", help="不立即重编视图")
    p_fgt.add_argument("--config", default=None, help="指定 config.yaml 路径")
    p_fgt.add_argument("--json", action="store_true", help="JSON 输出")
    p_fgt.set_defaults(func=_cmd_forget)

    p_tmb = subparsers.add_parser("tombstones", help="管理显式删除账本：list / restore")
    p_tmb.add_argument("tomb_action", choices=["list", "restore"])
    p_tmb.add_argument("tombstone_id", nargs="?", default=None)
    p_tmb.add_argument("--config", default=None)
    p_tmb.add_argument("--json", action="store_true")
    p_tmb.set_defaults(func=_cmd_tombstones)

    p_ing = subparsers.add_parser("ingest", help="增量采集 Claude Code / Codex 本地会话日志送入暂存闸门")
    p_ing.add_argument("--source", choices=["claude_code", "codex", "all"], default="all")
    p_ing.add_argument("--root", default=None, help="可选自定义会话日志目录")
    p_ing.add_argument("--config", default=None)
    p_ing.add_argument("--json", action="store_true")
    p_ing.set_defaults(func=_cmd_ingest)

    p_jdg = subparsers.add_parser("judge", help="使用云端大模型异步自评 Hook 注入质量并生成阈值校准报告")
    p_jdg.add_argument("--limit", type=int, default=30, help="单次最多评审的 trace 条数")
    p_jdg.add_argument("--dry-run", action="store_true", help="仅试评不写库")
    p_jdg.add_argument("--report-only", action="store_true", help="不调模型，仅基于历史评审生成校准报告")
    p_jdg.add_argument("--write-report", action="store_true", help="将校准报告写入 views/JUDGE_REPORT.md")
    p_jdg.add_argument("--config", default=None)
    p_jdg.add_argument("--json", action="store_true")
    p_jdg.set_defaults(func=_cmd_judge)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="memoryctl-core")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_core_commands(subparsers)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
