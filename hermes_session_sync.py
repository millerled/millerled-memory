"""Incremental, read-only capture of Hermes conversation text."""

from contextlib import closing
from datetime import datetime, timezone
from itertools import islice
import json
import re
import sqlite3

from hermes_origins import AUTOMATED_ORIGINS, RUNTIME_NOTICE_SLOTS, RUNTIME_USER_NOTICES
from session_memory import ARCHIVE_SOURCE_CHANGED, SessionMemory


REWOUND = 'm.active=0 AND m.compacted=0'
HIDDEN_SESSION_TABLE = '''CREATE TABLE IF NOT EXISTS hermes_hidden_sessions(
    namespace TEXT NOT NULL, session_id TEXT NOT NULL, replay_after_id INTEGER NOT NULL,
    replay_through_id INTEGER, PRIMARY KEY(namespace,session_id)) WITHOUT ROWID'''
RESET_HIDDEN_SESSION = '''INSERT INTO hermes_hidden_sessions VALUES(?,?,0,NULL)
    ON CONFLICT(namespace,session_id) DO UPDATE SET replay_after_id=0,replay_through_id=NULL
    WHERE replay_through_id IS NOT NULL'''


class HermesSyncError(ValueError):
    """A sync precondition failed. Messages contain no source text."""


def file_identity(path):
    stat = path.stat()
    if not stat.st_ino:
        raise HermesSyncError('Source filesystem does not expose a stable file identity')
    return f'{stat.st_dev}:{stat.st_ino}'


def _watermark(db):
    table = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'").fetchone()
    if not table or not re.search(r'\bid\s+INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b', table[0], re.I):
        raise HermesSyncError('Expected Hermes messages.id INTEGER PRIMARY KEY AUTOINCREMENT')
    sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()
    high_water = sequence[0] if sequence else 0
    last_row = db.execute('SELECT max(id) FROM messages').fetchone()[0]
    if type(high_water) is not int or high_water < max(last_row or 0, 0):
        raise HermesSyncError('Invalid Hermes message sequence')
    return high_water


def _rows(db, namespace, selector, start, stop, *, supports_rewind):
    column, value = selector
    # column comes from the validated selector below, and values are parameters.
    visibility = f'AND NOT COALESCE(({REWOUND}),0) ' if supports_rewind else ''
    for row in db.execute(
        'SELECT m.id, m.session_id, m.role, m.timestamp, m.content '
        'FROM messages m JOIN sessions s ON s.id=m.session_id '
        'WHERE m.id>? AND m.id<=? AND m.role IN (\'user\', \'assistant\') '
        "AND typeof(m.content)='text' AND (m.display_kind IS NULL OR m.display_kind='steer') "
        f"AND NOT (m.role='user' AND m.content COLLATE BINARY IN ({RUNTIME_NOTICE_SLOTS})) "
        f'AND m._compressed_summary=0 AND s.hidden=0 AND s.{column}=? {visibility}ORDER BY m.id',
        (start, stop, *RUNTIME_USER_NOTICES, value),
    ):
        message_id, session_id, role, timestamp, content = row
        try:
            observed = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise HermesSyncError('Invalid Hermes message timestamp in selected batch') from exc
        yield {'namespace': namespace, 'session_id': session_id, 'turn_id': str(message_id),
               'ordinal': message_id, 'observed_at': observed, 'speaker': role, 'content': content}


def _excluded_origin(db, selector):
    column, value = selector
    if column == 'id':
        session = db.execute('SELECT source FROM sessions WHERE id=?', (value,)).fetchone()
        value = session[0] if session else None
    return value if value in AUTOMATED_ORIGINS else None


def _suspend_automated_turns(db, namespace):
    rows = db.execute('SELECT namespace,session_id,turn_id,ordinal,observed_at,? AS speaker,\'\' AS content '
                      'FROM turns WHERE namespace=? AND speaker IN (\'user\',\'assistant\') ORDER BY id',
                      (ARCHIVE_SOURCE_CHANGED, namespace)).fetchall()
    return SessionMemory.write_turns(db, map(dict, rows), native_namespace=namespace)


def _scan_stop(db, start, ceiling, batch_size, *, session_id=None):
    where, values = 'id>? AND id<=?', [start, ceiling]
    if session_id is not None:
        where += ' AND session_id=?'
        values.append(session_id)
    boundary = db.execute('SELECT id FROM messages WHERE ' + where + ' ORDER BY id LIMIT 1 OFFSET ?',
                          [*values, batch_size - 1]).fetchone()
    return boundary[0] if boundary else ceiling


def _suspend_runtime_notices(original, target, namespace):
    rows = target.execute("SELECT namespace,session_id,turn_id,ordinal,observed_at,content FROM turns "
                          "WHERE namespace=? AND speaker='user' "
                          f'AND content COLLATE BINARY IN ({RUNTIME_NOTICE_SLOTS}) ORDER BY id',
                          (namespace, *RUNTIME_USER_NOTICES)).fetchall()
    suspended = []
    for row in rows:
        if original.execute("SELECT 1 FROM messages WHERE id=? AND session_id=? AND role='user' "
                            "AND content COLLATE BINARY=?", (row['turn_id'], row['session_id'], row['content'])).fetchone():
            suspended.append({**dict(row), 'speaker': ARCHIVE_SOURCE_CHANGED, 'content': ''})
    return SessionMemory.write_turns(target, suspended, native_namespace=namespace)['updated']


def _reconcile_visibility(original, target, namespace, selector, last_id, batch_size, *,
                          supports_rewind, backfill):
    target.execute(HIDDEN_SESSION_TABLE)
    column, value = selector
    sessions = dict(original.execute(f'SELECT id,hidden FROM sessions WHERE {column}=?', (value,)))
    suspended = 0
    for sid, hidden in sessions.items():
        if hidden == 0:
            continue
        target.execute(RESET_HIDDEN_SESSION, (namespace, sid))
        rows = target.execute('SELECT namespace,session_id,turn_id,ordinal,observed_at,? AS speaker,\'\' AS content '
                              "FROM turns WHERE namespace=? AND session_id=? AND speaker IN ('user','assistant')",
                              (ARCHIVE_SOURCE_CHANGED, namespace, sid)).fetchall()
        suspended += SessionMemory.write_turns(target, map(dict, rows), native_namespace=namespace)['updated']

    queued = [row for row in target.execute(
        'SELECT session_id,replay_after_id,replay_through_id FROM hermes_hidden_sessions '
        'WHERE namespace=? ORDER BY session_id', (namespace,)) if sessions.get(row['session_id']) == 0]
    if not backfill or not queued:
        return suspended, {}, False
    sid, start, ceiling = queued[0]
    # Freeze the old range on first unhide. New IDs continue on the main cursor.
    if ceiling is None:
        ceiling = last_id
    stop = _scan_stop(original, start, ceiling, batch_size, session_id=sid)
    counts = SessionMemory.write_turns(target, _rows(original, namespace, ('id', sid), start, stop,
                                                   supports_rewind=supports_rewind), native_namespace=namespace)
    if stop < ceiling:
        target.execute('UPDATE hermes_hidden_sessions SET replay_after_id=?,replay_through_id=? '
                       'WHERE namespace=? AND session_id=?', (stop, ceiling, namespace, sid))
    else:
        target.execute('DELETE FROM hermes_hidden_sessions WHERE namespace=? AND session_id=?', (namespace, sid))
    return suspended, counts, stop < ceiling or len(queued) > 1


def _rewound_rows(original, target, namespace, selector, checkpoint):
    if not target.execute("SELECT 1 FROM turns WHERE namespace=? AND speaker IN ('user','assistant') LIMIT 1",
                          (namespace,)).fetchone():
        return
    column, value = selector
    marked = iter(original.execute('SELECT m.session_id,CAST(m.id AS TEXT) FROM messages m '
                                   'JOIN sessions s ON s.id=m.session_id '
                                   f"WHERE s.{column}=? AND m.id<=? AND m.role IN ('user','assistant') AND {REWOUND}",
                                   (value, checkpoint)))
    while keys := list(islice(marked, 250)):
        placeholders = ','.join('(?,?)' for _ in keys)
        # A matching source flag only suspends the same native identity in this bound index.
        rows = target.execute(f'WITH marked(session_id,turn_id) AS (VALUES {placeholders}) '
                              "SELECT t.namespace,t.session_id,t.turn_id,t.ordinal,t.observed_at,? AS speaker,'' AS content "
                              'FROM marked JOIN turns t ON t.namespace=? AND t.session_id=marked.session_id '
                              "AND t.turn_id=marked.turn_id WHERE t.speaker IN ('user','assistant')",
                              [*(item for key in keys for item in key), ARCHIVE_SOURCE_CHANGED, namespace]).fetchall()
        yield from map(dict, rows)


def sync_hermes(database, source, namespace, *, channel=None, session_id=None, batch_size=1000,
                replay_after_id=None):
    """Commit one source snapshot range and its checkpoint together."""
    if not namespace.strip() or bool(channel) == bool(session_id):
        raise HermesSyncError('Specify a namespace and exactly one Hermes source selector')
    if not 1 <= batch_size <= 10000 or (replay_after_id is not None and replay_after_id < 0):
        raise HermesSyncError('Invalid batch size or replay cursor')
    selector = ('source', channel) if channel else ('id', session_id)
    source = source.resolve(strict=True)
    store = SessionMemory(database)
    if store.path == source or (store.path.exists() and store.path.samefile(source)):
        raise HermesSyncError('Source and target must be separate databases')
    identity = file_identity(source)
    binding = (str(source), identity, json.dumps(selector, ensure_ascii=False))
    with store.connect(write=True) as target:
        existing = target.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        tables = {row[0] for row in existing}
        if tables and not {'turns', 'turn_revisions', 'turns_fts'} <= tables:
            raise HermesSyncError('Target already contains an unrelated SQLite database')
        store.initialize(target)
        target.execute('BEGIN IMMEDIATE')
        if target.execute('SELECT 1 FROM session_collections WHERE namespace=?', (namespace,)).fetchone():
            raise HermesSyncError('Namespace already belongs to an automatic transcript collection')
        checkpoint = target.execute('SELECT * FROM hermes_sync WHERE namespace=?', (namespace,)).fetchone()
        last_id = 0
        if checkpoint:
            if tuple(checkpoint[key] for key in ('source_path', 'file_identity', 'selector')) != binding:
                raise HermesSyncError('Source file or selector changed. Use a new namespace')
            last_id = checkpoint['last_id']
        elif target.execute('SELECT 1 FROM turns WHERE namespace=? UNION ALL '
                            'SELECT 1 FROM session_withdrawals WHERE namespace=? LIMIT 1',
                            (namespace, namespace)).fetchone():
            raise HermesSyncError('Namespace already contains turns from another importer')
        if replay_after_id is not None and (not checkpoint or replay_after_id > last_id):
            raise HermesSyncError('Replay requires an existing checkpoint and a cursor at or below it')

        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=5)) as original:
            original.execute('BEGIN')
            high_water = _watermark(original)
            if high_water < last_id:
                raise HermesSyncError('Hermes message sequence moved backwards. Use a new namespace')
            start = last_id if replay_after_id is None else replay_after_id
            ceiling = high_water if replay_after_id is None else last_id
            excluded_origin = _excluded_origin(original, selector)
            rewound = hidden = notices = 0
            restored = {}
            more_visibility = False
            if excluded_origin is not None:
                stop = ceiling
                counts = _suspend_automated_turns(target, namespace)
            else:
                if checkpoint:
                    notices = _suspend_runtime_notices(original, target, namespace)
                columns = {row[1] for row in original.execute('PRAGMA table_info(messages)')}
                supports_rewind = {'active', 'compacted'} <= columns
                hidden, restored, more_visibility = _reconcile_visibility(
                    original, target, namespace, selector, last_id, batch_size,
                    supports_rewind=supports_rewind, backfill=replay_after_id is None)
                if supports_rewind and last_id:
                    changes = store.write_turns(target, _rewound_rows(original, target, namespace, selector, last_id),
                                                native_namespace=namespace)
                    rewound = changes['updated']
                stop = _scan_stop(original, start, ceiling, batch_size)
                counts = store.write_turns(target, _rows(original, namespace, selector, start, stop,
                                                       supports_rewind=supports_rewind),
                                           native_namespace=namespace)
                for key, count in restored.items():
                    counts[key] = counts.get(key, 0) + count
                counts['updated'] += rewound + hidden + notices
            if file_identity(source) != identity:
                raise HermesSyncError('Hermes source changed during the scan')

        if replay_after_id is None:
            last_id = stop
            target.execute(
                'INSERT INTO hermes_sync VALUES(?,?,?,?,?,?) '
                'ON CONFLICT(namespace) DO UPDATE SET last_id=excluded.last_id,synced_at=excluded.synced_at',
                (namespace, *binding, last_id, datetime.now(timezone.utc).isoformat()),
            )
    result = {'status': 'ok', 'namespace': namespace, 'mode': 'incremental' if replay_after_id is None else 'replay',
              'scanned_after_id': start, 'scanned_through_id': stop, 'checkpoint': last_id,
              'source_high_water': high_water, 'more': stop < ceiling or more_visibility, **counts}
    if excluded_origin is not None:
        result['excluded_origin'] = excluded_origin
    if rewound:
        result['rewound_suspended'] = rewound
    if hidden:
        result['hidden_suspended'] = hidden
    if notices:
        result['runtime_notices_suspended'] = notices
    if restored:
        result['visibility_replay'] = restored
    return result
