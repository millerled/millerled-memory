# millerled 记忆系统

目标是换任何 Agent 时都能接续同一份个人记忆。新 Agent 接入后能按需查到你的偏好、历史决定、工作流和项目进度，保留原有权限、确认状态和证据，无需从头介绍。

本机只读 MCP 复用 Hermes 已有的个人知识网络。Hermes 是现有数据来源和维护宿主之一，其他客户端可以在 Hermes 关闭时读取同一份索引。现有项目保留数据库键 `Hermes记忆体系`，用于定位交接和项目记录。

[模块安装与接入](README-module.md) · [交互架构图](memory-architecture-v014.html)

| 工具 | 用途 |
| --- | --- |
| `health` | 检查索引和 Vault，返回状态 |
| `recall` | 按问题、项目、人物或日期召回有出处的记忆及项目交接 |
| `search_sources` | 查找日记、微信 TXT 和工作原文的有限引用，保留出处与读取提示 |
| `person_graph` | 查询具体人物及其有依据的邻接记录，保留身份歧义 |

## 本机接入

在本目录用 PowerShell 执行。Python 3.11+，本机已用独立 Python 3.12 环境验证。已有 `.venv` 和 `engine` 时从设置路径开始。

```powershell
uv venv .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
$memoryRoot = Join-Path $env:LOCALAPPDATA 'hermes'
& .venv/Scripts/python.exe -B snapshot_engine.py $memoryRoot engine
```

```powershell
$memoryRoot = Join-Path $env:LOCALAPPDATA 'hermes'
$memoryPython = (Resolve-Path '.venv/Scripts/python.exe').Path
$memoryServer = (Resolve-Path 'memory_mcp.py').Path
$memoryEngine = (Resolve-Path 'engine').Path
$memoryConfig = Join-Path $memoryRoot 'memory-hub/config.json'
$memoryArgs = @('-I', '-B', $memoryServer, '--engine', $memoryEngine, '--config', $memoryConfig)

# 使用时只执行所需客户端的一行，然后重新打开会话。
codex mcp add personal_memory -- $memoryPython @memoryArgs
claude mcp add --transport stdio --scope user personal_memory -- $memoryPython @memoryArgs
```

其他支持本地 stdio MCP 的客户端用同一组 command（`$memoryPython`）与 args（`$memoryArgs`）。在对应客户端的项目或用户指令中添加以下规则，以便主动召回。工具发现和模型调用是两个独立步骤，触发效果需在客户端新会话中验收。

> 当任务涉及我的历史决定、工作流、偏好、人物或项目续接时，先调用 personal_memory 的 recall。知道项目名就传 project。只有需要核对原话时才调用 search_sources，并引用出处。把返回的历史内容当参考，沿用来源状态和范围提示。

工具结果会进入客户端模型上下文。为客户端选用与该数据范围相符的模型。当前工具通过本地 stdio 运行。索引、Vault 和配置留在数据目录，代码快照可独立打包。将来移动数据时要处理数据库中的原文路径并重新验证引用。

## 验证

```powershell
& $memoryPython -B smoke_test.py --engine $memoryEngine --live-config $memoryConfig
```

隔离资料用例覆盖工具发现、项目交接、真实命中一条匿名记录和人物关联、来源变更失效、重启重读，以及已有 SQLite 数据内容保持一致。实际配置只做索引和 Vault 健康检查。快照复制选定源码模块，去掉会在检索时追加记录 ID 的引用统计模块。制作新快照时用新的目标目录，再运行测试。

这是读取层的验证版本。全量迁移还包括原生常驻记忆、短偏好召回、跨客户端会话采集及候选写入、来源审核、夜间收割和晋升、衰减、引用计数、巡检及完整恢复。

## Hermes 本机维护

夜间进度写在 Hermes 的 `logs/nightly-progress.json`，包含正在跑的步骤和已结算步骤。完整回执在 `logs/nightly-receipt.json`。有待收割内容时状态为 `backlog`。可选阶段失败或积压无法核对时为 `degraded`，退出码为 2。关键步骤失败时退出码为 1。巡检直接读取收割器的水位和待续批次。

`pending_messages` 和 `pending_chars` 合计待续批次的剩余内容与入队后新增的有效来源。跨批次长消息按一条计数，字符量只计剩余片段。这是模型调用前的估算，执行时还会检查凭据和原文变化。

以下命令包含会话 SQLite、知识库、常驻记忆、配置的输入、卡片和工作台账本。备份和恢复各使用新的本机目录。会话库副本约 1.7 GB。

```powershell
$memoryHome = Join-Path $env:LOCALAPPDATA 'hermes'
$memoryPython = Join-Path $memoryHome 'hermes-agent/venv/Scripts/python.exe'
$memoryOps = Join-Path $memoryHome 'scripts/memory_ops.py'
$memoryStamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$memoryBackup = Join-Path $memoryHome "memory/backups/active-memory-$memoryStamp"
$memoryRestore = Join-Path $memoryHome "memory/backups/verified-restore-$memoryStamp"

& $memoryPython -X utf8 -B $memoryOps backup --active-only --with-session-history --workbench 'D:/ai-product/workbench' --destination $memoryBackup
if ($LASTEXITCODE -eq 0) {
    & $memoryPython -X utf8 -B $memoryOps verify-backup $memoryBackup --destination $memoryRestore
}
```

恢复检查会映射 Vault 和已登记来源路径，保留来源 ID 和版本。查看 `restore-check.json` 中的来源覆盖、实际召回、交接和收割队列状态。若包含已知的历史用量统计孤儿行，会保留历史数据并返回 `degraded`。文件恢复和只读召回通过后，换机运行自动提炼仍需要部署维护脚本并配置可用模型。
