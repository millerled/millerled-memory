from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .llm_client import OpenAICompatClient

RewriteFn = Callable[[str, list[str]], list[str]]

_SYSTEM_PROMPT = (
    "你是个人记忆检索的查询改写助手。将用户的模糊问题改写为 2 到 3 条互补的简短检索关键词短语，"
    "用于召回历史笔记与对话（可包含中英技术同义词或拆分多跳子问题，不要编造事实）。"
    "仅输出 JSON 字符串数组，例如：[\"PostgreSQL 数据库选型\", \"订单服务 持久化\"]。"
)


class QueryRewriter:
    """
    DeepSearch 式按需查询改写器（仅在首轮检索命中不足时触发）。
    - 兼容 DeepSeek / OpenAI `/v1/chat/completions` 协议，支持密钥文件热加载与本地免代理直连；
    - 严格受 timeout_sec（默认 2.5s）约束，超时或异常一律静默返回空列表，绝不阻塞 MCP。
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        base_url: str = "https://api.deepseek.com/v1",
        api_key_env: str = "DEEPSEEK_API_KEY",
        api_key_file: str | Path | None = None,
        fallback: dict[str, Any] | None = None,
        model: str = "deepseek-chat",
        timeout_sec: float = 2.5,
        max_rewrites: int = 3,
        rewrite_fn: RewriteFn | None = None,
    ):
        self.enabled = bool(enabled)
        self.base_url = base_url.rstrip("/")
        self.api_key_env = api_key_env
        self.model = model
        self.timeout_sec = max(0.3, float(timeout_sec))
        self.max_rewrites = max(1, min(int(max_rewrites), 4))
        self._rewrite_fn = rewrite_fn
        self.client = OpenAICompatClient(
            enabled=self.enabled,
            base_url=self.base_url,
            api_key_env=self.api_key_env,
            api_key_file=api_key_file,
            fallback=fallback,
            model=self.model,
            timeout_sec=self.timeout_sec,
            max_retries=0,
        )

    @property
    def available(self) -> bool:
        if not self.enabled:
            return False
        if self._rewrite_fn is not None:
            return True
        return self.client.available

    def status(self) -> dict[str, Any]:
        if self._rewrite_fn is not None:
            return {"enabled": self.enabled, "available": self.enabled, "mocked": True}
        return self.client.status()

    def rewrite(self, query: str, *, known_entities: list[str] | None = None) -> list[str]:
        if not self.available or not query.strip():
            return []
        entities = [e.strip() for e in (known_entities or []) if e and e.strip()][:25]
        try:
            if self._rewrite_fn is not None:
                raw_list = self._rewrite_fn(query, entities)
            else:
                raw_list = self._call_llm(query, entities)
        except Exception:
            return []

        cleaned: list[str] = []
        q_norm = query.strip().lower()
        for item in raw_list or []:
            s = str(item).strip()
            if s and s.lower() != q_norm and s not in cleaned:
                cleaned.append(s)
            if len(cleaned) >= self.max_rewrites:
                break
        return cleaned

    def _call_llm(self, query: str, entities: list[str]) -> list[str]:
        ent_hint = f"\n已知实体/项目参考：{', '.join(entities)}" if entities else ""
        parsed = self.client.chat_json_array(
            [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": f"原始查询：{query}{ent_hint}"},
            ],
            temperature=0.2,
            max_tokens=160,
        )
        return [str(x) for x in parsed]
