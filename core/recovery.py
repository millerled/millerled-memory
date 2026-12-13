"""Offline recovery of a completed v2 snapshot into a new, isolated directory."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from .compiler import ViewCompiler
from .config import MemoryConfig
from .store import MemoryStore


def _check(db, tables):
    found = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables <= found:
        raise ValueError(f"Missing snapshot tables: {sorted(tables-found)}")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")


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
                    active = dict(db.execute("SELECT id,tokens FROM records WHERE valid_to IS NULL"))
                    indexed = db.execute("SELECT id,tokens FROM records_fts").fetchall()
                    if len(indexed) != len(active) or dict(indexed) != active:
                        raise ValueError("FTS record or token mismatch")
                    counts["active"] = len(active)
                if name == "staging":
                    counts["proposals"] = db.execute("SELECT count(*) FROM proposals").fetchone()[0]
                    has_ledger = db.execute("SELECT 1 FROM sqlite_master WHERE name='tombstones'").fetchone()
                    tombs = {r[0] for r in db.execute("SELECT id FROM tombstones")} if has_ledger else set()
                    counts["tombstones"] = len(tombs)
                if name == "usage":
                    counts["usage_events"] = db.execute("SELECT count(*) FROM usage_events").fetchone()[0]
        audit = snapshot / "tombstones.jsonl"
        if audit.is_symlink() or (tombs and not audit.is_file()):
            raise ValueError("Missing or invalid tombstone audit")
        if audit.is_file():
            shutil.copyfile(audit, data / audit.name)
            with (data / audit.name).open(encoding="utf-8-sig") as stream:
                logged = {json.loads(line).get("tombstone_id") for line in stream if line.strip()}
            if not tombs <= logged:
                raise ValueError("Incomplete tombstone audit")
        cfg = MemoryConfig(data, *(data / (n+".sqlite") for n in (*required, "sessions")), base / "views")
        store = MemoryStore(cfg)
        counts["handoffs"] = len(store.handoffs(content=False))
        counts["views"] = len(ViewCompiler(store).compile_all())
        base.rename(destination)
        return counts
