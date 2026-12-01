"""Bind the portable memory module to a Memory Hub and configure local clients."""

import argparse
import asyncio
from base64 import b64encode
from datetime import date
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent
SERVER = "personal_memory"
REVIEW = {
    "coverage": "memory_coverage",
    "reading-window": "memory_reading_windows",
    "preview": "memory_review_preview",
    "checklist": "memory_review_checklist",
    "candidate-context": "memory_candidate_context",
    "candidate-opinion": "memory_candidate_opinion",
    "obsidian": "memory_obsidian_review",
    "identity-associations": "memory_person_associations",
}


def default_config() -> Path:
    candidates = []
    if root := os.environ.get("HERMES_HOME"):
        candidates.append(Path(root))
    if local := os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(local) / "hermes")
    candidates.append(Path.home() / ".hermes")
    paths = [root / "memory-hub/config.json" for root in candidates]
    return next((path for path in paths if path.is_file()), paths[0])


def launch_config(engine: Path, config: Path, allow_write: bool, *, session_db=None,
                  session_namespace=None, project_scope=None, resident_profile=None) -> dict:
    args = ["-I", "-B", str(ROOT / "memory_mcp.py"), "--engine", str(engine),
            "--config", str(config)]
    if allow_write:
        args.append("--allow-handoff-write")
    if bool(session_db) != bool(session_namespace):
        raise ValueError('Session database and namespace must be provided together')
    if session_db:
        from session_memory import session_scope

        args.extend(['--session-db', str(session_db.resolve())])
        for namespace in session_scope(session_namespace):
            args.extend(['--session-namespace', namespace])
    if project_scope is not None:
        if not project_scope.strip() or allow_write:
            raise ValueError('Project scope requires a non-empty project and read-only memory')
        args.extend(['--project-scope', project_scope.strip()])
    if resident_profile is not None:
        if allow_write:
            raise ValueError('Resident profiles require a read-only server')
        args.extend(['--resident-profile', str(resident_profile.absolute())])
    return {"command": sys.executable, "args": args}


def render_client(client: str, launch: dict) -> str:
    if client == "claude":
        return json.dumps({"mcpServers": {SERVER: launch}}, ensure_ascii=False, indent=2)
    if client == "hermes":
        import yaml

        return yaml.safe_dump({"mcp_servers": {SERVER: launch}}, allow_unicode=True, sort_keys=False)
    if client == "codex":
        return (f"[mcp_servers.{SERVER}]\n"
                + "\n".join(f"{key} = {json.dumps(value, ensure_ascii=False)}"
                            for key, value in launch.items()))
    return json.dumps(launch, ensure_ascii=False, indent=2)


def render_hook(client: str, engine: Path, config: Path, project: str) -> str:
    arguments = ['-I', '-B', str(ROOT / 'memory_hook.py'), '--engine', str(engine),
                 '--config', str(config), '--project', project, '--client', client]
    if client == 'claude':
        handler = {'type': 'command', 'command': sys.executable, 'args': arguments, 'timeout': 4}
        return json.dumps({'hooks': {'UserPromptSubmit': [{'hooks': [handler]}]}},
                          ensure_ascii=False, indent=2)
    argv = [sys.executable, *arguments]
    if os.name == 'nt':
        # The host runs this command through a Windows shell. Starting it with
        # a quoted executable can lose the first/last quotes before it runs.
        executable, parameters = ("'" + value.replace("'", "''") + "'"
                                  for value in (argv[0], subprocess.list2cmdline(argv[1:])))
        script = ("$ErrorActionPreference = 'Stop'\n"
                  '$start = [System.Diagnostics.ProcessStartInfo]::new()\n'
                  f'$start.FileName = {executable}\n'
                  f'$start.Arguments = {parameters}\n'
                  '$start.UseShellExecute = $false\n'
                  '$child = [System.Diagnostics.Process]::Start($start)\n'
                  '$child.WaitForExit()\nexit $child.ExitCode')
        encoded = b64encode(script.encode('utf-16-le')).decode('ascii')
        powershell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        command = subprocess.list2cmdline([str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive',
                                           '-EncodedCommand', encoded])
    else:
        command = shlex.join(argv)
    return ('[[hooks.UserPromptSubmit]]\n[[hooks.UserPromptSubmit.hooks]]\n'
            'type = "command"\ncommand = ' + json.dumps(command, ensure_ascii=False)
            + '\ntimeout = 4\n')


async def check(launch: dict) -> int:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async with stdio_client(StdioServerParameters(**launch)) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=30) as session:
            await session.initialize()
            tools = sorted(tool.name for tool in (await session.list_tools()).tools)
            result = await session.call_tool("health", {})
    status = result.structured_content or {}
    print(json.dumps({"tools": tools, **status}, ensure_ascii=False))
    readable = (status.get('index_readable') and status.get('vault_present')
                and status.get('session_readable', True) and status.get('profile_readable', True))
    return 0 if readable else 1


def data_home(config: Path) -> Path:
    options = json.loads(config.read_text(encoding="utf-8"))
    return (config.parent / options.get("hermes_home", "..")).resolve()


def engine_command(script: Path, config: Path, arguments: list[str]) -> int:
    env = {**os.environ, "HERMES_HOME": str(data_home(config)),
           "HERMES_MEMORY_PYTHON": sys.executable, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-B", str(script), "--config", str(config),
                           *arguments], env=env, check=False).returncode


def packet_command(engine: Path, config: Path, arguments: list[str]) -> int:
    os.environ['HERMES_HOME'] = str(data_home(config))
    sys.path.insert(0, str(engine / 'memory-hub'))
    from memory_hub import KINDS, MemoryHub
    from structured_memory import recall_packet

    parser = argparse.ArgumentParser(prog='memoryctl hub packet')
    parser.add_argument('text', nargs='?')
    for scope in ('person', 'project', 'since', 'until'):
        parser.add_argument('--' + scope)
    parser.add_argument('--categories', nargs='+', choices=sorted(KINDS | {'feelings', 'candidates'}))
    parser.add_argument('--per-category', type=int, default=5)
    parser.add_argument('--max-chars', type=int, default=12000)
    parser.add_argument('--search-mode', choices=('literal', 'lexical', 'hybrid', 'lexical-zh'), default='lexical-zh')
    parser.add_argument('--include-workflow-material', action='store_true', help='显式复核未确认工作流材料')
    parser.add_argument('--confirmed-only', action='store_true', help='仅返回已确认且通过来源核验的记录')
    parser.add_argument('--effective-at', type=date.fromisoformat, help='按北京时间日期复核某项决定、偏好或工作流')
    handoff = parser.add_mutually_exclusive_group()
    handoff.add_argument('--include-handoff', dest='include_handoff', action='store_true',
                         help='定向查询也附带项目交接')
    handoff.add_argument('--no-handoff', dest='include_handoff', action='store_false', help='省略项目交接')
    parser.set_defaults(include_handoff=None)
    hub = MemoryHub(config, initialize=False, track_references=False)
    result = recall_packet(hub, **vars(parser.parse_args(arguments)))
    print(json.dumps(result, ensure_ascii=False))
    return 0


def parser_for_module() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="绑定现有知识网络 config.json")
    parser.add_argument("--engine", type=Path, default=ROOT / "engine")
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser('session-import', help='幂等导入会话 JSONL 到独立 SQLite')
    sub.add_argument('database', type=Path)
    sub.add_argument('input', type=Path)
    sub.add_argument('--format', choices=('canonical', 'codex', 'claude'), default='canonical')
    sub.add_argument('--namespace', help='显式指定原生会话的检索范围')
    sub.add_argument('--project-root', type=Path, help='原生会话须匹配的项目目录，导入 .jsonl.zst 时必填')
    sub.add_argument('--watch', type=int, metavar='SECONDS', help='在当前进程增量读入新增的完整原生消息')
    sub = commands.add_parser('session-collect', help='发现并采集明确选定项目的原生会话')
    sub.add_argument('database', type=Path)
    sub.add_argument('source_root', type=Path, help='Codex sessions 或 Claude 单项目会话目录')
    sub.add_argument('--project-root', type=Path, required=True, help='与原生会话 cwd 精确匹配的项目目录')
    sub.add_argument('--format', choices=('codex', 'claude'), required=True)
    sub.add_argument('--namespace', required=True, help='只用于此项目与来源的会话命名空间')
    collection_mode = sub.add_mutually_exclusive_group()
    collection_mode.add_argument('--watch', type=int, metavar='SECONDS', help='在当前进程定时发现文件并追读')
    collection_mode.add_argument('--review-origins', action='store_true', help='只读核对已采集 Codex 会话的来源')
    sub = commands.add_parser('obsidian-structured', help='导出指定项目的结构化 Obsidian 笔记')
    sub.add_argument('--project', required=True)
    sub = commands.add_parser('snapshot-export', help='导出手动选定的已确认记录供其他机器只读查询')
    sub.add_argument('output', type=Path)
    sub.add_argument('--project', required=True)
    selection = sub.add_mutually_exclusive_group()
    selection.add_argument('--record-id', action='append', help='从当前确认记录手动选一条，可重复')
    selection.add_argument('--approved-snapshot', type=Path, help='按已审核副本中的原样条目刷新')
    sub.add_argument('--profile-manifest', type=Path, help='为指定远端读者重新核对基础资料选单')
    sub.add_argument('--profile-reader', help='只允许此读者访问该副本')
    sub.add_argument('--valid-hours', type=int, default=24)
    sub = commands.add_parser('handoff-update', help='预检、按版本更新或恢复项目交接')
    sub.add_argument('--project', required=True)
    draft = sub.add_mutually_exclusive_group(required=True)
    draft.add_argument('--file', type=Path, help='本地 UTF-8 交接草案')
    draft.add_argument('--from-version', help='恢复指定的历史版本')
    sub.add_argument('--apply', action='store_true', help='写入正式交接，并归档上一版本')
    sub.add_argument('--expected-updated-at', help='预检返回的版本戳，首次写入用 absent')
    sub = commands.add_parser('handoff-history', help='列出指定项目的本地交接版本')
    sub.add_argument('--project', required=True)
    sub = commands.add_parser('ruminate', help='只读检查记忆来源、更正谱系与疑似冲突')
    scope = sub.add_mutually_exclusive_group(required=True)
    scope.add_argument('--project')
    scope.add_argument('--all', action='store_true', help='扫描全部结构记录和身份别名')
    sub.add_argument('--limit', type=int, default=100)
    sub.add_argument('--record-queue', action='store_true', help='全库扫描并更新库外的本地复核队列')
    sub = commands.add_parser('rumination-queue', help='查询本地复核队列和已写的复核意见')
    sub.add_argument('--state', choices=('open', 'not_seen', 'all'), default='open')
    sub.add_argument('--case', type=int)
    sub.add_argument('--limit', type=int, default=100)
    sub = commands.add_parser('rumination-note', help='为本地复核待办追加一条意见')
    sub.add_argument('case', type=int)
    sub.add_argument('--file', type=Path, required=True)
    sub = commands.add_parser('rumination-retry', help='按待办范围准备或提交单批提炼方案')
    sub.add_argument('case', type=int)
    mode = sub.add_mutually_exclusive_group()
    mode.add_argument('--plan-file', type=Path, help='提交已绑定来源版本的本地证据方案')
    mode.add_argument('--show-passages', action='store_true', help='准备方案时显示限定批次的原文段落')
    sub = commands.add_parser('session-sync-hermes', help='从 Hermes state.db 增量采集指定范围的会话原文')
    sub.add_argument('database', type=Path)
    sub.add_argument('--source', type=Path, required=True)
    sub.add_argument('--namespace', required=True)
    selector = sub.add_mutually_exclusive_group(required=True)
    selector.add_argument('--channel', help='精确匹配 Hermes sessions.source')
    selector.add_argument('--session-id', help='精确匹配一个 Hermes session ID')
    sub.add_argument('--batch-size', type=int, default=1000)
    mode = sub.add_mutually_exclusive_group()
    mode.add_argument('--watch', type=int, metavar='SECONDS', help='持续同步，追平后每隔指定秒数轮询')
    mode.add_argument('--replay-after-id', type=int, help='重扫已同步的 ID 区间，保留正常检查点')
    sub = commands.add_parser('session-search', help='按 namespace 只读检索会话原文')
    sub.add_argument('database', type=Path)
    sub.add_argument('--namespace', required=True, action='append')
    sub.add_argument('--text', required=True)
    sub.add_argument('--budget-chars', type=int, default=6000)
    sub.add_argument('--strategy', choices=('bm25', 'session', 'window'), default='bm25')
    sub.add_argument('--excerpts', action='store_true', help='对超长命中返回带原文范围的短摘录')
    sub.add_argument('--reranker-model', type=Path, help='可选的本地 ONNX cross-encoder 文件')
    sub.add_argument('--reranker-tokenizer', type=Path, help='与本地模型匹配的 tokenizer.json')
    sub.add_argument('--rerank-top-k', type=int, default=40)
    sub.add_argument('--rerank-mode', choices=('model', 'rrf'), default='rrf')
    sub = commands.add_parser('session-distill', help='从历史用户会话生成带原文引用的本地复核候选')
    sub.add_argument('database', type=Path)
    sub.add_argument('--namespace', required=True, action='append')
    sub.add_argument('--session-id')
    sub.add_argument('--since', required=True, type=date.fromisoformat)
    sub.add_argument('--until', required=True, type=date.fromisoformat)
    sub.add_argument('--as-of', type=date.fromisoformat, help='复核基准日，默认使用所选偏移的当前日期')
    sub.add_argument('--utc-offset', default='+00:00', help='日历日期使用的 UTC 偏移，例如 +08:00')
    sub.add_argument('--limit', type=int, default=30)
    sub.add_argument('--offset', type=int, default=0, help='使用上一页的 next_offset 继续复核同一归档副本')
    sub.add_argument('--review-after-days', type=int, default=180)
    sub.add_argument('--counts-only', action='store_true', help='仅输出候选数量')
    sub.add_argument('--proposal-file', type=Path, help='核验本地历史候选 JSON，引用须绑定消息修订及原文字符区间')
    sub = commands.add_parser('harvest-audit', help='只读核验旧收割笔记的原生来源与时间')
    sub.add_argument('--note', type=Path, help='收割目录内的单份笔记相对路径')
    review = sub.add_mutually_exclusive_group()
    review.add_argument('--include-review', action='store_true', help='同时返回所选笔记对应的原生用户引句，供本地复核')
    review.add_argument('--review-index', action='store_true', help='列出待复核材料的位置，不输出引句')
    review.add_argument('--selection', help='用复核索引中的选择码只打开一条引句')
    sub.add_argument('--offset', type=int, default=0, help='复核索引下一页的 next_offset')
    sub.add_argument('--expand-cited-sessions', action='store_true', help='核对已验证引用之前同一会话的其他用户消息')
    sub.add_argument('--as-of', type=date.fromisoformat, help='复核年龄基准日，默认北京时间今天')
    sub = commands.add_parser('session-app-archive', help='预览、暂存或复查 Codex 应用归档原话')
    sub.add_argument('page', type=Path, help='read_thread JSON 或 -（标准输入）')
    sub.add_argument('--project-root', type=Path, required=True)
    action = sub.add_mutually_exclusive_group()
    action.add_argument('--counts-only', action='store_true')
    action.add_argument('--capture', help='预览返回的一条候选选择码')
    action.add_argument('--recheck', action='store_true', help='复查已暂存的引文，默认只读')
    sub.add_argument('--apply', action='store_true', help='将复查已证实变化的旧引文移出当前召回')
    sub.add_argument('--database', type=Path)
    sub.add_argument('--project')
    sub.add_argument('--namespace')
    sub = commands.add_parser('session-withdraw', help='预检或撤回指定命名空间内的会话或单条消息')
    sub.add_argument('database', type=Path)
    sub.add_argument('--namespace', required=True)
    sub.add_argument('--session-id', required=True)
    sub.add_argument('--turn-id', help='省略时撤回此会话，并阻止后续同步再入库')
    sub.add_argument('--apply', action='store_true', help='将所选消息从活跃召回与引文验证中撤回')
    sub = commands.add_parser('session-approve', help='预检或明确确认一条以历史用户原话为依据的记忆')
    sub.add_argument('database', type=Path)
    approval_input = sub.add_mutually_exclusive_group(required=True)
    approval_input.add_argument('--proposal-file', type=Path)
    approval_input.add_argument('--harvest-selection', help='旧收割审计的待复核选择码')
    sub.add_argument('--harvest-note', type=Path, help='选择码对应的旧收割笔记相对路径')
    sub.add_argument('--expand-cited-sessions', action='store_true', help='在同会话补查范围内复核选择码')
    sub.add_argument('--namespace', required=True)
    sub.add_argument('--project', required=True)
    sub.add_argument('--input-dir', type=Path, required=True)
    sub.add_argument('--title', required=True)
    sub.add_argument('--valid-to', help='确认记录的失效时刻。临时陈述必填，截止当刻起失效')
    sub.add_argument('--apply', action='store_true', help='将这条复核通过的候选写入正式知识库')
    sub.add_argument('--confirmation-source', help='批准这条记忆的明确依据或编号')
    for name in ('status', 'doctor'):
        sub = commands.add_parser(name, help='只读统一诊断，未知状态显式报告')
        sub.add_argument('--verify-sources', action='store_true')
        sub.add_argument('--verify-session-index', action='store_true')
        sub.add_argument('--project-root', type=Path)
        sub.add_argument('--backup-root', type=Path)
    sub = commands.add_parser('hook-config', help='生成明确续接指定项目时读取交接的 Hook 配置')
    sub.add_argument('client', choices=('codex', 'claude'))
    sub.add_argument('--project', required=True)
    for name in ("client", "check"):
        sub = commands.add_parser(name)
        if name == "client":
            sub.add_argument("client", choices=("codex", "claude", "hermes", "stdio"))
        sub.add_argument("--allow-handoff-write", action="store_true")
        sub.add_argument('--session-db', type=Path)
        sub.add_argument('--session-namespace', action='append', help='允许检索的会话范围，可重复指定')
        sub.add_argument('--project-scope', help='将只读记忆限制到一个明确项目')
        sub.add_argument('--resident-profile', type=Path, help='为此只读连接启用指定的常驻条目选单')
    sub = commands.add_parser("hub", help="运行原有知识网络子命令")
    sub.add_argument("arguments", nargs=argparse.REMAINDER)
    sub = commands.add_parser("review", help="运行原有审核、覆盖或阅读窗口工具")
    sub.add_argument("tool", choices=tuple(REVIEW))
    sub.add_argument("arguments", nargs=argparse.REMAINDER)
    sub = commands.add_parser("resident", help="显式读取指定的常驻记忆文件")
    sub.add_argument("name", choices=("USER", "MEMORY", "SOUL"))
    sub = commands.add_parser('profile-preview', help='本地预览一个可选的常驻条目及其选择信息')
    sub.add_argument('source', choices=('USER', 'MEMORY'))
    sub.add_argument('position', type=int, help='以独立的 § 行划分的非空条目序号，从 1 开始')
    sub = commands.add_parser("backup", help="本机创建现有数据的备用副本")
    sub.add_argument("destination", type=Path)
    sub.add_argument("--with-session-history", action="store_true")
    sub.add_argument("--workbench", type=Path)
    sub.add_argument('--session-db', type=Path, help='同时快照独立 session-memory SQLite')
    sub.add_argument('--with-review-queue', action='store_true', help='同时备份本地复核待办和意见')
    sub.add_argument('--repair-session-search-index', action='store_true',
                     help='仅在备份快照中重建已识别损坏的会话 trigram 派生索引')
    sub = commands.add_parser("restore", help="将备份恢复到新目录并验证")
    sub.add_argument("backup", type=Path)
    sub.add_argument("destination", type=Path)
    sub.add_argument('--quarantine-orphan-usage', action='store_true',
                     help='仅在恢复副本中保留隔离孤立会话统计，原库与备份保持可回读')
    sub.add_argument('--session-withdrawals-from', type=Path,
                     help='用同一会话索引的更新副本保留撤回、应用归档复查及 Hermes 回退结果')
    sub.add_argument('--confirm-legacy-session-origin', action='store_true',
                     help='确认无索引身份的旧备份与指定原库同源，命令仍核对原始路径和留存历史')
    return parser


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(ROOT))
    parser = parser_for_module()
    args = parser.parse_args()
    engine = args.engine.resolve()
    config = (args.config or default_config()).resolve()
    if args.command == 'session-app-archive':
        from session_app_archive import capture, inspect_page, read_page, recheck

        options = (args.database, args.project, args.namespace)
        selected = args.capture or args.recheck
        if (selected and not all(options)) or (not selected and any(options)):
            parser.error('--capture 或 --recheck 需要同时指定 --database、--project、--namespace')
        if args.apply and not args.recheck:
            parser.error('--apply 只能与 --recheck 一起使用')
        if args.page == Path('-'):
            page = read_page(sys.stdin.buffer)
        else:
            with args.page.open('rb') as stream:
                page = read_page(stream)
        archive = inspect_page(page, args.project_root, selection=args.capture)
        result = archive.report
        if selected:
            sys.path.insert(0, str(engine / 'memory-hub'))
            from memory_archive_sources import archive_source
            from memory_hub import MemoryHub

            approved, namespaces = archive_source(MemoryHub(config, initialize=False), args.project)
            if approved != args.database.resolve() or args.namespace not in namespaces:
                raise ValueError('Archive session database or namespace is not assigned to this project')
            if args.recheck:
                result = recheck(approved, args.namespace, archive, apply=args.apply)
            else:
                if len(result['candidates']) != 1:
                    raise ValueError('The selected quote did not match this archive page')
                result = capture(approved, args.namespace, archive, result['candidates'][0])
        if args.counts_only:
            result.pop('candidates')
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result['status'] in ('unknown_version', 'older_page', 'version_conflict') else 0
    if args.command == 'session-withdraw':
        from session_memory import SessionMemory

        try:
            result = SessionMemory(args.database).withdraw(args.namespace, args.session_id, args.turn_id,
                                                           apply=args.apply)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(json.dumps({'status': 'error', 'detail': str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == 'session-collect':
        from session_collect import SessionCollector
        from session_memory import SessionMemory

        if args.watch is not None and args.watch < 1:
            parser.error('--watch 秒数必须大于零')
        try:
            collector = SessionCollector(SessionMemory(args.database), args.source_root, args.project_root,
                                         args.format, args.namespace)
            if args.review_origins:
                report = collector.review_codex_origins()
                print(json.dumps(report, ensure_ascii=False))
                return 2 if report['status'] == 'degraded' else 0
            previous = None
            while True:
                result = collector.poll()
                result['status'] = ('degraded' if result['errors'] else
                                    'pending' if result['files_deferred'] else 'ok')
                if result != previous:
                    print(json.dumps(result, ensure_ascii=False), flush=True)
                if args.watch is None:
                    return 2 if result['errors'] else 0
                previous = result
                time.sleep(args.watch)
        except KeyboardInterrupt:
            return 130
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(json.dumps({'status': 'error', 'detail': str(exc)}, ensure_ascii=False))
            return 1
    if args.command == 'session-distill':
        from session_distillation import distill_sessions

        try:
            proposals = None
            if args.proposal_file is not None:
                with args.proposal_file.open(encoding='utf-8-sig') as stream:
                    data = stream.read(200001)
                if len(data) > 200000:
                    raise ValueError('Proposal file exceeds size limit')
                proposals = json.loads(data)
                if proposals is None:
                    raise ValueError('Proposal file must contain a JSON array')
            result = distill_sessions(args.database, args.namespace, since=args.since, until=args.until,
                                      session_id=args.session_id, limit=args.limit, as_of=args.as_of,
                                      counts_only=args.counts_only, review_after_days=args.review_after_days,
                                      utc_offset=args.utc_offset, proposals=proposals, offset=args.offset)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(json.dumps({'status': 'error', 'error_type': type(exc).__name__, 'detail': str(exc)},
                             ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == 'session-sync-hermes':
        from hermes_session_sync import HermesSyncError, sync_hermes

        if args.watch is not None and args.watch < 1:
            parser.error('--watch 秒数必须大于零')
        try:
            while True:
                try:
                    result = sync_hermes(args.database, args.source, args.namespace, channel=args.channel,
                                         session_id=args.session_id, batch_size=args.batch_size,
                                         replay_after_id=args.replay_after_id)
                except sqlite3.OperationalError as exc:
                    primary_code = getattr(exc, 'sqlite_errorcode', 0) & 255
                    if args.watch is None or primary_code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    print(json.dumps({'status': 'retry', 'reason': 'sqlite_busy'}), flush=True)
                    time.sleep(args.watch)
                    continue
                print(json.dumps(result, ensure_ascii=False), flush=True)
                if args.watch is None or result.get('excluded_origin'):
                    return 0
                if not result['more']:
                    time.sleep(args.watch)
        except HermesSyncError as exc:
            print(json.dumps({'status': 'error', 'detail': str(exc)}, ensure_ascii=False))
            return 1
        except KeyboardInterrupt:
            return 130
    if args.command in ('session-import', 'session-search'):
        from session_memory import SessionMemory

        store = SessionMemory(args.database)
        if args.command == 'session-import':
            from session_jsonl import TranscriptCursor, codex_archive, iter_agent_turns

            if (args.format != 'canonical') != bool(args.namespace):
                parser.error('Codex / Claude 导入须显式指定 --namespace；canonical 使用行内范围')
            if args.watch is not None and (args.watch < 1 or args.format == 'canonical'):
                parser.error('--watch 需要 Codex / Claude 格式和正整数秒数')
            if args.project_root is not None and args.format == 'canonical':
                parser.error('--project-root 适用于原生 Codex / Claude 会话')
            if codex_archive(args.input) and (args.format != 'codex' or args.project_root is None or args.watch is not None):
                parser.error('.jsonl.zst 需要 --format codex、--project-root 和一次性导入')
            try:
                if args.input.resolve() == store.path or (store.path.exists() and args.input.samefile(store.path)):
                    raise ValueError('Source and target must be separate files')
                project = args.project_root.resolve(strict=True) if args.project_root is not None else None
                if project is not None and not project.is_dir():
                    raise ValueError('Project root must be a directory')
                collection = ((args.namespace, str(project), str(project), f'{args.format}-import')
                              if project is not None else None)
                if args.format == 'canonical':
                    with args.input.open(encoding='utf-8-sig') as stream:
                        result = store.ingest(json.loads(line) for line in stream if line.strip())
                elif args.watch is None:
                    result = store.ingest(iter_agent_turns(args.input, args.format, args.namespace, project=project),
                                          collection=collection)
                else:
                    from dataclasses import replace

                    cursor = TranscriptCursor()
                    while True:
                        if cursor.identity is not None:
                            stat = args.input.stat()
                            if (stat.st_dev, stat.st_ino) == cursor.identity and stat.st_size == cursor.position:
                                time.sleep(args.watch)
                                continue
                        pending = replace(cursor)
                        try:
                            result = store.ingest(iter_agent_turns(args.input, args.format, args.namespace,
                                                                  cursor=pending, live=True, project=project),
                                                  collection=collection)
                        except sqlite3.OperationalError as exc:
                            primary_code = getattr(exc, 'sqlite_errorcode', 0) & 255
                            if primary_code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                                raise
                            time.sleep(args.watch)
                            continue
                        if cursor.identity is None or pending.position != cursor.position:
                            print(json.dumps(result, ensure_ascii=False), flush=True)
                        if pending.outside_project:
                            return 0
                        cursor = pending
                        time.sleep(args.watch)
            except KeyboardInterrupt:
                return 130
            except (OSError, ValueError, sqlite3.Error) as exc:
                print(json.dumps({'status': 'error', 'error_type': type(exc).__name__, 'detail': str(exc)},
                                 ensure_ascii=False))
                return 1
        else:
            ranked = None
            rerank = None
            if args.reranker_model or args.reranker_tokenizer:
                from session_reranker import LocalReranker, order_candidates

                if not args.reranker_model or not args.reranker_tokenizer:
                    parser.error('本地重排需要同时提供模型和 tokenizer 文件')
                if args.strategy != 'bm25':
                    parser.error('本地重排目前只支持 BM25 策略')
                try:
                    rerank = LocalReranker(args.reranker_model, args.reranker_tokenizer,
                                           top_k=args.rerank_top_k)
                except ImportError:
                    parser.error('本地重排需要可选依赖 onnxruntime、tokenizers 和 numpy')
                hits = store.rank(args.namespace, args.text)
                scores = rerank.score_prefix(args.text, hits)
                ranked = order_candidates(hits, scores, fuse=args.rerank_mode == 'rrf')
            result = store.context(args.namespace, args.text, budget_chars=args.budget_chars,
                                   strategy=args.strategy, ranked=ranked, excerpts=args.excerpts)
            if rerank is not None:
                result['reranker'] = {'mode': args.rerank_mode, 'scored_candidates': len(scores)}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command in ('status', 'doctor'):
        from memory_diagnostics import diagnose

        result = diagnose(engine, config, verify_sources=args.verify_sources,
                          verify_session_index=args.verify_session_index,
                          project_root=args.project_root, backup_root=args.backup_root)
        print(json.dumps(result, ensure_ascii=False))
        return {'ok': 0, 'degraded': 2, 'error': 1}[result['status']]
    if args.command != "restore" and not config.is_file():
        parser.error("找不到知识网络配置，请用 --config 指定已有 config.json")
    if args.command == 'harvest-audit':
        from harvest_audit import audit, harvest_paths

        if (args.include_review or args.selection is not None) and args.note is None:
            parser.error('--include-review 和 --selection 需要指定一份 --note')
        try:
            root, source = harvest_paths(config)
            result = audit(root, source, note=args.note, include_review=args.include_review,
                           as_of=args.as_of, expand_cited_sessions=args.expand_cited_sessions,
                           review_index=args.review_index, review_offset=args.offset, selection=args.selection)
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            print(json.dumps({'status': 'error', 'error_type': type(exc).__name__}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == 'session-approve':
        if ((args.harvest_selection is None) != (args.harvest_note is None)
                or args.expand_cited_sessions and args.harvest_selection is None):
            parser.error('--harvest-selection 需要指定 --harvest-note')
        sys.path.insert(0, str(engine / 'memory-hub'))
        from memory_hub import MemoryHub
        from session_approval import approve_session

        try:
            hub = MemoryHub(config, initialize=False, track_references=False)
            proposals, harvest = None, None
            if args.proposal_file is not None:
                with args.proposal_file.open(encoding='utf-8-sig') as stream:
                    raw = stream.read(12001)
                if len(raw) > 12000:
                    raise ValueError('Approval proposal file exceeds size limit')
                proposals = json.loads(raw)
            else:
                harvest = (args.harvest_note, args.harvest_selection, args.expand_cited_sessions)
            result = approve_session(hub, args.database, proposals, namespace=args.namespace, project=args.project,
                                     input_dir=args.input_dir, title=args.title, apply=args.apply,
                                     confirmation_source=args.confirmation_source, valid_to=args.valid_to, harvest=harvest)
        except (OSError, ValueError, RuntimeError, ImportError, TypeError, KeyError, sqlite3.Error) as exc:
            print(json.dumps({'status': 'error', 'error_type': type(exc).__name__, 'detail': str(exc)},
                             ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == 'snapshot-export':
        sys.path.insert(0, str(engine / 'memory-hub'))
        from memory_hub import MemoryHub
        from memory_io import BusyError, FileLock
        from memory_snapshot import export_snapshot, snapshot_bytes

        hub = MemoryHub(config, initialize=False, track_references=False)
        try:
            with FileLock(hub.root / 'snapshot-export.lock'):
                snapshot, omitted = export_snapshot(hub, args.project, args.record_id or (),
                                                    approved_snapshot=args.approved_snapshot, hours=args.valid_hours,
                                                    profile_reader=args.profile_reader, profile_manifest=args.profile_manifest)
            serialized = snapshot_bytes(snapshot)
            with args.output.open('xb') as stream:
                stream.write(serialized)
        except (BusyError, OSError, ValueError, sqlite3.Error) as exc:
            print(json.dumps({'status': 'error', 'error_type': type(exc).__name__, 'detail': str(exc)},
                             ensure_ascii=False))
            return 1
        receipt = {'project': snapshot['project'], 'records': len(snapshot['records']), 'omitted': omitted,
                   'exported_at': snapshot['exported_at'], 'expires_at': snapshot['expires_at']}
        if args.profile_reader is not None:
            receipt.update(reader=args.profile_reader, profile_entries=len(snapshot['profile']))
        print(json.dumps(receipt, ensure_ascii=False))
        return 0
    if args.command in ('handoff-update', 'handoff-history'):
        sys.path.insert(0, str(engine / 'memory-hub'))
        from memory_hub import MemoryHub
        from memory_handoff import (
            apply_handoff, list_handoff_history, preview_handoff, read_handoff_version,
        )

        project = args.project.strip()
        if not project:
            parser.error('项目名不能为空')
        hub = MemoryHub(config, initialize=False, track_references=False)
        if args.command == 'handoff-history':
            result = {'project': project, 'history': list_handoff_history(hub, project)}
        else:
            if args.apply != bool(args.expected_updated_at):
                parser.error('--apply 和 --expected-updated-at 必须同时使用')
            content = (args.file.read_bytes().decode('utf-8-sig') if args.file else
                       read_handoff_version(hub, project, args.from_version))
            if args.apply:
                expected = None if args.expected_updated_at == 'absent' else args.expected_updated_at
                result = apply_handoff(hub, project, content, expected_updated_at=expected)
            else:
                result = preview_handoff(hub, project, content)
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result.get('status') == 'conflict' else 0
    if args.command in ('obsidian-structured', 'ruminate', 'rumination-queue', 'rumination-note',
                        'rumination-retry'):
        sys.path.insert(0, str(engine / 'memory-hub'))
        from memory_hub import MemoryHub

        hub = MemoryHub(config, initialize=False, track_references=False)
        if args.command == 'ruminate':
            if args.record_queue:
                from memory_review_queue import refresh_queue

                if not args.all:
                    parser.error('--record-queue 只用于 --all，避免局部扫描误改变全库待办')
                result = refresh_queue(hub, limit=args.limit)
            else:
                from memory_rumination import inspect_memory

                result = inspect_memory(hub, project=args.project, limit=args.limit)
        elif args.command == 'rumination-queue':
            from memory_review_queue import list_queue

            result = list_queue(hub, state=args.state, case=args.case, limit=args.limit)
        elif args.command == 'rumination-note':
            from memory_review_queue import record_note

            with args.file.open(encoding='utf-8-sig') as stream:
                result = record_note(hub, args.case, stream.read(4001))
        elif args.command == 'rumination-retry':
            from memory_batch_retry import apply_retry, preview_retry

            if args.plan_file:
                with args.plan_file.open(encoding='utf-8-sig') as stream:
                    plan = stream.read(262145)
                if len(plan) > 262144:
                    raise ValueError('Retry plan exceeds size limit')
                result = apply_retry(hub, args.case, json.loads(plan))
            else:
                result = preview_retry(hub, args.case, show_passages=args.show_passages)
        else:
            from structured_memory import publish_structured

            result = publish_structured(hub, args.project)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == 'hook-config':
        if not args.project.strip():
            parser.error('项目名不能为空')
        print(render_hook(args.client, engine, config, args.project.strip()))
        return 0
    if args.command in ("client", "check"):
        launch = launch_config(engine, config, args.allow_handoff_write,
                               session_db=args.session_db, session_namespace=args.session_namespace,
                               project_scope=args.project_scope, resident_profile=args.resident_profile)
        if args.command == "check":
            return asyncio.run(check(launch))
        print(render_client(args.client, launch))
        return 0
    if args.command == "hub":
        if args.arguments and args.arguments[0] == 'packet':
            return packet_command(engine, config, args.arguments[1:])
        return engine_command(engine / "memory-hub/memory_hub.py", config,
                              args.arguments or ["--help"])
    if args.command == "review":
        return engine_command(engine / "scripts" / f"{REVIEW[args.tool]}.py", config, args.arguments)
    if args.command == "resident":
        root = data_home(config)
        note = root / ("SOUL.md" if args.name == "SOUL" else f"memories/{args.name}.md")
        print(note.read_text(encoding="utf-8"))
        return 0
    if args.command == 'profile-preview':
        from memory_mcp import add_engine_path

        add_engine_path(engine)
        from memory_hub import MemoryHub
        from resident_profile import preview

        hub = MemoryHub(config, initialize=False)
        print(json.dumps(preview(hub.home, args.source, args.position), ensure_ascii=False))
        return 0

    from memory_recovery import SessionReconciliationError, backup, restore

    if args.command == "backup":
        result = backup(engine, data_home(config), config, args.destination.resolve(),
                        session_history=args.with_session_history, workbench=args.workbench,
                        repair_session_index=args.repair_session_search_index, session_database=args.session_db,
                        review_queue=args.with_review_queue)
    else:
        try:
            result = restore(engine, args.backup.resolve(), args.destination.resolve(),
                             quarantine_orphan_usage=args.quarantine_orphan_usage,
                             session_withdrawals_from=args.session_withdrawals_from,
                             confirm_legacy_session_origin=args.confirm_legacy_session_origin)
        except SessionReconciliationError as exc:
            print(json.dumps({'status': 'error', 'scope': 'session reconciliation', 'reason': str(exc)}))
            return 1
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result.get("status") == "degraded" else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(json.dumps({'status': 'error', 'error_type': type(exc).__name__,
                          'scope': 'memoryctl operation'}, ensure_ascii=False))
        raise SystemExit(1)
