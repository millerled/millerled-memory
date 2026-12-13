"""Verify evidence on its originating machine without sending local file contents."""
from pathlib import Path
import json
import sqlite3
from contextlib import closing


def verify_local(matches, cfg):
    roots = [Path.home() / ".codex" / "sessions", Path.home() / ".claude" / "projects"]
    if cfg.obsidian_vault:
        roots.append(cfg.obsidian_vault)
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
    for row in matches:
        name, quote = row.get("source_path") or "", row.get("evidence_quote")
        if row.get("source_verified") is not None or not quote:
            continue
        path = sessions.get(name, Path(name))
        if path.drive.startswith(chr(92)) or not path.is_absolute() or not any(path.is_relative_to(root) for root in roots):
            continue
        try:
            path = path.resolve(strict=True)
            if not any(path.is_relative_to(root.resolve()) for root in roots):
                continue
            if path.suffix.lower() not in {".md", ".jsonl", ".txt"}:
                continue
            with path.open(encoding="utf-8", errors="replace") as stream:
                if path.suffix.lower() == ".jsonl":
                    row["source_verified"] = any(quote in line or quote in json.dumps(
                        json.loads(line), ensure_ascii=False) for line in stream if line.strip())
                else:
                    row["source_verified"] = quote in stream.read()
        except (OSError, ValueError):
            continue
