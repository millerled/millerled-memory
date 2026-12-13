"""Measured task outcomes, separate from legacy rehearsal and hook signals."""
from datetime import datetime, timezone
import re
from typing import Literal, get_args

from .store import db_session
from .write_gate import has_credential

TaskOutcome = Literal["helpful", "unused", "misleading", "stale", "unknown"]
EvidenceKind = Literal["user_confirmation", "verified_task_result", "not_applied", "insufficient"]
OUTCOMES = get_args(TaskOutcome)
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_KEY = "actor=? AND session_id=? AND project=? AND task_id=? AND record_id=?"


def task_context(actor, session, project, task_id):
    """Require an explicit task and project; an anonymous session cannot be paired."""
    actor, session, project, task_id = (str(v or "").strip() for v in (actor, session, project, task_id))
    if (actor in ("", "unknown-agent") or session in ("", "default") or not project
            or not _REFERENCE.fullmatch(task_id) or any(len(v) > 200 for v in (actor, session, project))
            or any(has_credential(v) for v in (actor, session, project, task_id))):
        return None
    return actor, session, project, task_id


def expose(store, context, items):
    """Keep original returned IDs, even if a provisional memory is later promoted."""
    ids = {it["id"] for it in items if it.get("project") == context[2]}
    if not ids:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    with db_session(store.connect_usage) as db:
        db.executemany("""INSERT OR IGNORE INTO task_feedback
            (actor,session_id,project,task_id,record_id,exposed_at) VALUES (?,?,?,?,?,?)""",
            ((*context, rid, now) for rid in ids))
    return len(ids)


def acknowledge(store, context, ids, outcome, evidence_kind, evidence_ref):
    if context is None:
        return {"ok": False, "reason": "explicit_task_session_project_required"}
    evidence_ref = (evidence_ref or "").strip()
    if outcome in ("helpful", "misleading", "stale"):
        valid = (evidence_kind in ("user_confirmation", "verified_task_result")
                 and _REFERENCE.fullmatch(evidence_ref) and not has_credential(evidence_ref))
    else:
        valid = ((outcome, evidence_kind) in (("unused", "not_applied"), ("unknown", "insufficient"))
                 and not evidence_ref)
    if not valid:
        return {"ok": False, "reason": "outcome_evidence_required_or_invalid"}
    ids = tuple(dict.fromkeys(r.strip() for r in ids if r.strip()))[:20]
    if not ids:
        return {"ok": False, "reason": "no_records"}
    now = datetime.now(timezone.utc).isoformat()
    result = dict(newly_recorded=0, resolved_unknown=0, deduplicated=0, not_exposed=0, conflicting=0)
    verdict = (outcome, evidence_kind, evidence_ref)
    with db_session(store.connect_usage) as db:
        db.execute("BEGIN IMMEDIATE")
        for rid in ids:
            key = (*context, rid)
            old = db.execute(f"SELECT outcome,evidence_kind,evidence_ref FROM task_feedback WHERE {_KEY}", key).fetchone()
            if old is None:
                result["not_exposed"] += 1
            elif old[0] is None or (old[0] == "unknown" and outcome != "unknown"):
                db.execute(f"""UPDATE task_feedback SET outcome=?,evidence_kind=?,evidence_ref=?,assessed_at=?
                    WHERE {_KEY}""", (*verdict, now, *key))
                result["newly_recorded" if old[0] is None else "resolved_unknown"] += 1
            else:
                result["deduplicated" if tuple(old) == verdict else "conflicting"] += 1
    return {"ok": not (result["not_exposed"] or result["conflicting"]), **result}
