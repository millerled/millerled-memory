"""Project handoff writes, including version checks against imported v1 projects."""
from contextlib import closing
from datetime import datetime, timezone
from .store import db_session
from .write_gate import has_credential


def save_project_handoff(store, project, content, expected_updated_at=None):
    proj = project.strip()
    if not proj or not content.strip():
        return {"ok": False, "reason": "empty_handoff"}
    if has_credential(content):
        return {"ok": False, "reason": "blocked_credential"}
    with db_session(store.connect_staging) as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute("SELECT content, updated_at, version FROM handoffs WHERE project = ?", (proj,)).fetchone()
        if cur is None:
            with closing(store.connect_main_ro()) as main:
                cur = main.execute("SELECT content,updated_at,version FROM handoffs WHERE project=?", (proj,)).fetchone()
        if expected_updated_at == "absent" and cur is not None:
            return {"ok": False, "reason": "conflict_exists", "current_updated_at": cur["updated_at"]}
        if expected_updated_at not in (None, "absent") and (cur is None or cur["updated_at"] != expected_updated_at):
            return {"ok": False, "reason": "conflict_stale", "current_updated_at": cur["updated_at"] if cur else None}
        if cur is not None:
            conn.execute(
                "INSERT INTO handoff_history (project, content, saved_at) VALUES (?, ?, ?)",
                (proj, cur["content"], cur["updated_at"]),
            )
            new_ver = int(cur["version"]) + 1
        else:
            new_ver = 1
        conn.execute(
            """
            INSERT INTO handoffs (project, content, updated_at, version)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(project) DO UPDATE SET
                content = excluded.content,
                updated_at = excluded.updated_at,
                version = excluded.version
            """,
            (proj, content.strip(), now, new_ver),
        )
    return {"ok": True, "project": proj, "version": new_ver, "updated_at": now}
