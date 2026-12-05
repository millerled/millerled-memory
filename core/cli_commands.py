from __future__ import annotations
import argparse
import json
import sys
from dataclasses import asdict

from .compiler import ViewCompiler
from .config import MemoryConfig
from .maintainer import Maintainer
from .store import MemoryStore


def _cmd_maintain(args: argparse.Namespace) -> int:
    cfg = MemoryConfig.load(args.config)
    store = MemoryStore(cfg)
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
    written = ViewCompiler(store).compile_all()
    if args.json:
        print(json.dumps({k: str(v) for k, v in written.items()}, ensure_ascii=False, indent=2))
    else:
        print(f"[millerled-memory export] 已编译输出至 {cfg.export_dir}:")
        for name, path in written.items():
            print(f"  - {name}: {path}")
    return 0


def register_core_commands(subparsers: argparse._SubParsersAction) -> None:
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="memoryctl-core")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_core_commands(subparsers)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
