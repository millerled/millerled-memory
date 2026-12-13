"""Verify evidence on its originating machine without sending local file contents."""
from pathlib import Path
import json
import sqlite3
from contextlib import closing


def verify_local(matches, cfg, *, stored_paths=False):
    roots = [Path.home() / ".codex" / "sessions", Path.home() / ".claude" / "projects"]
    if cfg.obsidian_vault:
        roots.append(cfg.obsidian_vault)
    if stored_paths:
        # Local records can also point to notes beside the database. Never extend bridge roots.
        roots.append(cfg.data_dir.parent)
    sessions = {}
    queue = cfg.data_dir / "local-ingest" / "staging.sqlite"
    if queue.is_file() and any(str(r.get("source_path")).startswith("session://") for r in matches):
        try:
            with closing(sqlite3.connect(queue.as_uri()+"?mode=ro", uri=True)) as db:
                for (raw,) in db.execute("SELECT source_path FROM ingest_cursors"):
                    p = Path(raw)
                    prefix = "codex_" if p.is_relative_to(roots[0]) else "cc_"
                    sessions["session://" + prefix + p.stem] = p
        except sqlite3.Error:
            pass
    grouped = {}
    for row in matches:
        name, quote = row.get("source_path") or "", row.get("evidence_quote")
        if row.get("source_verified") is not None or not quote:
            continue
        grouped.setdefault(name, []).append(row)
    for name, rows in grouped.items():
        path = sessions.get(name, Path(name))
        if path.drive.startswith(chr(92)) or not path.is_absolute() or not any(path.is_relative_to(root) for root in roots):
            continue
        try:
            path = path.resolve(strict=True)
            if not any(path.is_relative_to(root.resolve()) for root in roots):
                continue
            if not path.is_file() or path.suffix.lower() not in {".md", ".jsonl", ".txt"}:
                continue
            with path.open(encoding="utf-8", errors="replace") as stream:
                _verify_stream(stream, rows, session=path.suffix.lower() == ".jsonl")
        except (OSError, ValueError, RuntimeError):
            continue


def _verify_stream(stream, rows, *, session):
    pending = {}
    for row in rows:
        pending.setdefault(row["evidence_quote"], []).append(row)

    def match(text):
        for quote in list(pending):
            if quote in text:
                for row in pending.pop(quote):
                    row["source_verified"] = True
        return not pending

    if session:
        for line in stream:
            if line.strip() and (match(line) or match(json.dumps(json.loads(line), ensure_ascii=False))):
                return
    else:
        overlap = max(map(len, pending)) - 1
        tail = ""
        while chunk := stream.read(max(65536, overlap)):
            text = tail + chunk
            if match(text):
                return
            tail = text[-overlap:] if overlap else ""
    for group in pending.values():
        for row in group:
            row["source_verified"] = False
