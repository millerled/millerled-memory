"""HTTP transport shared by the stdio bridge and queue worker."""
from __future__ import annotations

import json
from typing import Any, Callable

import httpx


class RemoteMCPClient:
    """Minimal stateless StreamableHTTP JSON-RPC client for miller memory.mcp."""

    def __init__(
        self,
        url: str,
        *,
        bearer_token: str | None = None,
        timeout: float = 20.0,
        token_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self.url = url
        self.bearer_token = bearer_token
        self.timeout = timeout
        self.token_provider = token_provider
        self._req_id = 0
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> RemoteMCPClient:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        }
        self._client = httpx.AsyncClient(headers=headers, timeout=self.timeout, trust_env=False)
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _auth_headers(self) -> dict[str, str]:
        if self.bearer_token:
            return {"Authorization": f"Bearer {self.bearer_token}"}
        return {}

    async def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._client is None:
            raise RuntimeError("RemoteMCPClient is not open")
        self._req_id += 1
        payload = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params or {}}
        resp = await self._client.post(self.url, json=payload, headers=self._auth_headers())
        if resp.status_code == 401 and self.token_provider is not None:
            try:
                new_tok = (self.token_provider() or "").strip() or None
            except Exception:
                new_tok = None
            if new_tok and new_tok != self.bearer_token:
                self.bearer_token = new_tok
                resp = await self._client.post(self.url, json=payload, headers=self._auth_headers())
        resp.raise_for_status()
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            raw_line = next(
                (ln[6:] for ln in resp.text.splitlines() if ln.startswith("data: ")),
                "",
            )
            data = json.loads(raw_line)
        else:
            data = resp.json()
        if "error" in data:
            err = data["error"]
            raise RuntimeError(f"Remote MCP error {err.get('code')}: {err.get('message')}")
        return data.get("result") or {}
