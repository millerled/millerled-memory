from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from adapters.claude_code import collect_claude_code
from adapters.codex import collect_codex
from core.config import MemoryConfig
from core.maintainer import Maintainer
from core.query_rewriter import QueryRewriter
from core.retrieval import Retriever, tokenize_bilingual
from core.store import MemoryStore
from core.tombstone import TombstoneLedger
from core.write_gate import WriteGate


def _make_store(tmp_path: Path) -> MemoryStore:
    data_dir = tmp_path / "data"
    cfg = MemoryConfig(
        data_dir=data_dir,
        main_db=data_dir / "main.sqlite",
        staging_db=data_dir / "staging.sqlite",
        usage_db=data_dir / "usage.sqlite",
        sessions_db=data_dir / "sessions.sqlite",
        export_dir=tmp_path / "views",
        include_provisional=True,
        vector_enabled=False,
        raw={"guardrails": {"max_auto_promote_per_run": 100}},
    )
    return MemoryStore(cfg)


def test_adapters_claude_code_and_codex_incremental_ingest(tmp_path: Path) -> None:
    store = _make_store(tmp_path)

    # 1) 造 Claude Code JSONL（含合法规则、问句忽略、明文 Key 拦截）
    cc_dir = tmp_path / "claude_projects" / "gateway-svc"
    cc_dir.mkdir(parents=True)
    cc_log = cc_dir / "sess1.jsonl"
    cc_log.write_text(
        "\n".join([
            json.dumps({"message": {"role": "user", "content": "请记住每次发版前必须先跑 ruff check；顺便问下今天天气怎么样？"}}),
            json.dumps({"message": {"role": "user", "content": "严禁泄露 sk-live-999999999999"}}),
            json.dumps({"message": {"role": "assistant", "content": "好的，已记住。"}}),
        ]) + "\n",
        encoding="utf-8",
    )
    r_cc1 = collect_claude_code(store, root=tmp_path / "claude_projects")
    assert r_cc1["files_scanned"] == 1
    assert r_cc1["accepted"] == 1
    assert r_cc1["blocked_credential"] == 1

    # 二次增量扫描同一文件 -> 断点续采，0 新增
    r_cc2 = collect_claude_code(store, root=tmp_path / "claude_projects")
    assert r_cc2["files_scanned"] == 0 and r_cc2["turns_seen"] == 0

    # 2) 造 Codex JSONL（偏好 + 决策）
    cx_dir = tmp_path / "codex_sessions"
    cx_dir.mkdir(parents=True)
    (cx_dir / "rollout1.jsonl").write_text(
        json.dumps({"role": "user", "text": "最终决定统一使用 PostgreSQL 16 作为主库", "cwd": "/work/order-api"}) + "\n",
        encoding="utf-8",
    )
    r_cx = collect_codex(store, root=cx_dir)
    assert r_cx["files_scanned"] == 1 and r_cx["accepted"] == 1


def test_entity_hop_multihop_expansion(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    gate, maint = WriteGate(store), Maintainer(store)

    # 两条跨会话记录共享同一 entity="atlas_gateway"，但第二条不含“限流”关键词
    gate.propose(kind="decision", entity="atlas_gateway", content="核心网关 atlas_gateway 采用令牌桶限流算法", source_agent="claude-code", session_id="s1")
    gate.propose(kind="relation", entity="atlas_gateway", content="值班负责人是李明，审批窗口为每周四下午", source_agent="codex", session_id="s2", confidence=0.95)
    assert maint.run().promoted_count == 2

    ret = Retriever(store)
    # 只搜“令牌桶限流”，通过 Entity-Hop 自动把同实体第二条“李明/周四审批”也一跳捞出
    hits = ret.recall("令牌桶限流", agent_id="codex", session_id="s3", top_k=5)
    contents = [h["content"] for h in hits]
    assert any("令牌桶限流" in c for c in contents)
    assert any("李明" in c for c in contents)


def test_golden_regression_suite_10_invariants(tmp_path: Path) -> None:
    """CI 黄金回归门禁：端到端验证双语召回、双时态覆盖、防复活与改写兜底。"""
    store = _make_store(tmp_path)
    gate, maint = WriteGate(store), Maintainer(store)

    seeds = [
        ("constraint", "prod", "严禁在生产库执行无 WHERE 的 DELETE"),
        ("preference", "pkg", "Python 依赖管理统一使用 uv 工具"),
        ("decision", "region", "生产集群部署在阿里云华东一区"),
        ("workflow", "ci", "合入代码前必须通过 pytest 闭环测试"),
        ("event", "v2", "记忆系统 v2 脱离 Hermes 独立运行"),
    ]
    for i, (k, e, c) in enumerate(seeds):
        gate.propose(kind=k, entity=e, content=c, source_agent="claude-code", session_id=f"g{i}", confidence=0.95)
    assert maint.run(force=True).promoted_count == 5

    # 双时态覆盖 region
    gate.propose(kind="decision", entity="region", content="生产集群迁移至新加坡 AWS EKS", source_agent="codex", session_id="g_upd", explicit_user_intent=True)
    assert maint.run(force=True).promoted_count == 1

    ret = Retriever(store)
    h_region = ret.recall("生产集群部署在哪里", agent_id="eval", session_id="q1", top_k=3)
    assert h_region and "AWS EKS" in h_region[0]["content"]
    assert all("阿里云" not in h["content"] for h in h_region)

    # 遗忘一条并确认无法复活
    with store.connect_main_ro() as mconn:
        ci_id = mconn.execute("SELECT id FROM records WHERE entity = 'ci'").fetchone()["id"]
    TombstoneLedger(store).forget_record(ci_id, reason="改用新流程")
    assert gate.propose(kind="workflow", entity="ci", content="合入代码前必须通过 pytest 闭环测试", source_agent="codex", session_id="q2")["reason"] == "blocked_tombstone"

    # DeepSearch 改写兜底
    rw_ret = Retriever(store, rewriter=QueryRewriter(enabled=True, rewrite_fn=lambda q, ents: ["uv 工具 Python"]))
    h_rw = rw_ret.recall("平时装第三方库用啥神器", agent_id="eval", session_id="q3", top_k=3)
    assert h_rw and "uv" in h_rw[0]["content"]
