"""Shared OpenAI-compatible HTTP client with hot-reloaded key files, loopback proxy bypass, and health status."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_THINK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
_AUTH_HTTP_CODES = frozenset({401, 403})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class LLMAuthError(RuntimeError):
    """Raised when an OpenAI-compatible LLM endpoint rejects credentials (HTTP 401/403)."""


class KeyResolver:
    """Resolve API keys from an mtime-cached file (.env or raw single-line) with env var fallback."""

    def __init__(self, api_key_env: str = "DEEPSEEK_API_KEY", api_key_file: str | Path | None = None) -> None:
        self.api_key_env = (api_key_env or "DEEPSEEK_API_KEY").strip() or "DEEPSEEK_API_KEY"
        self.api_key_file: Path | None = Path(api_key_file).expanduser() if api_key_file else None
        self._cached_sig: tuple[int, int] | None = None
        self._cached_secret: str = ""

    def _parse_file_secret(self, raw_text: str) -> str:
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if not lines:
            return ""
        # Check for KEY=VALUE lines matching api_key_env first (e.g. .env file)
        for ln in lines:
            if "=" in ln:
                k, v = ln.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                if k == self.api_key_env:
                    val = v.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                        val = val[1:-1].strip()
                    return val
        # Otherwise treat a single non-assignment line as a raw secret
        if len(lines) == 1 and "=" not in lines[0]:
            val = lines[0]
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1].strip()
            return val
        return ""

    def resolve(self) -> tuple[str, str]:
        """Return (secret, source) where source is 'file', 'env', or 'none'."""
        if self.api_key_file is not None:
            try:
                st = self.api_key_file.stat()
                sig = (st.st_mtime_ns, st.st_size)
                if sig != self._cached_sig:
                    self._cached_secret = self._parse_file_secret(self.api_key_file.read_text(encoding="utf-8"))
                    self._cached_sig = sig
                if self._cached_secret:
                    return self._cached_secret, "file"
            except OSError:
                self._cached_sig = None
                self._cached_secret = ""

        env_val = os.environ.get(self.api_key_env, "").strip()
        if env_val:
            return env_val, "env"
        return "", "none"


def extract_json_array(text: str) -> list[Any]:
    """Robustly parse a JSON array from LLM output (stripping <think> blocks, fences, or prose)."""
    cleaned = _THINK_RE.sub("", text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        pass
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _urlopen(req: urllib.request.Request, timeout: float) -> Any:
    host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


class OpenAICompatClient:
    """Resilient OpenAI-compatible /chat/completions client with hot-reloaded keys and status telemetry."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        base_url: str = "https://api.deepseek.com/v1",
        api_key_env: str = "DEEPSEEK_API_KEY",
        model: str = "deepseek-chat",
        timeout_sec: float = 15.0,
        api_key_file: str | Path | None = None,
        fallback: dict[str, Any] | None = None,
        max_retries: int = 0,
    ) -> None:
        self.enabled = bool(enabled)
        self.base_url = (base_url or "https://api.deepseek.com/v1").rstrip("/")
        self.model = model or "deepseek-chat"
        self.timeout_sec = max(0.3, float(timeout_sec))
        self.max_retries = max(0, int(max_retries))
        self.resolver = KeyResolver(api_key_env=api_key_env, api_key_file=api_key_file)

        fb = fallback if isinstance(fallback, dict) and fallback.get("base_url") else None
        self.fallback_base_url: str = str(fb["base_url"]).rstrip("/") if fb else ""
        self.fallback_model: str = str(fb.get("model") or self.model) if fb else ""
        self.fallback_resolver: KeyResolver | None = (
            KeyResolver(
                api_key_env=str(fb.get("api_key_env") or api_key_env),
                api_key_file=fb.get("api_key_file") or None,
            )
            if fb
            else None
        )

        self.ok_calls: int = 0
        self.error_calls: int = 0
        self.auth_failed: bool = False
        self.last_error: str | None = None
        self.last_error_at: str | None = None

    @property
    def available(self) -> bool:
        if not self.enabled:
            return False
        primary_key, _ = self.resolver.resolve()
        if primary_key:
            return True
        if self.fallback_resolver is not None:
            fb_key, _ = self.fallback_resolver.resolve()
            return bool(fb_key)
        return False

    def status(self) -> dict[str, Any]:
        _, key_source = self.resolver.resolve()
        has_fb = False
        if self.fallback_resolver is not None:
            fb_key, _ = self.fallback_resolver.resolve()
            has_fb = bool(fb_key and self.fallback_base_url)
        return {
            "enabled": self.enabled,
            "available": self.available,
            "key_source": key_source,
            "base_url": self.base_url,
            "model": self.model,
            "has_fallback": has_fb,
            "ok_calls": self.ok_calls,
            "error_calls": self.error_calls,
            "auth_failed": self.auth_failed,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
        }

    def _post_chat(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> list[Any]:
        payload = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        req = urllib.request.Request(
            url=f"{base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with _urlopen(req, timeout=self.timeout_sec) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        content = str(raw["choices"][0]["message"]["content"] or "").strip()
        return extract_json_array(content)

    @staticmethod
    def _classify_error(exc: Exception) -> tuple[str, bool, bool]:
        """Return (sanitized_label, is_auth, is_transient)."""
        if isinstance(exc, urllib.error.HTTPError):
            code = int(exc.code)
            return f"HTTP {code}", code in _AUTH_HTTP_CODES, code in _TRANSIENT_HTTP_CODES
        if isinstance(exc, (urllib.error.URLError, TimeoutError)):
            return f"{type(exc).__name__}", False, True
        return f"{type(exc).__name__}", False, False

    def _record_failure(self, label: str, *, is_auth: bool) -> None:
        self.error_calls += 1
        self.auth_failed = is_auth
        self.last_error = label
        self.last_error_at = datetime.now(timezone.utc).isoformat()
        print(f"[millerled-memory llm_client] {label} ({self.base_url} model={self.model})", file=sys.stderr)

    def chat_json_array(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.1,
        max_tokens: int = 300,
    ) -> list[Any]:
        primary_key, _ = self.resolver.resolve()
        last_exc: Exception | None = None
        last_label = "no_api_key"
        last_auth = False

        if primary_key:
            for attempt in range(self.max_retries + 1):
                try:
                    out = self._post_chat(
                        base_url=self.base_url,
                        model=self.model,
                        api_key=primary_key,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                    self.ok_calls += 1
                    self.auth_failed = False
                    self.last_error = None
                    return out
                except Exception as exc:
                    last_exc = exc
                    last_label, last_auth, is_transient = self._classify_error(exc)
                    if last_auth or not is_transient or attempt >= self.max_retries:
                        break
                    time.sleep(0.3 * (attempt + 1))

        if self.fallback_resolver is not None and self.fallback_base_url:
            fb_key, _ = self.fallback_resolver.resolve()
            if fb_key:
                try:
                    out = self._post_chat(
                        base_url=self.fallback_base_url,
                        model=self.fallback_model,
                        api_key=fb_key,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                    self.ok_calls += 1
                    self.auth_failed = False
                    self.last_error = None
                    return out
                except Exception as exc:
                    last_exc = exc
                    last_label, last_auth, _ = self._classify_error(exc)

        self._record_failure(last_label, is_auth=last_auth)
        if last_auth:
            raise LLMAuthError(f"LLM authentication failed ({last_label})") from last_exc
        if last_exc is not None:
            raise last_exc
        return []
