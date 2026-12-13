"""Synchronize local Windows Hook cache and local Claude/Codex session ingests with VPS-hosted miller memory."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx

from adapters.claude_code import collect_claude_code
from adapters.codex import collect_codex
from core.config import MemoryConfig
from core.lessons import parse_lesson_meta
from core.store import MemoryStore, db_session
from core.write_gate import WriteGate, has_credential
from core.remote_client import RemoteMCPClient

MAX_QUEUE_RETRIES = 3

_REMOTE_BACKUP_SCRIPT = r"""
import fcntl, hashlib, io, json, shutil, sqlite3, sys, tarfile, tempfile
from pathlib import Path

base = Path(sys.argv[1]).expanduser()
prev_fp = sys.argv[2] if len(sys.argv) > 2 else ""
data_dir = base / "data"
views_dir = base / "views"
data_dir.mkdir(parents=True, exist_ok=True)
lock_path = data_dir / ".sync.lock"

with lock_path.open("a+") as lf:
    fcntl.flock(lf.fileno(), fcntl.LOCK_SH)
    try:
        h = hashlib.sha256()
        watched = []
        for fn in ("main.sqlite", "staging.sqlite", "usage.sqlite", "main.sqlite-wal", "staging.sqlite-wal", "usage.sqlite-wal", "tombstones.jsonl"):
            p = data_dir / fn
            if p.is_file():
                st = p.stat()
                watched.append(f"data/{fn}:{st.st_size}:{st.st_mtime_ns}")
        if views_dir.is_dir():
            for vf in sorted(views_dir.glob("*.md")):
                st = vf.stat()
                watched.append(f"views/{vf.name}:{st.st_size}:{st.st_mtime_ns}")
        h.update("\n".join(watched).encode("utf-8"))
        fp = h.hexdigest()

        if prev_fp and fp == prev_fp:
            sys.stdout.buffer.write((json.dumps({"skipped": True, "fingerprint": fp}) + "\n").encode("utf-8"))
            sys.exit(0)

        with tempfile.TemporaryDirectory(prefix="millerled-pull-") as tmp:
            tmp_p = Path(tmp)
            out_data = tmp_p / "data"
            out_data.mkdir(parents=True, exist_ok=True)

            for db_name in ("main.sqlite", "staging.sqlite", "usage.sqlite"):
                src = data_dir / db_name
                if src.is_file():
                    dst = out_data / db_name
                    sconn = sqlite3.connect(src, timeout=15.0)
                    dconn = sqlite3.connect(dst)
                    try:
                        sconn.backup(dconn)
                    finally:
                        dconn.close()
                        sconn.close()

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
            header = (json.dumps({"skipped": False, "fingerprint": fp}) + "\n").encode("utf-8")
            sys.stdout.buffer.write(header + buf.getvalue())
    finally:
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
"""

_REMOTE_PUSH_TRACES_SCRIPT = r"""
import contextlib, json, sys
from pathlib import Path
try:
    import fcntl
except ImportError:
    fcntl = None

base = Path(sys.argv[1]).expanduser()
data_dir = base / "data"
data_dir.mkdir(parents=True, exist_ok=True)
lock_path = data_dir / ".sync.lock"
trace_path = data_dir / "hook_traces.jsonl"
incoming = sys.stdin.read().splitlines()

with lock_path.open("a+") as lf:
    if fcntl is not None:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
    try:
        existing_ids = set()
        if trace_path.is_file():
            for line in trace_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    tid = str(json.loads(line).get("trace_id") or "")
                    if tid:
                        existing_ids.add(tid)
                except Exception:
                    continue
        appended = 0
        with trace_path.open("a", encoding="utf-8") as fh:
            for line in incoming:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                tid = str(obj.get("trace_id") or "")
                if not tid or tid in existing_ids:
                    continue
                existing_ids.add(tid)
                fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
                appended += 1
        print(json.dumps({"ok": True, "appended": appended}))
    finally:
        if fcntl is not None:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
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


@contextlib.contextmanager
def _local_sync_lock(data_dir: Path, timeout_sec: float = 5.0) -> Iterator[bool]:
    """Acquire a non-blocking/bounded local process lock to prevent overlapping sync runs."""
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / ".local-sync.lock"
    with lock_path.open("a+b") as lf:
        lf.seek(0)
        lf.write(b"0")
        lf.flush()
        deadline = time.monotonic() + timeout_sec
        acquired = False
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    lf.seek(0)
                    msvcrt.locking(lf.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl  # type: ignore

                    fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.15)
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        lf.seek(0)
                        msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl  # type: ignore

                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def _read_local_cursors(staging_db: Path) -> list[tuple[str, int, str]]:
    if not staging_db.is_file():
        return []
    try:
        with closing(sqlite3.connect(staging_db, timeout=10.0)) as conn:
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
    with closing(sqlite3.connect(staging_db, timeout=10.0)) as conn:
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
        conn.commit()


def ensure_queue_schema(conn: sqlite3.Connection) -> None:
    """Ensure local offline/ingest staging DB supports retry_count, dead_letters, and queued_acks."""
    existing = {r[1] for r in conn.execute("PRAGMA table_info(proposals)").fetchall()}
    if "retry_count" not in existing:
        conn.execute("ALTER TABLE proposals ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    if "last_error" not in existing:
        conn.execute("ALTER TABLE proposals ADD COLUMN last_error TEXT DEFAULT ''")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dead_letters (
            id TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            kind TEXT NOT NULL,
            entity TEXT DEFAULT '',
            content TEXT NOT NULL,
            source_agent TEXT NOT NULL,
            session_id TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 0.7,
            project TEXT DEFAULT '',
            slot_key TEXT DEFAULT '',
            meta_json TEXT DEFAULT '',
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT DEFAULT '',
            failed_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS queued_acks (
            id TEXT PRIMARY KEY,
            record_ids_json TEXT NOT NULL,
            outcome TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def open_local_queue_store(cfg: MemoryConfig) -> MemoryStore:
    """Open the dedicated local-ingest queue store and seed ingest_cursors once from main staging."""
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
    qstore = MemoryStore(queue_cfg, queue_only=True)
    if not _read_local_cursors(queue_cfg.staging_db):
        existing_cursors = _read_local_cursors(cfg.staging_db)
        if existing_cursors:
            _restore_local_cursors(queue_cfg.staging_db, existing_cursors)
    with db_session(qstore.connect_staging) as sconn:
        ensure_queue_schema(sconn)
    return qstore


def enqueue_offline_proposal(cfg: MemoryConfig, *, kind: str, **kwargs: Any) -> dict[str, Any]:
    """Queue a propose_memory or record_lesson call locally when the VPS is offline."""
    qstore = open_local_queue_store(cfg)
    gate = WriteGate(qstore)
    if kind == "lesson":
        res = gate.propose_lesson(
            trigger=str(kwargs.get("trigger") or ""),
            root_cause=str(kwargs.get("root_cause") or ""),
            fix_steps=list(kwargs.get("fix_steps") or []),
            avoid=str(kwargs.get("avoid") or ""),
            error_signatures=kwargs.get("error_signatures"),
            scope=str(kwargs.get("scope") or ""),
            project=str(kwargs.get("project") or ""),
            entity=str(kwargs.get("entity") or ""),
            slot_key=str(kwargs.get("slot_key") or ""),
            evidence_quote=str(kwargs.get("evidence_quote") or ""),
            source_agent=str(kwargs.get("source_agent") or "unknown-agent"),
            session_id=str(kwargs.get("session_id") or "default"),
            confidence=float(kwargs.get("confidence") or 0.88),
            explicit_user_intent=True,
        )
    else:
        res = gate.propose(
            kind=kind,
            content=str(kwargs.get("content") or ""),
            source_agent=str(kwargs.get("source_agent") or "unknown-agent"),
            session_id=str(kwargs.get("session_id") or "default"),
            entity=str(kwargs.get("entity") or ""),
            evidence_quote=str(kwargs.get("evidence_quote") or ""),
            explicit_user_intent=bool(kwargs.get("explicit_user_intent", False)),
            confidence=float(kwargs.get("confidence") or 0.75),
            project=str(kwargs.get("project") or ""),
            slot_key=str(kwargs.get("slot_key") or ""),
        )
    return {**res, "queued_offline": bool(res.get("accepted")), "offline_fallback": True}


def enqueue_offline_ack(
    cfg: MemoryConfig,
    *,
    record_ids: list[str],
    outcome: str,
    agent_id: str,
    session_id: str,
) -> dict[str, Any]:
    """Queue an ack_memory signal locally when the VPS is offline."""
    if outcome not in ("used", "wrong"):
        return {"ok": False, "queued_offline": False, "offline_fallback": True, "reason": "task_feedback_requires_online_exposure"}
    cleaned = [rid.strip() for rid in record_ids if rid and rid.strip()][:20]
    if not cleaned:
        return {"ok": True, "queued_offline": False, "offline_fallback": True}
    qstore = open_local_queue_store(cfg)
    raw = json.dumps({"ids": cleaned, "outcome": outcome, "agent_id": agent_id, "session_id": session_id}, sort_keys=True)
    qid = "qack_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    now = datetime.now(timezone.utc).isoformat()
    with db_session(qstore.connect_staging) as sconn:
        ensure_queue_schema(sconn)
        sconn.execute(
            """
            INSERT OR IGNORE INTO queued_acks
            (id, record_ids_json, outcome, agent_id, session_id, retry_count, last_error, created_at)
            VALUES (?, ?, ?, ?, ?, 0, '', ?)
            """,
            (qid, json.dumps(cleaned), outcome, agent_id, session_id, now),
        )
    return {
        "ok": True,
        "signal": "confirmed_used" if outcome == "used" else "negative_signal",
        "queued_offline": True,
        "offline_fallback": True,
        "queue_id": qid,
    }


def daily_snapshot(cfg: MemoryConfig, day=None) -> Path:
    """Publish a complete daily backup, including days with unchanged remote data."""
    root = cfg.data_dir.parent / "backups" / "vps-daily"
    today = root / (day or datetime.now()).strftime("%Y-%m-%d")
    today.mkdir(parents=True, exist_ok=True)
    marker = today / ".complete"
    names = ("main.sqlite", "staging.sqlite", "usage.sqlite")
    tomb = cfg.data_dir / "tombstones.jsonl"
    if marker.is_file() and all((today / n).is_file() for n in names) and (
            not tomb.is_file() or (today / tomb.name).is_file()):
        return today
    marker.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(dir=today) as temp:
        for name in names:
            source = cfg.data_dir / name
            with closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True)) as src, closing(
                sqlite3.connect(Path(temp) / name)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError(name)
        if tomb.is_file():
            shutil.copy2(tomb, Path(temp) / tomb.name)
        from core.recovery import check_deletions
        check_deletions(Path(temp))
        if not (Path(temp) / tomb.name).exists():
            (today / tomb.name).unlink(missing_ok=True)
        for path in Path(temp).iterdir():
            if path.suffix in (".sqlite", ".jsonl"):
                path.replace(today / path.name)
    marker.touch()
    completed = sorted(d for d in root.glob("????-??-??") if (d / ".complete").is_file())
    for old in completed[:-7]:
        shutil.rmtree(old)
    return today


def pull_from_vps(cfg: MemoryConfig, target: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    """Pull WAL-safe SQLite backups, tombstones, and compiled views from VPS using fingerprint pre-check."""
    ssh_host = target.get("ssh_host")
    ssh_key = target.get("ssh_key")
    remote_base = str(target.get("remote_base") or "~/.millerled-memory")
    if not ssh_host or not ssh_key:
        raise ValueError("ssh_host and ssh_key are required for pull")

    state_file = cfg.data_dir / ".vps-sync-state.json"
    prev_fp = ""
    if not force and state_file.is_file():
        try:
            prev_fp = str(json.loads(state_file.read_text(encoding="utf-8")).get("fingerprint") or "")
        except Exception:
            prev_fp = ""

    remote_cmd = f"python3 - {shlex.quote(remote_base)} {shlex.quote(prev_fp)}"
    ssh_cmd = [
        "ssh.exe" if Path("C:/Windows/System32/OpenSSH/ssh.exe").exists() else "ssh",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-i", str(ssh_key),
        str(ssh_host),
        remote_cmd,
    ]
    res = subprocess.run(
        ssh_cmd,
        input=_REMOTE_BACKUP_SCRIPT.encode("utf-8"),
        capture_output=True,
        check=False,
        timeout=90,
    )
    if res.returncode != 0:
        raise RuntimeError(f"SSH pull failed ({res.returncode}): {res.stderr.decode('utf-8', errors='replace')}")

    nl_idx = res.stdout.find(b"\n")
    if nl_idx == -1:
        raise RuntimeError("Unexpected empty/malformed pull response from VPS")
    header = json.loads(res.stdout[:nl_idx].decode("utf-8"))
    fp = str(header.get("fingerprint") or "")
    if header.get("skipped"):
        daily_snapshot(cfg)
        return {"ok": True, "skipped": True, "fingerprint": fp, "updated": []}

    archive_bytes = res.stdout[nl_idx + 1 :]
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.export_dir.mkdir(parents=True, exist_ok=True)
    saved_cursors = _read_local_cursors(cfg.staging_db)

    updated_files: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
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

    if fp:
        tmp_state = state_file.with_name(f".{state_file.name}.tmp")
        tmp_state.write_text(
            json.dumps({"fingerprint": fp, "updated_at": datetime.now(timezone.utc).isoformat()}, indent=2),
            encoding="utf-8",
        )
        tmp_state.replace(state_file)

    daily_snapshot(cfg)
    return {"ok": True, "skipped": False, "fingerprint": fp, "updated": sorted(updated_files), "cursors_preserved": len(saved_cursors)}


def _build_remote_tool_call(it: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    kind = str(it.get("kind") or "")
    meta_json = str(it.get("meta_json") or "")
    if kind == "lesson":
        parsed = parse_lesson_meta(meta_json)
        if parsed and parsed.get("trigger") and parsed.get("root_cause") and parsed.get("fix_steps"):
            return "record_lesson", {
                "trigger": parsed["trigger"],
                "root_cause": parsed["root_cause"],
                "fix_steps": list(parsed["fix_steps"]),
                "avoid": parsed.get("avoid") or "",
                "error_signatures": list(parsed.get("error_signatures") or []),
                "scope": parsed.get("scope") or "",
                "project": it.get("project") or "",
                "entity": it.get("entity") or "",
                "slot_key": it.get("slot_key") or "",
                "evidence_quote": it.get("evidence_quote") or "",
                "source_agent": it["source_agent"],
                "session_id": it["session_id"],
                "confidence": float(it.get("confidence") or 0.88),
            }
    return "propose_memory", {
        "kind": kind,
        "content": it["content"],
        "source_agent": it["source_agent"],
        "session_id": it["session_id"],
        "entity": it.get("entity") or "",
        "evidence_quote": it.get("evidence_quote") or "",
        "explicit_user_intent": float(it.get("confidence") or 0.0) >= 0.89,
        "confidence": float(it.get("confidence") or 0.75),
        "project": it.get("project") or "",
        "slot_key": it.get("slot_key") or "",
    }


def _is_transient_exc(exc: Exception) -> bool:
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code == 429
    return False


async def _push_queue_async(
    url: str,
    token: str | None,
    proposals: list[dict[str, Any]],
    acks: list[dict[str, Any]],
) -> dict[str, Any]:
    pushed_prop_ids: list[str] = []
    failed_props: list[tuple[str, str]] = []
    pushed_ack_ids: list[str] = []
    failed_acks: list[tuple[str, str]] = []
    transient_error: str | None = None

    async with RemoteMCPClient(url, bearer_token=token, timeout=20.0) as client:
        for it in proposals:
            if has_credential(str(it.get("content") or "")):
                failed_props.append((str(it["id"]), "blocked_credential"))
                continue
            tool_name, args_payload = _build_remote_tool_call(it)
            try:
                res = await client.rpc("tools/call", {"name": tool_name, "arguments": args_payload})
                if (res.get("structuredContent") or {}).get("accepted") is False:
                    failed_props.append((str(it["id"]), str(res["structuredContent"].get("reason", "rejected"))))
                elif res.get("isError"):
                    failed_props.append((str(it["id"]), str(res.get("content") or "remote_isError")[:240]))
                else:
                    pushed_prop_ids.append(str(it["id"]))
            except Exception as exc:
                if _is_transient_exc(exc):
                    transient_error = str(exc)
                    break
                failed_props.append((str(it["id"]), str(exc)[:240]))

        if transient_error is None:
            for ack in acks:
                try:
                    ids = json.loads(str(ack["record_ids_json"]))
                    res = await client.rpc(
                        "tools/call",
                        {
                            "name": "ack_memory",
                            "arguments": {
                                "record_ids": ids,
                                "outcome": ack["outcome"],
                                "agent_id": ack["agent_id"],
                                "session_id": ack["session_id"],
                            },
                        },
                    )
                    if res.get("isError"):
                        failed_acks.append((str(ack["id"]), str(res.get("content") or "remote_isError")[:240]))
                    else:
                        pushed_ack_ids.append(str(ack["id"]))
                except Exception as exc:
                    if _is_transient_exc(exc):
                        transient_error = str(exc)
                        break
                    failed_acks.append((str(ack["id"]), str(exc)[:240]))

    return {
        "pushed_prop_ids": pushed_prop_ids,
        "failed_props": failed_props,
        "pushed_ack_ids": pushed_ack_ids,
        "failed_acks": failed_acks,
        "transient_error": transient_error,
    }


def _record_queue_outcomes(qstore: MemoryStore, result: dict[str, Any], max_retries: int = MAX_QUEUE_RETRIES) -> int:
    dead_moved = 0
    now = datetime.now(timezone.utc).isoformat()
    with db_session(qstore.connect_staging) as sconn:
        ensure_queue_schema(sconn)
        if result["pushed_prop_ids"]:
            sconn.executemany("DELETE FROM proposals WHERE id = ?", [(pid,) for pid in result["pushed_prop_ids"]])
        for pid, err in result["failed_props"]:
            row = sconn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
            if row is None:
                continue
            new_retry = int(row["retry_count"] or 0) + 1
            if new_retry >= max_retries:
                sconn.execute(
                    """
                    INSERT OR REPLACE INTO dead_letters
                    (id, content_hash, kind, entity, content, source_agent, session_id, confidence,
                     project, slot_key, meta_json, retry_count, last_error, failed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["id"], row["content_hash"], row["kind"], row["entity"], row["content"],
                        row["source_agent"], row["session_id"], row["confidence"], row["project"],
                        row["slot_key"], row["meta_json"], new_retry, err, now,
                    ),
                )
                sconn.execute("DELETE FROM proposals WHERE id = ?", (pid,))
                dead_moved += 1
            else:
                sconn.execute(
                    "UPDATE proposals SET retry_count = ?, last_error = ? WHERE id = ?",
                    (new_retry, err, pid),
                )

        if result["pushed_ack_ids"]:
            sconn.executemany("DELETE FROM queued_acks WHERE id = ?", [(aid,) for aid in result["pushed_ack_ids"]])
        for aid, err in result["failed_acks"]:
            row = sconn.execute("SELECT retry_count FROM queued_acks WHERE id = ?", (aid,)).fetchone()
            if row is None:
                continue
            new_retry = int(row["retry_count"] or 0) + 1
            if new_retry >= max_retries:
                sconn.execute("DELETE FROM queued_acks WHERE id = ?", (aid,))
                dead_moved += 1
            else:
                sconn.execute(
                    "UPDATE queued_acks SET retry_count = ?, last_error = ? WHERE id = ?",
                    (new_retry, err, aid),
                )
    return dead_moved


def push_local_sessions(cfg: MemoryConfig, target: dict[str, Any], *, scan_logs: bool = True) -> dict[str, Any]:
    """Harvest incremental local sessions and flush pending proposals/lessons/acks to VPS with dead-letter safety."""
    url = target.get("url")
    token = target.get("bearer_token")
    if not url:
        raise ValueError("Remote MCP url is required for push-sessions")

    qstore = open_local_queue_store(cfg)
    cc_res = collect_claude_code(qstore) if scan_logs else {"source": "claude-code", "skipped": True}
    cx_res = collect_codex(qstore) if scan_logs else {"source": "codex", "skipped": True}

    with db_session(qstore.connect_staging) as sconn:
        ensure_queue_schema(sconn)
        pending = [
            dict(r)
            for r in sconn.execute(
                "SELECT id, kind, content, source_agent, session_id, entity, evidence_quote, "
                "confidence, project, slot_key, meta_json, retry_count "
                "FROM proposals ORDER BY created_at ASC"
            ).fetchall()
        ]
        pending_acks = [
            dict(r)
            for r in sconn.execute(
                "SELECT id, record_ids_json, outcome, agent_id, session_id, retry_count "
                "FROM queued_acks ORDER BY created_at ASC"
            ).fetchall()
        ]

    if not pending and not pending_acks:
        return {
            "ok": True,
            "claude_code": cc_res,
            "codex": cx_res,
            "queued": 0,
            "pushed": 0,
            "acks_pushed": 0,
            "dead_lettered": 0,
        }

    push_res = asyncio.run(_push_queue_async(str(url), str(token) if token else None, pending, pending_acks))
    dead_moved = _record_queue_outcomes(qstore, push_res)
    ok = not (push_res["transient_error"] or push_res["failed_props"] or push_res["failed_acks"])

    return {
        "ok": ok,
        "claude_code": cc_res,
        "codex": cx_res,
        "queued": len(pending),
        "pushed": len(push_res["pushed_prop_ids"]),
        "acks_queued": len(pending_acks),
        "acks_pushed": len(push_res["pushed_ack_ids"]),
        "dead_lettered": dead_moved,
        **({"transient_error": push_res["transient_error"]} if push_res["transient_error"] else {}),
    }


def push_hook_traces(cfg: MemoryConfig, target: dict[str, Any]) -> dict[str, Any]:
    """Incrementally push local Hook injection traces to VPS hook_traces.jsonl for cloud Judge."""
    import base64

    ssh_host = target.get("ssh_host")
    ssh_key = target.get("ssh_key")
    remote_base = str(target.get("remote_base") or "~/.millerled-memory")
    trace_file = cfg.data_dir / "hook_traces.jsonl"
    if not trace_file.is_file() or not ssh_host or not ssh_key:
        return {"ok": True, "skipped": True, "appended": 0}

    cursor_file = cfg.data_dir / ".vps-traces-cursor.json"
    prev_offset = 0
    if cursor_file.is_file():
        try:
            prev_offset = int(json.loads(cursor_file.read_text(encoding="utf-8")).get("offset") or 0)
        except Exception:
            prev_offset = 0

    raw_bytes = trace_file.read_bytes()
    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return {"ok": True, "skipped": True, "appended": 0}
    end_offset = last_nl + 1
    if end_offset < prev_offset:
        prev_offset = 0
    delta_bytes = raw_bytes[prev_offset:end_offset]
    if not delta_bytes.strip():
        return {"ok": True, "skipped": True, "appended": 0}

    script_b64 = base64.b64encode(_REMOTE_PUSH_TRACES_SCRIPT.encode("utf-8")).decode("ascii")
    py_one_liner = f"import base64; exec(base64.b64decode({script_b64!r}).decode('utf-8'))"
    remote_cmd = f"python3 -c {shlex.quote(py_one_liner)} {shlex.quote(remote_base)}"
    ssh_cmd = [
        "ssh.exe" if Path("C:/Windows/System32/OpenSSH/ssh.exe").exists() else "ssh",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-i", str(ssh_key),
        str(ssh_host),
        remote_cmd,
    ]
    res = subprocess.run(
        ssh_cmd,
        input=delta_bytes,
        capture_output=True,
        check=False,
        timeout=60,
    )
    if res.returncode != 0:
        raise RuntimeError(f"SSH trace push failed ({res.returncode}): {res.stderr.decode('utf-8', errors='replace')}")
    parsed = json.loads(res.stdout.decode("utf-8").strip() or "{}")

    tmp_cur = cursor_file.with_name(f".{cursor_file.name}.tmp")
    tmp_cur.write_text(
        json.dumps({"offset": end_offset, "updated_at": datetime.now(timezone.utc).isoformat()}, indent=2),
        encoding="utf-8",
    )
    tmp_cur.replace(cursor_file)
    return {"ok": bool(parsed.get("ok", True)), "skipped": False, "appended": int(parsed.get("appended") or 0)}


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
    parser.add_argument("--force-pull", action="store_true", help="Ignore fingerprint cache and pull full snapshot")
    args = parser.parse_args()

    cfg = MemoryConfig.load(args.config)
    target = _load_target_cfg(args)
    with _local_sync_lock(cfg.data_dir) as locked:
        if not locked:
            print(json.dumps({"ok": True, "skipped": True, "reason": "sync_already_running"}, ensure_ascii=False))
            return 0

        out: dict[str, Any] = {}
        rc = 0
        if args.action in ("push-sessions", "sync"):
            try:
                out["push"] = push_local_sessions(cfg, target)
                if target.get("ssh_host") and target.get("ssh_key"):
                    out["push_traces"] = push_hook_traces(cfg, target)
                if not out["push"].get("ok") or not out.get("push_traces", {}).get("ok", True):
                    rc = 1
            except Exception as exc:
                out["push"] = {"ok": False, "error": str(exc)}
                rc = 1
        if args.action in ("pull", "sync"):
            try:
                out["pull"] = pull_from_vps(cfg, target, force=args.force_pull)
            except Exception as exc:
                out["pull"] = {"ok": False, "error": str(exc)}
                rc = 1
        if args.action == "sync":
            stamp = cfg.data_dir / "sync-health.json"
            state = {"ok": rc == 0, "attempt": datetime.now(timezone.utc).isoformat()}
            if not rc:
                state["last_success"] = state["attempt"]
            elif stamp.is_file():
                try:
                    state["last_success"] = json.loads(stamp.read_text(encoding="utf-8")).get("last_success")
                except (ValueError, OSError):
                    pass
            tmp = stamp.with_suffix(".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            tmp.replace(stamp)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return rc


if __name__ == "__main__":
    raise SystemExit(main())
