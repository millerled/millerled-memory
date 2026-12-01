# 记忆召回与上下文收缩评测

本模块把 SQLite 作为持久化底座，把 session 作为原始会话的组织单位。结构化 Memory Hub 和会话原文可以分别查询，Obsidian 承担人的阅读和整理界面。评测使用公开资料和隔离临时库。

## 第一批 benchmark

- LoCoMo 使用对话、跨会话问题及标注的 evidence 对话编号。本地下载的 locomo10.json 有 10 组会话。排除无证据的对抗问题，并单独报告无效引用。[官方仓库](https://github.com/snap-research/locomo)
- LongMemEval-S cleaned 使用完整的所提供干扰会话，按每道问题隔离索引。主指标核对标为 has_answer 的完整消息是否保留。30 道拒答题单独计数，需在 reader 评测中验证。[官方仓库](https://github.com/xiaowu0162/LongMemEval) · [官方数据](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned)
- LongMemEval oracle 只包含证据会话，适合适配器测试，不能替代 LongMemEval-S 的完整检索难度。
- LLMLingua-2 作为后续 token 压缩候选，需在相同 reader、tokenizer、资料和预算下比较语义保留，本版尚未安装或测出相关分数。[官方仓库](https://github.com/microsoft/LLMLingua)

原始 dataset、下载 URL、文件字节数和 SHA-256 存放于 `.benchmark-data`，评测结果位于 `benchmark-runs`，均独立于正式记忆库。下载回执使用 `<数据名>.provenance.json`。评测会检查已有回执中的内容哈希。

## 现在测什么

当前 measured context reduction 是根据问题选择完整原文消息，保留原文和会话出处。预算使用 Unicode 字符数，包含输出的会话、日期和说话人标头。

字符预算限制的是 `context` 字段。MCP 的引用和状态 JSON 另有额外开销，因此本版字符节省不能解释为整个工具响应、完整 prompt 或 token 账单的等比例节省。候选审计列表保留在评测日志，MCP 只返回选中证据、引用及计数。

| 指标 | 含义 |
| --- | --- |
| evidence_recall | 每题保留的标注证据消息数 / 该题全部证据消息数，再对问题取平均 |
| all_evidence_rate | 全部标注证据均被保留的问题比例 |
| mean_saved_fraction | 相对该题完整历史节省的上下文字符比例，对问题取平均 |
| p95_latency_ms | 排序和上下文组装的延迟，不含首次建库和外部模型生成 |
| candidate_missing_ids | 在排序和展开阶段未进入候选的标注证据 |
| budget_lost_ids | 已进入候选、因上下文字符预算而未输出的证据 |

LoCoMo 使用 evidence 指定的完整消息，提供的图片文字说明在有该字段时一并作为消息资料。LongMemEval 使用 has_answer 指定的完整消息，session_id 保留为出处。标注、QA 参照答案、事件总结、人工 observation 和 has_answer 均不会进入检索索引。

这些指标能衡量“缩小上下文后还保留多少证据”，reader 的最终答案准确率和真正 token 开销在报告中为 null。常驻记忆的提炼、反复摘要、长期合并后遗忘等问题，仍需后续接入真实提炼器和固定 reader 才能评测。本版词法基线是在原始 session 消息上调用现有 memory_retrieval.rank_records，量化的是该检索组件，不能代表正式私有记忆库的完整回答质量。

## 对照策略

- `lexical` 调用当前引擎的词法排序。
- `lexical-clean` 在同一词法排序前增加查询词清理。
- `bm25` 使用 SQLite FTS5 / BM25 与查询词清理。
- `bm25-threshold` 在 BM25 候选中恢复清理后词法覆盖率至少 0.2 的门槛，用于定位候选过滤的影响。
- `window` 在相同 BM25 命中前后加入相邻一条消息。
- `session` 按命中的 session 展开消息，再逐条按预算选取。
- `head` 按库内既定顺序直接取能放入预算的消息，作为刻意较弱的回归对照。

每个策略的候选上限为 100。session/window 的展开仍可能增加后续候选，输出继续受同一预算限制。BM25 相比原始词法的差异包含查询清理、候选门槛与排序，应结合消融结果解释。误差所在阶段可以定位，单个得分变化本身不能证明唯一原因。

## 运行与比较

```powershell
$memoryPython = (Resolve-Path .venv/Scripts/python.exe).Path
& $memoryPython .\memory_bench.py run --dataset locomo --data .benchmark-data/locomo10.json --output benchmark-runs/新实验 --strategies lexical lexical-clean bm25 bm25-threshold session window head --budgets 2000 6000 12000
& $memoryPython .\memory_bench.py run --dataset longmemeval --data .benchmark-data/longmemeval_s_cleaned.json --output benchmark-runs/新长记忆实验 --budgets 2000 6000 12000
& $memoryPython .\memory_bench.py compare --before benchmark-runs/旧实验 --after benchmark-runs/新实验 --baseline bm25 --candidate bm25 --output benchmark-runs/本次版本比较
```

同一次运行中也可比较两个策略，例如 before 与 after 指向同一实验，baseline 为 bm25，candidate 为 window。输出目录必须是新目录，以保留已有结果。

运行保存数据哈希、预算、抽样范围、排除计数、代码哈希、源码副本、运行环境、逐题结果和汇总。源码和数据若在运行期间变化会拒绝产生正式结果。比较要求相同数据、问题及预算，并输出进步、退步、持平的题号和证据编号。

比较结果按会话组计算 LoCoMo 的配对 bootstrap 区间，避免把同一对话下的问题全部当作独立样本。LongMemEval 按问题分组。区间使用固定随机种子及 2,000 次重采样，公开集上的结果仍需用中文和私有领域题目验证泛化。

对每次优化固定执行同一数据与预算的对照，再检查 changed-cases.jsonl。先定位候选召回或预算组装阶段，结合词清理、门槛、排序和 session 展开单独变化的结果分析。跨模型评测还需固定模型版本、prompt、tokenizer、温度和原始回答，分别记录裁判与人工核对结果。

## SQLite / session 的可用入口

独立的 session 库可直接使用 JSONL 导入，无需 Obsidian。每行包含 namespace、session_id、turn_id、ordinal、observed_at、speaker、content。内容更正保留历史修订，重复导入相同消息不会生成新修订。

下面是一条合成输入。空消息可以保留，消息和会话 ID 仍需明确。

```json
{"namespace":"项目A","session_id":"会话001","turn_id":"消息001","ordinal":0,"observed_at":"2026-11-23","speaker":"user","content":"交付改到周日。"}
```

```powershell
& $memoryPython .\memoryctl.py session-import 'D:/记忆/sessions.sqlite' 'D:/记忆/events.jsonl'
& $memoryPython .\memoryctl.py session-search 'D:/记忆/sessions.sqlite' --namespace '项目A' --text '交付时间' --budget-chars 6000 --strategy bm25
& $memoryPython .\memoryctl.py client codex --session-db 'D:/记忆/sessions.sqlite' --session-namespace '项目A'
& $memoryPython .\memoryctl.py backup 'D:/备份/新快照' --session-db 'D:/记忆/sessions.sqlite'
```

客户端增加 session_recall 时绑定一组明确的 namespace，模型查询使用启动配置中的范围。远程访问还需认证和授权。会话中的话语保留为原文资料，具体事实仍须核对。新 session 库可以随模块备份，恢复位置为 `session-memory/sessions.sqlite`，重新生成客户端配置即可绑定恢复路径。

Hermes 的原生 SQLite 增量同步和 Codex、Claude Code 选定原生文件的增量采集可以共用会话库。每种来源独立绑定命名空间。结构化事实库与 session 库单独做一致性快照，Obsidian 可承担独立的阅读投影。公开对照分数要求完整原文证据，因此截短摘录仍需单独评估。 [模块使用说明](README-module.md#hermes-会话增量接入)

## miller 项目验收

可以用 v0.19.0 和当前安装目录对照中文定向查询。在隔离库中从随包说明取可核对的事实，再用各版本的实际 MCP 默认参数返回证据和延迟。

```powershell
& $memoryPython .\benchmark_zh_recall.py --baseline '<v0.19.0 解包目录>' --candidate '<候选解包目录>' --output .\zh-recall-comparison.json
```

英文公开集以原有三档字符预算做回归，并分开报告检索遗漏和预算遗漏。用户场景另外记录端到端行为。测试及试点资料的来源范围、原始时间、实际工具配置和用于作答的模型版本应随结果保留。

| 场景 | 验收证据 |
| --- | --- |
| 换 Agent 接续 | 三种客户端对同一已确认决定给出一致答案和可回查引用。新消息可见时延、启动到首次命中时延分别记录。 |
| 时间与更正 | 同一事项在更新前后各提问，核对当前答案、历史答案和无法判断时的拒答。长期偏好、临时计划和来源失效各自覆盖。 |
| 从旧会话找回决定 | 先在隔离样本做人工标注，再测候选精度、漏检率、重复率与引用一致性。合并及更正均用原始观察时间验证。 |
| 注入质量 | 中文口语、同义改写、相邻项目、过时交接和噪声混合。记录证据命中、最终答案、未授权内容返回次数、模型可见字符数和 P95。 |
| 远端及恢复 | 使用单独的测试身份完成实际客户端读取。验证有效授权、其他项目拒绝、撤销后拒绝、过期副本可识别以及恢复后相同召回。 |

授权越界与错误晋升需要独立通过。英文证据保留率和已测场景只计入对应能力，剩余能力单独等待实测。

## 历史会话候选提炼对照

```powershell
& $memoryPython .\benchmark_archive_declarations.py --baseline '<v0.50.0 解包目录>' --candidate '<候选解包目录>'
```

两版使用同一份合成会话 SQLite 和 `session-distill` 入口。主体用例核对候选类别及完整引句，独立留出用例按消息是否检出计分，并单列类别分歧。两组均验证字符位置与原文一致。包含临时安排、提问、转述、模板和整个消息的凭据过滤。实验无需模型和私人数据。

## 可选 cross-encoder 对照

使用 [模块使用说明](README-module.md#试用本地重排) 中的独立 Python 环境。官方发布的 TinyBERT-L2-v2 和 MiniLM-L6-v2 均使用 CPU ONNX QUInt8 AVX2 文件与各自的 tokenizer.json。模型用于计算查询与会话消息之间的相关性。

```powershell
& $rerankPython .\memory_bench.py run --dataset longmemeval --data .benchmark-data/longmemeval_s_cleaned.json --output benchmark-runs/新的重排实验 --strategies bm25 cross-encoder cross-encoder-rrf --budgets 2000 6000 12000 --reranker-model 'D:/模型/model_quint8_avx2.onnx' --reranker-tokenizer 'D:/模型/tokenizer.json' --rerank-top-k 40
& $rerankPython .\memory_bench.py compare --before benchmark-runs/新的重排实验 --after benchmark-runs/新的重排实验 --baseline bm25 --candidate cross-encoder-rrf --output benchmark-runs/新的重排对照
```

三种策略共用最多 100 条 BM25 候选。只有前缀参与重排，尾部按 BM25 排名继续参与预算组装。模型直接排序与等权名次融合共用一次评分。每种策略的查询延迟分别计入其所需的检索、模型评分和组装时间。评测回执记录模型文件哈希、运行时版本、候选前缀长度和输入截断预算，逐题结果可查看候选池以及进入预算的证据。初次 TinyBERT 实验的策略名为 `tinybert` 和 `tinybert-rrf`。

- [TinyBERT-L2-v2 官方模型与导出文件](https://huggingface.co/cross-encoder/ms-marco-TinyBERT-L2-v2/tree/81d1926f67cb8eee2c2be17ca9f793c7c3bd20cc)
- [MiniLM-L6-v2 官方模型与导出文件](https://huggingface.co/cross-encoder/ms-marco-MiniLM-L6-v2/tree/233902d25c440f23af6f7d6e94d2946bac0bee0a)
