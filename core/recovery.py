"""Offline recovery of a completed v2 snapshot into a new, isolated directory."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from .compiler import ViewCompiler
from .config import MemoryConfig
from .store import MemoryStore, db_session, has_pending_forget


def _check(db, tables):
    found = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables <= found:
        raise ValueError(f"Missing snapshot tables: {sorted(tables-found)}")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")


def check_deletions(data: Path) -> int:
    """Reject mixed generations even when each individual SQLite file is valid."""
    def connect(name):
        return closing(sqlite3.connect((data / name).as_uri() + "?mode=ro", uri=True))

    with connect("main.sqlite") as db:
        pending = has_pending_forget(db)
        deleted = {r[0] for r in db.execute(
            "SELECT id FROM records WHERE status='deleted' AND valid_to IS NOT NULL")}
        if db.execute("SELECT 1 FROM records WHERE status!='active' AND valid_to IS NULL LIMIT 1").fetchone():
            raise ValueError("Inactive record without end date")
    with connect("staging.sqlite") as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "pending_audit" in tables and db.execute("SELECT 1 FROM pending_audit LIMIT 1").fetchone():
            raise ValueError("Unpublished tombstone audit")
        if pending or has_pending_forget(db):
            raise ValueError("Pending forget in snapshot")
        ledger = {i: (rid, digest, active) for i, rid, digest, active in db.execute(
            "SELECT id,record_id,content_hash,active FROM tombstones")} if "tombstones" in tables else {}
    if deleted != {rid for rid, _, _ in ledger.values() if rid}:
        raise ValueError("Record and tombstone mismatch")
    audit = data / "tombstones.jsonl"
    if audit.is_symlink() or (ledger and not audit.is_file()):
        raise ValueError("Missing or invalid tombstone audit")
    states = {}
    if audit.is_file():
        with audit.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip():
                    continue
                event = json.loads(line)
                tid = event.get("tombstone_id")
                if tid not in ledger:
                    raise ValueError("Unknown tombstone in audit")
                rid, digest, _ = ledger[tid]
                if event.get("action") == "restore" and states.get(tid):
                    states[tid] = False
                elif (tid not in states and event.get("action") == ("forget" if rid else "block_pattern")
                      and event.get("record_id", "") == rid and event.get("content_hash") == digest):
                    states[tid] = True
                else:
                    raise ValueError("Invalid tombstone audit event")
    if any(states.get(i) != active for i, (_, _, active) in ledger.items()):
        raise ValueError("Incomplete tombstone audit")
    return len(ledger)


def restore(snapshot: Path, destination: Path) -> dict:
    snapshot = snapshot.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    if destination.resolve().is_relative_to(snapshot) or not (snapshot / ".complete").is_file():
        raise ValueError("Require a complete snapshot and a separate new destination")
    required = {"main": {"records", "records_fts"}, "staging": {"proposals", "handoffs"},
                "usage": {"usage_events", "judge_evaluations"}}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        base = Path(tmp) / "restore"
        data = base / "data"
        data.mkdir(parents=True)
        counts = {}
        for name, tables in required.items():
            source = snapshot / (name + ".sqlite")
            if not source.is_file() or source.is_symlink() or source.stat().st_size == 0:
                raise ValueError(f"Invalid snapshot database: {name}")
            if Path(str(source) + "-wal").exists() and Path(str(source) + "-wal").stat().st_size:
                raise ValueError("Snapshot contains unmerged WAL")
            target = data / source.name
            shutil.copyfile(source, target)
            with closing(sqlite3.connect(target)) as db:
                _check(db, tables)
                if name == "main":
                    active = db.execute("SELECT count(*) FROM records WHERE valid_to IS NULL").fetchone()[0]
                    indexed, unique, matching = db.execute("""
                        SELECT count(*), count(DISTINCT f.id), count(r.id)
                        FROM records_fts f LEFT JOIN records r
                        ON r.id=f.id AND r.valid_to IS NULL AND r.tokens=f.tokens
                    """).fetchone()
                    if not active == indexed == unique == matching:
                        raise ValueError("FTS record or token mismatch")
                    counts["active"] = active
                if name == "staging":
                    counts["proposals"] = db.execute("SELECT count(*) FROM proposals").fetchone()[0]
                if name == "usage":
                    counts["usage_events"] = db.execute("SELECT count(*) FROM usage_events").fetchone()[0]
        audit = snapshot / "tombstones.jsonl"
        if audit.is_symlink():
            raise ValueError("Invalid tombstone audit")
        if audit.is_file():
            shutil.copyfile(audit, data / audit.name)
        counts["tombstones"] = check_deletions(data)
        cfg = MemoryConfig(data, *(data / (n+".sqlite") for n in (*required, "sessions")), base / "views")
        store = MemoryStore(cfg)
        # Operational Judge leases are not durable facts. An older backup may predate a release.
        restored_at = datetime.now(timezone.utc).isoformat()
        with db_session(store.connect_usage) as db:
            counts["judge_policies_reset"] = db.execute(
                "SELECT count(*) FROM judge_policy_controls WHERE action IS NOT NULL").fetchone()[0]
            db.execute("""UPDATE judge_policy_controls SET
                review_after=max(review_after,?),action=NULL,applied_at=NULL,expires_at=NULL,exposures=0,adverse=0""",
                (restored_at,))
            db.execute("""INSERT OR IGNORE INTO judge_policy_controls(record_id,review_after)
                SELECT DISTINCT record_id,? FROM judge_policy_samples""", (restored_at,))
        counts["handoffs"] = len(store.handoffs(content=False))
        counts["views"] = len(ViewCompiler(store).compile_all())
        base.rename(destination)
        return counts
