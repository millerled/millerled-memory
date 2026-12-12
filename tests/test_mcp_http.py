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
