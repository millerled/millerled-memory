"""Asynchronous LLM-as-a-Judge evaluator & self-tuning analyzer for Hook/MCP memory injections."""

from __future__ import annotations

import hashlib
import json
import os
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .store import MemoryStore, db_session
from .write_gate import has_credential

JudgeFn = Callable[[dict[str, Any]], list[dict[str, Any]]]

VALID_VERDICTS = frozenset({"HELPFUL", "NOISE", "MISLEADING", "UNCERTAIN"})

_JUDGE_SYSTEM_PROMPT = (
    "你是个人 AI 记忆系统的严格裁判（LLM-as-a-Judge）。"
    "你会收到一次真实对话中自动拼接进上下文的记忆条目（injected_memories）、用户当时的提问（prompt）、"
    "可选的工作目录（cwd）以及可选的助手回复/用户追问（若缺失也完全正常，请直接基于提问与上下文语义严格判断）。\n"
    "请逐条评估每条被注入的记忆对本次任务的真实价值，输出严格 JSON 数组，每个元素包含：\n"
    '{"record_id": "...", "verdict": "HELPFUL|NOISE|MISLEADING|UNCERTAIN", "confidence": 0.0~1.0, "reason": "不超过40字的简短依据"}\n'
    "判定标准：\n"
    "- HELPFUL：与当前提问/项目/报错直接相关，能提供关键背景、约束、决策或修复步骤。\n"
    "- NOISE：记忆本身未必错误，但与当前问题/项目无关，拼进上下文纯属浪费 Token。\n"
    "- MISLEADING：与用户当前提问中的新事实、当前目录/技术栈或常识明显冲突、已过时，容易把 Agent 带偏。\n"
    "- UNCERTAIN：信息太少确实无法判断。\n"
    "仅输出 JSON 数组，不要输出任何额外解释。"
)


def _trace_file(store: MemoryStore) -> Path:
    return store.cfg.data_dir / "hook_traces.jsonl"


def record_injection_trace(
    store: MemoryStore,
    *,
    client: str,
    session_id: str,
    prompt: str,
    cwd: str = "",
    items: list[dict[str, Any]],
    source: str = "hook",
) -> str | None:
    """Append a lightweight zero-LLM trace entry for async cloud Judge evaluation."""
    if not items or not prompt.strip():
        return None
    if has_credential(prompt):
        return None

    clean_items: list[dict[str, Any]] = []
    for it in items[:6]:
        rid = str(it.get("id") or "").strip()
        content = str(it.get("content") or "").strip()
        if not rid or not content or has_credential(content):
            continue
        clean_items.append(
            {
                "id": rid,
                "kind": str(it.get("kind") or ""),
                "project": str(it.get("project") or ""),
                "score": round(float(it.get("score") or 0.0), 4),
                "freshness_score": round(float(it.get("freshness_score") or 0.0), 4),
                "provisional": bool(it.get("provisional", False)),
                "content": content[:320],
            }
        )
    if not clean_items:
        return None

    now_iso = datetime.now(timezone.utc).isoformat()
    raw_key = f"{client}|{session_id}|{prompt[:200]}|{','.join(i['id'] for i in clean_items)}"
    trace_id = "tr_" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:14]
    entry = {
        "trace_id": trace_id,
        "ts": now_iso,
        "source": source,
        "client": client,
        "session_id": session_id or "default",
        "cwd": Path(cwd).name if cwd else "",
        "prompt": prompt.strip()[:400],
        "items": clean_items,
    }
    try:
        fp = _trace_file(store)
        fp.parent.mkdir(parents=True, exist_ok=True)
        with fp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return trace_id
    except Exception:
        return None


def get_suppressed_hook_ids(store: MemoryStore) -> set[str]:
    """Return record_ids suppressed from automatic Hook injection (still searchable via MCP recall)."""
    try:
        with db_session(store.connect_usage) as uconn:
            rows = uconn.execute("SELECT record_id FROM hook_suppress").fetchall()
        return {str(r["record_id"]) for r in rows}
    except Exception:
        return set()


class MemoryJudge:
    """Cloud OpenAI-compatible LLM-as-a-Judge evaluator with safety guardrails and threshold self-tuning."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        enabled: bool | None = None,
        base_url: str | None = None,
        api_key_env: str | None = None,
        model: str | None = None,
        timeout_sec: float | None = None,
        judge_fn: JudgeFn | None = None,
    ) -> None:
        self.store = store
        cfg = store.cfg
        self.enabled = cfg.judge_enabled if enabled is None else bool(enabled)
        self.base_url = (base_url or cfg.judge_base_url).rstrip("/")
        self.api_key_env = api_key_env or cfg.judge_api_key_env
        self.model = model or cfg.judge_model
        self.timeout_sec = max(1.0, float(timeout_sec if timeout_sec is not None else cfg.judge_timeout_sec))
        self.min_conf_helpful = float(cfg.judge_min_conf_helpful)
        self.min_conf_misleading = float(cfg.judge_min_conf_misleading)
        self.noise_suppress_threshold = max(2, int(cfg.judge_noise_suppress_threshold))
        self._judge_fn = judge_fn

    @property
    def available(self) -> bool:
        if self._judge_fn is not None:
            return True
        if not self.enabled:
            return False
        return bool(os.environ.get(self.api_key_env, "").strip())

    def _call_llm(self, trace: dict[str, Any]) -> list[dict[str, Any]]:
        api_key = os.environ.get(self.api_key_env, "").strip()
        if not api_key:
            return []
        user_payload: dict[str, Any] = {
            "prompt": trace.get("prompt", ""),
            "cwd": trace.get("cwd", ""),
            "injected_memories": [
                {
                    "record_id": it["id"],
                    "kind": it.get("kind", ""),
                    "project": it.get("project", ""),
                    "content": it.get("content", ""),
                }
                for it in trace.get("items", [])
            ],
        }
        if trace.get("assistant_reply"):
            user_payload["assistant_reply"] = str(trace["assistant_reply"])[:800]
        if trace.get("user_followup"):
            user_payload["user_followup"] = str(trace["user_followup"])[:400]

        body = {
            "model": self.model,
            "temperature": 0.1,
            "max_tokens": 500,
            "messages": [
                {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
        }
        req = urllib.request.Request(
            url=f"{self.base_url}/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        content = raw["choices"][0]["message"]["content"].strip()
        if content.startswith("```"):
            content = content.strip("`").lstrip("json").strip()
        parsed = json.loads(content)
        return parsed if isinstance(parsed, list) else []

    def _load_pending_traces(self, limit: int) -> list[dict[str, Any]]:
        fp = _trace_file(self.store)
        if not fp.is_file():
            return []
        with db_session(self.store.connect_usage) as uconn:
            done = {
                (str(r["trace_id"]), str(r["record_id"]))
                for r in uconn.execute("SELECT trace_id, record_id FROM judge_evaluations").fetchall()
            }

        pending: list[dict[str, Any]] = []
        seen_traces: set[str] = set()
        for line in fp.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                tr = json.loads(line)
            except json.JSONDecodeError:
                continue
            tid = str(tr.get("trace_id") or "")
            if not tid or tid in seen_traces:
                continue
            seen_traces.add(tid)
            unjudged_items = [
                it for it in (tr.get("items") or [])
                if (tid, str(it.get("id") or "")) not in done
            ]
            if unjudged_items:
                pending.append({**tr, "items": unjudged_items})
            if len(pending) >= limit:
                break
        return pending

    def evaluate_pending(self, *, limit: int = 30, dry_run: bool = False) -> dict[str, Any]:
        """Evaluate unjudged injection traces and safely feed verdicts back into usage.sqlite."""
        if not self.available:
            return {
                "ok": False,
                "reason": "judge_unavailable",
                "evaluated_traces": 0,
                "evaluated_items": 0,
                "verdicts": {},
                "newly_suppressed": [],
            }

        pending = self._load_pending_traces(max(1, int(limit)))
        verdict_counts: dict[str, int] = defaultdict(int)
        newly_suppressed: list[str] = []
        evaluated_traces = 0
        evaluated_items = 0
        now_iso = datetime.now(timezone.utc).isoformat()

        for tr in pending:
            if has_credential(str(tr.get("prompt") or "")):
                continue
            try:
                raw_verdicts = self._judge_fn(tr) if self._judge_fn is not None else self._call_llm(tr)
            except Exception:
                continue

            item_map = {str(it["id"]): it for it in tr.get("items", [])}
            evaluated_traces += 1

            for v in raw_verdicts or []:
                if not isinstance(v, dict):
                    continue
                rid = str(v.get("record_id") or "").strip()
                verdict = str(v.get("verdict") or "UNCERTAIN").strip().upper()
                if rid not in item_map or verdict not in VALID_VERDICTS:
                    continue
                try:
                    conf = max(0.0, min(1.0, float(v.get("confidence") or 0.0)))
                except (TypeError, ValueError):
                    conf = 0.0
                reason = str(v.get("reason") or "").strip()[:240]
                it = item_map[rid]
                verdict_counts[verdict] += 1
                evaluated_items += 1

                if dry_run:
                    continue

                with db_session(self.store.connect_usage) as uconn:
                    uconn.execute(
                        """
                        INSERT OR IGNORE INTO judge_evaluations
                        (trace_id, record_id, verdict, confidence, reason, score_at_inject, kind, client, judged_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            tr["trace_id"],
                            rid,
                            verdict,
                            conf,
                            reason,
                            float(it.get("score") or 0.0),
                            str(it.get("kind") or ""),
                            str(tr.get("client") or "hook"),
                            now_iso,
                        ),
                    )
                    judge_sess = f"judge_{tr['trace_id']}"
                    if verdict == "HELPFUL" and conf >= self.min_conf_helpful:
                        uconn.execute(
                            """
                            INSERT OR IGNORE INTO usage_events
                            (ts, session_id, agent_id, record_id, signal, rank, score)
                            VALUES (?, ?, 'cloud-judge', ?, 'judge_helpful', 0, ?)
                            """,
                            (now_iso, judge_sess, rid, conf),
                        )
                    elif verdict == "MISLEADING" and conf >= self.min_conf_misleading:
                        uconn.execute(
                            """
                            INSERT OR IGNORE INTO usage_events
                            (ts, session_id, agent_id, record_id, signal, rank, score)
                            VALUES (?, ?, 'cloud-judge', ?, 'negative_signal', 0, ?)
                            """,
                            (now_iso, judge_sess, rid, conf),
                        )
                    elif verdict == "NOISE" and conf >= self.min_conf_helpful:
                        uconn.execute(
                            """
                            INSERT OR IGNORE INTO usage_events
                            (ts, session_id, agent_id, record_id, signal, rank, score)
                            VALUES (?, ?, 'cloud-judge', ?, 'judge_noise', 0, ?)
                            """,
                            (now_iso, judge_sess, rid, conf),
                        )
                        noise_cnt = uconn.execute(
                            "SELECT COUNT(*) FROM judge_evaluations WHERE record_id = ? AND verdict = 'NOISE' AND confidence >= ?",
                            (rid, self.min_conf_helpful),
                        ).fetchone()[0]
                        if int(noise_cnt) >= self.noise_suppress_threshold:
                            cur = uconn.execute(
                                """
                                INSERT OR IGNORE INTO hook_suppress
                                (record_id, noise_count, reason, suppressed_at)
                                VALUES (?, ?, ?, ?)
                                """,
                                (rid, int(noise_cnt), reason or "repeated_hook_noise", now_iso),
                            )
                            if cur.rowcount > 0:
                                newly_suppressed.append(rid)

        return {
            "ok": True,
            "dry_run": dry_run,
            "evaluated_traces": evaluated_traces,
            "evaluated_items": evaluated_items,
            "verdicts": dict(verdict_counts),
            "newly_suppressed": newly_suppressed,
        }

    def build_report(self) -> dict[str, Any]:
        """Compute self-tuning metrics and score-bucket calibration from judge_evaluations."""
        with db_session(self.store.connect_usage) as uconn:
            rows = [
                dict(r)
                for r in uconn.execute(
                    "SELECT record_id, verdict, confidence, reason, score_at_inject, kind, judged_at "
                    "FROM judge_evaluations ORDER BY judged_at DESC"
                ).fetchall()
            ]
            suppressed = [
                dict(r)
                for r in uconn.execute(
                    "SELECT record_id, noise_count, reason, suppressed_at FROM hook_suppress ORDER BY suppressed_at DESC"
                ).fetchall()
            ]

        counts: dict[str, int] = defaultdict(int)
        buckets: dict[str, dict[str, int]] = {
            "<0.70": defaultdict(int),
            "0.70-0.80": defaultdict(int),
            "0.80-0.85": defaultdict(int),
            "0.85-0.90": defaultdict(int),
            ">=0.90": defaultdict(int),
        }
        misleading_recent: list[dict[str, Any]] = []

        for r in rows:
            v = str(r["verdict"])
            counts[v] += 1
            sc = float(r.get("score_at_inject") or 0.0)
            if sc < 0.70:
                b = "<0.70"
            elif sc < 0.80:
                b = "0.70-0.80"
            elif sc < 0.85:
                b = "0.80-0.85"
            elif sc < 0.90:
                b = "0.85-0.90"
            else:
                b = ">=0.90"
            buckets[b][v] += 1
            if v == "MISLEADING" and len(misleading_recent) < 10:
                misleading_recent.append(
                    {
                        "record_id": r["record_id"],
                        "confidence": r["confidence"],
                        "reason": r["reason"],
                        "judged_at": r["judged_at"],
                    }
                )

        decisive = counts["HELPFUL"] + counts["NOISE"] + counts["MISLEADING"]
        helpful_rate = round(counts["HELPFUL"] / decisive, 4) if decisive else 0.0
        noise_rate = round(counts["NOISE"] / decisive, 4) if decisive else 0.0
        misleading_rate = round(counts["MISLEADING"] / decisive, 4) if decisive else 0.0

        # 按累积阈值（score >= th）的精准率自动推荐 hook.min_score
        recommended_min_score: float | None = None
        for th in (0.65, 0.70, 0.75, 0.80, 0.85, 0.90):
            sub = [r for r in rows if float(r.get("score_at_inject") or 0.0) >= th and r["verdict"] in ("HELPFUL", "NOISE", "MISLEADING")]
            if len(sub) >= 3:
                h_cnt = sum(1 for r in sub if r["verdict"] == "HELPFUL")
                if (h_cnt / len(sub)) >= 0.65:
                    recommended_min_score = th
                    break

        return {
            "total_evaluated": len(rows),
            "verdicts": dict(counts),
            "helpful_rate": helpful_rate,
            "noise_rate": noise_rate,
            "misleading_rate": misleading_rate,
            "suppressed_count": len(suppressed),
            "suppressed_records": suppressed[:20],
            "recent_misleading": misleading_recent,
            "score_buckets": {k: dict(v) for k, v in buckets.items()},
            "recommended_min_score": recommended_min_score,
        }

    def render_report_markdown(self, report: dict[str, Any] | None = None) -> str:
        rep = report or self.build_report()
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines = [
            f"<!-- Auto-compiled by millerled-memory judge at {now_str}. -->",
            "# JUDGE REPORT — 云端裁判自评与阈值校准简报",
            "",
            f"- 累计评审条目：**{rep['total_evaluated']}** 条",
            f"- 有效率（HELPFUL）：**{rep['helpful_rate']:.1%}** ｜ 噪音率（NOISE）：**{rep['noise_rate']:.1%}** ｜ 误导率（MISLEADING）：**{rep['misleading_rate']:.1%}**",
            f"- 已自动移出 Hook 主动注入（仍可 MCP `recall`）：**{rep['suppressed_count']}** 条",
        ]
        if rep.get("recommended_min_score") is not None:
            lines.append(f"- 推荐 `hook.min_score` 校准值：**`{rep['recommended_min_score']:.2f}`**")

        lines.extend(["", "## 1. 分分数段命中质量", "| 分数段 | HELPFUL | NOISE | MISLEADING | UNCERTAIN |", "| --- | ---: | ---: | ---: | ---: |"])
        for bname, bd in rep["score_buckets"].items():
            lines.append(
                f"| `{bname}` | {bd.get('HELPFUL', 0)} | {bd.get('NOISE', 0)} | {bd.get('MISLEADING', 0)} | {bd.get('UNCERTAIN', 0)} |"
            )

        if rep["recent_misleading"]:
            lines.extend(["", "## 2. 近期误导告警（待核查）"])
            for m in rep["recent_misleading"]:
                lines.append(f"- `{m['record_id']}` (conf={m['confidence']:.2f}): {m['reason']}")

        if rep["suppressed_records"]:
            lines.extend(["", "## 3. Hook 自动静默清单（高频噪音）"])
            for s in rep["suppressed_records"]:
                lines.append(f"- `{s['record_id']}` (noise×{s['noise_count']}): {s['reason']}")

        return "\n".join(lines) + "\n"
