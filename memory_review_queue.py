"""Keep local review state and human/agent notes separate from memory facts."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import re
import sqlite3

from memory_rumination import inspect_memory


SCHEMA = '''
    CREATE TABLE IF NOT EXISTS findings(
        id INTEGER PRIMARY KEY, lane TEXT NOT NULL, issue_key TEXT NOT NULL,
        detail TEXT NOT NULL, state TEXT NOT NULL, first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL, not_seen_since TEXT, occurrences INTEGER NOT NULL,
        UNIQUE(lane, issue_key));
    CREATE TABLE IF NOT EXISTS review_notes(
        id INTEGER PRIMARY KEY, finding_id INTEGER NOT NULL REFERENCES findings(id),
        created_at TEXT NOT NULL, note TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS batch_retries(
        finding_id INTEGER NOT NULL REFERENCES findings(id),
        failure_at TEXT NOT NULL, batch TEXT NOT NULL, completed_at TEXT,
        PRIMARY KEY(finding_id,failure_at));
'''
INCOMPLETE_SOURCE_CHECK = (
    'budget_exhausted', 'candidate_pool_incomplete', 'omitted_unavailable_sources',
    'omitted_changed_sources', 'omitted_outside_inputs', 'rejected_depth',
)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def queue_path(hub):
    path = (hub.root / 'rumination.sqlite').resolve()
    if path.parent != hub.root.resolve() or path.is_relative_to(hub.vault.resolve()):
        raise ValueError('The review queue must be outside the Obsidian vault')
    if path == hub.database.resolve():
        raise ValueError('Review queue and memory index must be separate')
    return path


def _connect(hub, *, write=False):
    path = queue_path(hub)
    if write and not hub.database.is_file():
        raise ValueError('Memory index is unavailable')
    db = sqlite3.connect(path if write else path.as_uri() + '?mode=ro', uri=not write, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return closing(db)


def _safe_label(raw, default):
    return raw if isinstance(raw, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', raw) else default


def _maintenance_issues(hub):
    """Read the most recent existing daily receipt without starting extraction."""
    try:
        receipt = json.loads((hub.home / 'memory/daily_status.json').read_text(encoding='utf-8-sig'))
        if (receipt['status'] not in ('ok', 'error') or
                not isinstance(receipt.get('finished_at'), str) or not receipt['finished_at']):
            return False, []
        knowledge = receipt['phases']['knowledge']
        if knowledge['status'] not in ('ok', 'partial', 'error'):
            return False, []
        analysis = knowledge.get('analysis') or {}
        errors = analysis.get('errors', [])
        if not isinstance(errors, list) or any(not isinstance(item, dict) for item in errors):
            return False, []
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False, []
    if not errors and knowledge['status'] != 'ok':
        errors = [{'stage': 'knowledge', 'error_type': knowledge.get('error_type', 'PartialAnalysis')}]
    issues = []
    for error in errors:
        stage = _safe_label(error.get('stage'), 'knowledge')
        error_type = _safe_label(error.get('error_type'), 'Unknown')
        issues.append({
            'kind': 'maintenance_failure', 'record_ids': [], 'stage': stage, 'reason': error_type,
            'source_id': _safe_label(error.get('source_id'), None),
            'pending_units': analysis.get('pending_units') if type(analysis.get('pending_units')) is int else None,
            'receipt_finished_at': receipt['finished_at'],
            'next_action': 'check_extractor_timeout' if stage == 'extract' and error_type == 'TimeoutError'
            else 'review_maintenance_receipt',
        })
    # A partial or skipped run provides observations, but cannot clear old
    # extraction failures that it might not have attempted.
    complete = knowledge['status'] == 'ok' and not errors and analysis.get('pending_units') == 0
    return complete, issues


def _issue_key(issue):
    return _dump([issue['kind'], issue.get('record_ids', []), issue.get('entity_ids', []),
                  issue.get('edge'), issue.get('stage'), issue.get('source_id')])


def _reconcile(db, lane, issues, complete, now, *, recovered=()):
    previous = {r['issue_key']: r for r in db.execute('SELECT * FROM findings WHERE lane=?', (lane,))}
    observed = {_issue_key(issue): issue for issue in issues}
    counts = dict(new=0, still_open=0, reopened=0, not_seen=0)
    for key, issue in observed.items():
        old = previous.get(key)
        if old is None:
            db.execute(
                "INSERT INTO findings(lane,issue_key,detail,state,first_seen,last_seen,occurrences) "
                "VALUES(?,?,?,'open',?,?,1)", (lane, key, _dump(issue), now, now))
            counts['new'] += 1
        else:
            db.execute("UPDATE findings SET detail=?,state='open',last_seen=?,not_seen_since=NULL,"
                       'occurrences=occurrences+1 WHERE id=?', (_dump(issue), now, old['id']))
            counts['still_open' if old['state'] == 'open' else 'reopened'] += 1
    missing = [(now, row['id']) for key, row in previous.items()
               if key not in observed and row['state'] == 'open' and (complete or key in recovered)]
    db.executemany("UPDATE findings SET state='not_seen',not_seen_since=? WHERE id=?", missing)
    counts['not_seen'] = len(missing)
    return {'complete': complete, **counts}


def refresh_queue(hub, *, limit=100):
    if not 1 <= limit <= 500:
        raise ValueError('Issue limit must be 1–500')
    with _connect(hub, write=True) as db, db:
        tables = {row['name'] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if tables and tables not in ({'findings', 'review_notes'}, {'findings', 'review_notes', 'batch_retries'}):
            raise ValueError('Review queue path contains an unrelated database')
        db.executescript(SCHEMA)
        # Serialize observation and reconciliation so an older scan cannot
        # overwrite a newer one just because it finished writing later.
        db.execute('BEGIN IMMEDIATE')
        result = inspect_memory(hub, limit=None)
        maintenance_complete, maintenance = _maintenance_issues(hub)
        from memory_batch_retry import verified_recovery_keys

        recovered = verified_recovery_keys(hub, db, maintenance)
        maintenance = [item for item in maintenance if _issue_key(item) not in recovered]
        checked = result['source_validation']
        records_complete = bool(result['records_scanned']) and not any(
            checked.get(key) for key in INCOMPLETE_SOURCE_CHECK)
        now = _now()
        records = _reconcile(db, 'records', result['issues'], records_complete, now)
        receipts = _reconcile(db, 'maintenance', maintenance, maintenance_complete, now, recovered=recovered)
        open_count = db.execute("SELECT count(*) FROM findings WHERE state='open'").fetchone()[0]
    result['issues_omitted'] = max(0, len(result['issues']) - limit)
    result['issues'] = result['issues'][:limit]
    result['queue'] = {'path': str(queue_path(hub)), 'records': records, 'maintenance': receipts,
                       'maintenance_issue_counts': dict(Counter(item['kind'] for item in maintenance)),
                       'open': open_count}
    return result


def _finding(row):
    item = dict(row)
    item.pop('issue_key')
    item['detail'] = json.loads(item['detail'])
    return item


def list_queue(hub, *, state='open', case=None, limit=100):
    if state not in ('open', 'not_seen', 'all') or not 1 <= limit <= 500:
        raise ValueError('Invalid queue filters')
    if not queue_path(hub).exists():
        if case is not None:
            raise ValueError('Review case not found')
        return {'counts': {}, 'findings': [], 'omitted': 0}
    with _connect(hub) as db:
        if case is not None:
            row = db.execute('SELECT * FROM findings WHERE id=?', (case,)).fetchone()
            if row is None:
                raise ValueError('Review case not found')
            notes = db.execute('SELECT id,created_at,note FROM review_notes WHERE finding_id=? ORDER BY id', (case,))
            return {'finding': _finding(row), 'notes': [dict(note) for note in notes]}
        counts = dict(db.execute('SELECT state,count(*) FROM findings GROUP BY state').fetchall())
        where, params = ('', []) if state == 'all' else (' WHERE state=?', [state])
        rows = db.execute('SELECT * FROM findings' + where + ' ORDER BY id LIMIT ?', [*params, limit]).fetchall()
        total = sum(counts.values()) if state == 'all' else counts.get(state, 0)
        return {'counts': counts, 'findings': [_finding(row) for row in rows],
                'omitted': max(0, total-len(rows))}


def record_note(hub, case, note):
    note = note.strip()
    if not note or len(note) > 4000:
        raise ValueError('Review note must contain 1–4000 characters')
    if not queue_path(hub).is_file():
        raise ValueError('Review case not found')
    with _connect(hub, write=True) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM findings WHERE id=?', (case,)).fetchone():
            raise ValueError('Review case not found')
        existing = db.execute('SELECT id FROM review_notes WHERE finding_id=? AND note=?',
                              (case, note)).fetchone()
        if existing:
            return {'case': case, 'note_id': existing['id'], 'unchanged': True, 'memory_record_writes': 0}
        cursor = db.execute('INSERT INTO review_notes(finding_id,created_at,note) VALUES(?,?,?)',
                            (case, _now(), note))
        return {'case': case, 'note_id': cursor.lastrowid, 'unchanged': False, 'memory_record_writes': 0}
