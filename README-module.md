# millerled 记忆系统 · 模块接入

目标是任何 Agent 都能接续同一份个人记忆。更换客户端或模型后，已接入的 Agent 能按需召回同一份偏好、决定、工作流和项目进度，并保留来源和确认状态。

把模块绑定到一份已有的 Memory Hub 配置。Hermes 提供现有数据和维护入口，也可同其他本机客户端及命令行共读同一索引。要接到独立恢复库，使用恢复目录里的 `memory-hub/config.json`。读取已有记忆时模块可以独立于 Hermes 应用运行。正文中的 `Hermes记忆体系` 是现有项目存储键，也是已配置的 Hook 续接用语中的项目名。

## 跨 Agent 接入方式

| Agent 支持的能力 | 接入方式 |
| --- | --- |
| 本机 stdio MCP | 绑定同一记忆库，使用配套 Skill 或项目指令引导模型按需查询。支持 Hook 时可在明确续接时提前带入交接。 |
| 本地命令执行 | 配套 Skill 可用 `memoryctl.py hub packet` 读取同一索引。 |
| 文件或文本输入 | 可以提供经选择的结构化 Markdown。自动召回和跨设备按权限读本机库仍有待接入。 |

当前项目的 Codex 与 Claude Code 已接入只读 MCP。接入新 Agent 后，用同一问题核对是否能召回相同的已确认信息和来源，并检查其他项目是否受访问范围限制。

### 远端读取

Windows 继续持有可写主库。坚果云适合 Obsidian 笔记和已完成的一致性备份。SQLite WAL 要求读写进程和库在同一主机，跨端复制运行中的库文件无法替代服务。 [SQLite WAL](https://sqlite.org/wal.html) · [SQLite 在线备份](https://sqlite.org/backup.html)

腾讯云上的 Agent 可读取服务器磁盘上的限定项目副本。本机休眠期间，服务器仍可提供最近发布且在有效期内的版本。其他机器上的 Agent 可用 SSH stdio 读取服务器上的同一份副本。腾讯云实例和登录身份沿用该实例已有的 SSH 管理方式。 [腾讯云 CVM SSH 密钥](https://intl.cloud.tencent.com/document/product/213/6092) · [轻量应用服务器实例密钥](https://intl.cloud.tencent.com/document/product/1103/41392)

Muse Code 支持 stdio 和 Streamable HTTP。安装在可执行 `ssh` 的机器时，可把下方只读 SSH 命令作为它的本地 MCP 配置。个人版 Meta Muse 的帮助文档另提供自建连接器入口，公开分发的连接器通过开发平台提交和审核。个人账号可用性和自建入口对 MCP URL 及鉴权方式的支持需要实际连接验证。合成项目已用标准客户端在本机验证带鉴权的 Streamable HTTPS，现有远端部署入口为 SSH。 [Muse Code MCP 文档](https://meta-models.github.io/muse-code-sdk/next/guides/extend/mcp-servers/) · [Meta Muse 自建连接器](https://www.meta.com/en-gb/help/superintelligence/1687253048996149/) · [连接器上架指南](https://platform.muse.ai/docs) · [MCP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

### 可独立服务的项目副本

先从本机 `recall` 的项目结果选取允许传输的记录 ID。导出只接收指定项目内通过来源核验且已经确认的记录。预检输出会列出遗漏原因，新副本保留标题、陈述、时间和引用 ID。

```powershell
$memoryPython = (Resolve-Path .venv/Scripts/python.exe).Path
& $memoryPython .\memoryctl.py snapshot-export ./approved-project.json --project '演示项目' --record-id '<已选记录 ID>' --valid-hours 24
& $memoryPython -I -B .\memory_snapshot.py ./approved-project.json --project '演示项目'
```

第二条命令是 MCP 客户端的 stdio 启动项，可以在副本所在机器执行。服务配置固定项目名，提供 `health` 和 `recall`。`health` 带发布时间、截止时间与可用状态。副本到期或发生项目不匹配时拒绝召回。

`recall` 支持简短主题、原文关键词或引用编号。精确命中返回 `records`。遇到 `related_only` 时，只返回可能相关的标题和编号。Agent 可以用其中一个编号再查，核对陈述是否支持用户问的对象、条件和时间。省略 `text` 时列出当前副本的有效记录。

### 按已审核内容刷新副本

保留上一次审核并成功发布的副本。下一次刷新将它传入 `--approved-snapshot`，并写到新文件。

```powershell
& $memoryPython .\memoryctl.py snapshot-export ./refresh.json --project '演示项目' --approved-snapshot ./last-published.json --valid-hours 24
```

每条记录重新核对当前来源、确认状态、使用期限和上次审核的原样内容。同 ID 的工作流改写后会在预检中显示 `changed_since_approval`。原副本的传输有效期结束后，仍可用它来核对这些条目的授权范围。刷新成功发布后，以新副本作为下一次的输入。所有条目都已退出时，也发布这份新版空副本，让读端立即清空结果。新增内容或需要恢复发布的条目由人重新选择并审核。

### 通过 SSH 发布和读取同一份副本

服务器安装代码包及其锁定依赖，并为单个项目指定本地目录和目标文件。让远端项目账号持有该目录，SSH 公钥分别绑定发布和读取两个固定命令。示例中的路径、项目名和公钥在部署时替换。

```text
restrict,command="/usr/bin/python3 -I -S -B /opt/miller/memory_snapshot.py /srv/miller/project.json --project '演示项目' --clock-state /srv/miller/project-clock.json --install" ssh-ed25519 <发布者公钥>
restrict,command="/opt/miller/.venv/bin/python -I -B /opt/miller/memory_snapshot.py /srv/miller/project.json --project '演示项目' --clock-state /srv/miller/project-clock.json --reader codex --reader-grant /etc/miller/grants/codex.json" ssh-ed25519 <读端公钥>
```

在各客户端的 SSH 配置中分别使用对应身份，固定已核对的服务器主机密钥，并设置 `StrictHostKeyChecking yes`、`IdentitiesOnly yes` 和 `BatchMode yes`。两个命令使用 `-T` 关闭终端分配。 [OpenSSH 服务端密钥选项](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT) · [OpenSSH 客户端配置](https://man.openbsd.org/ssh_config.5#StrictHostKeyChecking)

导出后可在 bash 中运行 `ssh -T miller-project-publisher miller-publish < approved-project.json`。Windows PowerShell 可用 Python 把文件按原字节交给 SSH。

```powershell
$publish = @'
import subprocess
import sys
from pathlib import Path

subprocess.run(['ssh', '-T', sys.argv[1], 'miller-publish'],
               input=Path(sys.argv[2]).read_bytes(), check=True)
'@
& $memoryPython -c $publish miller-project-publisher .\approved-project.json
```

已经支持 stdio 的外部 Agent 可配置以下启动项。运行在服务器上的 Agent 也可以由有权读取该文件的账号直接启动前面的本地命令。

```json
{"command": "ssh", "args": ["-T", "miller-project-reader", "miller-read"]}
```

Muse Code 的个人设置可将该命令放在 `mcpServers` 下。首次核对时可以在 Muse Code 的 `/mcp` 中检查服务器状态和工具列表。 [Muse Code MCP 设置](https://meta-models.github.io/muse-code-sdk/next/guides/extend/mcp-servers/)

```json
{
  "schema_version": 1,
  "mcpServers": {
    "miller": {
      "type": "stdio",
      "command": "ssh",
      "args": ["-T", "miller-project-reader", "miller-read"]
    }
  }
}
```

发布的回执只返回范围、时间和条数。同一主库按顺序导出，安装端核对项目、格式和有效期，按导出时间接受更新，并用一次文件替换提交。两台机器需校准系统时间。内容相同的重试无需再写文件，旧版本和同一时间戳的冲突版本会被拒绝。撤回后保持原选择的记录 ID 重新导出，旧证据失效后可产生空副本。发布后已连接的读端在下次查询时即可看到更新。复制到其他目录的旧快照依自己的有效期生效。

v0.53.0 可用 `--clock-state` 保存已经观察到的到期时刻。发布与读取使用同一台主机上的同一状态文件和本地锁。读端先保存已跨过的期限再返回结果。SSH 重连或进程重启后，时钟回拨期间也会从保存的时间下界继续计时。状态文件缺失、损坏或无法写入时拒绝需要它的读取。

首次启用时在空的副本目标路径发布，让发布端建立状态文件。项目账号需要能更新自己的时钟状态，发布命令仍由单独的 SSH 公钥绑定。恢复时单独核对最新状态与副本，避免把两者同时恢复到旧版本。已有只读目录和省略该参数的调用继续使用 v0.35.0 的进程内计时。服务器仍需校准时间，首次观察前的错误时钟会影响到期判断。

v0.55.0 在使用 `--clock-state` 的发布中，把最近获准的副本标识也写入同一状态文件。只恢复副本文件时，替换进去的旧版无法通过核验。发布中断时，重发同一份副本可恢复读取，也可按正常流程发布更新版本。现有时钟状态在首次成功重发时补上发布标识。发布端与所有读端应一起升级，恢复备份时保留最新状态文件。

v0.54.0 的 `--reader` 和 `--reader-grant` 将读端身份及授权文件绑定到固定的 SSH 命令。授权文件由服务器管理员管理，远端项目账号只读。每个项目、每个读端使用独立文件。以下示例在服务器管理员 shell 中为 `codex` 创建一次全新的授权。

```bash
install -d -m 0755 /etc/miller/grants
grant_tmp=$(mktemp /etc/miller/grants/.codex.XXXXXX)
python3 -c 'import json,sys,uuid; print(json.dumps(dict(project=sys.argv[1], reader=sys.argv[2], generation=uuid.uuid4().hex)))' '演示项目' codex > "$grant_tmp" &&
  chmod 0644 "$grant_tmp" &&
  mv "$grant_tmp" /etc/miller/grants/codex.json
```

撤回时移除对应授权文件，保留其他读端的授权。已连接读端在接下来的健康检查和召回中会被拒绝。彻底停用某把密钥时，也从 SSH 授权清单移除它。重新授权时生成新的 UUID 并重新连接，恢复备份时也应重建授权。已经返回的内容仍可能保存在客户端历史中。省略两个参数的旧配置沿用 SSH 层授权。

### 为一个远端 Agent 选定基础资料

v0.70.0 支持在某个读端的同一 MCP 连接上，通过 `profile` 读取选定的基础资料，通过 `recall` 查询已确认的项目记录。使用下面本地基础资料的 `profile-preview` 生成明确选单，专门审核可发送给这个读端的条目。导出重新核对当前文字、账本、有效期和可识别凭据。每条资料仅包含文本和截止时间，副本本身也有有效期。

```powershell
& $memoryPython .\memoryctl.py snapshot-export ./muse-private.json --project '演示项目' --profile-reader muse --profile-manifest ./approved-muse-profile.json --approved-snapshot ./approved-project.json --valid-hours 24
```

`--approved-snapshot` 可使用已审核的项目副本或该读端的上次副本。也可改用 `--record-id` 选取项目记录，或只导出基础资料。每次刷新都显式传入该读端的选单。移除一个条目后重新导出和发布，已连接读端下次调用就会更新。可用 `[]` 选单清空基础资料，同时保留选中的项目记录。完全撤回读端时移除其授权文件。

发布和读取使用同一组 `--with-profile --reader muse --clock-state /srv/miller/muse-clock.json`。安装命令加 `--install`，读取命令加 `--reader-grant /etc/miller/grants/muse.json`。两条命令都指向新的 `/srv/miller/muse-private.json`。每个读端使用独立副本、时钟文件和受限 SSH 命令，副本的文件访问权限限定给对应服务账号和管理员。普通项目副本继续提供 `health` 和 `recall`。

## 解包并验证

在解包目录中执行。安装需要 Python 3.11 或以上版本和 uv。

```powershell
uv sync --locked --python 3.12
$memoryPython = (Resolve-Path .venv/Scripts/python.exe).Path
& $memoryPython .\memoryctl.py check
```

默认查找当前 Hermes 的知识网络配置。可选的全局参数 `--config` 放在子命令前。

本版使用 `pyproject.toml` 与 `uv.lock` 锁定传递依赖。Python 支持范围为 3.11–3.13，当前验收环境是 Windows Python 3.12。`requirements.txt` 保留顶层依赖列表，用于已有调用方。

```powershell
& $memoryPython .\memoryctl.py --config 'C:/恢复副本/memory-hub/config.json' check
```

## 接入客户端

```powershell
& $memoryPython .\memoryctl.py client codex
& $memoryPython .\memoryctl.py client claude
& $memoryPython .\memoryctl.py client hermes
```

- **Codex** 将地址对应的 `[mcp_servers.personal_memory]` 节放入客户端的 `config.toml`。
- **Claude Code** 将 JSON 中的 `personal_memory` 项并入项目的 `.mcp.json`，通过项目工具授权启用。
- **Hermes** 将 YAML 中的 `personal_memory` 项并入现有 `mcp_servers`。重新启动宿主后可以运行 `hermes mcp test personal_memory` 端到端验证。
- 支持本地 stdio MCP 的其他客户端用 `client stdio` 生成启动命令和参数。

默认工具是 `health`、`recall`、`search_sources`、`person_graph`。如果某个客户端需要保存交接，生成配置时加 `--allow-handoff-write`。该客户端获得 `save_handoff`，同名项目已有交接时会替换全文并保留旧版。修改已有交接时，传入 `recall` 返回的 `handoff.updated_at` 作为 `expected_updated_at`，防止覆盖复核期间写入的版本。为兼容旧客户端，省略版本戳时，检查基于服务收到写入请求后看到的当前版本。正式事实的确认和更正使用已有本地命令。

## 安装配套 Skill

把包里的 `skills/personal-memory` 整个目录放入客户端的 Skill 目录。Skill 提供调用规则，数据读取仍使用上面配置的 MCP。仅支持 MCP 的客户端也可以把 `SKILL.md` 正文作为项目指令使用。

| 客户端 | 个人 Skill 目录 | 项目 Skill 目录 |
| --- | --- | --- |
| Codex | `%USERPROFILE%/.codex/skills`（如设置了 `CODEX_HOME`，用其 `skills` 子目录） | `.agents/skills` |
| Claude Code | `%USERPROFILE%/.claude/skills` | `.claude/skills` |
| Hermes | 实际 `HERMES_HOME` 下的 `skills` | — |

例如在解包目录执行以下命令，为当前 Windows 用户安装到 Codex。若已安装同名 Skill，先核对现有目录。

```powershell
$skillRoot = Join-Path ($env:CODEX_HOME ?? (Join-Path $env:USERPROFILE '.codex')) 'skills'
New-Item -Path $skillRoot -ItemType Directory -Force | Out-Null
Copy-Item -LiteralPath './skills/personal-memory' -Destination $skillRoot -Recurse
```

打开新会话，用「继续上次的某个项目，先查交接」验证调用。也可以在 Codex 中用 `$personal-memory` 明确选中 Skill。自动选择取决于客户端和模型。

## 自动读取项目交接

在模块目录用安装环境的 Python 生成项目专用配置。项目名应与记忆库内的交接名称一致。

```powershell
& $memoryPython .\memoryctl.py hook-config codex --project 'Hermes记忆体系'
& $memoryPython .\memoryctl.py hook-config claude --project 'Hermes记忆体系'
```

Codex 输出 TOML，可并入项目 `.codex/config.toml` 或个人 `config.toml`。Claude Code 输出 JSON，将其中的 `hooks.UserPromptSubmit` 项合并到项目 `.claude/settings.json` 或个人 `settings.json` 的对应列表。保留已有 Hook 项。生成结果使用当前模块及 Python 的绝对路径，移动模块后重新生成。

v0.62.0 在 Windows 为 Codex 生成 PowerShell 启动命令，并以编码的参数传递脚本位置、配置路径和项目名，保留空格、中文和引号。可用 `memoryctl.py doctor --project-root .` 检查生成后的路径。Codex 的 Hook 信任与实际执行由客户端单独检查。

Codex 首次使用新 Hook 时，在 `/hooks` 中核对并信任该定义。Claude Code 按客户端的项目信任设置加载 Hook。配置生效后，新会话输入「继续Hermes记忆体系」或「继续Hermes记忆体系，检查当前进度」会在模型请求前读取交接。「继续」或普通问题由 Skill 和 MCP 按当前对话处理。多个项目可分别生成配置，追加到对应事件的列表中。

Hook 通过模块自带引擎只读访问选定索引。单次查询超时两秒，最多带入 6,000 字符交接，附更新时间、人工交接标记及截断状态。交接满 30 天或日期异常时返回 `review_due`，应核对当前项目状态再引用。未命中时输出为空，查询失败时退出码为零，并向客户端错误流报告本轮读取不可用。已获取的交接随当前请求送入客户端使用的模型。自动触发支持上述明确的续接句式，更复杂的指代由 Skill 配合 MCP 查询。

运行 `smoke_hook.py --engine ./engine` 可在临时库验证触发、无关问题、项目隔离、损坏配置、输出长度和数据只读。它使用虚构内容。

## 统一诊断与恢复验收

```powershell
& $memoryPython .\memoryctl.py status --project-root .
& $memoryPython .\memoryctl.py doctor --verify-sources --project-root .
```

两个入口均只读。`--verify-sources` 复用现有来源复核逻辑。诊断显示索引绑定、依赖版本、积压单元、Hermes 会话队列、最近维护回执、备份恢复及项目 Hook 配置。缺失信息显式标为 `unknown`，损坏项目标为 `error`，部分问题标为 `degraded`。退出码分别为成功 0、错误 1、降级或未知 2。Hook 配置可读和路径存在只证明配置状态，其信任与实际执行分别保留未知。

维护回执超过 48 小时标为过期，这是本版采用的诊断阈值。不同维护频率可以后续调整。默认备份目录是数据根目录的 `memory/backups`，存于其它位置时传 `--backup-root`。报告包含本地路径、计数和复核提示，应按个人资料保存。

`doctor --verify-session-index` 额外检查 Hermes 会话库完整性，大库检查可能需要较长时间，本版使用 30 秒计算预算，超预算标为未知。默认状态查询将未执行的深度检查标为未知。备份与恢复的完整性检查会等待完成。

```powershell
& $memoryPython .\memoryctl.py backup 'D:/私人备份/新快照' --with-session-history
& $memoryPython .\memoryctl.py restore 'D:/私人备份/新快照' 'D:/私人备份/独立恢复目录' --quarantine-orphan-usage
& $memoryPython .\memoryctl.py --config 'D:/私人备份/独立恢复目录/memory-hub/config.json' check
```

新备份增加逐文件 SHA-256，用于在恢复前发现复制后发生的内容损坏。旧版备份仍可恢复，文件哈希核验范围标为未知。恢复始终使用新目录，在报告中分别列出文件完整性、来源有效性和会话统计引用。存在未核验来源时总体状态保留降级，防止记录数相同掩盖证据问题。

若 SQLite 明确报告会话快照的 `messages_fts_trigram` 倒排索引损坏，可在备份命令增加 `--repair-session-search-index`。该选项仅重建快照中已识别的派生全文索引，复核完整性和消息数量，并记录 `snapshot_repairs`。其它数据库缺陷仍中止备份。原会话库的修复需单独安排。

`--quarantine-orphan-usage` 显式选择将恢复副本内失去父会话的 `session_model_usage` 行迁入该副本的 `recovery-quarantine.sqlite`。保留原始行号和全部列，原库与备份可继续回读。该选项处理的是会话统计，来源不合格的事实仍保留待复核。清洁合成库可完整通过验收，真实库须按具体问题解释恢复报告。

`smoke_recovery.py --engine ./engine` 使用合成原文验证只读诊断、缺库、损坏回执、数据损坏拒绝、隔离恢复、完整保留统计、来源问题降级、MCP 与项目召回。

## 现有功能入口

v0.6.0 支持从 Hermes 原生会话库增量同步到独立的 SQLite session 库。客户端通过可选的 MCP `session_recall` 查询绑定的命名空间。固定预算的公开评测和逐题比较见 [BENCHMARKS.md](BENCHMARKS.md)。默认四个知识网络工具继续可用。

| 能力 | 模块入口 |
| --- | --- |
| 项目记忆、人物、历史、原文、来源与证据 | MCP 工具，或 `memoryctl.py hub packet/query/graph/source-search` |
| 扫描输入、导入微信 TXT、确认和更正、交接 | `memoryctl.py hub scan/wechat-import/confirm/supersede/handoff` |
| 覆盖、阅读窗口、证据审核、候选上下文及意见 | `memoryctl.py review coverage/reading-window/preview/checklist/candidate-context/candidate-opinion` |
| Obsidian 审核和人物关联 | `memoryctl.py review obsidian/identity-associations` |
| 显式读取常驻记忆 | `memoryctl.py resident USER`，也支持 `MEMORY` 和 `SOUL` |
| 按客户端选用少量常驻资料 | `memoryctl.py profile-preview USER <序号>`，再用 `client ... --resident-profile <选单>` |
| 原生 Hermes 会话增量同步 | `memoryctl.py session-sync-hermes`，可轮询新消息 |
| 会话原文检索 | `memoryctl.py session-search` 或可选 MCP `session_recall` |
| 备份与恢复 | `memoryctl.py backup <新目录>` 和 `memoryctl.py restore <备份> <新目录>` |

```powershell
& $memoryPython .\memoryctl.py hub packet --project '项目名称'
& $memoryPython .\memoryctl.py review coverage
& $memoryPython .\memoryctl.py backup 'D:/私人备份/新的目录' --with-session-history --workbench 'D:/ai-product/workbench'
```

代码包与私人数据分别保存。已有 Hermes 的自动注入、夜间编排、引用计数和模型提炼由宿主入口运行。可执行的本地审核和维护模块随包交付，日常扫描、审核、备份和既有记忆召回可单独运行。MCP 调用返回的内容会进入客户端模型的上下文。

### 给本机客户端选用基础资料

v0.25.0 的 `profile` 工具按需读取用户选给该客户端的有效常驻条目。默认连接只有原有知识网络工具。选单最多列出 8 条，每条最多 320 个字符，来源限于 `USER.md` 和 `MEMORY.md`。项目限定的连接可用同一选项显式增加少量通用个人资料，项目检索仍受原范围约束。

```powershell
& $memoryPython .\memoryctl.py profile-preview USER 1
& $memoryPython .\memoryctl.py client codex --resident-profile 'D:/私人配置/codex-profile.local.json'
& $memoryPython .\memoryctl.py check --resident-profile 'D:/私人配置/codex-profile.local.json'
```

`profile-preview` 按文件内独立 `§` 行划分条目，忽略空段，序号从 1 开始。仅在本机查看返回的 `entry.text`。核对后将返回的 `selection` 对象放入私人 UTF-8 JSON 数组。不同客户端可使用不同选单。选单持有来源、整条原文指纹及账本删除次数。账本须已登记该条目，超过使用期限、出现重复、修改正文或移除条目时停止返回。账本记录删除后，重新加入相同条目也要重新选用。

v0.69.0 在本地选用预览和 `profile` 读取时省略含有可识别凭据的条目。旧选单里的这类条目计入 `unavailable_entries`。其余条目的序号照常按原文件计算。

要撤销授权，从选单移除对应项或移走选单。已连接的客户端下一次调用就会使用新范围。已返回的资料仍可能保存在现有会话上下文或日志。恢复备份时按当前授权核对选单与账本。项目 Hook 和远端项目副本沿用各自的入口。

v0.22.0 的收割器将会话正文与用户追加说明纳入待处理统计，过滤内部通知、隐藏会话、子会话、工具和压缩摘要。`doctor` 分别显示夜间回执的队列状态和当前待处理消息量。每轮开始固定本轮水位上限，新到消息由后续一轮处理。

旧的恢复队列在提炼前核对会话、角色和原文。尚未形成提炼计划的批次可去掉当前排除的输入。已形成计划的批次遇到范围变化，或排队原文已改变，保留原队列和水位供复核。正式任务使用相应版本的收割入口后生效。

## Hermes 会话增量接入

`session-sync-hermes` 只读打开 Hermes 的 `state.db`，按原生消息 ID 读取有序批次。命名空间绑定一个源文件和一个筛选条件。可用 `--session-id` 精确选择单个会话，也可用 `--channel desktop` 选择该 Hermes 渠道中的所有可见会话。先用单个会话验证范围，再按需把对应命名空间接给客户端。

```powershell
$sessionDb = 'D:/记忆/hermes-sessions.sqlite'
$hermesSource = "$env:LOCALAPPDATA/hermes/state.db"
& $memoryPython .\memoryctl.py session-sync-hermes $sessionDb --source $hermesSource --namespace 'hermes-project' --session-id '<Hermes 会话 ID>' --watch 30
# 在另一个终端中检索，或生成客户端配置
& $memoryPython .\memoryctl.py session-search $sessionDb --namespace 'hermes-project' --text '交付时间'
& $memoryPython .\memoryctl.py client codex --session-db $sessionDb --session-namespace 'hermes-project'
```

- 省略 `--watch` 时执行一批。输出 `more: true` 时可重复运行，直到追平。轮询追平后按指定秒数等待，可用 Ctrl+C 退出。目标库里保留断点，重启时沿用同一命令。每批同步提交会话原文、FTS 索引和断点，失败后可从同一点重试。
- 同步保留普通用户和助手的文本、用户追加指令、源会话 ID、消息 ID 及 UTC 时间。规则过滤隐藏会话、工具记录、内部通知、生成的压缩摘要和非文本字段。Hermes 会话压缩或回退前的原文也可能保留，引用应结合时间和后续更正理解。
- v0.40.0 按 Hermes 的原生来源区分互动会话和后台任务。`cron`、`kanban`、`subagent` 和 `tool` 不进入会话索引，按渠道和按会话 ID 的选择采用同一检查。旧命名空间已错误纳入的内容会在该命名空间下次同步时从当前召回退出，旧文本留在历史修订。回执用 `excluded_origin` 标明来源，`updated` 是本轮暂停的行数，监听该来源时处理一次便退出。来源字段为空的旧互动会话沿用原有解析。
- v0.43.0 夜间收割也使用同一组来源规则，覆盖积压计数、新批次和旧队列复查。没有待应用计划的旧队列会跳过已排除的消息。若当前批次已经保存计划或写入部分内容，恢复会停在该批次供复核，保留旧笔记和游标。旧数据库缺少来源列或字段值时仍可读取。
- v0.73.0 过滤 Hermes 以用户角色写入的已知工具调用上限提示和两条压缩续接提示。仅逐字匹配，其他文本照常采集。会话同步在原生会话、消息、角色和原文一致时暂停旧索引中对应的回合，回执记录在 `runtime_notices_suspended`，旧修订仍可审计。夜间队列复核和历史引文核验使用相同判断。
- v0.74.0 识别完整的能力条件偏好，例如在有某个设置选项时长期选择某种通知方式并保留个人原因。提炼和归档审批都保留整句条件、持续性和理由。截去条件或理由的引文、一次性库存、假设、他人转述和问句继续拒绝。条件偏好不得用更宽泛的摘要替换原句。
- 新消息按递增 ID 自动接入。v0.44.0 检查 Hermes 的 `active` 与 `compacted` 标记。两个标记均为 0 的回退或被替代原文不进入召回，普通压缩归档仍可查。已索引的这类行在下一次同步时暂停，原文留在旧修订，即使原生库没有新增 ID 也会检查。恢复旧备份后先同步一次即可补做检查。旧源库缺少标记列或字段值时沿用旧选择规则。
- v0.47.0 在原生会话隐藏时暂停该会话已采集的回合。检测到解除隐藏后，在继续采集新增消息的同时，按旧水位分批补录。显式撤回和原生回退始终受各自的过滤规则约束。旧版运行期间已经解除隐藏且从未采集的历史，可指定 `--replay-after-id <起始 ID>` 分批重扫，下一批传上一次的 `scanned_through_id`。该命令也适用于原地内容更正，旧修订保留。上游物理删除须使用 `session-withdraw` 同步到副本。替换源文件或调整筛选条件时使用新命名空间。
- 使用 `backup --session-db` 可连同断点备份，恢复到 `session-memory/sessions.sqlite` 后，以该副本作为目标并指向同一源即可续传。v0.5 的会话库首次写入时升级到 schema 2。升级后的写入请使用 v0.6 或后续版本。
- 轮询由模块本地进程执行。普通 JSONL 导入继续可用，Hermes 管理的命名空间由对应的原生同步入口维护。

## Codex 和 Claude Code 会话采集

明确选择要记住的原生 JSONL 文件。用不同的命名空间区分来源或项目，重复多个 `--session-namespace` 可让一个客户端检索选中的范围。

```powershell
$sessionDb = 'D:/记忆/projects.sqlite'
& $memoryPython .\memoryctl.py session-import $sessionDb '<Codex rollout JSONL>' --format codex --namespace '项目/codex'
& $memoryPython .\memoryctl.py session-import $sessionDb '<Claude Code transcript JSONL>' --format claude --namespace '项目/claude' --watch 10
& $memoryPython .\memoryctl.py client codex --session-db $sessionDb --session-namespace '项目/codex' --session-namespace '项目/claude'
& $memoryPython .\memoryctl.py session-search $sessionDb --namespace '项目/codex' --namespace '项目/claude' --text '交付时间' --excerpts
```

单文件导入保留用户正文和助手文本，跳过工具、推理、系统注入及 Claude 辅助会话。Codex 当前格式同时记录消息和内部响应，采集读取面向用户的消息事件，以免重复。`--watch` 只处理写完的一行，启动后按字节位置追读。进程重启会重新扫描，已有消息幂等处理。Codex 缺少稳定消息 ID 的旧事件以行号引用，适用于只追加的源文件。

v0.39.0 可直接读取 Codex 应用归档中的 `.jsonl.zst`，并使用与普通 JSONL 相同的原文身份和项目校验。压缩归档要求一次性导入和 `--project-root`。导入在本地流式解压，目标写入同一事务；解压或解析失败会回滚。本机环境通过锁定的 `backports.zstd` 支持现有 Python 版本。指定项目根目录的单文件导入使用新命名空间，之后沿用同一项目和原生格式即可继续导入。目录监听继续用于原生追加日志。

```powershell
& $memoryPython .\memoryctl.py session-import $sessionDb '<Codex 归档 .jsonl.zst>' --format codex --namespace '项目/codex-archive' --project-root $projectRoot
```

v0.17.0 可按指定项目发现新文件。Codex 的源目录为其 `sessions` 目录。Claude Code 的源目录为 `projects` 下单个项目的 transcript 目录。为每个项目和客户端选一个新命名空间。

```powershell
$projectRoot = 'D:/工作/项目'
& $memoryPython .\memoryctl.py session-collect $sessionDb '<Codex sessions 目录>' --project-root $projectRoot --format codex --namespace '项目/auto-codex' --watch 10
& $memoryPython .\memoryctl.py session-collect $sessionDb '<Claude 单项目会话目录>' --project-root $projectRoot --format claude --namespace '项目/auto-claude' --watch 10
```

省略 `--watch` 时扫描一次。有错误的文件单独报告，其余文件继续处理。命名空间与源目录、项目目录和客户端类型绑定。Codex 要求会话元数据和对应轮次的 `cwd` 均匹配项目根目录，Claude Code 要求消息自己的 `cwd` 匹配。缺少作用域证据的旧会话可先人工确认，再用单文件方式导入到另一个命名空间。

v0.67.0 在指定项目根目录的 Codex 导入和目录采集中，跳过会话元数据明确标为 `subagent` 的独立子会话。目录采集将其计入 `files_outside_project`。已有索引若曾采入子会话，可核对会话 ID 后，通过 `session-withdraw` 将它从对应命名空间的当前检索中撤回。指定单个普通 JSONL 文件且省略项目范围时，仍可按原方式人工导入。

v0.68.0 可对既有 Codex 目录采集运行 `--review-origins`。须使用原来的源目录、项目和命名空间。命令只读核对当前仍在索引中的会话，输出明确标记为子 Agent 的 ID 和回合数。原文件缺失、断点不唯一或来源无法核验时，回执将会话列为 `unverified`，退出码为 2。回执不含对话正文。单文件手工导入没有目录采集断点，需另按原始文件核查。

```powershell
& $memoryPython .\memoryctl.py session-collect $sessionDb '<原 Codex sessions 目录>' --project-root $projectRoot --format codex --namespace '项目/auto-codex' --review-origins
& $memoryPython .\memoryctl.py session-withdraw $sessionDb --namespace '项目/auto-codex' --session-id '<已核验的子 Agent 会话 ID>'
```

第二条命令预检撤回范围。核对后可加 `--apply` 完成撤回。审查按文件身份、已保存的首尾锚点和原生 `session_meta` 核对来源。文件仍在追加时可以复核已提交的部分，以实际返回状态为准。

v0.30.0 的 `session-collect` 把已处理的文件位置和会话行一起写入 SQLite。重启后跳过元数据一致的文件，有追加时从上一条完整行之后继续。尚未写完的末行等下一轮。`files_skipped` 统计跳过的文件，`bytes_consumed` 统计新处理的完整字节数。读取期间文件变化会暂缓到下次，回执显示 `pending`。源应按追加方式写入。采集核对文件身份、大小和已提交内容首尾各最多 4 KiB，覆盖小文件全段、大文件首尾。替换、截断或已知边界变化请先核对来源。旧库首次使用新采集器需要建立断点。源中出现与索引抵触的同 ID 消息，又找不到上次入库的原位置和内容时，本文件会保留复核。第一次保存断点后会话库使用 schema 5，修改会话库的模块也须使用 v0.30.0 或更新版本。

`session_recall` 的访问范围由 MCP 启动参数决定。多范围查询用同一字符预算，引用带命名空间、会话 ID、消息 ID 和修订号。可以传配置内的 `namespace` 单独核对某个来源。传 `excerpts=true` 后，超出剩余预算的消息可返回包含关键词的有界原文及字符位置。查询项目内一条具体旧决定时，`recall` 的 `include_handoff=false` 和 `budget_chars` 可减少整份交接占据的上下文。

v0.41.0 在会话检索、上下文扩展、历史提炼和审批中省略包含可辨识明文凭据的整条消息。识别包含显式密码赋值、常见授权头、带密码的连接地址、私钥标记和部分令牌格式。普通密码管理讨论仍可检索。过滤在查询时执行，适用于已建立的索引，原始会话和字符坐标可在本机源档核查。历史审批所引消息被识别为包含凭据时，结构化召回和新导出也会排除。快照发布拒绝包含已识别凭据的新副本，新版读取旧副本时只提供剩余合格记录。此规则覆盖已列出的可识别格式，未标注或独立出现的任意口令仍可能漏判。

v0.42.0 将相同规则用于 Hermes 夜间收割和 Memory Hub 的模型请求。发给模型前按完整消息或源单元检查，再构造片段和引文。旧收割队列会回查完整原文，待执行计划如果涉及被排除的原文则保留供复核。仅包含被排除消息的收割批次仍会推进扫描进度。被识别为含凭据的模型输出只记录错误原因；已保存的敏感交接会从自动注入和项目召回中省略，本地旧交接仍可核查。

v0.56.0 支持显式赋值标签或 `Authorization: Bearer`、`Authorization: Basic` 与下一行的独立值。项目副本也会把同一记录的标题和陈述一起检查，覆盖标签在标题、值在陈述的情况。检查以单条消息、源单元或记录为边界。

v0.57.0 在完整会话索引、已审批引文复核和 Hermes 原生收割中，额外检查同一会话紧邻的两条对话。上一条末行含显式标签、下一条首行符合值形态时，省略包含值的整条消息。Hermes 在新批次和待续批次中都能跨水位回查。普通压缩保留的原文参与核对，明确回退的原文不参与配对。独立副本和仅保存摘录的归档入口仍按各自可见的完整记录检查。

v0.31.0 在多范围召回中合并角色、精确观察时间和原文完全相同的副本。仅有日期或没有可靠时刻的消息逐条返回，保留后来重述和不同角色的陈述。默认 BM25 的前 100 条若被副本占用，可继续扫描到 500 条。仍未补齐时回执中的 `candidate_scan_capped` 为真。`window` 和 `session` 继续沿各来源展开邻近消息，随后在预算内合并副本。

v0.64.0 的 `window` 用会话索引查询命中前后最近的合格消息，避免先加载整场会话。邻居范围、原文引用、凭据过滤和字符预算沿用原规则。显式使用 `session` 时仍按会话展开。

v0.65.0 在 6,000 至 12,000 字符的 `window` 查询中，优先为高排序的直接命中分配预算。邻近消息按关联命中的名次加六计算优先级。如果该消息也直接命中，排序时取较靠前的名次。其他预算沿用窗口的原顺序。默认策略为 `bm25`。

### 从活跃召回撤回会话

`session-withdraw` 按命名空间、会话 ID 和可选消息 ID 先预检受影响的数量，加 `--apply` 后撤回。省略消息 ID 会撤回整段会话，并阻止该范围今后的追加。消息级撤回会阻止该消息的同 ID 重放和修订。

```powershell
& $memoryPython .\memoryctl.py session-withdraw $sessionDb --namespace '项目/auto-codex' --session-id '<会话 ID>' --turn-id '<消息 ID>'
& $memoryPython .\memoryctl.py session-withdraw $sessionDb --namespace '项目/auto-codex' --session-id '<会话 ID>' --turn-id '<消息 ID>' --apply
```

撤回后，活跃会话检索、Markdown 原文搜索、结构化召回及新项目副本会排除以该消息为依据的内容。原生会话文件、已生成的本地 Obsidian 摘录和可审计修订继续保留。已分发的离线副本在替换或到期前仍可被其读端访问。发生撤回后，会话库升级到 schema 3，后续导入与同步需使用 v0.18.0 或更新版本。若客户端需要核验批准笔记的原文召回，也应切到对应版本。

撤回后的备份含有撤回记录。若要从较早备份恢复，可加 `restore --session-withdrawals-from <同一会话库的更新副本>`，在恢复目标重放后续撤回。v0.45.0 也会补回 Hermes 已确认的暂停状态，原生会话库离线时仍可恢复。命令核对两份索引的来源绑定，以及较新索引是否保留待暂停消息的精确旧修订。同一来源的修订无法对齐时，恢复在创建目标前中止。回执中的 `hermes_suspensions_applied` 是实际暂停数。只有旧备份时，恢复结果会反映旧备份的可见范围。

v0.46.0 的 Hermes 收割状态按待续批次和入队后新增的有效消息估算积压。跨批次的消息只算一次，字符量只计未完成的片段。执行阶段继续检查原文和凭据。

v0.47.0 可在恢复时补回同一来源的隐藏会话队列。水位来自恢复的索引，补录需要重新连到绑定的原生 Hermes 数据库。夜间收割有独立水位。

v0.48.0 夜间收割会记下跨过水位时因隐藏而跳过的消息。解除隐藏后，先完成新增对话，再补录旧消息。长消息只重试未处理的片段，恢复沿用原来的写入回执和笔记标记。待补状态保存消息编号、会话和必要的片段校验信息。状态可随完整会话备份恢复。升级前已越过的隐藏历史需要另行核对。已生成的旧摘录继续遵循现有撤回规则。

v0.49.0 写入新的收割块时，用该块所引用消息中最晚的原生时间标记观察时刻，采用北京时间。缺少时间时标记未知。写入时间仍单独保留。Memory Hub 只处理显式配置为输入的笔记。含新版标记的笔记按块搜索、核对引文和提炼，模型总结按二手材料处理。旧格式内容保留原有日期解析，旧文件没有自动改写。

v0.50.0 的 `harvest-audit` 读取配置中的收割目录与本机原生 `state.db`。默认汇总来源状态、日期差异和待复核陈述数量。按会话 ID 和消息号核对，分别报告隐藏、回退、后台或子会话、非对话、缺失及可识别凭据。普通压缩后仍保留的原文另计。明确选择一份笔记后可预览原生用户原话及其字符位置，长期陈述进入待复核列表。正文来自当前可读的原消息，旧摘要和人工附录只保留在原笔记中。复核年龄按北京时间计算。

```powershell
& $memoryPython .\memoryctl.py --config $memoryConfig harvest-audit
& $memoryPython .\memoryctl.py --config $memoryConfig harvest-audit --note '专题/单份笔记.md' --include-review
```

v0.59.0 可加 `--expand-cited-sessions`，补查选定范围内已核验引用所在会话的未引用用户消息。范围以每个会话最后一个获核验的引用为界。补查的消息编号须更早，原始时间也不能晚于该引用，且受 `--as-of` 约束。目录级结果只报告统计。需要本地复核原话时，同时指定 `--note`、`--include-review`，候选出现在 `uncited_session_messages.review`，携带原文时间与字符位置。按所选笔记确定引用范围。隐藏、回退、后台、子会话、非对话和可识别凭据仍按来源规则处理。

v0.60.0 可用 `--review-index` 定位待复核候选。索引只列相对笔记路径、类别、原始时间、范围和选择码。用 `--offset` 传上一页的 `next_offset` 继续查看。再用同一笔记和 `--selection` 只打开一条。`source_scope` 为 `uncited` 时加上 `--expand-cited-sessions`。选择码会随原文或范围变化而失效。重新运行索引可取得当前候选。选取过程只读，候选仍供人工复核。

```powershell
& $memoryPython .\memoryctl.py --config $memoryConfig harvest-audit --expand-cited-sessions --review-index
& $memoryPython .\memoryctl.py --config $memoryConfig harvest-audit --note '<相对路径>' --selection '<选择码>' --expand-cited-sessions
```

旧笔记的消息号可作为找回原话的线索。输出中的字符位置以当前原生消息为准。如需确认一条候选，先用后续会话索引流程取得对应的命名空间和修订号。

v0.51.0 扩展了长期复用指令、口语偏好、共同决定、工作流程和更正的原话识别。可以在同一段里保留独立表达的长期约定，并核对紧随其后的期限。模板、转述、疑问、试行及只指向「上面的流程」的句子按相应规则跳过。候选继续等待人工复核。

v0.58.0 补充识别用户描述的重复步骤和明确的交付格式约定。包含先后动作的稳定做法归为流程，反复导出时选定日期、编号等字段格式归为规则。候选保留原文及字符区间，供人工复核。识别规则同时检查限时安排、待确认提议和他人做法。

## 历史会话再提炼

先将选中的归档导入单独的会话库，再用明确的日期和范围扫描用户原话。

```powershell
& $memoryPython .\memoryctl.py session-distill $sessionDb --namespace '项目/codex' --since 2025-01-01 --until 2026-10-31 --utc-offset=+08:00 --counts-only
```

省略 `--counts-only` 后输出可从原文复核的候选。v0.21.0 从用户消息的独立声明行与顶层 Markdown 列表项识别显式记忆请求、偏好、决定、流程和更正。也识别列表中带有持续用语的部分第一人称偏好。跳过 Markdown 引用、代码和末尾为问号的句子，范围内重复原话保留最近一条引用。引文最多 300 字符，字符区间沿用原消息。

v0.36.0 每页最多返回 100 条。复核固定归档副本时，把上一页的 `next_offset` 传给 `--offset`，其余参数保持相同，建议显式指定 `--as-of`。返回 `null` 表示到页尾。统计覆盖整个所选范围，`omitted_for_limit` 是本页之后还剩的条数。持续采集中的索引会使页码对应的内容变化，逐页完整复核时使用固定副本。

日期默认按 UTC，可用 `--utc-offset` 按指定偏移过滤和计算年龄。v0.34.0 保留原始日历日期，带时区的时间精确到微秒。缺时间、无时区的时刻或无效日期会计入选定来源范围的 `unusable_observed_at`，原会话仍可回查。超过复核年龄的决定和流程会标记待复核，长期偏好和规则保留其原始观察日期。候选供人工复核，默认无模型调用，也无正式记忆写入。隐含决定与深缩进条目可以先查原文，再用候选文件核验。有些 Hermes 抽稀归档只有工具输出，提炼用户决定时应从包含用户发言的完整备份或源会话库取材。

v0.37.0 扩展了「我更喜欢」「我习惯」「今后，每次」和 `I usually prefer` 等显式声明。带明确短期限定的行计入 `temporary_declarations`，跳过自动长期候选。规则覆盖「决定：仅本轮……」等行首限定，以及「仅用于本次」「本周有效」「有效至2026-04-15」和「只……到周五」等句内限定。手工提交引文时会标记 `temporal_scope: temporary`。确认这类陈述需要显式传 `--valid-to`，即使选中的原文片段省去了同一行的期限。开始时刻沿用原观察时间，到达截止时刻即失效。日期型参数按北京时间当天零点解释。短期识别采用字面规则，手工复核时仍需读上下文。

v0.38.0 同时检查同一用户消息紧接的下一行，例如「这项安排本周有效」或「有效期：周五」。空行、独立列表项、引用和独立消息划开范围。应用归档中同一消息的相邻文本片段可连起来检查，附件划开范围。应用归档复查可发现同一引文后来加了期限，先预览待暂停条数，再用 `--apply` 暂停旧的长期引文。暂停保留已确认的来源笔记，召回和新导出的副本会排除该引文。

v0.71.0 在同一条用户消息中也识别跨一个空行、以「上述决定」「这项约定」等开头的期限说明。手工候选省略期限行时，确认预检仍需提供截止时间。「决定：」后直接写出疑问、未定或试行语气时，自动提纯省略该候选。

v0.72.0 增加三类需要复核的口语候选。明确确认更名的陈述、原始资料与可共享内容的成对约定，以及带明确个人长期理由的偏好，都可保留原句供复核。识别仍以单条用户消息为范围，依赖其他消息补全对象时，复核应查阅相邻原话。

从旧会话提炼到显式规则未覆盖的原话后，可准备一个本地 JSON 数组，再用 `--proposal-file` 复核。每项包含 `kind`、`quote`、`source`，可选 `proposed_statement`。`source` 包含 `namespace`、`session_id`、`turn_id`、`revision`、`content_start` 和 `content_end`。字符区间从零起算，结尾位置为开区间。校验使用给定命名空间和时间窗内的现行用户消息，拒绝旧修订、非用户原话和不匹配的引文。改写建议会保持待复核状态。

### 预览 Codex 应用归档

v0.28.0 可读取手动选取的 Codex 应用 `read_thread` JSON 页。先按页面上的 `cwd` 精确核对项目目录，再从带可靠回合日期的用户原话中找显式声明。跳过已标明不完整的消息。`has_more` 表示应用仍有旧页，当前页缺少的回合或引文保持待查。引文保留聊天、回合、消息、分段和 Python 字符区间。

```powershell
& $memoryPython .\memoryctl.py session-app-archive ./archive-page.json --project-root $projectRoot --counts-only
& $memoryPython .\memoryctl.py session-app-archive ./archive-page.json --project-root $projectRoot
& $memoryPython .\memoryctl.py session-app-archive ./archive-page.json --project-root $projectRoot --capture '<选择码>' --database $sessionDb --namespace '项目甲/codex-app' --project '项目甲'
```

输入也可用 `-` 从标准输入读取。显式暂存时，选择码绑定原引文、坐标和回合时间。命令只把选中的引文写入该项目已绑定的专用命名空间。将返回的 `proposals` 数组交给下节的 `session-approve`。同坐标重新暂存不同原文会推进修订，使旧审批退出当前召回。应用之后发生的变化须重新核查，撤回沿用 `session-withdraw`。

暂存时记录来源消息最近一次看到的应用 `updatedAt` 和全文摘要。旧页及存在同秒冲突的页面不能直接暂存。已暂存原话的来源变化可用 `--recheck` 预检，带 `--apply` 时才执行复查结果。缺页、看不到原分段、内容截断和缺时间仍保留待查状态。新版引文须明确暂存并重新确认。永久撤回仍用 `session-withdraw`。

```powershell
& $memoryPython .\memoryctl.py session-app-archive ./new-page.json --project-root $projectRoot --recheck --database $sessionDb --namespace '项目甲/codex-app' --project '项目甲'
```

已暂存的旧版条目如果没有来源版本，可从仍匹配的应用页明确暂存同一引文来建立基准。首次版本化暂存会将会话库升级到 schema 4。v0.28.0 可继续做只读检索，修改会话索引请使用 v0.29.0 或更新模块。若需从较早备份恢复，`restore --session-withdrawals-from` 使用同一索引的更新副本同步已知的复查结果和撤回。恢复流程只补回来源版本和失效状态。

v0.32.0 在新建或首次写入时登记会话索引身份。SQLite 备份保留该身份，更新副本可以移到其他路径。恢复命令在创建目录前拒绝身份不同的索引。撤回和应用归档版本取自更新副本的同一个只读事务，写入恢复副本后再审查来源，回执的 `session_reconciliation_basis` 记录校验依据。

无身份的旧备份仍可直接恢复。若要补回后续撤回，先核实指定文件就是备份时的原索引，再在 `--session-withdrawals-from` 之外加 `--confirm-legacy-session-origin`。命令会核对备份记录的原始路径和已保存的全部会话修订，缺少可核对历史时中止。若原库已有身份，成功补回后恢复副本会承接它。归档确认投入使用后，客户端回退版本仍须支持对归档原话的来源与撤回校验。

v0.33.0 暂存一条引文时，也核对同一条源消息里已保存的其他可见原话。仍能核对的引文继续可用，位置或原文变化的引文转入历史。恢复合并遇到同秒不同摘要，或者显式应用复查发现这种冲突时，会记录待解决的来源版本，暂停无法交叉核对的引文。恢复回执列出 `version_conflicts`。同秒的两份页面均无法再次暂存，等到可靠的较新页面才能重新选择并确认。维护入口使用 v0.33.0 或更新版本执行这些规则。

### 确认一条归档记忆

在知识库 `config.json` 的 `archive_sessions` 中绑定项目、会话库和命名空间。相对数据库路径以配置文件所在目录为准。目标目录须已列在 Vault 的 `work` 输入中，所属项目要一致。这里的配置用于本机复核，客户端读权延用已登记的项目范围。

```json
{
  "archive_sessions": {
    "项目甲": {"database": "D:/miller/sessions.sqlite", "namespaces": ["codex-project-a"]}
  }
}
```

把复核通过的偏好或决定放进只含一项的候选数组。运行 `session-approve` 进行只读预检。确认要写入时，为同一条命令加 `--apply --confirmation-source '已核对的人工批准依据'`。

v0.66.0 的预检显示候选的观察年龄和到期复核标记。它还列出同项目、同类别、标题一致且当前有效的最多五条已确认记录，附观察日期、有效期和文字是否一致。结果用于比较已确认记录与历史原话，标题不同的更正仍需按主题查找。对已知只适用于过去的陈述，可通过 `--valid-to` 保留历史有效期。预检和对照不写入记忆。

v0.52.0 按原话的完整语境核验手工引文。引用块、代码、模板、明确假设和从问句裁剪出的短句会被拒绝。可以引用包含配置名或引号的完整用户陈述。读取已确认归档时也会复核可用的原始语境，无法作为独立陈述的旧审批暂时退出当前召回和新快照。原有笔记和历史快照继续按原路径保留。

```powershell
& $memoryPython .\memoryctl.py session-approve 'D:/miller/sessions.sqlite' --proposal-file .\reviewed.json --namespace 'codex-project-a' --project '项目甲' --input-dir 'D:/Vault/项目甲' --title '答复语言'
```

v0.61.0 支持直接预检旧收割候选。先使用目标项目已绑定的 Hermes 会话索引，再将 `harvest-audit --review-index` 中的笔记与选择码交给 `session-approve`。决定和偏好沿用人工确认入口。`uncited` 候选需要 `--expand-cited-sessions`。原生内容、时间、文件身份与索引来源必须一致。经此入口确认的记录在召回和导出时也会复查原生来源。备份恢复后，这些记录仍依赖原配置的 Hermes 原生文件可用。流程仍需提供本项目已确认的实际工作证据。

```powershell
& $memoryPython .\memoryctl.py --config $memoryConfig session-approve $sessionDb --harvest-note '<相对路径>' --harvest-selection '<选择码>' --expand-cited-sessions --namespace 'hermes-project' --project '项目甲' --input-dir 'D:/Vault/项目甲' --title '<已复核标题>'
```

确认后会写入引文及来源编号，并可立即从 `recall` 的已确认视图读到。查询会同时核对归档笔记和原会话的引用修订。输入文件或引用变化时，当前召回停止使用该条记录。启用前应升级调用此库的读取模块，以便所有客户端执行同一套证据校验。备份时用 `backup --session-db <已绑定的会话库>`，恢复后重新绑定到本次备份中的会话副本。未包含的绑定会在恢复报告中列出。

## 指定日期召回与已确认档案

当前召回在排序前应用记录的生效和截止时间。已确认的前任记录仍在有效期内时，可继续召回和导出。到切换时点后，接任记录进入当前结果。较早的明确失效时间继续生效。工作流依赖与远端项目副本按同一时点核验。

只读取已确认偏好时使用 `confirmed_only`。有明确项目、主题和日期时，可再指定 `effective_at` 查看当日的有效决定、偏好或流程。

```powershell
& $memoryPython .\memoryctl.py hub packet --project '项目甲' --categories preference --confirmed-only
& $memoryPython .\memoryctl.py hub packet '验收规则' --project '项目甲' --categories decision --effective-at 2026-10-01
```

日期取北京时间当日零点。明确生效日优先，首版可沿用有依据的观察日。带日期的更正按开始时刻包含、结束时刻排除。发生过更正但日期缺失的条目仍需人工核对。返回 `insufficient`、`conflicting` 或 `incomplete` 时，应向用户说明证据不足、冲突或覆盖不完整。`validity` 随引用保留，当前项目交接不进入这两种查阅方式。

## 单次夜间维护入口

在锁定依赖的模块环境中，可用 `engine/scripts/daily_memory.py --home <Hermes目录> --skip-semantic` 执行 Markdown 收割和知识索引。此模式仅需要 YAML 运行依赖，不会发起新的 mem0 收割或对账。如果队列正在处理一份已有且尚未写完的语义计划，则保留计划和水位，并以 `pending_semantic_plan` 报告积压。请将合适的模型端点配置在选定 Hermes 目录中。

## 重建代码包

```powershell
& $memoryPython .\package_memory.py "$env:LOCALAPPDATA/hermes" .\millerled-memory-v0.74.0.zip
```

打包时取已安装的引擎源码和固定的本模块文件清单。安装后可以更新程序文件并继续绑定原数据配置。

## 试用本地重排

v0.7.0 的 `session-search` 可显式加载兼容的 ONNX cross-encoder，重排 BM25 候选。默认检索继续使用 BM25，MCP 和会话同步沿用原入口。模型和 tokenizer 由使用者放在本地，推理在 CPU 上运行。

```powershell
uv venv .rerank-venv --python 3.12
$rerankPython = '.\.rerank-venv\Scripts\python.exe'
uv pip install --python $rerankPython onnxruntime==1.32.0 tokenizers==0.23.3 numpy==2.5.5
& $rerankPython .\memoryctl.py session-search 'D:/记忆/hermes-sessions.sqlite' --namespace 'hermes-project' --text '收到的反馈有哪些' --reranker-model 'D:/模型/model_quint8_avx2.onnx' --reranker-tokenizer 'D:/模型/tokenizer.json' --rerank-mode rrf
```

`rrf` 等权融合 BM25 与 cross-encoder 的名次，`model` 直接按模型分数排序。默认最多为前 40 条候选打分，后续候选保留原顺序。模型输入最多 192 tokens，最终返回的消息原文仍按原字符预算选取。已测试模型见 [评测说明](BENCHMARKS.md)。

## 中文结构化召回与 Obsidian 跨端页

v0.20.0 的 MCP `recall` 和 `hub packet` 默认使用 `lexical-zh`。每个类别先执行词法召回，候选为空时尝试去掉识别到的口语外框，再按完整短语查找。项目、人物、日期、类别和来源核验沿用当前范围。返回元数据标记 `question_frame_fallback`，原始问句仍在查询范围中。可显式选择 `lexical` 或 `literal`。`search_sources` 继续支持原话查询。

按具体主题查询时，默认将返回预算留给记录及证据。只传 `project` 可以读取项目交接。需要同时查某个主题和交接时，MCP 可传 `include_handoff=true`，命令行可加 `--include-handoff`。

```powershell
& $memoryPython .\memoryctl.py obsidian-structured --project 'Hermes记忆体系'
& $memoryPython .\smoke_structured.py --engine ./engine --output 'C:/Temp/新的中文回归报告.json'
```

`obsidian-structured` 在现有 Obsidian 输出目录的 `跨端结构化` 内维护一份项目 Markdown。它按类别列出当前通过来源核验的结构记录、记录状态、时间及可用的站内来源链接。记录自身的简短陈述属于结构字段。更多证据摘录、会话原文、SQLite 和人工交接原稿由已有入口维护。重生成保留笔记的手写补充。坚果云以笔记文件为单位同步，SQLite 和会话库留在运行主机。

## 反刍与谱系复核

v0.9.0 的反刍入口在本机只读运行，输出问题类别、受影响的本地 ID 和建议的复核动作。它沿用召回时的来源核验，检查缺失、未确认或越项目的工作流依据，校验新旧版本的互指关系和循环。全库模式也检查身份别名的断链与循环。相同项目、类别、标题及身份集合下的不同陈述标为疑似冲突，相同陈述标为疑似重复。

```powershell
& $memoryPython .\memoryctl.py ruminate --project 'Hermes记忆体系'
& $memoryPython .\memoryctl.py ruminate --all --limit 100
```

按 `next_action` 分派后续工作。结构异常先核对来源与索引，含义有分歧时由复核 Agent 对照原文、时间与适用范围并给出候选建议。确认的更正沿用 `hub supersede`，保留前后版本。历史会话可按范围回放以补充依据。审计结果里相同标题仅构成复核线索，语义不同但标题不同的冲突仍需要另行评估。

v0.10.0 可把全库审计和最近的夜间维护回执写入本地复核队列。队列是配置旁的独立 `rumination.sqlite`。扫描重复发现时沿用编号，复核意见按编号保存。两类检查分别判断覆盖程度。扫描充分且原问题未出现时，标为 `not_seen`，供复核者判断是否已解决。复发会恢复为 `open`。夜间维护只有在提炼阶段完成、没有错误且没有待处理单元时才可将旧问题标为 `not_seen`。

```powershell
& $memoryPython .\memoryctl.py ruminate --all --record-queue
& $memoryPython .\memoryctl.py rumination-queue
& $memoryPython .\memoryctl.py rumination-queue --case 1
& $memoryPython .\memoryctl.py rumination-note 1 --file 'D:/本地审核/复核意见.md'
& $memoryPython .\memoryctl.py backup 'D:/本地备份/新目录' --with-review-queue
```

每次完整刷新都检查全库，`--limit` 只限制回显数量。复核意见是本地建议，事实确认和更正沿用既有入口。选择 `--with-review-queue` 时，现有备份与恢复流程会带上待办、编号和意见。队列不写入 Obsidian，现有夜间任务无需改动即可继续生成回执。

## 单批提炼恢复

v0.11.0 允许用一份本地证据方案完成提炼失败的单源批次。这个入口适用于来源仍可核验、全部剩余单元能放进单批预算的情况。预览默认只显示绑定和单元数量。显式指定 `--show-passages` 才在本地输出可引用的段落。

```powershell
& $memoryPython .\memoryctl.py rumination-retry 2
& $memoryPython .\memoryctl.py rumination-retry 2 --show-passages
& $memoryPython .\memoryctl.py rumination-retry 2 --plan-file 'D:/本地审核/重试方案.json'
& $memoryPython .\memoryctl.py ruminate --all --record-queue
```

方案 JSON 由预览返回的完整 `binding` 和 `plan` 组成。后者包含 `entities` 与 `records`，记录以 `evidence_ids` 指向段落 ID，并按既有提炼格式注明 `kind`、`entities` 和 `claim_type`。系统负责从段落生成引句并做结构校验。提交记录仍是来源材料。程序复核实际来源、已应用的计划、处理标记和入库证据后，把完成回执保存在独立队列里。如果提交已完成但回执中断，用同一方案重跑可补回执。刷新时，已验证回执只处理匹配的旧故障。更新的失败、无关待处理单元和其他待办各自保留。

## 工作流复用与候选复核

v0.12.0 的可移植 MCP `recall` 和 `hub packet` 默认只在工作流分类返回已确认且通过来源及依赖检查的记录。中文回退沿用相同条件。候选工作流可供显式复核，原有 `source` 等状态会随结果返回。结构化 Obsidian 页分别列出可复用工作流和待确认的工作流材料。

```powershell
& $memoryPython .\memoryctl.py hub packet --project 'Hermes记忆体系' --categories workflow
& $memoryPython .\memoryctl.py hub packet --project 'Hermes记忆体系' --categories workflow --include-workflow-material
```

MCP 的复核开关为 `include_workflow_material=true`。若全部候选都还未确认或已失去有效依据，默认工作流分类可以为空。此规则适用于新版模块入口；客户端使用新版启动配置后生效。

## 限定项目的客户端绑定

只读记忆服务可绑定到一个项目。客户端即使省略 `project`，召回、原文查找和人物图也采用启动时的绑定值。传入别的项目会被拒绝。此模式使用结构化记忆与该项目核验依据，兼容已有项目交接。

v0.23.0 起可在同一只读连接中显式加入该项目的会话库和命名空间。`--session-db` 必须和配置中 `archive_sessions` 对应该项目的数据库是同一份文件。重复指定的 `--session-namespace` 只能选择登记范围内的值。启动和读取时都会校验绑定。如果运行期间收窄授权范围，失去授权的连接停止读取会话；结构化召回继续按原项目查询。

```powershell
& $memoryPython .\memoryctl.py client codex --project-scope 'Hermes记忆体系'
& $memoryPython .\memoryctl.py client claude --project-scope 'Hermes记忆体系'
& $memoryPython .\memoryctl.py check --project-scope 'Hermes记忆体系'
& $memoryPython .\memoryctl.py check --project-scope '项目甲' --session-db 'D:/miller/sessions.sqlite' --session-namespace 'codex-project-a'
```

配置范围与数据范围分别生效。把 Codex 的片段放在项目配置中，使服务只在该项目加载。Claude Code 可把相同启动配置登记为当前目录的 local scope，保存在本机用户的项目项。健康检查会报告绑定名称。

## 预检、更新和恢复项目交接

v0.14.0 的 `handoff-update` 默认只读预检，显示项目、当前版本戳、前后字数和是否有改动。正式写入需要同时给出 `--apply` 和预检返回的 `--expected-updated-at`。写入时版本已变更会返回 `conflict` 和退出码 2，应重新核对草案。首次创建可传 `absent`。

```powershell
& $memoryPython .\memoryctl.py handoff-update --project 'Hermes记忆体系' --file 'D:/本地审核/交接.md'
& $memoryPython .\memoryctl.py handoff-update --project 'Hermes记忆体系' --file 'D:/本地审核/交接.md' --apply --expected-updated-at '<预检版本戳>'
& $memoryPython .\memoryctl.py handoff-history --project 'Hermes记忆体系'
& $memoryPython .\memoryctl.py handoff-update --project 'Hermes记忆体系' --from-version '<历史版本戳>'
& $memoryPython .\memoryctl.py handoff-update --project 'Hermes记忆体系' --from-version '<历史版本戳>' --apply --expected-updated-at '<预检版本戳>'
```

旧稿与新稿在同一 SQLite 事务中归档和切换。历史只保存在本机索引，随模块的本地备份和恢复携带。项目绑定的旧版只读 Hook 和 MCP 可以读取当前版本。直接走 Hermes 的旧版 `hub handoff` 写入入口时，仍按旧版行为处理。项目交接更新优先使用带版本检查的模块入口。
