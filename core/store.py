from __future__ import annotations

import sqlite3
from pathlib import Path
from .config import MemoryConfig

MAIN_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    entity TEXT DEFAULT '',
    content TEXT NOT NULL,
    tokens TEXT NOT NULL,
    evidence_quote TEXT DEFAULT '',
    source_agent TEXT DEFAULT 'user',
    status TEXT NOT NULL DEFAULT 'active',
    pinned INTEGER NOT NULL DEFAULT 0,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    superseded_by TEXT,
    created_at TEXT NOT NULL,
    last_confirmed_at TEXT,
    freshness_score REAL NOT NULL DEFAULT 1.0,
    tier TEXT NOT NULL DEFAULT 'hot',
    embedding BLOB,
    project TEXT DEFAULT '',
    title TEXT DEFAULT '',
    source_path TEXT DEFAULT '',
    evidence_start INTEGER DEFAULT -1,
    evidence_end INTEGER DEFAULT -1,
    observed_at TEXT DEFAULT '',
    slot_key TEXT DEFAULT '',
    meta_json TEXT DEFAULT ''
);
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    id UNINDEXED, tokens, tokenize='porter unicode61'
);
CREATE TABLE IF NOT EXISTS handoffs (
    project TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS handoff_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    content TEXT NOT NULL,
    saved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    type TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS aliases (
    from_id TEXT PRIMARY KEY,
    to_id TEXT NOT NULL,
    confirmation_source TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS record_entities (
    record_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    PRIMARY KEY(record_id, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_records_project ON records(project);
CREATE INDEX IF NOT EXISTS idx_entities_label ON entities(label);
CREATE INDEX IF NOT EXISTS idx_aliases_to ON aliases(to_id);
"""

STAGING_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    entity TEXT DEFAULT '',
    content TEXT NOT NULL,
    tokens TEXT NOT NULL,
    evidence_quote TEXT DEFAULT '',
    source_agent TEXT NOT NULL,
    session_id TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.7,
    route_tier TEXT NOT NULL,
    mention_count INTEGER NOT NULL DEFAULT 1,
    distinct_agents TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    project TEXT DEFAULT '',
    slot_key TEXT DEFAULT '',
    meta_json TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_proposals_hash ON proposals(content_hash);
CREATE INDEX IF NOT EXISTS idx_proposals_tier ON proposals(route_tier);
CREATE TABLE IF NOT EXISTS handoffs (
    project TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS handoff_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    content TEXT NOT NULL,
    saved_at TEXT NOT NULL
);
"""

USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    signal TEXT NOT NULL,
    rank INTEGER DEFAULT 0,
    score REAL DEFAULT 0.0,
    UNIQUE(session_id, record_id, signal)
);
CREATE INDEX IF NOT EXISTS idx_usage_record ON usage_events(record_id, ts);
CREATE TABLE IF NOT EXISTS judge_evaluations (
    trace_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.0,
    reason TEXT DEFAULT '',
    score_at_inject REAL NOT NULL DEFAULT 0.0,
    kind TEXT DEFAULT '',
    client TEXT DEFAULT 'hook',
    judged_at TEXT NOT NULL,
    PRIMARY KEY(trace_id, record_id)
);
CREATE TABLE IF NOT EXISTS hook_suppress (
    record_id TEXT PRIMARY KEY,
    noise_count INTEGER NOT NULL DEFAULT 0,
    reason TEXT DEFAULT '',
    suppressed_at TEXT NOT NULL
);
"""

_EXTRA_RECORD_COLS = {
    "embedding": "BLOB",
    "project": "TEXT DEFAULT ''",
    "title": "TEXT DEFAULT ''",
    "source_path": "TEXT DEFAULT ''",
    "evidence_start": "INTEGER DEFAULT -1",
    "evidence_end": "INTEGER DEFAULT -1",
    "observed_at": "TEXT DEFAULT ''",
    "slot_key": "TEXT DEFAULT ''",
    "meta_json": "TEXT DEFAULT ''",
}

_EXTRA_PROPOSAL_COLS = {
    "project": "TEXT DEFAULT ''",
    "slot_key": "TEXT DEFAULT ''",
    "meta_json": "TEXT DEFAULT ''",
}


class MemoryStore:
    def __init__(self, cfg: MemoryConfig):
        self.cfg = cfg
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self._init_db(cfg.main_db, MAIN_SCHEMA)
        self._ensure_columns(cfg.main_db, "records", _EXTRA_RECORD_COLS)
        self._init_db(cfg.staging_db, STAGING_SCHEMA)
        self._ensure_columns(cfg.staging_db, "proposals", _EXTRA_PROPOSAL_COLS)
        self._init_db(cfg.usage_db, USAGE_SCHEMA)

    @staticmethod
    def _init_db(path: Path, schema: str) -> None:
        with sqlite3.connect(path, timeout=15.0) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.executescript(schema)

    @staticmethod
    def _ensure_columns(db_path: Path, table: str, cols_spec: dict[str, str]) -> None:
        with sqlite3.connect(db_path, timeout=15.0) as conn:
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for col, typ in cols_spec.items():
                if col not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")

    def connect_main_ro(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"{self.cfg.main_db.as_uri()}?mode=ro", uri=True, timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def connect_main_rw(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.cfg.main_db, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def connect_staging(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.cfg.staging_db, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def connect_usage(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.cfg.usage_db, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn
