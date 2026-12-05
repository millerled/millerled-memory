from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Callable

RewriteFn = Callable[[str, list[str]], list[str]]

_SYSTEM_PROMPT = (
    "你是个人记忆检索的查询改写助手。将用户的模糊问题改写为 2 到 3 条互补的简短检索关键词短语，"
    "用于召回历史笔记与对话（可包含中英技术同义词或拆分多跳子问题，不要编造事实）。"
    "仅输出 JSON 字符串数组，例如：[\"PostgreSQL 数据库选型\", \"订单服务 持久化\"]。"
)


class QueryRewriter:
    """
    DeepSearch 式按需查询改写器（仅在首轮检索命中不足时触发）。
    - 兼容 DeepSeek / OpenAI `/v1/chat/completions` 协议，纯标准库零额外依赖；
    - 严格受 timeout_sec（默认 2.5s）约束，超时或异常一律静默返回空列表，绝不阻塞 MCP。
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        base_url: str = "https://api.deepseek.com/v1",
        api_key_env: str = "DEEPSEEK_API_KEY",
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

    @property
    def available(self) -> bool:
        if not self.enabled:
            return False
        if self._rewrite_fn is not None:
            return True
        return bool(os.environ.get(self.api_key_env, "").strip())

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
        api_key = os.environ.get(self.api_key_env, "").strip()
        if not api_key:
            return []
        ent_hint = f"\n已知实体/项目参考：{', '.join(entities)}" if entities else ""
        payload = {
            "model": self.model,
            "temperature": 0.2,
            "max_tokens": 160,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": f"原始查询：{query}{ent_hint}"},
            ],
        }
        req = urllib.request.Request(
            url=f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"].strip()
        # 兼容模型偶发输出 ```json ... ``` 包裹
        if content.startswith("```"):
            content = content.strip("`").lstrip("json").strip()
        parsed = json.loads(content)
        return parsed if isinstance(parsed, list) else []
