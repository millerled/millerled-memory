# millerled-memory v2.x 演进路线图

版本策略：在真正跨过“程序性经验记忆与跨月行为验证”门槛之前，统一保持在 `v2.x` 稳步迭代。

## 已完成里程碑
- **v2.0.0**：彻底去 Hermes 化独立内核 `core/`、四库 WAL 隔离、受控写入闸门、三档应用信号、红线豁免衰减、熔断保护、`SOUL/USER/MEMORY` 视图编译与 v1→v2 迁移工具。
- **v2.1**：`handoffs` 迁出主库守住 MCP 100% `?mode=ro`、`PRAGMA data_version` NumPy 向量矩阵缓存、可配置相似度阈值与查询前缀、`review list/approve/reject` CLI 审批闭环、MIT `LICENSE`。
- **v2.2**：显式删除账本 `core/tombstone.py`（防旧快照与垃圾总结复活 + `forget` / `tombstones` CLI）、按需 DeepSearch 查询改写 `core/query_rewriter.py`（2.5s 超时静默降级 + Multi-Query RRF）。
- **v2.3**：多 Agent 增量被动采集 `adapters/`（Claude Code + Codex 断点续采）、实体一跳图谱扩展（Entity-Hop 多跳召回）、黄金回归测试门禁接入 CI。

## 下一阶段规划（v2.4+）
- **程序性经验记忆（`kind=lesson`）**：记录“触发条件 + 避坑步骤 + 生效范围”，让跨 Agent 真正做到吃一堑长一智。
- **级联信念修正**：核心决策变更时（如弃用某个旧工具），自动识别并提示降权关联旧工作流。
- **真实生产行为观测**：基于 `usage_events` 与 `nightly-receipt.json` 统计重复交代率、误导率与跨 Agent 续接成功率。
