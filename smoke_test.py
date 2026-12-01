"""Exercise the MCP transport without model calls or production memory writes."""

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from memory_mcp import add_engine_path


@asynccontextmanager
async def connect(engine: Path, config: Path, *, allow_write: bool = False):
    server = Path(__file__).with_name("memory_mcp.py")
    args = ["-I", "-B", str(server), "--engine", str(engine), "--config", str(config)]
    if allow_write:
        args.append("--allow-handoff-write")
    params = StdioServerParameters(command=sys.executable, args=args)
    async with stdio_client(params) as (requests, responses):
        async with ClientSession(requests, responses, read_timeout_seconds=30) as client:
            await client.initialize()
            yield client


async def call(client: ClientSession, name: str, **args) -> dict:
    result = await client.call_tool(name, args)
    if result.is_error or result.structured_content is None:
        raise AssertionError(f"{name} failed: {result.content}")
    return result.structured_content


async def smoke(engine: Path, live_config: Path | None) -> None:
    add_engine_path(engine)
    from memory_hub import MemoryHub

    with TemporaryDirectory() as directory:
        root = Path(directory)
        config = root / "config.json"
        vault = root / "vault"
        inbox = vault / "diary"
        inbox.mkdir(parents=True)
        config.write_text(json.dumps({
            "vault": str(vault),
            "hermes_home": str(root),
            "inputs": [{"kind": "diary", "path": "diary", "project": "测试项目"}],
        }), encoding="utf-8")
        async with connect(engine, config) as client:
            assert (await call(client, "health"))["index_readable"] is False
        assert not (root / "memory.sqlite").exists()

        source = inbox / "2026-11-15.md"
        statement = "匿名测试人物今天验证了跨客户端记忆。"
        source.write_text(statement, encoding="utf-8")
        hub = MemoryHub(config)
        hub.scan()

        def extract(batch):
            return {
                "entities": [{"key": "p", "name": "匿名测试人物", "type": "person"}],
                "records": [{
                    "kind": "event", "title": statement, "statement": statement,
                    "claim_type": "reported", "entities": ["p"], "occurred_at": None,
                    "evidence": [{"unit_id": batch["units"][0]["id"], "quote": statement}],
                }],
            }

        analysis = hub.analyze(1, extract)
        assert analysis["completed_batches"] == 1 and not analysis["errors"], analysis
        hub.handoff("测试项目", "已经完成隔离资料导入。")
        db_before = hub.database.read_bytes()

        async with connect(engine, config) as client:
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {"health", "recall", "search_sources", "person_graph"}
            assert all(tool.annotations and tool.annotations.read_only_hint for tool in tools)
            assert (await call(client, "health")) == {
                "index_readable": True, "schema_version": 1, "vault_present": True
            }
            result = await call(client, "recall", project="测试项目")
            assert result["handoff"]["content"] == "已经完成隔离资料导入。"
            assert result["categories"]["event"][0]["statement"] == statement
            assert result["meta"]["model_calls"] == 0 and not result["meta"]["mem0_called"]
            assert (await client.call_tool("recall", {})).is_error
            query = {"text": "跨客户端记忆", "search_mode": "literal",
                     "since": "2026-11-14", "until": "2026-11-16"}
            assert (await call(client, "search_sources", **query))["references"]
            graph = await call(client, "person_graph", person="匿名测试人物")
            assert len(graph["seeds"]) == 1 and graph["records"]

        # A fresh server must see the same handoff and reject stale evidence.
        source.write_text("来源已修改且尚未重新登记。", encoding="utf-8")
        async with connect(engine, config) as client:
            recalled = await call(client, "recall", project="测试项目")
            assert recalled["handoff"] == result["handoff"] and not recalled["categories"]["event"]
            stale = await call(client, "search_sources", **query)
            assert not stale["references"] and stale["meta"]["omitted_changed_sources"] == 1
        assert hub.database.read_bytes() == db_before
        async with connect(engine, config, allow_write=True) as writer:
            version = result["handoff"]["updated_at"]
            stale = await call(writer, "save_handoff", project="测试项目", content="过期草案。",
                               expected_updated_at="absent")
            assert stale["status"] == "conflict" and stale["updated_at"] == version
            saved = await call(writer, "save_handoff", project="测试项目", content="客户端 A 保存的交接。",
                               expected_updated_at=version)
            assert saved["project"] == "测试项目" and saved["archived_updated_at"] == version
            created = await call(writer, "save_handoff", project="新项目", content="初次交接。")
            assert created["status"] == "updated" and created["archived_updated_at"] is None
        async with connect(engine, config) as reader:
            result = await call(reader, "recall", project="测试项目")
            assert result["handoff"]["content"] == "客户端 A 保存的交接。"
            tools = {tool.name for tool in (await reader.list_tools()).tools}
            assert "save_handoff" not in tools
    print("PASS: STDIO discovery, scoped recall, source search, graph, restart, and stale-source exclusion")
    print("PASS: opted-in handoff write visible to a new read-only MCP session")

    if live_config:
        async with connect(engine, live_config) as client:
            status = await call(client, "health")
            assert status["index_readable"] and status["vault_present"], status
        print(f"PASS: live index and Vault available (schema {status['schema_version']})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--live-config", type=Path)
    args = parser.parse_args()
    asyncio.run(smoke(args.engine.resolve(), args.live_config.resolve() if args.live_config else None))
