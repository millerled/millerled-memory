from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp")

from starlette.testclient import TestClient

from memory_mcp_v2 import build_http_app, create_server_v2


def _write_test_cfg(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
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
    return cfg


def test_tool_mode_gating_and_default_agent(tmp_path: Path) -> None:
    cfg = _write_test_cfg(tmp_path)

    full_names = {t.name for t in asyncio.run(create_server_v2(cfg, tool_mode="full").list_tools())}
    assert full_names == {
        "health",
        "recall",
        "person_graph",
        "search_sources",
        "profile",
        "propose_memory",
        "record_lesson",
        "ack_memory",
        "save_handoff",
    }

    gated_srv = create_server_v2(cfg, tool_mode="public-gated", default_agent="muse")
    gated_tools = {t.name: t for t in asyncio.run(gated_srv.list_tools())}
    assert set(gated_tools.keys()) == {
        "health",
        "recall",
        "person_graph",
        "search_sources",
        "profile",
        "propose_memory",
        "record_lesson",
        "ack_memory",
    }
    assert "save_handoff" not in gated_tools
    assert gated_tools["propose_memory"].input_schema["properties"]["source_agent"]["default"] == "muse"
    assert gated_tools["recall"].input_schema["properties"]["agent_id"]["default"] == "muse"

    ro_names = {t.name for t in asyncio.run(create_server_v2(cfg, tool_mode="read-only").list_tools())}
    assert ro_names == {"health", "recall", "person_graph", "search_sources", "profile"}


def test_http_app_probes_roundtrip_and_bearer_auth(tmp_path: Path) -> None:
    cfg = _write_test_cfg(tmp_path)
    app = build_http_app(
        cfg,
        tool_mode="public-gated",
        default_agent="muse",
        trust_proxy=True,
        allow_unauthenticated=True,
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }

    with TestClient(app) as client:
        assert client.head("/healthz").status_code == 200
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.head("/mcp").status_code == 200
        plain_get = client.get("/mcp")
        assert plain_get.status_code == 200
        assert plain_get.json() == {"status": "ok"}

        init_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "muse-test", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        assert init_resp.json()["result"]["serverInfo"]["name"] == "miller memory.mcp"

        list_resp = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert "save_handoff" not in tool_names
        assert {"recall", "propose_memory", "record_lesson", "profile"} <= tool_names

        # public-gated 下 health() 不泄露本地磁盘路径 main_db
        health_resp = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "health", "arguments": {}}},
        )
        assert health_resp.status_code == 200
        assert "main_db" not in health_resp.json()["result"]["structuredContent"]

        # Muse 写入一条候选记忆后再检索召回
        prop_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "propose_memory",
                    "arguments": {
                        "kind": "preference",
                        "content": "用户在 Muse 中偏好先给简洁结论，再附可执行步骤与命令验证结果。",
                        "project": "Agent工作台",
                        "slot_key": "profile.muse_style",
                        "explicit_user_intent": True,
                        "confidence": 0.9,
                    },
                },
            },
        )
        assert prop_resp.status_code == 200
        prop_sc = prop_resp.json()["result"]["structuredContent"]
        assert prop_sc["accepted"] is True

        rec_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "recall",
                    "arguments": {"query": "Muse 偏好 简洁结论"},
                },
            },
        )
        assert rec_resp.status_code == 200
        rec_sc = rec_resp.json()["result"]["structuredContent"]
        assert any("Muse 中偏好先给简洁结论" in it["content"] for it in rec_sc["items"])

    # 启用 Bearer Token 时的鉴权门控
    auth_app = build_http_app(
        cfg,
        tool_mode="public-gated",
        default_agent="muse",
        trust_proxy=True,
        bearer_token="top-secret-token",
    )
    with TestClient(auth_app) as client:
        assert client.head("/mcp").status_code == 200
        assert client.get("/healthz").status_code == 200
        unauth = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert unauth.status_code == 401
        ok = client.post(
            "/mcp",
            headers={**headers, "Authorization": "Bearer top-secret-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert ok.status_code == 200


def test_task_feedback_uses_server_token_identity(tmp_path: Path) -> None:
    cfg = _write_test_cfg(tmp_path)
    tokens = tmp_path / "tokens.yaml"
    tokens.write_text("one: client-one\ntwo: client-two\n", encoding="utf-8")
    app = build_http_app(cfg, tokens_file=tokens)
    with TestClient(app, base_url="http://127.0.0.1:8390") as client:
        def call(token, name, **args):
            res = client.post("/mcp", headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-06-18",
                "Authorization": "Bearer " + token,
            }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": name, "arguments": args}})
            assert res.status_code == 200
            return res.json()["result"]["structuredContent"]

        assert call("one", "propose_memory", kind="rule", content="task probe", project="local")["accepted"]
        scope = dict(project="local", task_id="task-1", session_id="test-1")
        exposed = call("one", "recall", query="task probe", agent_id="client-two", **scope)
        ids = [row["id"] for row in exposed["items"]]
        assert exposed["outcome_tracking"]["exposed"] == 1
        ack = dict(record_ids=ids, outcome="unused", evidence_kind="not_applied", **scope)
        assert call("two", "ack_memory", agent_id="client-one", **ack)["not_exposed"] == 1
        assert call("one", "ack_memory", **ack)["newly_recorded"] == 1


def test_remote_mcp_bridge_stdio_to_http_end_to_end(tmp_path: Path) -> None:
    import socket
    import sys
    import threading
    import time
    import uvicorn
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    cfg = _write_test_cfg(tmp_path)
    app = build_http_app(
        cfg,
        tool_mode="full",
        default_agent="unknown-agent",
        trust_proxy=True,
        bearer_token="bridge-secret",
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    uv_srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=uv_srv.run, daemon=True)
    th.start()
    try:
        for _ in range(40):
            if uv_srv.started:
                break
            time.sleep(0.1)
        assert uv_srv.started

        async def _exercise() -> None:
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-I",
                    "-B",
                    str(Path(__file__).resolve().parent.parent / "remote_mcp_bridge.py"),
                    "--url",
                    f"http://127.0.0.1:{port}/mcp",
                    "--bearer-token",
                    "bridge-secret",
                    "--default-agent",
                    "codex",
                ],
            )
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer, read_timeout_seconds=15) as session:
                    await session.initialize()
                    tools = {t.name for t in (await session.list_tools()).tools}
                    assert {"health", "recall", "propose_memory", "save_handoff"} <= tools
                    res = await session.call_tool(
                        "propose_memory",
                        {
                            "kind": "decision",
                            "content": "Codex 通过 remote_mcp_bridge 写入远程主库后，所有客户端可立即召回。",
                            "project": "BridgeTest",
                            "explicit_user_intent": True,
                            "confidence": 0.9,
                        },
                    )
                    assert not res.is_error
                    assert res.structured_content["accepted"] is True
                    rec = await session.call_tool("recall", {"query": "remote_mcp_bridge 远程主库"})
                    assert any("BridgeTest" in it["project"] for it in rec.structured_content["items"])

        asyncio.run(_exercise())
    finally:
        uv_srv.should_exit = True
        th.join(timeout=5)


def test_remote_mcp_bridge_offline_fallback_and_write_queue(tmp_path: Path) -> None:
    import socket
    import sys
    import threading
    import time
    import uvicorn
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from core.config import MemoryConfig
    from core.maintainer import Maintainer
    from core.store import MemoryStore
    from core.write_gate import WriteGate
    from sync_vps_memory import open_local_queue_store, push_local_sessions

    cfg_local = _write_test_cfg(tmp_path / "local")
    store_local = MemoryStore(MemoryConfig.load(cfg_local))
    WriteGate(store_local).propose(
        kind="decision",
        entity="backup",
        project="OfflineFallback",
        content="云端断网时允许降级读取本地同步备份镜像，同时把新提案写进本地重放队列。",
        source_agent="codex",
        session_id="s-off",
        explicit_user_intent=True,
        confidence=0.92,
    )
    assert Maintainer(store_local).run().promoted_count == 1

    async def _exercise_offline() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-I",
                "-B",
                str(Path(__file__).resolve().parent.parent / "remote_mcp_bridge.py"),
                "--url",
                "http://127.0.0.1:9/unreachable-mcp",
                "--default-agent",
                "antigravity",
                "--timeout",
                "0.3",
                "--fallback-config",
                str(cfg_local),
            ],
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=15) as session:
                await session.initialize()
                rec = await session.call_tool("recall", {"query": "断网 降级 读取本地同步备份"})
                assert not rec.is_error
                assert rec.structured_content["offline_fallback"] is True
                assert any("OfflineFallback" in it["project"] for it in rec.structured_content["items"])

                q_prop = await session.call_tool(
                    "propose_memory",
                    {
                        "kind": "decision",
                        "content": "离线状态下先落盘进 local-ingest 队列等待联网上云。",
                        "project": "OfflineQueue",
                        "explicit_user_intent": True,
                        "confidence": 0.91,
                    },
                )
                assert not q_prop.is_error
                assert q_prop.structured_content["queued_offline"] is True

                q_lesson = await session.call_tool(
                    "record_lesson",
                    {
                        "trigger": "离线时遇到端口冲突",
                        "root_cause": "旧隧道残留占用了 38133 端口",
                        "fix_steps": ["停止旧计划任务后再启动服务"],
                        "error_signatures": ["Address already in use"],
                        "project": "OfflineQueue",
                    },
                )
                assert not q_lesson.is_error
                assert q_lesson.structured_content["queued_offline"] is True

                q_ack = await session.call_tool(
                    "ack_memory",
                    {"record_ids": ["rec_demo_1"], "outcome": "used"},
                )
                assert not q_ack.is_error
                assert q_ack.structured_content["queued_offline"] is True

                tracked = await session.call_tool("recall", {
                    "query": "断网 降级 读取本地同步备份", "project": "OfflineFallback",
                    "task_id": "offline-check", "session_id": "s-off",
                })
                assert tracked.structured_content["outcome_tracking"] == {"status": "read_only", "exposed": 0}
                asserted = await session.call_tool("ack_memory", {
                    "record_ids": [tracked.structured_content["items"][0]["id"]],
                    "project": "OfflineFallback", "task_id": "offline-check", "session_id": "s-off",
                    "outcome": "unused", "evidence_kind": "not_applied",
                })
                assert asserted.is_error
                assert asserted.structured_content["reason"] == "task_feedback_requires_online_exposure"

                bad_hoff = await session.call_tool(
                    "save_handoff",
                    {"project": "OfflineQueue", "content": "离线不允许覆盖交接"},
                )
                assert bad_hoff.is_error

    asyncio.run(_exercise_offline())

    # 联网后启动远端服务端，验证离线的 propose / lesson(含 meta_json) / ack 全量回放上云
    cfg_remote = _write_test_cfg(tmp_path / "remote")
    remote_app = build_http_app(
        cfg_remote,
        tool_mode="full",
        default_agent="unknown-agent",
        trust_proxy=True,
        bearer_token="sync-secret",
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    uv_srv = uvicorn.Server(uvicorn.Config(remote_app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=uv_srv.run, daemon=True)
    th.start()
    try:
        for _ in range(40):
            if uv_srv.started:
                break
            time.sleep(0.1)
        assert uv_srv.started

        sync_res = push_local_sessions(
            MemoryConfig.load(cfg_local),
            {"url": f"http://127.0.0.1:{port}/mcp", "bearer_token": "sync-secret"},
            scan_logs=False,
        )
        assert sync_res["ok"] is True
        assert sync_res["pushed"] == 2
        assert sync_res["acks_pushed"] == 1

        qstore = open_local_queue_store(MemoryConfig.load(cfg_local))
        with qstore.connect_staging() as qc:
            assert qc.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0
            assert qc.execute("SELECT COUNT(*) FROM queued_acks").fetchone()[0] == 0

        rstore = MemoryStore(MemoryConfig.load(cfg_remote))
        with rstore.connect_staging() as rc:
            rows = [dict(r) for r in rc.execute("SELECT kind, meta_json, source_agent FROM proposals").fetchall()]
            assert len(rows) == 2
            lesson_rows = [r for r in rows if r["kind"] == "lesson"]
            assert len(lesson_rows) == 1 and "Address already in use" in lesson_rows[0]["meta_json"]
            assert all(r["source_agent"] == "antigravity" for r in rows)
    finally:
        uv_srv.should_exit = True
        th.join(timeout=5)


def test_auth_guardrail_multitoken_body_limit_ratelimit_and_deadletter(tmp_path: Path) -> None:
    import json
    from core.config import MemoryConfig
    from sync_vps_memory import MAX_QUEUE_RETRIES, _record_queue_outcomes, open_local_queue_store

    cfg = _write_test_cfg(tmp_path)

    # 1) 防裸奔护栏：外部暴露未配 Token 且未传 allow_unauthenticated 时拒绝启动
    with pytest.raises(ValueError, match="Refusing to start external/proxied"):
        build_http_app(cfg, trust_proxy=True)

    # 2) 多 Token 分权：只读 Token vs 全权限 Token + 独立归因
    tokens_file = tmp_path / "tokens.yaml"
    tokens_file.write_text(
        (
            "tokens:\n"
            "  tok_ro:\n"
            "    agent: viewer-agent\n"
            "    tool_mode: read-only\n"
            "  tok_admin:\n"
            "    agent: owner-agent\n"
            "    tool_mode: full\n"
        ),
        encoding="utf-8",
    )
    app = build_http_app(
        cfg,
        tool_mode="public-gated",
        trust_proxy=True,
        tokens_file=tokens_file,
        max_body_bytes=4096,
        rate_limit_rpm=20,
        write_limit_rpm=2,
    )
    base_h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    with TestClient(app) as client:
        ro_list = client.post(
            "/mcp",
            headers={**base_h, "Authorization": "Bearer tok_ro"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert ro_list.status_code == 200
        ro_names = {t["name"] for t in ro_list.json()["result"]["tools"]}
        assert ro_names == {"health", "recall", "person_graph", "search_sources", "profile"}

        adm_list = client.post(
            "/mcp",
            headers={**base_h, "Authorization": "Bearer tok_admin"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert adm_list.status_code == 200
        adm_names = {t["name"] for t in adm_list.json()["result"]["tools"]}
        assert "save_handoff" in adm_names

        # 包体超限拦截 413
        oversized = client.post(
            "/mcp",
            headers={**base_h, "Authorization": "Bearer tok_admin"},
            content=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "recall", "arguments": {"query": "x" * 5000}}}),
        )
        assert oversized.status_code == 413

        # 写限流拦截 429（第3次写入超 write_limit_rpm=2，但同 Token 读仍放行）
        for idx in range(2):
            ok_w = client.post(
                "/mcp",
                headers={**base_h, "Authorization": "Bearer tok_admin"},
                json={
                    "jsonrpc": "2.0",
                    "id": 10 + idx,
                    "method": "tools/call",
                    "params": {
                        "name": "propose_memory",
                        "arguments": {"kind": "preference", "content": f"测试限流写入记录编号 {idx} 内容足够长。", "explicit_user_intent": True},
                    },
                },
            )
            assert ok_w.status_code == 200
            assert ok_w.json()["result"]["structuredContent"]["accepted"] is True

        blocked_w = client.post(
            "/mcp",
            headers={**base_h, "Authorization": "Bearer tok_admin"},
            json={
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "propose_memory",
                    "arguments": {"kind": "preference", "content": "第三次写入触发速率限制验证。", "explicit_user_intent": True},
                },
            },
        )
        assert blocked_w.status_code == 429

        still_ok_r = client.post(
            "/mcp",
            headers={**base_h, "Authorization": "Bearer tok_admin"},
            json={"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "health", "arguments": {}}},
        )
        assert still_ok_r.status_code == 200
        assert still_ok_r.json()["result"]["structuredContent"]["default_agent"] == "owner-agent"

    # 3) 毒丸死信隔离：失败达到 MAX_QUEUE_RETRIES 后移入 dead_letters 并释放队列
    q_cfg = MemoryConfig.load(cfg)
    qstore = open_local_queue_store(q_cfg)
    with qstore.connect_staging() as qc:
        qc.execute(
            """
            INSERT INTO proposals
            (id, content_hash, kind, entity, content, tokens, evidence_quote, source_agent,
             session_id, confidence, route_tier, mention_count, distinct_agents, created_at, expires_at, project, slot_key, meta_json, retry_count, last_error)
            VALUES ('prop_poison', 'h1', 'decision', '', 'bad payload', 'bad', '', 'codex', 's1', 0.8, 'T2_STAGING', 1, '["codex"]', '2026-12-13T00:00:00Z', NULL, '', '', '', 0, '')
            """
        )
        qc.commit()
    for _ in range(MAX_QUEUE_RETRIES):
        _record_queue_outcomes(
            qstore,
            {
                "pushed_prop_ids": [],
                "failed_props": [("prop_poison", "HTTP 400 validation error")],
                "pushed_ack_ids": [],
                "failed_acks": [],
                "transient_error": None,
            },
        )
    with qstore.connect_staging() as qc:
        assert qc.execute("SELECT COUNT(*) FROM proposals WHERE id = 'prop_poison'").fetchone()[0] == 0
        dl = qc.execute("SELECT retry_count, last_error FROM dead_letters WHERE id = 'prop_poison'").fetchone()
        assert dl is not None and dl["retry_count"] == MAX_QUEUE_RETRIES


def test_sse_receive_passthrough_401_ratelimit_and_limiter_pruning(tmp_path: Path) -> None:
    import collections
    import time
    from memory_mcp_v2 import _PublicMCPASGIWrapper, _SlidingRateLimiter

    # 1) _SlidingRateLimiter 过期 key 清理与上限封顶
    limiter = _SlidingRateLimiter(max_requests=5, window_seconds=1.0, max_keys=64)
    old_ts = time.monotonic() - 10.0
    for i in range(80):
        limiter._hits[f"ip:stale-{i}"] = collections.deque([old_ts])
    assert limiter.allow("ip:fresh") is True
    assert "ip:stale-0" not in limiter._hits
    assert "ip:fresh" in limiter._hits

    for i in range(200):
        limiter.allow(f"ip:burst-{i}")
    assert len(limiter._hits) <= limiter.max_keys * 2 + 1

    # 2) SSE GET 与 POST _replay_receive 不伪造 http.disconnect
    seen: list[tuple[str, bool, dict[str, Any]]] = []

    async def _fake_sub_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        method = scope["method"]
        if method == "GET":
            msg = await receive()
            seen.append((method, receive is orig_get_receive, msg))
        else:
            first = await receive()
            second = await receive()
            seen.append((method, first == {"type": "http.request", "body": b'{"ok":true}', "more_body": False}, second))

    wrapper = _PublicMCPASGIWrapper(
        {"public-gated": _fake_sub_app},
        default_mode="public-gated",
        token_policies={"secret-1": {"agent": "muse", "tool_mode": "public-gated"}},
        rate_limit_rpm=3,
        trust_proxy=True,
    )

    async def _sent(_: dict[str, Any]) -> None:
        return None

    async def orig_get_receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    post_calls = 0

    async def orig_post_receive() -> dict[str, Any]:
        nonlocal post_calls
        post_calls += 1
        if post_calls == 1:
            return {"type": "http.request", "body": b'{"ok":true}', "more_body": False}
        return {"type": "custom.keepalive"}

    asyncio.run(
        wrapper(
            {
                "type": "http",
                "method": "GET",
                "path": "/mcp",
                "headers": [
                    (b"accept", b"text/event-stream"),
                    (b"authorization", b"Bearer secret-1"),
                ],
                "client": ("10.0.0.1", 1234),
            },
            orig_get_receive,
            _sent,
        )
    )
    asyncio.run(
        wrapper(
            {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"authorization", b"Bearer secret-1"),
                ],
                "client": ("10.0.0.1", 1234),
            },
            orig_post_receive,
            _sent,
        )
    )
    assert seen[0][0] == "GET" and seen[0][1] is True
    assert seen[1][0] == "POST" and seen[1][1] is True and seen[1][2] == {"type": "custom.keepalive"}

    # 3) 401 暴力枚举触发 429 限流
    cfg = _write_test_cfg(tmp_path)
    app = build_http_app(
        cfg,
        tool_mode="public-gated",
        trust_proxy=True,
        bearer_token="real-secret",
        rate_limit_rpm=3,
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Forwarded-For": "203.0.113.9",
    }
    with TestClient(app) as client:
        statuses = [
            client.post(
                "/mcp",
                headers={**headers, "Authorization": f"Bearer wrong-{i}"},
                json={"jsonrpc": "2.0", "id": i, "method": "tools/list", "params": {}},
            ).status_code
            for i in range(4)
        ]
        assert statuses == [401, 401, 401, 429]


def test_push_hook_traces_incremental_and_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import shlex
    import subprocess
    import sys
    from core.config import MemoryConfig
    from sync_vps_memory import push_hook_traces

    cfg_local = _write_test_cfg(tmp_path / "local")
    cfg = MemoryConfig.load(cfg_local)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    trace_fp = cfg.data_dir / "hook_traces.jsonl"
    remote_dir = tmp_path / "remote_base"
    remote_dir.mkdir(parents=True, exist_ok=True)

    trace_fp.write_text(
        json.dumps({"trace_id": "tr_1", "prompt": "p1", "items": []}) + "\n"
        + json.dumps({"trace_id": "tr_2", "prompt": "p2", "items": []}) + "\n",
        encoding="utf-8",
    )

    real_run = subprocess.run

    def _fake_ssh_run(cmd, input=b"", **kwargs):
        # Extract the remote python3 -c <py> <remote_base> payload from the ssh argv tail
        remote_cmdline = shlex.split(cmd[-1])
        assert remote_cmdline[0] == "python3" and remote_cmdline[1] == "-c"
        local_cmd = [sys.executable, "-c", remote_cmdline[2], remote_cmdline[3]]
        return real_run(local_cmd, input=input, capture_output=True, check=False)

    monkeypatch.setattr(subprocess, "run", _fake_ssh_run)
    target = {"ssh_host": "dummy@host", "ssh_key": "dummy.key", "remote_base": remote_dir.as_posix()}

    res1 = push_hook_traces(cfg, target)
    assert res1["ok"] is True and res1["skipped"] is False and res1["appended"] == 2
    res2 = push_hook_traces(cfg, target)
    assert res2["ok"] is True and res2["skipped"] is True and res2["appended"] == 0

    # Append one duplicate trace_id and one new trace_id
    with trace_fp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"trace_id": "tr_2", "prompt": "dup", "items": []}) + "\n")
        fh.write(json.dumps({"trace_id": "tr_3", "prompt": "p3", "items": []}) + "\n")
    res3 = push_hook_traces(cfg, target)
    assert res3["ok"] is True and res3["appended"] == 1
    remote_lines = (remote_dir / "data" / "hook_traces.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(remote_lines) == 3


def test_llm_client_key_resolver_think_parse_and_judge_auth_shortcircuit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import os
    import urllib.error
    import urllib.request
    from core.config import MemoryConfig
    from core.judge import MemoryJudge, record_injection_trace
    from core.llm_client import KeyResolver, OpenAICompatClient, extract_json_array
    from core.store import MemoryStore

    # 1) KeyResolver supports .env and raw single-line hot-reload on mtime/size change
    env_file = tmp_path / "ds.env"
    env_file.write_text("OTHER=1\nDEEPSEEK_API_KEY='sk-first-key'\n", encoding="utf-8")
    resolver = KeyResolver("DEEPSEEK_API_KEY", env_file)
    assert resolver.resolve() == ("sk-first-key", "file")

    env_file.write_text("DEEPSEEK_API_KEY=sk-rotated-key-2\n", encoding="utf-8")
    st = env_file.stat()
    os.utime(env_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert resolver.resolve() == ("sk-rotated-key-2", "file")

    raw_file = tmp_path / "raw.key"
    raw_file.write_text("sk-raw-only\n", encoding="utf-8")
    assert KeyResolver("DEEPSEEK_API_KEY", raw_file).resolve() == ("sk-raw-only", "file")

    # 2) extract_json_array strips <think> and markdown code fences
    raw_llm = "<think>reasoning here [not json]</think>\n```json\n[{\"record_id\": \"r1\", \"verdict\": \"HELPFUL\"}]\n```"
    assert extract_json_array(raw_llm) == [{"record_id": "r1", "verdict": "HELPFUL"}]

    # 3) Loopback proxy bypass + fallback failover + 401 short-circuit in MemoryJudge
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    calls: list[str] = []

    class _Resp:
        def __init__(self, body: bytes) -> None:
            self._body = body
        def __enter__(self) -> _Resp:
            return self
        def __exit__(self, *_: Any) -> None:
            return None
        def read(self) -> bytes:
            return self._body

    def _fake_open(req, timeout=10):
        calls.append(req.full_url)
        if "3430" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key"))
        return _Resp(b'{"choices":[{"message":{"content":"[\\"fb_kw\\"]"}}]}')

    monkeypatch.setattr(urllib.request, "urlopen", _fake_open)
    client = OpenAICompatClient(
        enabled=True,
        base_url="http://127.0.0.1:3430/v1",
        api_key_file=env_file,
        model="auto/deepseek-v4.1-flash",
        fallback={"base_url": "https://api.deepseek.com/v1", "api_key_env": "FB_KEY"},
    )
    monkeypatch.setenv("FB_KEY", "sk-fb-valid")
    # Note: loopback builds an opener without ProxyHandler, so patch build_opener too
    class _Opener:
        def open(self, req, timeout=10):
            return _fake_open(req, timeout=timeout)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: _Opener())

    assert client.chat_json_array([{"role": "user", "content": "hi"}]) == ["fb_kw"]
    assert len(calls) == 2 and client.status()["ok_calls"] == 1

    # Judge without fallback short-circuits on first 401 instead of hitting all traces
    calls.clear()
    cfg = _write_test_cfg(tmp_path / "judge_cfg")
    store = MemoryStore(MemoryConfig.load(cfg))
    for i in range(3):
        record_injection_trace(
            store,
            client="claude",
            session_id=f"s-{i}",
            prompt=f"query {i}",
            items=[{"id": f"rec_{i}", "kind": "decision", "content": f"fact {i}"}],
        )
    judge = MemoryJudge(store, enabled=True, base_url="http://127.0.0.1:3430/v1", api_key_file=env_file, fallback={})
    ev = judge.evaluate_pending(limit=10)
    assert ev["ok"] is False and "auth_error" in ev and len(calls) == 1


def test_inbound_hashed_tokens_hot_reload_xrealip_and_bridge_refresh(tmp_path: Path) -> None:
    import hashlib
    import json
    import os
    import socket
    import sys
    import threading
    import time
    import uvicorn
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from memory_mcp_v2 import _TokenPolicyStore

    cfg = _write_test_cfg(tmp_path)
    tok_file = tmp_path / "tokens.yaml"
    h_ag = hashlib.sha256(b"tok-ag-1").hexdigest()
    h_exp = hashlib.sha256(b"tok-expired").hexdigest()
    tok_file.write_text(
        (
            "tokens:\n"
            "  ag_key:\n"
            f"    token_sha256: {h_ag}\n"
            "    agent: antigravity\n"
            "    tool_mode: full\n"
            "    rate_limit_rpm: 20\n"
            "  exp_key:\n"
            f"    token_sha256: {h_exp}\n"
            "    agent: old\n"
            "    tool_mode: read-only\n"
            "    expires_at: '2020-01-01T00:00:00Z'\n"
        ),
        encoding="utf-8",
    )

    pstore = _TokenPolicyStore(tokens_file=tok_file, reload_interval_sec=0.0)
    assert pstore.authenticate({b"authorization": b"Bearer tok-ag-1"})[1]["agent"] == "antigravity"
    assert pstore.authenticate({b"x-api-key": b"tok-ag-1"})[1]["agent"] == "antigravity"
    assert pstore.authenticate({b"authorization": b"Bearer tok-expired"}) == (None, None)

    # Malformed YAML retains previous valid policies
    tok_file.write_text("::: [broken yaml", encoding="utf-8")
    st = tok_file.stat()
    os.utime(tok_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert pstore.authenticate({b"authorization": b"Bearer tok-ag-1"})[1]["agent"] == "antigravity"

    # Update tokens.yaml with rotated key and disabled old key
    h_ag2 = hashlib.sha256(b"tok-ag-2").hexdigest()
    tok_file.write_text(
        (
            "tokens:\n"
            "  ag_old:\n"
            f"    token_sha256: {h_ag}\n"
            "    agent: antigravity\n"
            "    tool_mode: full\n"
            "    disabled: true\n"
            "  ag_new:\n"
            f"    token_sha256: {h_ag2}\n"
            "    agent: antigravity\n"
            "    tool_mode: full\n"
        ),
        encoding="utf-8",
    )
    st = tok_file.stat()
    os.utime(tok_file, ns=(st.st_atime_ns, st.st_mtime_ns + 4_000_000_000))
    assert pstore.authenticate({b"authorization": b"Bearer tok-ag-1"}) == (None, None)
    assert pstore.authenticate({b"authorization": b"Bearer tok-ag-2"})[1]["agent"] == "antigravity"

    # X-Real-IP and rightmost X-Forwarded-For defeat spoofed left hop
    app = build_http_app(cfg, tool_mode="full", trust_proxy=True, tokens_file=tok_file, rate_limit_rpm=2)
    assert app._client_key({"client": ("10.0.0.1", 1)}, {b"x-real-ip": b"198.51.100.2", b"x-forwarded-for": b"1.2.3.4, 198.51.100.2"}, None) == "ip:198.51.100.2"
    assert app._client_key({"client": ("10.0.0.1", 1)}, {b"x-forwarded-for": b"1.2.3.4, 198.51.100.9"}, None) == "ip:198.51.100.9"

    # Bridge auto-refreshes token from config_json on 401 without restarting bridge
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    tok_file.write_text(
        (
            "tokens:\n"
            "  bridge_tok:\n"
            f"    token_sha256: {h_ag}\n"
            "    agent: antigravity\n"
            "    tool_mode: full\n"
        ),
        encoding="utf-8",
    )
    srv_app = build_http_app(cfg, tool_mode="full", trust_proxy=True, tokens_file=tok_file)
    uv_srv = uvicorn.Server(uvicorn.Config(srv_app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=uv_srv.run, daemon=True)
    th.start()
    try:
        for _ in range(40):
            if uv_srv.started:
                break
            time.sleep(0.1)
        assert uv_srv.started

        bridge_cfg = tmp_path / "bridge.json"
        bridge_cfg.write_text(json.dumps({"url": f"http://127.0.0.1:{port}/mcp", "bearer_token": "tok-ag-1"}), encoding="utf-8")

        async def _exercise() -> None:
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-I", "-B",
                    str(Path(__file__).resolve().parent.parent / "remote_mcp_bridge.py"),
                    "--config-json", str(bridge_cfg),
                    "--default-agent", "antigravity",
                ],
            )
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer, read_timeout_seconds=15) as session:
                    await session.initialize()
                    h1 = await session.call_tool("health", {})
                    assert not h1.is_error and h1.structured_content["default_agent"] == "antigravity"

                    # Rotate server + local bridge_cfg while bridge process stays alive
                    tok_file.write_text(
                        f"tokens:\n  bridge_tok:\n    token_sha256: {h_ag2}\n    agent: antigravity\n    tool_mode: full\n",
                        encoding="utf-8",
                    )
                    st2 = tok_file.stat()
                    os.utime(tok_file, ns=(st2.st_atime_ns, st2.st_mtime_ns + 6_000_000_000))
                    bridge_cfg.write_text(json.dumps({"url": f"http://127.0.0.1:{port}/mcp", "bearer_token": "tok-ag-2"}), encoding="utf-8")
                    srv_app.policy_store._last_check = 0.0

                    h2 = await session.call_tool("health", {})
                    assert not h2.is_error and h2.structured_content["default_agent"] == "antigravity"

        asyncio.run(_exercise())
    finally:
        uv_srv.should_exit = True
        th.join(timeout=5)






