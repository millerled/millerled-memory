"""Preview, replace, and recover a project handoff in the local Memory Hub."""

from datetime import datetime, timezone

from memory_sensitive import CredentialContentError, contains_credential


def handoff_age(updated_at, *, now=None):
    """Flag old project status separately from evidence verification."""
    review_after_days = 30
    try:
        updated = datetime.fromisoformat(updated_at)
        seconds = ((now or datetime.now(timezone.utc)) - updated).total_seconds()
        age_days = int(seconds // 86400) if seconds >= 0 else None
    except (TypeError, ValueError):
        age_days = None
    return {'age_days': age_days, 'review_after_days': review_after_days,
            'review_due': age_days is None or age_days >= review_after_days}


def _read_current(db, project):
    row = db.execute(
        "SELECT content, updated_at FROM handoffs WHERE project=?", (project,),
    ).fetchone()
    return dict(row) if row is not None else None


def _describe(project, content, current):
    return {
        "project": project,
        "updated_at": current["updated_at"] if current else None,
        "current_chars": len(current["content"]) if current else 0,
        "proposed_chars": len(content),
        "changed": current is None or current["content"] != content,
    }


def _validate(project, content):
    if not project.strip():
        raise ValueError("A concrete project is required")
    if not content.strip() or len(content) > 10_000:
        raise ValueError("A handoff must contain between 1 and 10000 characters")
    if contains_credential(content):
        raise CredentialContentError('Handoff contains a credential pattern')


def preview_handoff(hub, project, content):
    _validate(project, content)
    with hub.read_connect() as db:
        current = _read_current(db, project)
    return {"status": "preview", **_describe(project, content, current)}


def apply_handoff(hub, project, content, *, expected_updated_at):
    _validate(project, content)
    if not hub.database.is_file():
        raise FileNotFoundError("Memory Hub index is unavailable")
    from memory_io import FileLock

    with FileLock(hub.root / "hub.lock", timeout=0), hub.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = _read_current(db, project)
        result = _describe(project, content, current)
        if result["updated_at"] != expected_updated_at:
            return {"status": "conflict", **result, "expected_updated_at": expected_updated_at}
        if not result["changed"]:
            return {"status": "unchanged", **result}

        updated_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        if current:
            if updated_at == current["updated_at"]:
                raise RuntimeError("Handoff version did not advance")
            db.execute(
                "CREATE TABLE IF NOT EXISTS handoff_history ("
                "project TEXT NOT NULL, updated_at TEXT NOT NULL, content TEXT NOT NULL, "
                "archived_at TEXT NOT NULL, PRIMARY KEY(project, updated_at))",
            )
            db.execute(
                "INSERT INTO handoff_history (project, updated_at, content, archived_at) "
                "VALUES (?, ?, ?, ?)",
                (project, current["updated_at"], current["content"], updated_at),
            )
        db.execute(
            "INSERT INTO handoffs (project, content, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(project) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at",
            (project, content, updated_at),
        )
    return {"status": "updated", "project": project, "updated_at": updated_at,
            "archived_updated_at": result["updated_at"]}


def _has_history(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='handoff_history'",
    ).fetchone() is not None


def list_handoff_history(hub, project):
    with hub.read_connect() as db:
        if not _has_history(db):
            return []
        return [dict(row) for row in db.execute(
            "SELECT updated_at, archived_at, length(content) AS chars "
            "FROM handoff_history WHERE project=? ORDER BY rowid DESC", (project,),
        )]


def read_handoff_version(hub, project, updated_at):
    with hub.read_connect() as db:
        if _has_history(db):
            row = db.execute(
                "SELECT content FROM handoff_history WHERE project=? AND updated_at=?",
                (project, updated_at),
            ).fetchone()
            if row is not None:
                return row["content"]
    raise ValueError("Archived handoff version was not found")
