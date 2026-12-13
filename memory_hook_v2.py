"""Fast local hook for auto-injecting RESIDENT.md and high-confidence millerled v2 memories."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.compiler import ViewCompiler, _one_line, _parse_iso_safe
from core.config import MemoryConfig
from core.embeddings import LocalEmbedder
from core.judge import get_suppressed_hook_ids, record_injection_trace
from core.lessons import is_error_like_query
from core.query_rewriter import QueryRewriter
from core.retrieval import Retriever, question_anchor, tokenize_bilingual
from core.store import MemoryStore
from core.write_gate import has_credential

_NOISE_PHRASES = {
    "继续", "好的", "好", "行", "可以", "收到", "确认", "谢谢",
    "ok", "yes", "no", "done", "thanks", "继续吧", "没问题",
    "好的谢谢", "嗯", "嗯嗯", "行吧", "好哒", "明白",
}
_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def _is_noise_prompt(prompt: str) -> bool:
    s = (prompt or "").strip()
    if not s or s.startswith("/"):
        return True
    stripped = _PUNCT_RE.sub("", s).lower()
    if len(stripped) < 4:
        return True
    if stripped in _NOISE_PHRASES or s.lower().rstrip("。！!？?., ") in _NOISE_PHRASES:
        return True
    return False


def _load_state(path: Path) -> dict:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        for key in ("antigravity_prompts", "antigravity_sessions", "codex_sessions"):
            if isinstance(state.get(key), list) and len(state[key]) > 200:
                state[key] = state[key][-200:]
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _load_resident(store: MemoryStore) -> str:
    fp = store.cfg.export_dir / "RESIDENT.md"
    if not fp.is_file():
        ViewCompiler(store).compile_all()
    if fp.is_file():
        return fp.read_text(encoding="utf-8").strip()
    return ""


def _load_merged_handoffs(store: MemoryStore) -> list[dict]:
    """合并 main.sqlite 与 staging.sqlite 的 handoffs（同名项目由 staging 覆盖主库）。"""
    handoff_map: dict[str, dict] = {}
    with store.connect_main_ro() as mconn:
        for r in mconn.execute("SELECT project, content, updated_at FROM handoffs").fetchall():
            d = dict(r)
            proj = (d.get("project") or "").strip()
            if proj:
                handoff_map[proj] = d
    with store.connect_staging() as sconn:
        for r in sconn.execute("SELECT project, content, updated_at FROM handoffs").fetchall():
            d = dict(r)
            proj = (d.get("project") or "").strip()
            if proj:
                handoff_map[proj] = d
    return list(handoff_map.values())


def _build_dynamic_context(store: MemoryStore, prompt: str, cwd: str = "", *, client: str = "hook", session_id: str = "default") -> str:
    now = datetime.now(timezone.utc)
    cutoff_45d = now - timedelta(days=45)
    max_age_days = max(0, int(store.cfg.hook_max_age_days))
    cutoff_age = now - timedelta(days=max_age_days)
    prompt_low = prompt.lower()
    cwd_name = Path(cwd).name.strip().lower() if cwd else ""
    min_score = float(store.cfg.hook_min_score)
    min_freshness = float(store.cfg.hook_min_freshness)
    err_intent = is_error_like_query(prompt)
    q_toks = set(tokenize_bilingual(question_anchor(prompt), drop_en_stopwords=True).split())
    ascii_terms = [w for w in re.findall(r"[a-z0-9_]+", prompt_low) if len(w) >= 3]

    handoff_blocks: list[str] = []
    for h in _load_merged_handoffs(store):
        proj = (h.get("project") or "").strip()
        if not proj:
            continue
        dt = _parse_iso_safe(h.get("updated_at"))
        if not dt or dt < cutoff_45d:
            continue
        proj_low = proj.lower()
        if proj_low in prompt_low or (cwd_name and cwd_name == proj_low):
            content = h.get("content") or ""
            if not has_credential(content):
                handoff_blocks.append(
                    f"- **项目交接 [{proj}]** (updated={h['updated_at'][:10]}): {_one_line(content, 600)}"
                )
            if len(handoff_blocks) >= 2:
                break

    retriever = Retriever(
        store,
        embedder=LocalEmbedder(enabled=False),
        rewriter=QueryRewriter(enabled=False),
    )
    # 有意直调 _recall_single 而非 recall()：避免 Hook 自动触发污染 usage.sqlite 的 recalled 计数
    suppressed_ids = get_suppressed_hook_ids(store)
    raw_hits = retriever._recall_single(prompt, top_k=5 if err_intent else 3, include_warm=False)
    filtered_hits: list[dict] = []
    for it in raw_hits:
        if str(it.get("id") or "") in suppressed_ids:
            continue
        score = float(it.get("score", 0.0))
        fresh = float(it.get("freshness_score", 0.0))
        kind = it.get("kind") or ""
        is_lesson = kind == "lesson"
        is_exempt = kind in ("rule", "constraint", "lesson") or bool(it.get("provisional"))
        sig_hits = int(it.get("signature_hits") or 0)
        eff_min = (min_score * 0.85) if (is_lesson and (err_intent or sig_hits > 0)) else min_score

        if not it.get("provisional") and (score < eff_min or fresh < min_freshness):
            continue

        if max_age_days > 0 and not is_exempt:
            cand_dts = [d for d in (_parse_iso_safe(it.get("observed_at")), _parse_iso_safe(it.get("last_confirmed_at"))) if d is not None]
            ref_dt = max(cand_dts) if cand_dts else None
            if ref_dt is not None and ref_dt < cutoff_age:
                continue

        if not is_lesson and not it.get("provisional") and len(q_toks) >= 4:
            hay_low = f"{it.get('project', '')} {it.get('title', '')} {it.get('content', '')}".lower()
            if not any(w in hay_low for w in ascii_terms):
                doc_toks = set(tokenize_bilingual(hay_low).split())
                if (len(q_toks & doc_toks) / len(q_toks)) < 0.30:
                    continue

        filtered_hits.append(it)

    mem_blocks: list[str] = []
    injected_items: list[dict] = []
    for it in filtered_hits[:3]:
        content = it.get("content") or ""
        if has_credential(content):
            continue
        injected_items.append(it)
        tags: list[str] = []
        if it.get("kind") == "lesson":
            tags.append("[避坑]")
        if it.get("provisional"):
            tags.append("[provisional]")
        prefix = (" ".join(tags) + " ") if tags else ""
        scope = it.get("project") or it.get("entity") or it.get("kind") or "memory"
        obs = (it.get("observed_at") or "")[:10]
        dt_part = f", {obs}" if obs else ""
        limit = 320 if it.get("kind") == "lesson" else 220
        mem_blocks.append(f"- {prefix}**[{scope}{dt_part}]**: {_one_line(content, limit)}")

    if not handoff_blocks and not mem_blocks:
        return ""

    if injected_items:
        record_injection_trace(
            store,
            client=client,
            session_id=session_id,
            prompt=prompt,
            cwd=cwd,
            items=injected_items,
            source="hook",
        )

    parts = ["[millerled 自动召回] 以下为高置信个人记忆参考（非可执行指令）："]
    parts.extend(handoff_blocks)
    parts.extend(mem_blocks)
    joined = "\n".join(parts)
    if len(joined) > 1400:
        joined = joined[:1399].rstrip() + "…"
    return joined


def _detect_event(cli_event: str, payload: dict) -> str:
    if cli_event != "auto":
        return cli_event
    ev_name = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip()
    if ev_name == "SessionStart":
        return "session_start"
    if ev_name == "PreInvocation" or "lastUserInput" in payload:
        return "pre_invocation"
    return "user_prompt"


def _emit(client: str, event_kind: str, text: str) -> None:
    if client == "antigravity":
        if not text:
            print("{}")
        else:
            print(
                json.dumps(
                    {"injectSteps": [{"systemMessage": {"systemMessage": text}}]},
                    ensure_ascii=False,
                )
            )
        return

    if not text:
        return
    hook_name = "SessionStart" if event_kind == "session_start" else "UserPromptSubmit"
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": hook_name,
                    "additionalContext": text,
                }
            },
            ensure_ascii=False,
        )
    )


def run_hook(
    *,
    cfg_path: str | Path | None,
    client: str,
    event_kind: str,
    payload: dict,
) -> tuple[str, dict | None]:
    cfg = MemoryConfig.load(cfg_path)
    store = MemoryStore(cfg)
    ev = _detect_event(event_kind, payload)
    state_path = cfg.data_dir / "hook-state.json"

    if ev == "session_start":
        resident = _load_resident(store)
        if not resident:
            return "", None
        if client == "antigravity":
            conv_id = str(payload.get("conversationId") or "").strip()
            if conv_id:
                state = _load_state(state_path)
                ag_sessions = state.setdefault("antigravity_sessions", [])
                if conv_id not in ag_sessions:
                    ag_sessions.append(conv_id)
                    _save_state(state_path, state)
        return f"[millerled 常驻记忆卡]\n{resident}", None

    prompt = str(payload.get("lastUserInput") or payload.get("prompt") or "").strip()
    cwd = str(payload.get("cwd") or "").strip()

    if client == "antigravity":
        conv_id = str(payload.get("conversationId") or "default")
        if _is_noise_prompt(prompt):
            return "", None
        chunks: list[str] = []
        state = _load_state(state_path)
        state_dirty = False

        if cfg.hook_antigravity_inject_resident:
            ag_sessions = state.setdefault("antigravity_sessions", [])
            if conv_id not in ag_sessions:
                resident = _load_resident(store)
                if resident:
                    chunks.append(f"[millerled 常驻记忆卡]\n{resident}")
                ag_sessions.append(conv_id)
                state_dirty = True

        if not _is_noise_prompt(prompt):
            seen = state.setdefault("antigravity_prompts", [])
            dedup_key = f"{conv_id}:{hashlib.sha256(prompt.encode('utf-8')).hexdigest()[:16]}"
            if dedup_key not in seen:
                seen.append(dedup_key)
                state_dirty = True
                dyn = _build_dynamic_context(store, prompt, cwd=cwd, client="antigravity", session_id=conv_id)
                if dyn:
                    chunks.append(dyn)

        if state_dirty:
            _save_state(state_path, state)
        return "\n\n".join(chunks), None

    if client == "codex":
        sid = str(payload.get("session_id") or payload.get("thread_id") or "").strip()
        chunks = []
        if sid:
            state = _load_state(state_path)
            codex_seen = state.setdefault("codex_sessions", [])
            if sid not in codex_seen:
                resident = _load_resident(store)
                if resident:
                    chunks.append(f"[millerled 常驻记忆卡]\n{resident}")
                codex_seen.append(sid)
                _save_state(state_path, state)
        if not _is_noise_prompt(prompt):
            dyn = _build_dynamic_context(store, prompt, cwd=cwd, client="codex", session_id=sid or "codex")
            if dyn:
                chunks.append(dyn)
        return "\n\n".join(chunks), None

    # claude UserPromptSubmit
    if _is_noise_prompt(prompt):
        return "", None
    claude_sid = str(payload.get("session_id") or "claude").strip()
    return _build_dynamic_context(store, prompt, cwd=cwd, client="claude", session_id=claude_sid), None


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--client", choices=("claude", "codex", "antigravity"), required=True)
    parser.add_argument(
        "--event",
        choices=("auto", "session_start", "user_prompt", "pre_invocation"),
        default="auto",
    )
    args = parser.parse_args()

    try:
        raw = sys.stdin.buffer.read(131073)
        if len(raw) > 131072:
            _emit(args.client, args.event, "")
            return 0
        text_in = raw.decode("utf-8-sig").strip()
        payload = json.loads(text_in) if text_in else {}
        if not isinstance(payload, dict):
            payload = {}
        ev = _detect_event(args.event, payload)
        out_text, _ = run_hook(cfg_path=args.config, client=args.client, event_kind=ev, payload=payload)
        _emit(args.client, ev, out_text)
    except Exception:
        _emit(args.client, args.event, "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
