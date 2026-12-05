# millerled-memory v2 独立内核接入指南

本压缩包不会覆盖你原有的 `engine_sources/`、`hermes_origins.py`、`memory_mcp.py` 或 `memoryctl.py`，可直接解压到仓库根目录并行验证与切换。

## 1. 解压与跑通闭环测试
```bash
# 将压缩包内所有文件复制到 millerled-memory 根目录后：
uv add --dev pytest
uv run pytest tests/test_core_loop.py -v
```

## 2. 启用可选本地 CPU 向量 + FTS5 双路 RRF（按需）
```bash
uv add fastembed
```
然后在 `config.yaml` 中将 `retrieval.vector.enabled` 改为 `true`，运行一次 `maintain` 即可自动为热/温层记录回填本地向量：
```bash
uv run python -m core.cli_commands maintain
```
未安装 `fastembed` 或 `enabled: false` 时，系统自动平滑降级为纯 SQLite FTS5 单路检索（p50 ~2 ms）。

## 3. 接入多 Agent（Claude Code / Codex / Cursor）
在 MCP 客户端配置中指向 `memory_mcp_v2.py`（验证稳定后可直接替换原 `memory_mcp.py`）：
```json
{
  "mcpServers": {
    "personal-memory": {
      "command": "uv",
      "args": ["run", "python", "memory_mcp_v2.py"],
      "env": {
        "MILLERLED_MEMORY_CONFIG": "/path/to/millerled-memory/config.yaml",
        "MILLERLED_MEMORY_HOME": "/path/to/.millerled-memory"
      }
    }
  }
}
```
