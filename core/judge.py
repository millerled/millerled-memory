"""Asynchronous LLM-as-a-Judge evaluator & self-tuning analyzer for Hook/MCP memory injections."""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .llm_client import LLMAuthError, OpenAICompatClient
from .store import MemoryStore, db_session
from .write_gate import has_credential

JudgeFn = Callable[[dict[str, Any]], list[dict[str, Any]]]

VALID_VERDICTS = frozenset({"HELPFUL", "NOISE", "MISLEADING", "UNCERTAIN"})
REVIEW_WINDOW = timedelta(days=30)
EFFECT_TTL = timedelta(days=30)
JUDGE_DELTA = -0.5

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
    raw_key = f"v2|{client}|{session_id}|{prompt[:200]}|{','.join(i['id'] for i in clean_items)}"
    trace_id = "tr_" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:14]
    entry = {
        "trace_id": trace_id,
        "policy_version": 2,
        "action_eligible": store.cfg.judge_can_act,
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


def _actions(conn, now):
    return list(conn.execute("""SELECT record_id,action,applied_at,expires_at,exposures,adverse
        FROM judge_policy_controls WHERE action IS NOT NULL AND applied_at<=? AND expires_at>?
        ORDER BY applied_at DESC,record_id""", (now, now)))


def hook_judge_actions(store: MemoryStore) -> dict[str, str]:
    """V1 suppressions have no provenance/expiry; never apply them in the Hook."""
    if not store.cfg.judge_can_act:
        return {}
    try:
        with db_session(store.connect_usage) as uconn:
            return {r["record_id"]: r["action"] for r in _actions(uconn, datetime.now(timezone.utc).isoformat())}
    except Exception:
        return {}


def get_suppressed_hook_ids(store: MemoryStore) -> set[str]:
    return {rid for rid, action in hook_judge_actions(store).items() if action == "suppress"}


def _sample_key(trace, item, now):
    if (trace.get("policy_version") != 2 or trace.get("source") != "hook"
            or item.get("provisional") or str(item.get("id", "")).startswith("prop_")):
        return None
    client = str(trace.get("client") or "").strip().casefold()
    sid = str(trace.get("session_id") or "").strip()
    if client not in ("claude", "codex", "antigravity") or sid.casefold() in ("", "default", client, "unknown"):
        return None
    try:
        exposed = datetime.fromisoformat(trace["ts"])
        if exposed.tzinfo is None or not now - REVIEW_WINDOW <= exposed <= now:
            return None
    except (ValueError, KeyError, TypeError):
        return None
    key = hashlib.sha256(json.dumps([client, sid], ensure_ascii=False).encode("utf-8")).hexdigest()
    return key, exposed.astimezone(timezone.utc).isoformat()


class MemoryJudge:
    """Cloud OpenAI-compatible LLM-as-a-Judge evaluator with safety guardrails and threshold self-tuning."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        enabled: bool | None = None,
        base_url: str | None = None,
        api_key_env: str | None = None,
        api_key_file: str | Path | None = None,
        fallback: dict[str, Any] | None = None,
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
        self.shadow_mode = not cfg.judge_can_act
        self._judge_fn = judge_fn
        self.client = OpenAICompatClient(
            enabled=self.enabled,
            base_url=self.base_url,
            api_key_env=self.api_key_env,
            api_key_file=api_key_file if api_key_file is not None else cfg.judge_api_key_file,
            fallback=fallback if fallback is not None else cfg.judge_fallback,
            model=self.model,
            timeout_sec=self.timeout_sec,
            max_retries=1,
        )

    @property
    def available(self) -> bool:
        if self._judge_fn is not None:
            return True
        return self.client.available

    def status(self) -> dict[str, Any]:
        if self._judge_fn is not None:
            return {"enabled": self.enabled, "available": True, "mocked": True}
        return self.client.status()

    def _record_sample(self, db, trace, item, rid, now):
        key = _sample_key(trace, item, now)
        if not key:
            return False
        active = not self.shadow_mode and trace.get("action_eligible") is True
        added = db.execute("INSERT OR IGNORE INTO judge_policy_samples VALUES(?,?,?,?,?)",
                           (rid, key[0], trace["trace_id"], key[1], int(active))).rowcount
        return added and (self.shadow_mode or active)

    def _assess_policy(self, db, rid, now):
        cfg = self.store.cfg
        control = db.execute("SELECT review_after FROM judge_policy_controls WHERE record_id=?", (rid,)).fetchone()
        after = max((now - REVIEW_WINDOW).isoformat(), control[0] if control else "")
        observed, helpful, noise, misleading = db.execute("""
            SELECT count(*),
                count(CASE WHEN verdict='HELPFUL' AND confidence>=? THEN 1 END),
                count(CASE WHEN verdict='NOISE' AND confidence>=? THEN 1 END),
                count(CASE WHEN verdict='MISLEADING' AND confidence>=? THEN 1 END)
            FROM judge_policy_samples s JOIN judge_evaluations e USING(trace_id,record_id)
            WHERE s.record_id=? AND exposed_at>? AND exposed_at<=? AND (? OR active_mode=1)
        """, (self.min_conf_helpful, self.min_conf_helpful, self.min_conf_misleading,
              rid, after, now.isoformat(), self.shadow_mode)).fetchone()
        known = helpful + noise + misleading
        if not observed or known < cfg.judge_min_exposures or known / observed < cfg.judge_bad_ratio:
            return None
        bad = max(noise, misleading)
        if bad / known < cfg.judge_bad_ratio:
            return None
        action = "suppress" if noise > misleading else "penalty"
        if not self.shadow_mode:
            expiry = (now + EFFECT_TTL).isoformat()
            db.execute("""INSERT INTO judge_policy_controls VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(record_id) DO UPDATE SET action=excluded.action,applied_at=excluded.applied_at,
                expires_at=excluded.expires_at,review_after=excluded.review_after,
                exposures=excluded.exposures,adverse=excluded.adverse""",
                (rid, action, now.isoformat(), expiry, expiry, known, bad))
        return {"record_id": rid, "action": action, "observed": observed, "evaluated": known,
                "adverse": bad, "ratio": bad / known}

    def _call_llm(self, trace: dict[str, Any]) -> list[dict[str, Any]]:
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

        parsed = self.client.chat_json_array(
            [
                {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            temperature=0.1,
            max_tokens=500,
        )
        return [x for x in parsed if isinstance(x, dict)]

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
        with fp.open(encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    tr = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(tr, dict) or not isinstance(tr.get("items"), list):
                    continue
                tid = str(tr.get("trace_id") or "")
                if not tid or tid in seen_traces:
                    continue
                seen_traces.add(tid)
                unjudged_items = [
                    it for it in (tr.get("items") or [])
                    if isinstance(it, dict) and (tid, str(it.get("id") or "")) not in done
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
        evaluated_traces = 0
        evaluated_items = 0
        now = datetime.now(timezone.utc)
        touched = set()
        auth_error: str | None = None
        for tr in pending:
            if has_credential(str(tr.get("prompt") or "")):
                continue
            try:
                raw_verdicts = self._judge_fn(tr) if self._judge_fn is not None else self._call_llm(tr)
            except LLMAuthError as exc:
                auth_error = str(exc)
                break
            except Exception:
                continue

            item_map = {str(it["id"]): it for it in tr["items"] if it.get("id")}
            evaluated_traces += 1

            seen = set()
            for v in raw_verdicts or []:
                if not isinstance(v, dict):
                    continue
                rid = str(v.get("record_id") or "").strip()
                verdict = str(v.get("verdict") or "UNCERTAIN").strip().upper()
                if rid not in item_map or rid in seen or verdict not in VALID_VERDICTS:
                    continue
                seen.add(rid)
                try:
                    raw_conf = float(v.get("confidence") or 0.0)
                    conf = max(0.0, min(1.0, raw_conf)) if math.isfinite(raw_conf) else 0.0
                except (TypeError, ValueError):
                    conf = 0.0
                reason = str(v.get("reason") or "").strip()[:240]
                if has_credential(reason):
                    reason = ""
                it = item_map[rid]
                if not dry_run:
                    with db_session(self.store.connect_usage) as db:
                        db.execute("BEGIN IMMEDIATE")
                        count = db.execute("""INSERT OR IGNORE INTO judge_evaluations
                            (trace_id,record_id,verdict,confidence,reason,score_at_inject,kind,client,judged_at)
                            VALUES (?,?,?,?,?,?,?,?,?)""", (
                                tr["trace_id"], rid, verdict, conf, reason, float(it.get("score") or 0.0),
                                str(it.get("kind") or ""), str(tr.get("client") or "hook"), now.isoformat(),
                            )).rowcount
                        if not count:
                            continue
                        if self._record_sample(db, tr, it, rid, now):
                            touched.add(rid)
                verdict_counts[verdict] += 1
                evaluated_items += 1

        proposed = []
        if touched:
            with db_session(self.store.connect_usage) as db:
                db.execute("BEGIN IMMEDIATE")
                # Score against the whole completed batch, not the first unfavorable prefix.
                now = datetime.now(timezone.utc)
                for rid in sorted(touched):
                    decision = self._assess_policy(db, rid, now)
                    if decision:
                        proposed.append(decision)
        return {
            "ok": auth_error is None or evaluated_traces > 0,
            "dry_run": dry_run,
            "shadow_mode": self.shadow_mode,
            "evaluated_traces": evaluated_traces,
            "evaluated_items": evaluated_items,
            "verdicts": dict(verdict_counts),
            "newly_suppressed": [d["record_id"] for d in proposed if not self.shadow_mode and d["action"] == "suppress"],
            "newly_penalized": [d["record_id"] for d in proposed if not self.shadow_mode and d["action"] == "penalty"],
            "would_suppress": [d["record_id"] for d in proposed if self.shadow_mode and d["action"] == "suppress"],
            "would_penalize": [d["record_id"] for d in proposed if self.shadow_mode and d["action"] == "penalty"],
            "decisions": proposed,
            **({"auth_error": auth_error} if auth_error else {}),
        }

    def build_report(self) -> dict[str, Any]:
        """Compute self-tuning metrics and score-bucket calibration from judge_evaluations."""
        now = datetime.now(timezone.utc)
        with db_session(self.store.connect_usage) as uconn:
            rows = [
                dict(r)
                for r in uconn.execute(
                    "SELECT trace_id,record_id,verdict,confidence,reason,score_at_inject,kind,judged_at "
                    "FROM judge_evaluations ORDER BY judged_at DESC"
                ).fetchall()
            ]
            actions = _actions(uconn, now.isoformat()) if not self.shadow_mode else []
            suppressed = [dict(r) for r in actions if r["action"] == "suppress"]
            penalized = [dict(r) for r in actions if r["action"] == "penalty"]
            ignored = uconn.execute("SELECT count(*) FROM hook_suppress").fetchone()[0]
            samples = {(r[0], r[1]) for r in uconn.execute(
                "SELECT trace_id,record_id FROM judge_policy_samples WHERE exposed_at>? AND exposed_at<=?",
                ((now - REVIEW_WINDOW).isoformat(), now.isoformat()))}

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
        helpful_rate = round(counts["HELPFUL"] / decisive, 4) if decisive else None
        noise_rate = round(counts["NOISE"] / decisive, 4) if decisive else None
        misleading_rate = round(counts["MISLEADING"] / decisive, 4) if decisive else None

        # Advisory only, using recent exposure-deduplicated and confident samples.
        recommended_min_score: float | None = None
        eligible = [r for r in rows if (r["trace_id"], r["record_id"]) in samples
                    and r["verdict"] in ("HELPFUL", "NOISE", "MISLEADING")
                    and r["confidence"] >= (self.min_conf_misleading if r["verdict"] == "MISLEADING"
                                             else self.min_conf_helpful)]
        for th in (0.65, 0.70, 0.75, 0.80, 0.85, 0.90):
            sub = [r for r in eligible if float(r.get("score_at_inject") or 0.0) >= th]
            if len(sub) >= self.store.cfg.judge_min_exposures:
                h_cnt = sum(1 for r in sub if r["verdict"] == "HELPFUL")
                if (h_cnt / len(sub)) >= 0.65:
                    recommended_min_score = th
                    break

        return {
            "total_evaluated": len(rows),
            "shadow_mode": self.shadow_mode,
            "distinct_evaluated_in_window": len(eligible),
            "decisive_audit_rows": decisive,
            "verdicts": dict(counts),
            "helpful_rate": helpful_rate,
            "noise_rate": noise_rate,
            "misleading_rate": misleading_rate,
            "suppressed_count": len(suppressed),
            "suppressed_records": suppressed[:20],
            "penalized_count": len(penalized),
            "penalized_records": penalized[:20],
            "legacy_suppressions_ignored": ignored,
            "recent_misleading": misleading_recent,
            "score_buckets": {k: dict(v) for k, v in buckets.items()},
            "recommended_min_score": recommended_min_score,
        }

    def render_report_markdown(self, report: dict[str, Any] | None = None) -> str:
        rep = report or self.build_report()
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        def rate(k):
            return f"{rep[k]:.1%}" if rep[k] is not None else "未知"

        lines = [
            f"<!-- Auto-compiled by millerled-memory judge at {now_str}. -->",
            "# JUDGE REPORT — 云端裁判自评与阈值校准简报",
            "",
            f"- 累计评审条目：**{rep['total_evaluated']}** 条",
            f"- 有效率（HELPFUL）：**{rate('helpful_rate')}** ｜ 噪音率（NOISE）：**{rate('noise_rate')}** ｜ 误导率（MISLEADING）：**{rate('misleading_rate')}**",
            f"- 影子模式：**{rep['shadow_mode']}**；旧版静默行仅留档：{rep['legacy_suppressions_ignored']} 条",
            f"- 已自动移出 Hook 主动注入（仍可 MCP `recall`）：**{rep['suppressed_count']}** 条",
            f"- Hook 软调序（仅排序 {JUDGE_DELTA:+.1f}，过门槛后计算）：**{rep['penalized_count']}** 条",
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
                lines.append(f"- `{s['record_id']}` ({s['adverse']}/{s['exposures']})，到期 {s['expires_at']}")

        if rep.get("would"):
            lines.extend(["", "## 4. 影子建议（未应用）"])
            for row in rep["would"]:
                lines.append(f"- WOULD_{row['action'].upper()} `{row['record_id']}` ({row['adverse']}/{row['evaluated']})")

        return "\n".join(lines) + "\n"
