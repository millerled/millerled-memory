"""Check native Hermes dialogue authority and background work origins."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3

from memory_sensitive import hermes_credential_ids

AUTOMATED_ORIGINS = ('cron', 'kanban', 'subagent', 'tool')
# Hermes SessionDB stores these exact runtime markers with role='user'.
RUNTIME_USER_NOTICES = (
    "You've reached the maximum number of tool-calling iterations allowed. Please provide a final response "
    "summarizing what you've found and accomplished so far, without calling any more tools.",
    'Continue from the compressed conversation context above. This marker exists because no human user turn was available.',
    'Continue from the compressed conversation context above. This marker exists because the compacted '
    'transcript contained no preserved user turn.',
)
RUNTIME_NOTICE_SLOTS = ','.join('?' for _ in RUNTIME_USER_NOTICES)


def available_fields(columns, fields):
    return ','.join(name if name in columns else 'NULL AS ' + name for name in fields)


def session_issue(session):
    if session is None:
        return 'missing_source'
    hidden, source, parent = session
    if hidden:
        return 'hidden_source'
    if source in AUTOMATED_ORIGINS or parent:
        return 'background_or_child'
    return None


def dialogue_issue(row):
    if row['active'] == row['compacted'] == 0:
        return 'rewound_source'
    if (row['role'] not in ('user', 'assistant') or row['display_kind'] not in (None, 'steer')
            or row['_compressed_summary'] or not isinstance(row['content'], str) or not row['content'].strip()):
        return 'outside_dialogue'
    if row['role'] == 'user' and row['content'] in RUNTIME_USER_NOTICES:
        return 'outside_dialogue'
    return None


def verify_hermes_turn(index, namespace, sid, turn_id, observed_at, content, *, expected_source=None):
    """Recheck a Windows or Linux Hermes import against its bound live source."""
    if not isinstance(turn_id, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', turn_id):
        return False
    message_id = int(turn_id)
    if message_id >= 2**63:
        return False
    try:
        checkpoint = index.execute('SELECT source_path,file_identity,selector,last_id FROM hermes_sync WHERE namespace=?',
                                   (namespace,)).fetchone()
        if not checkpoint or type(checkpoint[3]) is not int or checkpoint[3] < message_id:
            return False
        path = Path(checkpoint[0]).resolve(strict=True)
        stat = path.stat()
        if (not path.is_file() or not stat.st_ino or f'{stat.st_dev}:{stat.st_ino}' != checkpoint[1]
                or expected_source is not None and not path.samefile(expected_source)):
            return False
        selector = json.loads(checkpoint[2])
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)) as native:
            native.row_factory = sqlite3.Row
            native.execute('BEGIN')
            session_cols = {row[1] for row in native.execute('PRAGMA table_info(sessions)')}
            meta = available_fields(session_cols, ('hidden', 'source', 'parent_session_id'))
            session = native.execute('SELECT ' + meta + ' FROM sessions WHERE id=?', (sid,)).fetchone()
            if session_issue(session) or selector not in (['id', sid], ['source', session['source']]):
                return False
            message_cols = {row[1] for row in native.execute('PRAGMA table_info(messages)')}
            meta = available_fields(message_cols, ('active', 'compacted', 'display_kind', '_compressed_summary'))
            row = native.execute('SELECT role,content,timestamp,' + meta +
                                 " FROM messages WHERE session_id=? AND id=? AND role='user'", (sid, message_id)).fetchone()
            if (not row or dialogue_issue(row) or row['content'] != content or type(row['timestamp']) not in (int, float)
                    or datetime.fromtimestamp(row['timestamp'], timezone.utc) != datetime.fromisoformat(observed_at)
                    or hermes_credential_ids(native, [message_id])):
                return False
        current = path.stat()
        return (stat.st_dev, stat.st_ino) == (current.st_dev, current.st_ino)
    except (TypeError, ValueError, OSError, OverflowError, sqlite3.Error):
        return False
