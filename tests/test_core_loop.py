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


def test_handoff_staging_isolation_and_review_cli(tmp_path: Path) -> None:
    from core.cli_commands import main as cli_main
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"storage:\n  data_dir: '{(tmp_path / 'data').as_posix()}'\n  export_dir: '{(tmp_path / 'views').as_posix()}'\n",
        encoding="utf-8",
    )
    store = MemoryStore(MemoryConfig.load(cfg_file))
    # 模拟写 handoff 到 staging.sqlite，main.sqlite 保持零写入
    with store.connect_staging() as sconn:
        sconn.execute(
            "INSERT INTO handoffs (project, content, updated_at, version) VALUES ('proj-x', '交接内容 v1', '2026-12-05T00:00:00+00:00', 1)"
        )
    ret = Retriever(store)
    h = ret.get_handoff("proj-x")
    assert h is not None and h["content"] == "交接内容 v1"
    with store.connect_main_ro() as mconn:
        assert mconn.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0] == 0

    # 测试 T3 提案通过 review CLI 批准并立即晋升
    gate = WriteGate(store)
    p = gate.propose(kind="preference", entity="theme", content="编辑器统一使用深色主题", source_agent="codex", session_id="s1", confidence=0.6)
    assert p["route_tier"] == "T3_REVIEW"
    assert cli_main(["review", "list", "--config", str(cfg_file)]) == 0
    assert cli_main(["review", "approve", p["id"], "--promote", "--config", str(cfg_file)]) == 0
    with store.connect_main_ro() as mconn:
        assert mconn.execute("SELECT COUNT(*) FROM records WHERE entity = 'theme' AND status = 'active'").fetchone()[0] == 1


def test_vector_cache_and_query_prefix(tmp_path: Path) -> None:
    seen_inputs: list[str] = []
    def fake_embed(texts: list[str]) -> list[list[float]]:
        seen_inputs.extend(texts)
        return [[1.0, 0.0] if ("持久化" in t or "PostgreSQL" in t) else [0.0, 1.0] for t in texts]

    store = _make_store(tmp_path, vector_enabled=True)
    emb = LocalEmbedder(enabled=True, query_prefix="QUERY: ", embed_fn=fake_embed)
    gate = WriteGate(store)
    maint = Maintainer(store, embedder=emb)
    ret = Retriever(store, embedder=emb)

    gate.propose(kind="decision", entity="db", content="底层选用 PostgreSQL 16", source_agent="claude-code", session_id="s1")
    maint.run()

    hits1 = ret.recall("持久化引擎", agent_id="codex", session_id="s2")
    ver1 = ret._vec_cache_ver
    hits2 = ret.recall("持久化引擎", agent_id="codex", session_id="s3")
    assert hits1 and hits2 and "PostgreSQL 16" in hits1[0]["content"]
    assert ret._vec_cache_ver == ver1
    assert any(s.startswith("QUERY: ") for s in seen_inputs)


def test_tombstone_prevents_resurrection_and_supports_restore(tmp_path: Path) -> None:
    from core.cli_commands import main as cli_main
    from core.tombstone import TombstoneLedger

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"storage:\n  data_dir: '{(tmp_path / 'data').as_posix()}'\n  export_dir: '{(tmp_path / 'views').as_posix()}'\n",
        encoding="utf-8",
    )
    store = MemoryStore(MemoryConfig.load(cfg_file))
    gate = WriteGate(store)
    maint = Maintainer(store)
    ret = Retriever(store)

    # 1) 晋升一条记忆到主库
    gate.propose(kind="workflow", entity="hermes", content="每天通过 Hermes 宿主同步个人记忆摘要", source_agent="claude-code", session_id="s1")
    assert maint.run().promoted_count == 1
    with store.connect_main_ro() as mconn:
        rid = mconn.execute("SELECT id FROM records WHERE entity = 'hermes'").fetchone()["id"]

    # 2) 使用 memoryctl forget 显式遗忘并落入墓碑账本
    assert cli_main(["forget", rid, "--reason", "已弃用 Hermes", "--config", str(cfg_file)]) == 0
    assert ret.recall("Hermes 宿主同步", agent_id="codex", session_id="s2") == []

    # 3) 精确内容复活 -> 被 WriteGate 直接拦截
    res_exact = gate.propose(kind="workflow", entity="hermes", content="每天通过 Hermes 宿主同步个人记忆摘要", source_agent="codex", session_id="s3")
    assert res_exact["accepted"] is False and res_exact["reason"] == "blocked_tombstone"

    # 4) 轻微改写借尸还魂 -> 仍被高相似墓碑拦截
    res_sim = gate.propose(kind="workflow", entity="hermes", content="每天通过 Hermes 宿主同步个人记忆摘要脚本", source_agent="codex", session_id="s4")
    assert res_sim["accepted"] is False and res_sim["reason"] == "blocked_tombstone"

    # 5) 历史残留提案绕过 WriteGate 直接躺在 staging 里 -> 夜间 Maintainer 同样拦截清除
    with store.connect_staging() as sconn:
        sconn.execute(
            """
            INSERT INTO proposals (id, content_hash, kind, entity, content, tokens, evidence_quote,
                source_agent, session_id, confidence, route_tier, mention_count, distinct_agents, created_at)
            VALUES ('prop_zombie', 'fakehash', 'workflow', 'hermes', '每天通过 Hermes 宿主同步个人记忆摘要',
                'hermes 每天 天通 通过 宿主 主同 同步 步个 个人 人记 记忆 忆摘 摘要', '', 'legacy', 's0', 0.9, 'T2_NIGHTLY', 1, '["legacy"]', '2026-12-05T00:00:00+00:00')
            """
        )
    r_maint = maint.run()
    assert r_maint.promoted_count == 0
    with store.connect_staging() as sconn:
        assert sconn.execute("SELECT COUNT(*) FROM proposals WHERE id = 'prop_zombie'").fetchone()[0] == 0

    # 6) 解除墓碑后允许重新写入
    tomb_id = TombstoneLedger(store).list_active()[0]["id"]
    assert cli_main(["tombstones", "restore", tomb_id, "--config", str(cfg_file)]) == 0
    res_ok = gate.propose(kind="workflow", entity="hermes", content="每天通过 Hermes 宿主同步个人记忆摘要", source_agent="codex", session_id="s5")
    assert res_ok["accepted"] is True


def test_deepsearch_query_rewrite_multi_query_rrf(tmp_path: Path) -> None:
    from core.query_rewriter import QueryRewriter

    store = _make_store(tmp_path, vector_enabled=False)
    gate, maint = WriteGate(store), Maintainer(store)
    gate.propose(kind="decision", entity="order_db", content="订单服务数据库最终选型 PostgreSQL 16", source_agent="claude-code", session_id="s1")
    assert maint.run().promoted_count == 1

    def fake_rewrite(q: str, entities: list[str]) -> list[str]:
        assert "order_db" in entities
        return ["PostgreSQL 数据库选型", "订单服务 数据库"]

    rewriter = QueryRewriter(enabled=True, rewrite_fn=fake_rewrite)
    ret = Retriever(store, rewriter=rewriter)

    # 模糊无词法重叠查询 -> 首轮 0 命中 -> 自动触发改写 + Multi-Query RRF 命中 Top-1
    hits = ret.recall("交易系统底层持久化引擎定了吗", agent_id="codex", session_id="s2")
    assert len(hits) == 1
    assert "PostgreSQL 16" in hits[0]["content"]
    assert len(ret.last_rewritten_queries) == 2


def test_deepsearch_query_rewrite_timeout_graceful_fallback(tmp_path: Path) -> None:
    from core.query_rewriter import QueryRewriter

    store = _make_store(tmp_path, vector_enabled=False)
    gate, maint = WriteGate(store), Maintainer(store)
    gate.propose(kind="decision", entity="cache", content="会话缓存采用 Redis Cluster", source_agent="claude-code", session_id="s1")
    maint.run()

    def failing_rewrite(q: str, entities: list[str]) -> list[str]:
        raise TimeoutError("simulated 2.5s timeout")

    ret = Retriever(store, rewriter=QueryRewriter(enabled=True, rewrite_fn=failing_rewrite))
    # 即使改写器超时抛错，仍静默降级返回首轮结果，绝不崩溃
    hits = ret.recall("Redis Cluster", agent_id="codex", session_id="s2")
    assert len(hits) == 1 and "Redis Cluster" in hits[0]["content"]
    assert ret.last_rewritten_queries == []


def test_migrate_v1_to_v2_skips_tombstoned_records(tmp_path: Path) -> None:
    import sqlite3
    from core.migrate_v1_to_v2 import migrate_v1_to_v2
    from core.tombstone import TombstoneLedger

    legacy_db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(legacy_db) as src:
        src.executescript(
            """
            CREATE TABLE entities (id TEXT PRIMARY KEY, label TEXT, type TEXT);
            CREATE TABLE aliases (from_id TEXT PRIMARY KEY, to_id TEXT, confirmation_source TEXT);
            CREATE TABLE sources (id TEXT PRIMARY KEY, path TEXT);
            CREATE TABLE handoffs (project TEXT PRIMARY KEY, content TEXT, updated_at TEXT);
            CREATE TABLE records (
                id TEXT PRIMARY KEY, source_id TEXT, kind TEXT, title TEXT, payload TEXT,
                status TEXT, occurred_at TEXT, observed_at TEXT, recorded_at TEXT, project TEXT
            );
            """
        )
        src.execute("INSERT INTO entities VALUES ('e1', 'hermes', 'tool')")
        src.execute("INSERT INTO sources VALUES ('src1', 'notes.md')")
        src.execute(
            "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "rec_blocked", "src1", "workflow", "旧同步",
                json.dumps({"statement": "每天通过 Hermes 宿主同步个人记忆摘要", "entities": ["e1"], "evidence": [{"quote": "Hermes 同步", "start": 0, "end": 9}]}),
                "active", "2026-12-01", "2026-12-01", "2026-12-01T00:00:00+00:00", "proj-a",
            ),
        )
        src.execute(
            "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "rec_keep", "src1", "decision", "独立内核",
                json.dumps({"statement": "主记忆内核完全脱离 Hermes 独立运行", "entities": [], "evidence": [{"quote": "脱离 Hermes", "start": 0, "end": 9}]}),
                "active", "2026-12-02", "2026-12-02", "2026-12-02T00:00:00+00:00", "proj-a",
            ),
        )

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"storage:\n  data_dir: '{(tmp_path / 'v2_data').as_posix()}'\n  export_dir: '{(tmp_path / 'v2_views').as_posix()}'\nretrieval:\n  vector:\n    enabled: false\n",
        encoding="utf-8",
    )
    cfg = MemoryConfig.load(cfg_file)
    store = MemoryStore(cfg)
    TombstoneLedger(store).add_pattern(
        kind="workflow",
        entity="hermes",
        content="每天通过 Hermes 宿主同步个人记忆摘要",
        reason="已弃用",
    )

    res = migrate_v1_to_v2(legacy_db, cfg, compute_vectors=False)
    assert res["migrated_records"] == 1
    assert res["skipped_tombstones"] == 1
    assert res["active_fts_rows"] == 1

    with store.connect_main_ro() as mconn:
        ids = [r["id"] for r in mconn.execute("SELECT id FROM records").fetchall()]
        fts_ids = [r["id"] for r in mconn.execute("SELECT id FROM records_fts").fetchall()]
        assert ids == ["rec_keep"]
        assert fts_ids == ["rec_keep"]


def test_resident_view_auto_evicts_dormant_and_stale_items(tmp_path: Path) -> None:
    from datetime import timedelta

    store = _make_store(tmp_path)
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(days=2)).isoformat()
    old_iso = (now - timedelta(days=45)).isoformat()

    with store.connect_staging() as sconn:
        sconn.execute(
            "INSERT INTO handoffs (project, content, updated_at, version) VALUES (?, ?, ?, 1)",
            ("ActiveProj", "正在调试网关热重载与缓存策略", recent_iso),
        )
        sconn.execute(
            "INSERT INTO handoffs (project, content, updated_at, version) VALUES (?, ?, ?, 1)",
            ("DormantProj", "半年前的旧原型验证", old_iso),
        )

    with store.connect_main_rw() as mconn:
        mconn.execute(
            """
            INSERT INTO records (id, kind, entity, content, tokens, status, pinned, valid_from, created_at, freshness_score, tier, project, observed_at)
            VALUES ('r_hot', 'preference', 'editor', '默认使用 UTF-8 编码和 4 空格缩进', '默认 使用 utf 编码 空格 缩进', 'active', 0, ?, ?, 0.92, 'hot', 'ActiveProj', ?)
            """,
            (recent_iso, recent_iso, recent_iso[:10]),
        )
        mconn.execute(
            """
            INSERT INTO records (id, kind, entity, content, tokens, status, pinned, valid_from, created_at, freshness_score, tier, project, observed_at)
            VALUES ('r_stale', 'preference', 'old_tool', '已不再活跃的低保鲜偏好设置', '不再 活跃 低保鲜 偏好 设置', 'active', 0, ?, ?, 0.42, 'hot', 'DormantProj', ?)
            """,
            (old_iso, old_iso, old_iso[:10]),
        )

    resident = ViewCompiler(store).compile_resident()
    assert len(resident) <= 2800
    assert "ActiveProj" in resident
    assert "DormantProj" not in resident
    assert "另有 1 个休眠项目" in resident
    assert "UTF-8 编码" in resident
    assert "已不再活跃的低保鲜偏好设置" not in resident


def test_memory_hook_v2_filters_noise_and_dedups_antigravity(tmp_path: Path) -> None:
    from memory_hook_v2 import run_hook

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"storage:\n  data_dir: '{(tmp_path / 'data').as_posix()}'\n  export_dir: '{(tmp_path / 'views').as_posix()}'\nretrieval:\n  vector:\n    enabled: false\n",
        encoding="utf-8",
    )
    store = MemoryStore(MemoryConfig.load(cfg_file))
    gate, maint = WriteGate(store), Maintainer(store)
    for bg_ent, bg_txt in (
        ("drink", "平时习惯喝深烘美式咖啡不加糖"),
        ("editor", "前端代码统一使用 Prettier 自动格式化"),
        ("sport", "周末上午固定进行十公里有氧慢跑"),
        ("os", "主力开发机运行 Windows 11 专业版"),
    ):
        gate.propose(kind="decision", entity=bg_ent, content=bg_txt, source_agent="claude-code", session_id="s0")
    gate.propose(
        kind="decision",
        entity="gateway",
        content="网关服务统一运行在端口 3425 并启用本地缓存",
        source_agent="claude-code",
        session_id="s1",
        project="GatewayProj",
    )
    assert maint.run().promoted_count == 5
    ViewCompiler(store).compile_all()

    # 1) 噪声词 & 斜杠命令不注入
    for noise in ("继续", "好的", "/compact", "ok"):
        txt, _ = run_hook(
            cfg_path=cfg_file,
            client="claude",
            event_kind="user_prompt",
            payload={"hook_event_name": "UserPromptSubmit", "prompt": noise},
        )
        assert txt == ""

    # 2) Antigravity PreInvocation 高置信命中注入，同一 conversationId + prompt 第二次去重跳过
    agy_payload = {
        "hookEventName": "PreInvocation",
        "conversationId": "conv-123",
        "lastUserInput": "帮我查一下网关服务端口 3425 的本地缓存配置",
    }
    first_txt, _ = run_hook(cfg_path=cfg_file, client="antigravity", event_kind="pre_invocation", payload=agy_payload)
    assert "3425" in first_txt
    second_txt, _ = run_hook(cfg_path=cfg_file, client="antigravity", event_kind="pre_invocation", payload=agy_payload)
    assert second_txt == ""

    # 3) Codex 首轮带 session_id 注入 RESIDENT.md + 动态召回，同 session_id 第二轮仅动态召回
    c1, _ = run_hook(
        cfg_path=cfg_file,
        client="codex",
        event_kind="user_prompt",
        payload={"session_id": "codex-s1", "prompt": "网关服务端口 3425 是怎么配的"},
    )
    assert "[millerled 常驻记忆卡]" in c1 and "3425" in c1
    c2, _ = run_hook(
        cfg_path=cfg_file,
        client="codex",
        event_kind="user_prompt",
        payload={"session_id": "codex-s1", "prompt": "网关服务端口 3425 缓存怎么清"},
    )
    assert "[millerled 常驻记忆卡]" not in c2 and "3425" in c2


def test_archive_index_view_and_slot_key_normalization(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    gate, maint = WriteGate(store), Maintainer(store)

    res = gate.propose(
        kind="rule",
        entity="safety",
        content="禁止在未备份前直接删除主数据库",
        source_agent="claude-code",
        session_id="s1",
        slot_key=" Core.DB_Safety ",
    )
    assert res["accepted"] is True
    gate.propose(
        kind="relation",
        entity="张三",
        content="张三是本项目核心协作工程师",
        source_agent="claude-code",
        session_id="s1",
        confidence=0.95,
        slot_key="People.Zhang_San",
    )
    assert maint.run().promoted_count == 2

    with store.connect_main_ro() as mconn:
        slots = {r["kind"]: r["slot_key"] for r in mconn.execute("SELECT kind, slot_key FROM records").fetchall()}
        assert slots["rule"] == "core.db_safety"
        assert slots["relation"] == "people.zhang_san"

    written = ViewCompiler(store).compile_all()
    assert "ARCHIVE_INDEX.md" in written
    idx_txt = written["ARCHIVE_INDEX.md"].read_text(encoding="utf-8")
    assert "`00-CORE`" in idx_txt and "`04-PEOPLE`" in idx_txt
    assert "core.db_safety" in idx_txt


def test_memory_hook_v2_merges_main_and_staging_handoffs_and_min_score(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from memory_hook_v2 import run_hook

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        (
            f"storage:\n"
            f"  data_dir: '{(tmp_path / 'data').as_posix()}'\n"
            f"  export_dir: '{(tmp_path / 'views').as_posix()}'\n"
            f"retrieval:\n"
            f"  vector:\n"
            f"    enabled: false\n"
            f"hook:\n"
            f"  min_score: 0.60\n"
            f"  antigravity_inject_resident: true\n"
        ),
        encoding="utf-8",
    )
    store = MemoryStore(MemoryConfig.load(cfg_file))
    now_iso = datetime.now(timezone.utc).isoformat()
    # main.sqlite 存 ProjectAlpha，staging.sqlite 存 ProjectBeta
    with store.connect_main_rw() as mconn:
        mconn.execute(
            "INSERT INTO handoffs (project, content, updated_at, version) VALUES (?, ?, ?, 1)",
            ("ProjectAlpha", "主库里的 Alpha 交接：已完成接口联调，下一步做灰度发布", now_iso),
        )
    with store.connect_staging() as sconn:
        sconn.execute(
            "INSERT INTO handoffs (project, content, updated_at, version) VALUES (?, ?, ?, 1)",
            ("ProjectBeta", "暂存区里的 Beta 交接：正在迁移数据库脚本", now_iso),
        )

    # 即使 staging 非空，查 ProjectAlpha 也必须能命中 main.sqlite 里的交接
    out_alpha, _ = run_hook(
        cfg_path=cfg_file,
        client="claude",
        event_kind="user_prompt",
        payload={"prompt": "帮我看看 ProjectAlpha 现在的交接进度"},
    )
    assert "ProjectAlpha" in out_alpha and "灰度发布" in out_alpha

    # Antigravity 首轮注入 RESIDENT.md + 动态召回，同 conversationId 第二条不同 prompt 不再重复注入 RESIDENT.md
    ag1, _ = run_hook(
        cfg_path=cfg_file,
        client="antigravity",
        event_kind="pre_invocation",
        payload={"conversationId": "ag-conv-1", "lastUserInput": "检查 ProjectAlpha 的发布进度"},
    )
    assert "[millerled 常驻记忆卡]" in ag1 and "灰度发布" in ag1
    ag2, _ = run_hook(
        cfg_path=cfg_file,
        client="antigravity",
        event_kind="pre_invocation",
        payload={"conversationId": "ag-conv-1", "lastUserInput": "那 ProjectBeta 目前做到哪一步了"},
    )
    assert "[millerled 常驻记忆卡]" not in ag2 and "迁移数据库脚本" in ag2

    # Antigravity 若先触发 SessionStart，则紧接着的 PreInvocation 不再重复注入 RESIDENT.md
    ag_ss, _ = run_hook(
        cfg_path=cfg_file,
        client="antigravity",
        event_kind="session_start",
        payload={"conversationId": "ag-conv-2"},
    )
    assert "[millerled 常驻记忆卡]" in ag_ss
    ag_pi, _ = run_hook(
        cfg_path=cfg_file,
        client="antigravity",
        event_kind="pre_invocation",
        payload={"conversationId": "ag-conv-2", "lastUserInput": "检查 ProjectAlpha 的发布进度"},
    )
    assert "[millerled 常驻记忆卡]" not in ag_pi and "灰度发布" in ag_pi


def test_lesson_procedural_memory_error_boost_view_and_hook(tmp_path: Path) -> None:
    from memory_hook_v2 import run_hook

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        (
            f"storage:\n"
            f"  data_dir: '{(tmp_path / 'data').as_posix()}'\n"
            f"  export_dir: '{(tmp_path / 'views').as_posix()}'\n"
            f"retrieval:\n"
            f"  vector:\n"
            f"    enabled: false\n"
        ),
        encoding="utf-8",
    )
    store = MemoryStore(MemoryConfig.load(cfg_file))
    gate, maint, ret = WriteGate(store), Maintainer(store), Retriever(store)

    # 1) 凭证硬拦截同样覆盖 lesson 的 meta_json / fix_steps
    blocked = gate.propose_lesson(
        trigger="401 Unauthorized",
        root_cause="令牌失效",
        fix_steps=["重新导出 sk-secretkey1234567890"],
        source_agent="claude-code",
        session_id="s-sec",
    )
    assert blocked["accepted"] is False and blocked["reason"] == "blocked_credential"

    # 2) 写入一条普通笔记 + 一条程序性避坑记忆（均含 SQLite / locked 关键词）
    gate.propose(
        kind="decision",
        entity="sqlite",
        project="MemoryCore",
        content="MemoryCore 使用 SQLite WAL 模式存储本地记忆数据并定期检查 locked 状态",
        source_agent="claude-code",
        session_id="s1",
    )
    res_lesson = gate.propose_lesson(
        trigger="Windows 多进程访问 SQLite 报 sqlite3.OperationalError: database is locked",
        root_cause="未设置 busy_timeout 且在只读连接与写连接并发切换时缺少重试",
        fix_steps=["连接初始化执行 PRAGMA busy_timeout=5000", "只读场景显式用 ?mode=ro 挂载"],
        avoid="不要在多个 Agent 间共享同一个未加锁的写连接",
        error_signatures=["OperationalError", "database is locked", "SQLITE_BUSY"],
        project="MemoryCore",
        entity="sqlite",
        source_agent="claude-code",
        session_id="s2",
    )
    assert res_lesson["accepted"] is True and res_lesson["route_tier"] == "T1_PROVISIONAL"
    assert "OperationalError" in res_lesson["error_signatures"]

    # 3) 晋升后保留 meta_json，遇到同类报错查询时 lesson 排在普通 decision 之前
    receipt = maint.run()
    assert receipt.promoted_count == 2

    hits = ret.recall(
        "跑脚本报错 sqlite3.OperationalError: database is locked 怎么修",
        agent_id="codex",
        session_id="s3",
        top_k=5,
    )
    assert hits and hits[0]["kind"] == "lesson"
    assert hits[0].get("lesson", {}).get("root_cause")
    assert hits[0].get("signature_hits", 0) >= 2

    # 4) 支持按 kinds=['lesson'] 精确过滤
    only_lessons = ret.recall(
        "SQLite WAL 模式",
        agent_id="codex",
        session_id="s4",
        kinds=["lesson"],
    )
    assert all(h["kind"] == "lesson" for h in only_lessons)

    # 5) ViewCompiler 输出 LESSONS.md，Hook 遇到报错自动带 [避坑] 注入
    views = ViewCompiler(store).compile_all()
    assert "LESSONS.md" in views
    lessons_md = views["LESSONS.md"].read_text(encoding="utf-8")
    assert "PRAGMA busy_timeout=5000" in lessons_md and "MemoryCore" in lessons_md

    hook_out, _ = run_hook(
        cfg_path=cfg_file,
        client="claude",
        event_kind="user_prompt",
        payload={"prompt": "又遇到 OperationalError: database is locked 报错了"},
    )
    assert "[避坑]" in hook_out and "busy_timeout=5000" in hook_out


def test_maintainer_anchors_on_observed_at_and_hook_blocks_stale_unconfirmed(tmp_path: Path) -> None:
    from datetime import timedelta
    from memory_hook_v2 import run_hook
    from core.retrieval import tokenize_bilingual

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        (
            f"storage:\n"
            f"  data_dir: '{(tmp_path / 'data').as_posix()}'\n"
            f"  export_dir: '{(tmp_path / 'views').as_posix()}'\n"
            f"retrieval:\n"
            f"  vector:\n"
            f"    enabled: false\n"
            f"hook:\n"
            f"  min_score: 0.70\n"
            f"  max_age_days: 45\n"
        ),
        encoding="utf-8",
    )
    store = MemoryStore(MemoryConfig.load(cfg_file))
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(days=2)).isoformat()
    old_obs_iso = (now - timedelta(days=90)).isoformat()

    # 1) observed_at 距今 90 天但 re-harvest created_at 仅 2 天：Maintainer 必须按 observed_at 计算真实衰减
    with store.connect_main_rw() as mconn:
        tok_old = tokenize_bilingual("旧版反代接口路由规则 gemini3.8flash")
        mconn.execute(
            """
            INSERT INTO records (id, kind, entity, content, tokens, status, pinned, valid_from, created_at, observed_at, last_confirmed_at, freshness_score, tier, project)
            VALUES ('r_old_status', 'status', 'proxy', '旧版反代接口路由规则 gemini3.8flash 已暂停', ?, 'active', 0, ?, ?, ?, ?, 1.0, 'hot', 'CPA')
            """,
            (tok_old, recent_iso, recent_iso, old_obs_iso[:10], old_obs_iso[:10]),
        )
        mconn.execute("INSERT INTO records_fts (id, tokens) VALUES ('r_old_status', ?)", (tok_old,))

        tok_dec = tokenize_bilingual("开源项目拆解代码与论文阅读工作流")
        mconn.execute(
            """
            INSERT INTO records (id, kind, entity, content, tokens, status, pinned, valid_from, created_at, observed_at, last_confirmed_at, freshness_score, tier, project)
            VALUES ('r_old_dec', 'workflow', 'coding', '开源项目拆解代码与论文阅读工作流经验总结', ?, 'active', 0, ?, ?, ?, ?, 1.0, 'hot', 'Coding')
            """,
            (tok_dec, recent_iso, recent_iso, old_obs_iso[:10], old_obs_iso[:10]),
        )
        mconn.execute("INSERT INTO records_fts (id, tokens) VALUES ('r_old_dec', ?)", (tok_dec,))

        for bg_i in range(4):
            bt = tokenize_bilingual(f"无关背景记录 {bg_i} 周末跑步与咖啡习惯")
            mconn.execute(
                """
                INSERT INTO records (id, kind, entity, content, tokens, status, pinned, valid_from, created_at, observed_at, freshness_score, tier)
                VALUES (?, 'preference', 'bg', ?, ?, 'active', 0, ?, ?, ?, 1.0, 'hot')
                """,
                (f"r_bg_{bg_i}", f"无关背景记录 {bg_i} 周末跑步与咖啡习惯", bt, recent_iso, recent_iso, recent_iso[:10]),
            )
            mconn.execute("INSERT INTO records_fts (id, tokens) VALUES (?, ?)", (f"r_bg_{bg_i}", bt))

    Maintainer(store).run(force=True)
    with store.connect_main_ro() as mconn:
        r_st = mconn.execute("SELECT tier, freshness_score FROM records WHERE id = 'r_old_status'").fetchone()
        assert r_st["tier"] == "cold" and r_st["freshness_score"] < 0.15

    # 2) 超 45 天未确认的 r_old_dec：Hook 静默不推送误导，但主动深查 Retriever.recall() 仍可检索
    hook_out, _ = run_hook(
        cfg_path=cfg_file,
        client="claude",
        event_kind="user_prompt",
        payload={"prompt": "帮我看看开源项目拆解代码与论文阅读工作流"},
    )
    assert "开源项目拆解代码" not in hook_out
    deep_hits = Retriever(store).recall("开源项目拆解代码与论文阅读工作流", agent_id="codex", session_id="s-deep")
    assert any(h["id"] == "r_old_dec" for h in deep_hits)


def test_hook_allows_recently_confirmed_old_record_and_adapter_strips_any_drive_prefix(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone
    from adapters.base import SessionTurn, distill_turn
    from memory_hook_v2 import run_hook

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        (
            f"storage:\n"
            f"  data_dir: '{(tmp_path / 'data').as_posix()}'\n"
            f"  export_dir: '{(tmp_path / 'views').as_posix()}'\n"
            f"retrieval:\n"
            f"  vector:\n"
            f"    enabled: false\n"
            f"hook:\n"
            f"  min_score: 0.65\n"
            f"  max_age_days: 45\n"
        ),
        encoding="utf-8",
    )
    store = MemoryStore(MemoryConfig.load(cfg_file))
    gate, maint = WriteGate(store), Maintainer(store)
    for bg_ent, bg_txt in (
        ("drink", "平时习惯喝深烘美式咖啡不加糖"),
        ("editor", "前端代码统一使用 Prettier 自动格式化"),
        ("sport", "周末上午固定进行十公里有氧慢跑"),
        ("os", "主力开发机运行 Windows 11 专业版"),
    ):
        gate.propose(kind="decision", entity=bg_ent, content=bg_txt, source_agent="claude-code", session_id="s0")
    gate.propose(
        kind="workflow",
        entity="deploy",
        project="ReleaseOps",
        content="ReleaseOps 发版前必须先跑 smoke_check 脚本验证健康检查接口",
        source_agent="claude-code",
        session_id="s1",
    )
    assert maint.run().promoted_count == 5

    now = datetime.now(timezone.utc)
    old_obs = (now - timedelta(days=90)).strftime("%Y-%m-%d")
    recent_conf = (now - timedelta(days=1)).isoformat()
    with store.connect_main_rw() as mconn:
        mconn.execute(
            "UPDATE records SET observed_at = ?, last_confirmed_at = ?, freshness_score = 0.95 WHERE project = 'ReleaseOps'",
            (old_obs, recent_conf),
        )

    # 虽 observed_at 已 90 天，但昨天刚 confirmed_used，Hook 应放行推送
    out, _ = run_hook(
        cfg_path=cfg_file,
        client="claude",
        event_kind="user_prompt",
        payload={"prompt": "ReleaseOps 发版前 smoke_check 脚本怎么跑"},
    )
    assert "smoke_check" in out

    # 任意 Windows 盘符编码目录名（如 E--、F--）均不污染 entity
    props = distill_turn(
        SessionTurn(
            source_agent="claude-code",
            session_id="s-drive",
            role="user",
            text="以后统一使用 uv 来管理 Python 虚拟环境依赖。",
            project="E--workspace-demo",
        )
    )
    assert props and props[0]["entity"] == ""


def test_cloud_judge_self_scoring_suppress_and_threshold_calibration(tmp_path: Path) -> None:
    from core.judge import MemoryJudge, get_suppressed_hook_ids, record_injection_trace
    from memory_hook_v2 import run_hook

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        (
            f"storage:\n"
            f"  data_dir: '{(tmp_path / 'data').as_posix()}'\n"
            f"  export_dir: '{(tmp_path / 'views').as_posix()}'\n"
            f"retrieval:\n"
            f"  vector:\n"
            f"    enabled: false\n"
            f"hook:\n"
            f"  min_score: 0.65\n"
            f"judge:\n"
            f"  enabled: true\n"
            f"  min_exposures: 3\n"
        ),
        encoding="utf-8",
    )
    store = MemoryStore(MemoryConfig.load(cfg_file))
    gate, maint, ret = WriteGate(store), Maintainer(store), Retriever(store)
    for bg_ent, bg_txt in (
        ("drink", "平时习惯喝深烘美式咖啡不加糖"),
        ("editor", "前端代码统一使用 Prettier 自动格式化"),
        ("sport", "周末上午固定进行十公里有氧慢跑"),
        ("os", "主力开发机运行 Windows 11 专业版"),
    ):
        gate.propose(kind="decision", entity=bg_ent, content=bg_txt, source_agent="claude-code", session_id="s0")
    gate.propose(
        kind="decision",
        entity="gateway",
        project="GatewayProj",
        content="GatewayProj 网关服务统一运行在端口 3425 并启用本地缓存",
        source_agent="claude-code",
        session_id="s1",
    )
    assert maint.run().promoted_count == 5

    # 1) Hook 注入后自动记录轻量 hook_traces.jsonl（无需 user_followup）
    out1, _ = run_hook(
        cfg_path=cfg_file,
        client="claude",
        event_kind="user_prompt",
        payload={"session_id": "s-judge-1", "prompt": "帮我查一下 GatewayProj 网关服务端口 3425 缓存配置"},
    )
    assert "3425" in out1
    trace_fp = store.cfg.data_dir / "hook_traces.jsonl"
    assert trace_fp.is_file() and "3425" in trace_fp.read_text(encoding="utf-8")

    # 取到主库里 gateway 与 drink 的真实 record_id
    with store.connect_main_ro() as mconn:
        gw_id = mconn.execute("SELECT id FROM records WHERE entity = 'gateway'").fetchone()["id"]
        drink_id = mconn.execute("SELECT id FROM records WHERE entity = 'drink'").fetchone()["id"]

    # 额外模拟 3 条把 drink 误注进写代码对话的 trace（分数落在 0.72~0.76）
    for i in range(3):
        record_injection_trace(
            store,
            client="claude",
            session_id=f"s-noise-{i}",
            prompt=f"帮我排查第 {i} 个 Docker 网络超时问题",
            cwd="GatewayProj",
            items=[{"id": drink_id, "kind": "decision", "project": "", "score": 0.74, "freshness_score": 0.9, "content": "平时习惯喝深烘美式咖啡不加糖"}],
        )
    # 再模拟 2 条高分 HELPFUL trace（分数 >= 0.85），便于校准推荐阈值
    for i in range(2):
        record_injection_trace(
            store,
            client="claude",
            session_id=f"s-ok-{i}",
            prompt=f"检查 GatewayProj 第 {i} 个端口 3425 路由",
            cwd="GatewayProj",
            items=[{"id": gw_id, "kind": "decision", "project": "GatewayProj", "score": 0.88, "freshness_score": 1.0, "content": "GatewayProj 网关服务统一运行在端口 3425 并启用本地缓存"}],
        )

    def fake_judge(trace: dict) -> list[dict]:
        res = []
        for it in trace["items"]:
            if it["id"] == gw_id:
                res.append({"record_id": it["id"], "verdict": "HELPFUL", "confidence": 0.92, "reason": "直接提供端口 3425 配置"})
            else:
                res.append({"record_id": it["id"], "verdict": "NOISE", "confidence": 0.95, "reason": "咖啡偏好与排查网络无关"})
        return res

    judge = MemoryJudge(store, judge_fn=fake_judge)
    ev = judge.evaluate_pending(limit=20)
    assert ev["ok"] is True
    assert ev["verdicts"].get("HELPFUL", 0) >= 3
    assert ev["verdicts"].get("NOISE", 0) == 3
    assert drink_id in ev["would_suppress"]
    assert not ev["newly_suppressed"]
    assert drink_id not in get_suppressed_hook_ids(store)

    # 2) Shadow collection never prevents a direct lookup.
    hook_drink, _ = run_hook(
        cfg_path=cfg_file,
        client="claude",
        event_kind="user_prompt",
        payload={"session_id": "s-after", "prompt": "我平时习惯喝什么美式咖啡加不加糖"},
    )
    mcp_hits = ret.recall("美式咖啡不加糖", agent_id="claude-code", session_id="s-mcp")
    assert any(h["id"] == drink_id for h in mcp_hits)

    # 3) 校准报告能正确统计并给出推荐阈值
    rep = judge.build_report()
    assert rep["suppressed_count"] == 0
    assert rep["recommended_min_score"] == 0.75
    md = judge.render_report_markdown({**rep, "would": ev["decisions"]})
    assert "JUDGE REPORT" in md and drink_id in md

    # 4) CLI judge --report-only --write-report 入口回归验证
    from core.cli_commands import main as cli_main

    assert cli_main(["judge", "--report-only", "--write-report", "--config", str(cfg_file), "--json"]) == 0
    assert (store.cfg.export_dir / "JUDGE_REPORT.md").is_file()

def test_readonly_recall_returns_hits_without_recording_usage(tmp_path):
    from contextlib import closing

    store = _make_store(tmp_path)
    result = WriteGate(store).propose(
        kind="workflow", project="fixture", entity="restore",
        content="restorefixture checks backup parity", explicit_user_intent=True,
        source_agent="fixture_writer", session_id="fixture-write",
    )
    assert result["accepted"]
    assert Maintainer(store).run().promoted_count == 1
    with closing(store.connect_usage()) as db:
        before = db.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
    restored = Retriever(MemoryStore(store.cfg, readonly=True))
    hits = restored.recall("restorefixture", project="fixture", agent_id="fixture_reader", session_id="read-only")
    assert [hit["content"] for hit in hits] == ["restorefixture checks backup parity"]
    with closing(store.connect_usage()) as db:
        assert db.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == before
