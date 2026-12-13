from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from .config import MemoryConfig

# V1 Judge wrote into the same signal namespace as authentic MCP acknowledgements.
# Its dedicated writer and unwrapped session namespace identify those rows.
LEGACY_JUDGE_USAGE = "agent_id='cloud-judge' AND session_id GLOB 'judge_*' AND signal IN ('judge_helpful','judge_noise','negative_signal')"

_SHARED_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_forget (
    id TEXT PRIMARY KEY, record_id TEXT NOT NULL, digest TEXT NOT NULL,
    reason TEXT NOT NULL, deleted_at TEXT NOT NULL, export_views INTEGER NOT NULL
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
"""

MAIN_SCHEMA = _SHARED_SCHEMA + """
CREATE TABLE IF NOT EXISTS promotions (proposal_id TEXT PRIMARY KEY, record_id TEXT UNIQUE NOT NULL);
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
CREATE TABLE IF NOT EXISTS record_revision (id INTEGER PRIMARY KEY, rev INTEGER NOT NULL);
INSERT OR IGNORE INTO record_revision VALUES (1,0);
""" + "".join(f"""
CREATE TRIGGER IF NOT EXISTS records_{op} AFTER {op} ON records
BEGIN UPDATE record_revision SET rev=rev+1 WHERE id=1; END;
""" for op in ("INSERT", "UPDATE", "DELETE")) + """
CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    id UNINDEXED, tokens, tokenize='porter unicode61'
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
CREATE INDEX IF NOT EXISTS idx_vec_len ON records(length(embedding))
WHERE valid_to IS NULL AND tier IN ('hot','warm');
CREATE INDEX IF NOT EXISTS idx_live_title ON records(title COLLATE NOCASE)
WHERE valid_to IS NULL AND status='active';
CREATE INDEX IF NOT EXISTS idx_live_entity ON records(entity, freshness_score DESC)
WHERE valid_to IS NULL AND status='active';
CREATE INDEX IF NOT EXISTS idx_entity_records ON record_entities(entity_id, record_id);
CREATE INDEX IF NOT EXISTS idx_entities_label ON entities(label);
CREATE INDEX IF NOT EXISTS idx_aliases_to ON aliases(to_id);
"""

STAGING_SCHEMA = _SHARED_SCHEMA + """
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
CREATE TABLE IF NOT EXISTS judge_policy_samples (
    record_id TEXT NOT NULL, exposure_key TEXT NOT NULL, trace_id TEXT NOT NULL,
    exposed_at TEXT NOT NULL, active_mode INTEGER NOT NULL,
    PRIMARY KEY (record_id,exposure_key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS judge_policy_controls (
    record_id TEXT PRIMARY KEY, action TEXT, applied_at TEXT, expires_at TEXT,
    review_after TEXT NOT NULL, exposures INTEGER NOT NULL DEFAULT 0,
    adverse INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_live_judge_controls ON judge_policy_controls(expires_at) WHERE action IS NOT NULL;
CREATE TABLE IF NOT EXISTS task_feedback (
    actor TEXT NOT NULL, session_id TEXT NOT NULL, project TEXT NOT NULL,
    task_id TEXT NOT NULL, record_id TEXT NOT NULL,
    exposed_at TEXT NOT NULL, outcome TEXT, assessed_at TEXT,
    evidence_kind TEXT, evidence_ref TEXT,
    PRIMARY KEY (actor, session_id, project, task_id, record_id)
) WITHOUT ROWID;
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


def has_pending_forget(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_forget'").fetchone()
                and conn.execute("SELECT 1 FROM pending_forget LIMIT 1").fetchone())


@contextmanager
def db_session(connect, *, transaction=None):
    """Own the connection and its commit/rollback, or borrow both from the caller."""
    if transaction is not None:
        yield transaction
        return
    # sqlite3.Connection.__exit__ handles transactions but does not release the file.
    with closing(connect()) as db, db:
        yield db


class MemoryStore:
    def __init__(self, cfg: MemoryConfig, *, queue_only=False, readonly=False):
        self.cfg = cfg
        self.readonly = readonly
        if readonly:
            for path in (cfg.staging_db, cfg.main_db):
                if path.is_file():
                    with closing(self._connect(path, readonly=True)) as conn:
                        if has_pending_forget(conn):
                            raise RuntimeError("Pending forget requires writable recovery")
            return
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        stage_pending = self._init_db(cfg.staging_db, STAGING_SCHEMA, "proposals", _EXTRA_PROPOSAL_COLS)
        if not queue_only:
            main_pending = self._init_db(cfg.main_db, MAIN_SCHEMA, "records", _EXTRA_RECORD_COLS)
            self._init_db(cfg.usage_db, USAGE_SCHEMA)
            if stage_pending or main_pending:
                from .tombstone import TombstoneLedger
                TombstoneLedger(self).recover_pending()

    @staticmethod
    def _init_db(path: Path, schema: str, table=None, columns=None):
        with closing(sqlite3.connect(path, timeout=15.0)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            if table:
                MemoryStore._upgrade(conn, table, columns)
            conn.executescript(schema)
            return bool(table and has_pending_forget(conn))

    @staticmethod
    def _upgrade(conn, table, columns):
        # Older mirrors may lack columns referenced by indexes in the current schema.
        names = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if names and not columns.keys() <= names:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                names = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                for col, typ in columns.items():
                    if col not in names:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")

    @staticmethod
    def _ensure_columns(db_path, table, cols_spec):
        with closing(sqlite3.connect(db_path, timeout=15.0)) as conn:
            MemoryStore._upgrade(conn, table, cols_spec)

    @staticmethod
    def _connect(path: Path, *, readonly=False) -> sqlite3.Connection:
        target = path.as_uri() + "?mode=ro" if readonly else path
        conn = sqlite3.connect(target, uri=readonly, timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def connect_main_ro(self) -> sqlite3.Connection:
        return self._connect(self.cfg.main_db, readonly=True)

    def connect_main_rw(self) -> sqlite3.Connection:
        return self._connect(self.cfg.main_db, readonly=self.readonly)

    def connect_staging_ro(self) -> sqlite3.Connection:
        return self._connect(self.cfg.staging_db, readonly=True)

    def connect_staging(self) -> sqlite3.Connection:
        return self._connect(self.cfg.staging_db, readonly=self.readonly)

    def connect_usage(self) -> sqlite3.Connection:
        return self._connect(self.cfg.usage_db, readonly=self.readonly)

    def handoffs(self, *, content=True):
        fields = "project, updated_at" + (", content" if content else "")
        result = {}
        for connect in (self.connect_main_ro, self.connect_staging_ro):
            with closing(connect()) as db:
                for row in db.execute(f"SELECT {fields} FROM handoffs"):
                    if project := row["project"].strip():
                        result[project] = dict(row)
        return result

    def record_usage(self, events, *, release_judge=False):
        """Resolve late acknowledgements while holding the same writer lock as promotion cleanup."""
        if not events:
            return 0
        with db_session(self.connect_usage) as usage:
            usage.execute("BEGIN IMMEDIATE")
            raw_ids = {e[3] for e in events}
            pending = {rid for rid in raw_ids if rid.startswith("prop_")}
            mapping = {}
            aliases = {}
            active_ids = set()
            if pending or release_judge:
                with closing(self.connect_main_ro()) as main:
                    if main.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='promotions'").fetchone():
                        if pending:
                            marks = ",".join("?" for _ in pending)
                            mapping = dict(main.execute(
                                f"SELECT proposal_id,record_id FROM promotions WHERE proposal_id IN ({marks})", tuple(pending)))
                        if release_judge:
                            marks = ",".join("?" for _ in raw_ids)
                            aliases = dict(main.execute(
                                f"SELECT record_id,proposal_id FROM promotions WHERE record_id IN ({marks})", tuple(raw_ids)))
                    if release_judge:
                        ids = {mapping.get(r, r) for r in raw_ids}
                        marks = ",".join("?" for _ in ids)
                        active_ids = {r[0] for r in main.execute(
                            f"SELECT id FROM records WHERE id IN ({marks}) AND valid_to IS NULL AND status='active'", tuple(ids))}
            insert = "INSERT OR IGNORE INTO usage_events(ts,session_id,agent_id,record_id,signal,rank,score) VALUES(?,?,?,?,?,?,?)"
            rows = [(ts, sid, agent, mapping.get(rid, rid), signal, rank, score)
                    for ts, sid, agent, rid, signal, rank, score in events]
            if not release_judge:
                return usage.executemany(insert, rows).rowcount
            aliases.update((rid, pid) for pid, rid in mapping.items())
            written = 0
            for event in rows:
                ts, sid, _, rid, signal, _, _ = event
                # Main may have committed promotion before staging/usage cleanup.
                pid = aliases.get(rid)
                if pid and usage.execute("SELECT 1 FROM usage_events WHERE session_id=? AND record_id=? AND signal=?",
                                         (sid, pid, signal)).fetchone():
                    continue
                added = usage.execute(insert, event).rowcount
                written += added
                if added and signal == "confirmed_used" and rid in active_ids:
                    usage.execute("""INSERT INTO judge_policy_controls(record_id,review_after) VALUES(?,?)
                        ON CONFLICT(record_id) DO UPDATE SET
                        review_after=max(excluded.review_after,coalesce(applied_at,review_after)),
                        action=NULL,applied_at=NULL,expires_at=NULL,exposures=0,adverse=0""", (rid, ts))
            return written
