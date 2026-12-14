from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

_ENV_VAR = re.compile(r"\$\{([^:}]+)(?::-(.*?)|:(.*?))?\}")


def _expand(value: str) -> Path:
    def _sub(m: re.Match[str]) -> str:
        key, default = m.group(1), (m.group(2) or m.group(3) or "")
        return os.environ.get(key, default)

    return Path(os.path.expanduser(_ENV_VAR.sub(_sub, value))).resolve()


def _judge_thresholds(data):
    if not isinstance(data, dict):
        return {}, 12, 0.8
    n, ratio = data.get("min_exposures"), data.get("bad_ratio")
    return (data, n if type(n) is int and n >= 3 else 12,
            float(ratio) if type(ratio) in (int, float) and 0.5 < ratio <= 1 else 0.8)


@dataclass(frozen=True)
class MemoryConfig:
    data_dir: Path
    main_db: Path
    staging_db: Path
    usage_db: Path
    sessions_db: Path
    export_dir: Path
    obsidian_vault: Path | None = None
    include_provisional: bool = True
    vector_enabled: bool = False
    vector_model_name: str = "BAAI/bge-small-zh-v1.5"
    rrf_k: int = 60
    vector_min_sim: float = 0.58
    vector_fallback_sim: float = 0.52
    vector_query_prefix: str = ""
    rewrite_enabled: bool = False
    rewrite_base_url: str = "https://api.deepseek.com/v1"
    rewrite_api_key_env: str = "DEEPSEEK_API_KEY"
    rewrite_model: str = "deepseek-chat"
    rewrite_timeout_sec: float = 2.5
    rewrite_min_hits: int = 2
    rewrite_max_queries: int = 3
    hook_min_score: float = 0.82
    hook_min_freshness: float = 0.40
    hook_max_age_days: int = 45
    hook_antigravity_inject_resident: bool = True
    judge_enabled: bool = False
    judge_shadow_mode: bool = True
    judge_base_url: str = "https://api.deepseek.com/v1"
    judge_api_key_env: str = "DEEPSEEK_API_KEY"
    judge_model: str = "deepseek-chat"
    judge_timeout_sec: float = 15.0
    judge_min_conf_helpful: float = 0.80
    judge_min_conf_misleading: float = 0.85
    judge_min_exposures: int = 12
    judge_bad_ratio: float = 0.8
    legacy_hermes_enabled: bool = False
    raw: dict = field(default_factory=dict)
    rewrite_api_key_file: Path | None = None
    judge_api_key_file: Path | None = None
    rewrite_fallback: dict = field(default_factory=dict)
    judge_fallback: dict = field(default_factory=dict)

    @property
    def judge_can_act(self) -> bool:
        return self.judge_enabled is True and self.judge_shadow_mode is False

    @classmethod
    def load(cls, path: str | Path | None = None) -> "MemoryConfig":
        cfg_path = Path(path or os.environ.get("MILLERLED_MEMORY_CONFIG", "config.yaml"))
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if (yaml and cfg_path.exists()) else {}
        st = data.get("storage", {})
        ret = data.get("retrieval", {})
        vec = ret.get("vector", {})
        rw = ret.get("rewrite", {})
        hk = data.get("hook", {})
        jg, judge_min, judge_ratio = _judge_thresholds(data.get("judge"))
        data_dir = _expand(st.get("data_dir", "${MILLERLED_MEMORY_HOME:~/.millerled-memory/data}"))
        export_dir = _expand(st.get("export_dir", "${MILLERLED_MEMORY_HOME:~/.millerled-memory/views}"))
        vault_raw = str(os.environ.get("MILLERLED_OBSIDIAN_VAULT") or st.get("obsidian_vault", "")).strip()
        return cls(
            data_dir=data_dir,
            main_db=data_dir / st.get("main_db", "main.sqlite"),
            staging_db=data_dir / st.get("staging_db", "staging.sqlite"),
            usage_db=data_dir / st.get("usage_db", "usage.sqlite"),
            sessions_db=data_dir / st.get("sessions_db", "sessions.sqlite"),
            export_dir=export_dir,
            obsidian_vault=_expand(vault_raw) if vault_raw else None,
            include_provisional=bool(ret.get("include_provisional", True)),
            vector_enabled=bool(vec.get("enabled", False)),
            vector_model_name=str(vec.get("model_name", "BAAI/bge-small-zh-v1.5")),
            rrf_k=int(vec.get("rrf_k", 60)),
            vector_min_sim=float(vec.get("min_vec_sim", 0.58)),
            vector_fallback_sim=float(vec.get("fallback_vec_sim", 0.52)),
            vector_query_prefix=str(vec.get("query_prefix", "")),
            rewrite_enabled=bool(rw.get("enabled", False)),
            rewrite_base_url=str(rw.get("base_url", "https://api.deepseek.com/v1")),
            rewrite_api_key_env=str(rw.get("api_key_env", "DEEPSEEK_API_KEY")),
            rewrite_model=str(rw.get("model", "deepseek-chat")),
            rewrite_timeout_sec=float(rw.get("timeout_sec", 2.5)),
            rewrite_min_hits=int(rw.get("min_hits_trigger", 2)),
            rewrite_max_queries=int(rw.get("max_rewrites", 3)),
            hook_min_score=float(hk.get("min_score", 0.82)),
            hook_min_freshness=float(hk.get("min_freshness", 0.40)),
            hook_max_age_days=int(hk.get("max_age_days", 45)),
            hook_antigravity_inject_resident=bool(hk.get("antigravity_inject_resident", True)),
            judge_enabled=jg.get("enabled") is True,
            judge_shadow_mode=jg.get("shadow_mode") is not False,
            judge_base_url=str(jg.get("base_url", rw.get("base_url", "https://api.deepseek.com/v1"))),
            judge_api_key_env=str(jg.get("api_key_env", rw.get("api_key_env", "DEEPSEEK_API_KEY"))),
            judge_model=str(jg.get("model", rw.get("model", "deepseek-chat"))),
            judge_timeout_sec=float(jg.get("timeout_sec", 15.0)),
            judge_min_conf_helpful=float(jg.get("min_conf_helpful", 0.80)),
            judge_min_conf_misleading=float(jg.get("min_conf_misleading", 0.85)),
            judge_min_exposures=judge_min,
            judge_bad_ratio=judge_ratio,
            legacy_hermes_enabled=bool(data.get("legacy_hermes", {}).get("enabled", False)),
            raw=data,
            rewrite_api_key_file=_expand(str(rw["api_key_file"])) if str(rw.get("api_key_file") or "").strip() else None,
            judge_api_key_file=(
                _expand(str(jg["api_key_file"]))
                if str(jg.get("api_key_file") or "").strip()
                else (_expand(str(rw["api_key_file"])) if str(rw.get("api_key_file") or "").strip() else None)
            ),
            rewrite_fallback=dict(rw["fallback"]) if isinstance(rw.get("fallback"), dict) else {},
            judge_fallback=dict(jg["fallback"]) if isinstance(jg.get("fallback"), dict) else {},
        )
