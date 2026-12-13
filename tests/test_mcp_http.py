from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from starlette.testclient import TestClient

from memory_mcp_v2 import build_http_app, create_server_v2


def _write_test_cfg(tmp_path: Path) -> Path:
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
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }

    with TestClient(app) as client:
        assert client.head("/healthz").status_code == 200
        assert client.get("/healthz").json()["tool_mode"] == "public-gated"
        assert client.head("/mcp").status_code == 200
        plain_get = client.get("/mcp")
        assert plain_get.status_code == 200
        assert plain_get.json()["status"] == "ok"
        assert plain_get.json()["service"] == "miller memory.mcp"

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


def test_remote_mcp_bridge_offline_fallback_readonly(tmp_path: Path) -> None:
    import sys
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from core.config import MemoryConfig
    from core.maintainer import Maintainer
    from core.store import MemoryStore
    from core.write_gate import WriteGate

    cfg = _write_test_cfg(tmp_path)
    store = MemoryStore(MemoryConfig.load(cfg))
    WriteGate(store).propose(
        kind="decision",
        entity="backup",
        project="OfflineFallback",
        content="云端断网时允许降级读取本地同步备份镜像，同时禁止写入防止分叉。",
        source_agent="codex",
        session_id="s-off",
        explicit_user_intent=True,
        confidence=0.92,
    )
    assert Maintainer(store).run().promoted_count == 1

    async def _exercise() -> None:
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
                "0.5",
                "--fallback-config",
                str(cfg),
            ],
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=15) as session:
                await session.initialize()
                rec = await session.call_tool("recall", {"query": "断网 降级 读取本地同步备份"})
                assert not rec.is_error
                assert rec.structured_content["offline_fallback"] is True
                assert any("OfflineFallback" in it["project"] for it in rec.structured_content["items"])

                bad_write = await session.call_tool(
                    "propose_memory",
                    {"kind": "decision", "content": "离线时不允许写入本地以防分叉"},
                )
                assert bad_write.is_error

    asyncio.run(_exercise())


