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
    legacy_hermes_enabled: bool = False
    raw: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path | None = None) -> "MemoryConfig":
        cfg_path = Path(path or os.environ.get("MILLERLED_MEMORY_CONFIG", "config.yaml"))
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if (yaml and cfg_path.exists()) else {}
        st = data.get("storage", {})
        ret = data.get("retrieval", {})
        vec = ret.get("vector", {})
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
            legacy_hermes_enabled=bool(data.get("legacy_hermes", {}).get("enabled", False)),
            raw=data,
        )
