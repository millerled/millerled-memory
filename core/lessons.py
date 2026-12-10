"""Procedural pitfall memory (kind='lesson') schema, error-signal detector, and formatter."""

from __future__ import annotations

import json
import re
from typing import Any

# 检测报错/异常/排障类查询的特征词（中英双语）
_ERROR_QUERY_RE = re.compile(
    r"(?:"
    r"\b(?:error|exception|traceback|failed|failure|fatal|panic|errno|timeout|timed\s+out|"
    r"exit\s+code|segmentation\s+fault|core\s+dumped|locked|corrupt|refused|denied|"
    r"not\s+found|invalid|mismatch|conflict|crash|hung|hang|oom|killed|"
    r"sqlite_[a-z_]+|http\s*(?:4\d\d|5\d\d)|[A-Z][a-zA-Z0-9]*(?:Error|Exception|Warning))\b"
    r"|(?:报错|异常|失败|踩坑|避坑|坑点|卡死|死锁|超时|冲突|无法|崩溃|乱码|权限不足|找不到|不生效|回滚|修不了|怎么修|如何解决)"
    r")",
    re.IGNORECASE,
)

# 自动从 trigger 中提取 ASCII 错误指纹（异常类名、错误码、snake_case/UPPER_CASE 常量等）
_SIG_TOKEN_RE = re.compile(
    r"(?:"
    r"[A-Z][a-zA-Z0-9]{2,}(?:Error|Exception|Warning|Fault)"
    r"|[A-Z]{2,}_[A-Z0-9_]{2,}"
    r"|(?:HTTP|ERR|ENOENT|EACCES|EPERM|ECONNREFUSED|ETIMEDOUT|SQLITE_[A-Z_]+)"
    r"|\b[45]\d\d\b"
    r")"
)

_SLUG_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+", re.IGNORECASE)


def is_error_like_query(query: str) -> bool:
    """判断用户输入/检索词是否带有报错、异常或排障意图。"""
    if not query:
        return False
    return bool(_ERROR_QUERY_RE.search(query))


def normalize_fix_steps(fix_steps: str | list[str]) -> list[str]:
    if isinstance(fix_steps, str):
        parts = [ln.strip(" -•\t\r\n") for ln in re.split(r"[\n;；]+", fix_steps) if ln.strip(" -•\t\r\n")]
        return parts or ([fix_steps.strip()] if fix_steps.strip() else [])
    out: list[str] = []
    for item in fix_steps:
        s = str(item or "").strip()
        if s:
            out.append(s)
    return out


def extract_error_signatures(trigger: str, explicit_signatures: list[str] | None = None) -> list[str]:
    """合并显式传入的错误指纹与从 trigger 自动提取的异常类名/错误码。"""
    seen: set[str] = set()
    out: list[str] = []

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if len(v) < 3:
            return
        key = v.lower()
        if key not in seen:
            seen.add(key)
            out.append(v)

    for s in (explicit_signatures or []):
        _add(s)
    for m in _SIG_TOKEN_RE.findall(trigger or ""):
        _add(m)
    return out[:16]


def build_lesson_payload(
    *,
    trigger: str,
    root_cause: str,
    fix_steps: str | list[str],
    avoid: str = "",
    error_signatures: list[str] | None = None,
    scope: str = "",
) -> dict[str, Any]:
    trig = str(trigger or "").strip()
    cause = str(root_cause or "").strip()
    steps = normalize_fix_steps(fix_steps)
    av = str(avoid or "").strip()
    sigs = extract_error_signatures(trig, error_signatures)
    return {
        "trigger": trig,
        "root_cause": cause,
        "fix_steps": steps,
        "avoid": av,
        "error_signatures": sigs,
        "scope": str(scope or "").strip(),
    }


def build_lesson_content(payload: dict[str, Any]) -> str:
    """将结构化避坑记忆渲染为高可读单段文本（兼容 FTS5 / 向量 / Markdown 视图）。"""
    parts: list[str] = []
    if payload.get("trigger"):
        parts.append(f"[触发] {payload['trigger']}")
    if payload.get("root_cause"):
        parts.append(f"[根因] {payload['root_cause']}")
    steps = payload.get("fix_steps") or []
    if steps:
        numbered = "; ".join(f"{i}) {s}" for i, s in enumerate(steps, start=1))
        parts.append(f"[修复] {numbered}")
    if payload.get("avoid"):
        parts.append(f"[避坑] {payload['avoid']}")
    return " | ".join(parts)


def build_lesson_meta_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def parse_lesson_meta(meta_json: str | None) -> dict[str, Any] | None:
    if not meta_json:
        return None
    try:
        data = json.loads(meta_json)
        if isinstance(data, dict) and ("trigger" in data or "fix_steps" in data or "root_cause" in data):
            return data
    except Exception:
        pass
    return None


def match_error_signatures(query: str, meta_json: str | None) -> int:
    """统计查询串中精确命中的 error_signatures 数量（大小写不敏感）。"""
    if not query or not meta_json:
        return 0
    meta = parse_lesson_meta(meta_json)
    if not meta:
        return 0
    sigs = meta.get("error_signatures") or []
    if not sigs:
        return 0
    q_low = query.lower()
    hits = 0
    for sig in sigs:
        s = str(sig or "").strip().lower()
        if len(s) >= 3 and s in q_low:
            hits += 1
    return hits


def default_lesson_slot_key(project: str, trigger: str, entity: str = "") -> str:
    """为未显式指定 slot_key 的 lesson 生成稳定的 6 域规范键。"""
    base = _SLUG_RE.sub("_", (entity or trigger or "general").strip().lower()).strip("_")[:36] or "general"
    proj = _SLUG_RE.sub("_", (project or "").strip().lower()).strip("_")[:24]
    if proj:
        return f"proj.{proj}.lesson.{base}"
    return f"core.lesson.{base}"
