from __future__ import annotations
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.compiler import ViewCompiler
from core.config import MemoryConfig
from core.embeddings import LocalEmbedder
from core.maintainer import Maintainer
from core.retrieval import Retriever
from core.store import MemoryStore
from core.write_gate import WriteGate


def _make_store(tmp_path: Path, *, vector_enabled: bool = False, raw_overrides: dict | None = None) -> MemoryStore:
    data_dir = tmp_path / "data"
    export_dir = tmp_path / "views"
    cfg = MemoryConfig(
        data_dir=data_dir,
        main_db=data_dir / "main.sqlite",
        staging_db=data_dir / "staging.sqlite",
        usage_db=data_dir / "usage.sqlite",
        sessions_db=data_dir / "sessions.sqlite",
        export_dir=export_dir,
        obsidian_vault=None,
        include_provisional=True,
        vector_enabled=vector_enabled,
        legacy_hermes_enabled=False,
        raw=raw_overrides or {},
    )
    return MemoryStore(cfg)


def test_credential_blocked(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    gate = WriteGate(store)
    res = gate.propose(
        kind="workflow",
        content="生产环境 OpenAI Key 是 sk-proj-1234567890abcdef",
        source_agent="claude-code",
        session_id="s1",
    )
    assert res["accepted"] is False
    assert res["reason"] == "blocked_credential"
    with store.connect_staging() as conn:
        assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0


def test_cross_agent_consensus_and_provisional_recall(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    gate = WriteGate(store)
    retriever = Retriever(store)

    r1 = gate.propose(
        kind="decision", entity="millerled-memory",
        content="记忆内核统一采用四库分离 SQLite WAL 架构",
        evidence_quote="决定采用四库分离 SQLite WAL 架构",
        source_agent="claude-code", session_id="s1",
    )
    assert r1["accepted"] is True and r1["route_tier"] == "T2_NIGHTLY"

    r2 = gate.propose(
        kind="decision", entity="millerled-memory",
        content="记忆内核统一采用四库分离 SQLite WAL 架构",
        source_agent="codex", session_id="s2",
    )
    assert r2["merged"] is True and r2["route_tier"] == "T1_PROVISIONAL"

    hits_1 = retriever.recall("四库分离 SQLite 架构", agent_id="cursor", session_id="s3")
    hits_2 = retriever.recall("四库分离 SQLite 架构", agent_id="cursor", session_id="s3")
    assert len(hits_1) == 1
    assert hits_1[0]["provisional"] is True
    assert hits_1[0]["id"] == hits_2[0]["id"]

    with store.connect_usage() as uconn:
        cnt = uconn.execute(
            "SELECT COUNT(*) FROM usage_events WHERE session_id = 's3' AND signal = 'recalled'"
        ).fetchone()[0]
        assert cnt == 1


def test_decay_redline_exemption_and_negative_feedback(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    maint = Maintainer(store)
    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(days=90)).isoformat()

    status_rec = {
        "id": "rec_status", "kind": "status", "status": "active",
        "pinned": 0, "created_at": old_ts, "last_confirmed_at": None,
    }
    score_s, tier_s, flag_s = maint.compute_freshness(status_rec, None, now)
    assert tier_s == "cold" and score_s < 0.15 and flag_s is False

    rule_rec = {
        "id": "rec_rule", "kind": "constraint", "status": "active",
        "pinned": 1, "created_at": old_ts, "last_confirmed_at": None,
    }
    score_r, tier_r, flag_r = maint.compute_freshness(rule_rec, None, now)
    assert score_r == 1.0 and tier_r == "hot" and flag_r is False

    neg_usage = {"recalled": 2, "confirmed_used": 0, "negative_signal": 2, "last_confirmed_at": None}
    score_n, tier_n, flag_n = maint.compute_freshness(
        {**status_rec, "kind": "preference", "created_at": now.isoformat()},
        neg_usage, now,
    )
    assert tier_n == "cold" and flag_n is True and score_n <= 0.15


def test_bitemporal_conflict_t1_supersedes_and_t2_parks(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    gate = WriteGate(store)
    maint = Maintainer(store)

    gate.propose(
        kind="decision", entity="deploy_env", content="服务部署在阿里云华东一区 Kubernetes 集群",
        source_agent="claude-code", session_id="s1",
    )
    assert maint.run().promoted_count == 1

    # T2 推断高重叠冲突 -> 停泊 T3 人工审阅
    gate.propose(
        kind="decision", entity="deploy_env", content="服务部署在阿里云华东一区 Kubernetes 集群旧版",
        source_agent="codex", session_id="s2",
    )
    r_t2 = maint.run()
    assert r_t2.parked_conflict_count == 1 and r_t2.promoted_count == 0

    # T1 用户显式更新（即使值完全替换、词法重叠极低）-> 自动将旧记录标为 superseded
    gate.propose(
        kind="decision", entity="deploy_env", content="服务部署在新加坡 AWS EKS 集群",
        source_agent="claude-code", session_id="s3", explicit_user_intent=True,
    )
    assert maint.run().promoted_count == 1

    with store.connect_main_ro() as mconn:
        statuses = [r["status"] for r in mconn.execute("SELECT status FROM records ORDER BY created_at").fetchall()]
        assert statuses == ["superseded", "active"]


def test_circuit_breaker_and_view_compiler(tmp_path: Path) -> None:
    store = _make_store(tmp_path, raw_overrides={"guardrails": {"max_auto_promote_per_run": 2}})
    gate = WriteGate(store)
    maint = Maintainer(store)

    gate.propose(kind="constraint", content="严禁在生产库直接执行 DROP TABLE", source_agent="claude-code", session_id="s1")
    gate.propose(kind="preference", content="所有 Python 项目统一使用 uv 管理虚拟环境", source_agent="claude-code", session_id="s1", confidence=0.9)
    gate.propose(kind="decision", content="夜间维护采用独立 cron 脱离 Hermes 宿主", source_agent="codex", session_id="s2")

    tripped = maint.run()
    assert tripped.circuit_tripped is True and tripped.dry_run is True
    receipt_file = store.cfg.data_dir / "nightly-receipt.json"
    assert json.loads(receipt_file.read_text(encoding="utf-8"))["circuit_tripped"] is True

    forced = maint.run(force=True)
    assert forced.promoted_count == 3 and forced.dry_run is False

    written = ViewCompiler(store).compile_all()
    assert {"SOUL.md", "USER.md", "MEMORY.md", "REVIEW_QUEUE.md"} <= set(written.keys())
    assert "DROP TABLE" in written["SOUL.md"].read_text(encoding="utf-8")
    assert "uv" in written["USER.md"].read_text(encoding="utf-8")
    assert "脱离 Hermes" in written["MEMORY.md"].read_text(encoding="utf-8")


def test_dual_path_rrf_vector_retrieval_and_fallback(tmp_path: Path) -> None:
    # 模拟本地语义编码器：让“PostgreSQL 数据库”与“持久化引擎”落在同一语义向量方向（零词法重叠）
    def fake_embed(texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            if any(k in t for k in ("PostgreSQL", "持久化引擎")):
                out.append([0.95, 0.05, 0.0])
            elif any(k in t for k in ("美式咖啡", "饮品")):
                out.append([0.05, 0.95, 0.0])
            else:
                out.append([0.0, 0.0, 1.0])
        return out

    store = _make_store(tmp_path, vector_enabled=True)
    embedder = LocalEmbedder(enabled=True, embed_fn=fake_embed)
    gate = WriteGate(store)
    maint = Maintainer(store, embedder=embedder)
    retriever = Retriever(store, embedder=embedder)

    gate.propose(kind="decision", entity="db", content="订单服务最终选用 PostgreSQL 16", source_agent="claude-code", session_id="s1")
    gate.propose(kind="preference", entity="drink", content="平时只喝深烘美式咖啡", source_agent="claude-code", session_id="s1", confidence=0.9)
    receipt = maint.run()
    assert receipt.embeddings_computed == 2

    # 零词重叠语义改写查询 -> 通过双路 RRF 精准命中 Top-1
    hits = retriever.recall("交易系统底层持久化引擎定了吗", agent_id="codex", session_id="s2")
    assert len(hits) >= 1
    assert "PostgreSQL 16" in hits[0]["content"]

    # 关闭向量时平滑降级为纯 FTS5，不报错且字面查询正常命中
    fallback_ret = Retriever(store, embedder=LocalEmbedder(enabled=False))
    lex_hits = fallback_ret.recall("PostgreSQL 16", agent_id="codex", session_id="s3")
    assert len(lex_hits) == 1 and "PostgreSQL 16" in lex_hits[0]["content"]


def test_fts_cleanup_on_supersede_and_usage_remap(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    gate = WriteGate(store)
    maint = Maintainer(store)
    ret = Retriever(store)

    p1 = gate.propose(
        kind="decision", entity="gateway", content="旧网关部署在南京节点",
        source_agent="codex", session_id="s1", explicit_user_intent=True,
    )
    assert maint.run().promoted_count == 1

    # 新提案替换旧记录
    p2 = gate.propose(
        kind="decision", entity="gateway", content="新网关迁移至广州节点",
        source_agent="claude-code", session_id="s2", explicit_user_intent=True,
    )
    # 模拟提案阶段即产生 usage 信号
    with store.connect_usage() as uconn:
        uconn.execute(
            "INSERT INTO usage_events (ts, session_id, agent_id, record_id, signal) VALUES (?, 's2', 'claude-code', ?, 'confirmed_used')",
            (datetime.now(timezone.utc).isoformat(), p2["id"]),
        )
    assert maint.run().promoted_count == 1

    # 旧词 "南京节点" 不应再命中 FTS5
    assert ret.recall("南京节点", agent_id="codex", session_id="s3") == []
    hits = ret.recall("广州节点", agent_id="codex", session_id="s3")
    assert len(hits) == 1 and "广州节点" in hits[0]["content"]

    # usage_events 中的 prop_xxx 应已迁移为新 rec_xxx
    with store.connect_usage() as uconn:
        rows = uconn.execute("SELECT record_id FROM usage_events WHERE signal='confirmed_used'").fetchall()
        assert rows and rows[0]["record_id"] == hits[0]["id"]


def test_person_graph_alias_and_search_sources(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    src_file = tmp_path / "note.md"
    src_file.write_text("今天和小张一起调通了无人车电调释放脚本。", encoding="utf-8")

    now = datetime.now(timezone.utc).isoformat()
    with store.connect_main_rw() as conn:
        conn.execute("INSERT INTO entities (id, label, type) VALUES ('e_main', '张三', 'person')")
        conn.execute("INSERT INTO entities (id, label, type) VALUES ('e_alias', '小张', 'person')")
        conn.execute("INSERT INTO aliases (from_id, to_id, confirmation_source) VALUES ('e_alias', 'e_main', 'test')")
        conn.execute(
            """
            INSERT INTO records (id, kind, entity, content, tokens, evidence_quote, source_agent,
                                 status, pinned, valid_from, created_at, freshness_score, tier,
                                 project, title, source_path, observed_at)
            VALUES ('r1', 'event', '张三', '张三协同调试无人车电调释放脚本', '张三 协同 调试 无人车 电调',
                    '今天和小张一起调通了无人车电调释放脚本。', 'test', 'active', 0, ?, ?, 1.0, 'hot',
                    '无人车项目', '电调脚本', ?, '2026-12-01')
            """,
            (now, now, str(src_file)),
        )
        conn.execute("INSERT INTO record_entities (record_id, entity_id) VALUES ('r1', 'e_main')")

    ret = Retriever(store)
    g = ret.person_graph("小张")
    assert len(g["records"]) == 1 and g["records"][0]["id"] == "r1"

    s = ret.search_sources("无人车电调释放脚本", search_mode="literal")
    assert s["count"] == 1 and s["matches"][0]["source_verified"] is True
