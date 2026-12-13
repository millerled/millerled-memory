"""Synchronize local Windows Hook cache and local Claude/Codex session ingests with VPS-hosted miller memory."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from adapters.claude_code import collect_claude_code
from adapters.codex import collect_codex
from core.config import MemoryConfig
from core.store import MemoryStore
from remote_mcp_bridge import RemoteMCPClient

_REMOTE_BACKUP_SCRIPT = r"""
import io, os, shutil, sqlite3, sys, tarfile, tempfile
from pathlib import Path

base = Path(sys.argv[1]).expanduser()
data_dir = base / "data"
views_dir = base / "views"

with tempfile.TemporaryDirectory(prefix="millerled-pull-") as tmp:
    tmp_p = Path(tmp)
    out_data = tmp_p / "data"
    out_data.mkdir(parents=True, exist_ok=True)

    for db_name in ("main.sqlite", "staging.sqlite", "usage.sqlite"):
        src = data_dir / db_name
        if src.is_file():
            dst = out_data / db_name
            with sqlite3.connect(src, timeout=15.0) as sconn, sqlite3.connect(dst) as dconn:
                sconn.backup(dconn)

    tomb = data_dir / "tombstones.jsonl"
    if tomb.is_file():
        shutil.copy2(tomb, out_data / "tombstones.jsonl")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for f in out_data.iterdir():
            tf.add(f, arcname=f"data/{f.name}")
        if views_dir.is_dir():
            for vf in sorted(views_dir.glob("*.md")):
                tf.add(vf, arcname=f"views/{vf.name}")
    sys.stdout.buffer.write(buf.getvalue())
"""


def _load_target_cfg(args: argparse.Namespace) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if args.target_json:
        data = json.loads(Path(args.target_json).expanduser().read_text(encoding="utf-8"))
    for key in ("ssh_host", "ssh_key", "remote_base", "url", "bearer_token"):
        val = getattr(args, key, None)
        if val:
            data[key] = val
    return data


def _read_local_cursors(staging_db: Path) -> list[tuple[str, int, str]]:
    if not staging_db.is_file():
        return []
    try:
        with sqlite3.connect(staging_db, timeout=10.0) as conn:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingest_cursors'"
            ).fetchone()
            if not has_tbl:
                return []
            return list(conn.execute("SELECT source_path, last_line, updated_at FROM ingest_cursors").fetchall())
    except sqlite3.Error:
        return []


def _restore_local_cursors(staging_db: Path, rows: list[tuple[str, int, str]]) -> None:
    if not rows or not staging_db.is_file():
        return
    with sqlite3.connect(staging_db, timeout=10.0) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ingest_cursors (
                source_path TEXT PRIMARY KEY,
                last_line INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.executemany(
            "INSERT OR REPLACE INTO ingest_cursors (source_path, last_line, updated_at) VALUES (?, ?, ?)",
            rows,
        )


def pull_from_vps(cfg: MemoryConfig, target: dict[str, Any]) -> dict[str, Any]:
    """Pull WAL-safe SQLite backups, tombstones, and compiled views from VPS to local Hook cache."""
    ssh_host = target.get("ssh_host")
    ssh_key = target.get("ssh_key")
    remote_base = target.get("remote_base") or "/home/led/.millerled-memory"
    if not ssh_host or not ssh_key:
        raise ValueError("ssh_host and ssh_key are required for pull")

    ssh_cmd = [
        "ssh.exe" if Path("C:/Windows/System32/OpenSSH/ssh.exe").exists() else "ssh",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=10",
        "-i", str(ssh_key),
        str(ssh_host),
        f"python3 - {remote_base}",
    ]
    res = subprocess.run(
        ssh_cmd,
        input=_REMOTE_BACKUP_SCRIPT.encode("utf-8"),
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"SSH pull failed ({res.returncode}): {res.stderr.decode('utf-8', errors='replace')}")

    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.export_dir.mkdir(parents=True, exist_ok=True)
    saved_cursors = _read_local_cursors(cfg.staging_db)

    updated_files: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(res.stdout), mode="r:gz") as tf:
        with tempfile.TemporaryDirectory(prefix="millerled-extract-") as tmp:
            tmp_p = Path(tmp)
            tf.extractall(tmp_p, filter="data")

            ext_data = tmp_p / "data"
            if ext_data.is_dir():
                for src in ext_data.iterdir():
                    if not src.is_file():
                        continue
                    dst = cfg.data_dir / src.name
                    if src.suffix == ".sqlite":
                        with closing(sqlite3.connect(src)) as sconn, closing(sqlite3.connect(dst, timeout=15.0)) as dconn:
                            sconn.backup(dconn)
                    else:
                        tmp_dst = dst.with_name(f".{dst.name}.tmp")
                        tmp_dst.write_bytes(src.read_bytes())
                        tmp_dst.replace(dst)
                    updated_files.append(f"data/{src.name}")

            ext_views = tmp_p / "views"
            if ext_views.is_dir():
                for src in ext_views.glob("*.md"):
                    dst = cfg.export_dir / src.name
                    tmp_dst = dst.with_name(f".{dst.name}.tmp")
                    tmp_dst.write_bytes(src.read_bytes())
                    tmp_dst.replace(dst)
                    updated_files.append(f"views/{src.name}")

    _restore_local_cursors(cfg.staging_db, saved_cursors)

    # Keep rolling daily local snapshot backup (up to 7 days) under backups/vps-daily/YYYY-MM-DD
    snap_root = cfg.data_dir.parent / "backups" / "vps-daily"
    today_dir = snap_root / datetime.now().strftime("%Y-%m-%d")
    if not today_dir.exists():
        today_dir.mkdir(parents=True, exist_ok=True)
        for db_name in ("main.sqlite", "staging.sqlite", "usage.sqlite"):
            src_db = cfg.data_dir / db_name
            if src_db.is_file():
                with closing(sqlite3.connect(src_db, timeout=15.0)) as sc, closing(sqlite3.connect(today_dir / db_name)) as dc:
                    sc.backup(dc)
        tomb = cfg.data_dir / "tombstones.jsonl"
        if tomb.is_file():
            shutil.copy2(tomb, today_dir / "tombstones.jsonl")
        if snap_root.is_dir():
            old_dirs = sorted(d for d in snap_root.iterdir() if d.is_dir())[:-7]
            for od in old_dirs:
                shutil.rmtree(od, ignore_errors=True)

    return {"ok": True, "updated": sorted(updated_files), "cursors_preserved": len(saved_cursors)}


async def _push_proposals_async(url: str, token: str | None, items: list[dict[str, Any]]) -> list[str]:
    pushed_ids: list[str] = []
    async with RemoteMCPClient(url, bearer_token=token, timeout=20.0) as client:
        for it in items:
            try:
                res = await client.rpc(
                    "tools/call",
                    {
                        "name": "propose_memory",
                        "arguments": {
                            "kind": it["kind"],
                            "content": it["content"],
                            "source_agent": it["source_agent"],
                            "session_id": it["session_id"],
                            "entity": it.get("entity") or "",
                            "evidence_quote": it.get("evidence_quote") or "",
                            "explicit_user_intent": float(it.get("confidence") or 0.0) >= 0.89,
                            "confidence": float(it.get("confidence") or 0.75),
                            "project": it.get("project") or "",
                            "slot_key": it.get("slot_key") or "",
                        },
                    },
                )
                if not res.get("isError"):
                    pushed_ids.append(str(it["id"]))
            except Exception:
                break
    return pushed_ids


def push_local_sessions(cfg: MemoryConfig, target: dict[str, Any]) -> dict[str, Any]:
    """Harvest incremental Windows Claude Code / Codex sessions and forward proposals to VPS."""
    url = target.get("url")
    token = target.get("bearer_token")
    if not url:
        raise ValueError("Remote MCP url is required for push-sessions")

    queue_dir = cfg.data_dir / "local-ingest"
    queue_dir.mkdir(parents=True, exist_ok=True)
    queue_cfg = replace(
        cfg,
        data_dir=queue_dir,
        main_db=queue_dir / "main.sqlite",
        staging_db=queue_dir / "staging.sqlite",
        usage_db=queue_dir / "usage.sqlite",
        sessions_db=queue_dir / "sessions.sqlite",
        vector_enabled=False,
    )
    qstore = MemoryStore(queue_cfg)
    if not _read_local_cursors(queue_cfg.staging_db):
        existing_cursors = _read_local_cursors(cfg.staging_db)
        if existing_cursors:
            _restore_local_cursors(queue_cfg.staging_db, existing_cursors)

    cc_res = collect_claude_code(qstore)
    cx_res = collect_codex(qstore)

    with qstore.connect_staging() as sconn:
        pending = [
            dict(r)
            for r in sconn.execute(
                "SELECT id, kind, content, source_agent, session_id, entity, evidence_quote, confidence, project, slot_key "
                "FROM proposals ORDER BY created_at ASC"
            ).fetchall()
        ]

    pushed_ids: list[str] = []
    if pending:
        pushed_ids = asyncio.run(_push_proposals_async(str(url), str(token) if token else None, pending))
        if pushed_ids:
            with qstore.connect_staging() as sconn:
                sconn.executemany("DELETE FROM proposals WHERE id = ?", [(pid,) for pid in pushed_ids])

    return {
        "ok": len(pushed_ids) == len(pending),
        "claude_code": cc_res,
        "codex": cx_res,
        "queued": len(pending),
        "pushed": len(pushed_ids),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("pull", "push-sessions", "sync"))
    parser.add_argument("--config", default=None, help="Local config.yaml path")
    parser.add_argument("--target-json", default=None, help="JSON file with ssh_host, ssh_key, remote_base, url, bearer_token")
    parser.add_argument("--ssh-host", default=None)
    parser.add_argument("--ssh-key", default=None)
    parser.add_argument("--remote-base", default=None)
    parser.add_argument("--url", default=None)
    parser.add_argument("--bearer-token", default=None)
    args = parser.parse_args()

    cfg = MemoryConfig.load(args.config)
    target = _load_target_cfg(args)
    out: dict[str, Any] = {}
    rc = 0
    if args.action in ("push-sessions", "sync"):
        try:
            out["push"] = push_local_sessions(cfg, target)
            if not out["push"].get("ok"):
                rc = 1
        except Exception as exc:
            out["push"] = {"ok": False, "error": str(exc)}
            rc = 1
    if args.action in ("pull", "sync"):
        try:
            out["pull"] = pull_from_vps(cfg, target)
        except Exception as exc:
            out["pull"] = {"ok": False, "error": str(exc)}
            rc = 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
