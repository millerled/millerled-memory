"""Lossless SQLite session storage and bounded, query-dependent context selection."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from memory_sensitive import TURN_HAS_CREDENTIAL, register_credential_checks


STOPWORDS = set('a an the is are was were do does did what when where who how which of to in on at for and or with about has have had would could can me my i you'.split())
SESSION_TABLES = {'turns', 'turn_revisions', 'turns_fts'}
SESSION_SCHEMAS = (0, 1, 2, 3, 4, 5)
ARCHIVE_SOURCE_CHANGED = 'archive-source-changed'
CONTEXT_CANDIDATES = 100
FEDERATED_SCAN_LIMIT = 500
WINDOW_NEIGHBOR_DELAY = 6
OBSERVED_INSTANT = re.compile(r'\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\Z')
WITHDRAWAL_TABLE = '''CREATE TABLE IF NOT EXISTS session_withdrawals(
    namespace TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
    withdrawn_at TEXT NOT NULL, PRIMARY KEY(namespace,session_id,turn_id)) WITHOUT ROWID'''
IDENTITY_TABLE = '''CREATE TABLE IF NOT EXISTS session_index_identity(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT NOT NULL CHECK(length(identity)=32))'''
INSERT_IDENTITY = 'INSERT OR IGNORE INTO session_index_identity VALUES(1,?)'


def terms(text):
    words = re.findall(r'[a-z0-9_]+', text.lower())
    for run in re.findall(r'[\u3400-\u9fff]+', text):
        words.extend(run[i:i+2] for i in range(len(run)-1))
    return list(dict.fromkeys(word for word in words if word not in STOPWORDS))


def header(row, federated=False):
    namespace = row['namespace'] + '/' if federated else ''
    return f"[{namespace}{row['session_id']}/{row['turn_id']} | {row['observed_at']} | {row['speaker']}]\n"


def render(row):
    return header(row) + row['content'] + '\n'


def turn_reference(row, federated=False):
    reference = {key: row[key] for key in ('session_id', 'turn_id', 'revision')}
    if federated:
        reference['namespace'] = row['namespace']
    return reference


def copied_passage(row):
    observed = row['observed_at']
    if OBSERVED_INSTANT.fullmatch(observed):
        try:
            datetime.fromisoformat(observed)
        except ValueError:
            pass
        else:
            return row['speaker'], observed, row['content']
    return (row['id'],)


def session_scope(namespace):
    namespaces = (namespace,) if isinstance(namespace, str) else tuple(namespace or ())
    if not 1 <= len(namespaces) <= 16 or any(
        not isinstance(name, str) or not name.strip() for name in namespaces
    ) or len(set(namespaces)) != len(namespaces):
        raise ValueError('Supply 1–16 distinct, non-empty session namespaces')
    return namespaces


def matching_excerpt(content, query, size):
    words = sorted(terms(query)[:64], key=len, reverse=True)
    if not words or size < 40:
        return None
    patterns = [rf'(?<![a-z0-9_]){re.escape(word)}(?![a-z0-9_])' if word.isascii() else re.escape(word)
                for word in words]
    match = re.search('|'.join(patterns), content, flags=re.IGNORECASE)
    if not match or match.end() - match.start() > size:
        return None
    start = min(max(0, match.start() - (size - len(match[0])) // 2), len(content) - size)
    return start, start + size


def _apply_withdrawal(db, scope, withdrawn_at):
    db.execute('INSERT OR IGNORE INTO session_withdrawals VALUES(?,?,?,?)', (*scope, withdrawn_at))
    where = 'namespace=? AND session_id=?' + (' AND turn_id=?' if scope[2] else '')
    args = scope if scope[2] else scope[:2]
    for row in db.execute('SELECT * FROM turns WHERE ' + where, args):
        db.execute('INSERT INTO turn_revisions VALUES(?,?,?)',
                   (row['id'], row['revision'], json.dumps(dict(row), ensure_ascii=False)))
    return db.execute('DELETE FROM turns WHERE ' + where, args).rowcount


class SessionMemory:
    def __init__(self, path):
        self.path = Path(path).resolve()

    @contextmanager
    def connect(self, *, write=False):
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path if write else self.path.as_uri() + '?mode=ro',
                             uri=not write, timeout=10)
        db.row_factory = sqlite3.Row
        register_credential_checks(db)
        try:
            with db:
                yield db
        finally:
            db.close()

    def ingest(self, rows, *, collection=None):
        with self.connect(write=True) as db:
            self.initialize(db)
            db.execute('BEGIN IMMEDIATE')
            if collection:
                self.bind_collection(db, collection)
            return self.write_turns(db, rows, collection_namespace=collection[0] if collection else None)

    @staticmethod
    def bind_collection(db, collection):
        namespace, *binding = collection
        current = db.execute('SELECT source_path, project_path, format FROM session_collections WHERE namespace=?',
                             (namespace,)).fetchone()
        if current is not None:
            if tuple(current) != tuple(binding):
                raise ValueError('Collection source, project or format changed. Use a new namespace')
            return
        bound = db.execute('SELECT 1 FROM hermes_sync WHERE namespace=? UNION ALL '
                           'SELECT 1 FROM turns WHERE namespace=? UNION ALL '
                           'SELECT 1 FROM session_withdrawals WHERE namespace=? LIMIT 1',
                           (namespace, namespace, namespace)).fetchone()
        if bound:
            raise ValueError('Collection requires a namespace without existing session turns')
        db.execute('INSERT INTO session_collections VALUES(?,?,?,?)', collection)

    @staticmethod
    def initialize(db):
        schema = db.execute('PRAGMA user_version').fetchone()[0]
        if schema not in SESSION_SCHEMAS:
            raise ValueError('Unsupported session schema')
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if tables and not SESSION_TABLES <= tables:
            raise ValueError('Target already contains an unrelated SQLite database')
        db.executescript('''
            CREATE TABLE IF NOT EXISTS turns(
              id INTEGER PRIMARY KEY, namespace TEXT NOT NULL, session_id TEXT NOT NULL,
              turn_id TEXT NOT NULL, ordinal INTEGER NOT NULL, observed_at TEXT NOT NULL,
              speaker TEXT NOT NULL, content TEXT NOT NULL, index_text TEXT NOT NULL,
              revision INTEGER NOT NULL, UNIQUE(namespace,session_id,turn_id));
            CREATE INDEX IF NOT EXISTS turns_scope ON turns(namespace,session_id,ordinal);
            CREATE TABLE IF NOT EXISTS turn_revisions(
              turn_key INTEGER NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,
              PRIMARY KEY(turn_key,revision));
            CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(index_text,content='turns',content_rowid='id');
            CREATE TRIGGER IF NOT EXISTS turns_insert AFTER INSERT ON turns BEGIN
              INSERT INTO turns_fts(rowid,index_text) VALUES(new.id,new.index_text); END;
            CREATE TRIGGER IF NOT EXISTS turns_delete AFTER DELETE ON turns BEGIN
              INSERT INTO turns_fts(turns_fts,rowid,index_text) VALUES('delete',old.id,old.index_text); END;
            CREATE TRIGGER IF NOT EXISTS turns_update AFTER UPDATE ON turns BEGIN
              INSERT INTO turns_fts(turns_fts,rowid,index_text) VALUES('delete',old.id,old.index_text);
              INSERT INTO turns_fts(rowid,index_text) VALUES(new.id,new.index_text); END;
            CREATE TABLE IF NOT EXISTS hermes_sync(
              namespace TEXT PRIMARY KEY, source_path TEXT NOT NULL, file_identity TEXT NOT NULL,
              selector TEXT NOT NULL, last_id INTEGER NOT NULL, synced_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS session_collections(
              namespace TEXT PRIMARY KEY, source_path TEXT NOT NULL, project_path TEXT NOT NULL,
              format TEXT NOT NULL);
        ''')
        db.execute(WITHDRAWAL_TABLE)
        if schema < 2 or SessionMemory.index_identity(db) is None:
            with db:
                db.execute('BEGIN IMMEDIATE')
                if SessionMemory.index_identity(db) is None:
                    SessionMemory.set_identity(db)
                if db.execute('PRAGMA user_version').fetchone()[0] < 2:
                    db.execute('PRAGMA user_version=2')

    @staticmethod
    def index_identity(db):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_index_identity'").fetchone():
            return None
        row = db.execute('SELECT identity FROM session_index_identity WHERE singleton=1').fetchone()
        if not row or not re.fullmatch('[a-f0-9]{32}', row[0]):
            raise ValueError('Session index identity is invalid')
        return row[0]

    @staticmethod
    def set_identity(db, identity=None):
        db.execute(IDENTITY_TABLE)
        db.execute(INSERT_IDENTITY, (identity or uuid4().hex,))

    def withdraw(self, namespace, session_id, turn_id=None, *, apply=False):
        """Withdraw a precise turn or session from current reads and subsequent replay."""
        if any(not isinstance(key, str) or not key.strip() for key in (namespace, session_id)) or (
            turn_id is not None and (not isinstance(turn_id, str) or not turn_id.strip())
        ):
            raise ValueError('Use an exact namespace, session ID and optional turn ID')
        if not self.path.is_file():
            raise ValueError('Session database is unavailable')
        scope = (namespace, session_id, turn_id or '')
        where = 'namespace=? AND session_id=?' + (' AND turn_id=?' if turn_id is not None else '')
        args = scope if turn_id is not None else scope[:2]
        with self.connect(write=apply) as db:
            db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            schema = db.execute('PRAGMA user_version').fetchone()[0]
            if not SESSION_TABLES <= tables or schema not in SESSION_SCHEMAS:
                raise ValueError('Unsupported session index schema')
            has_withdrawals = 'session_withdrawals' in tables
            existing = db.execute('SELECT 1 FROM session_withdrawals WHERE namespace=? AND session_id=? '
                                  "AND turn_id IN ('',?) LIMIT 1", scope).fetchone() if has_withdrawals else None
            if existing:
                return {'status': 'unchanged', 'namespace': namespace, 'session_id': session_id,
                        'turn_id': turn_id, 'turns': 0}
            count = db.execute('SELECT COUNT(*) FROM turns WHERE ' + where, args).fetchone()[0]
            if not count and not (turn_id is None and has_withdrawals and db.execute(
                    'SELECT 1 FROM session_withdrawals WHERE namespace=? AND session_id=? LIMIT 1', args).fetchone()):
                raise ValueError('The selected session or turn is unavailable')
            if apply:
                if self.index_identity(db) is None:
                    self.set_identity(db)
                db.execute(WITHDRAWAL_TABLE)
                _apply_withdrawal(db, scope, datetime.now(timezone.utc).isoformat())
                if schema < 3:
                    db.execute('PRAGMA user_version=3')
        return {'status': 'withdrawn' if apply else 'preview', 'namespace': namespace,
                'session_id': session_id, 'turn_id': turn_id, 'turns': count}

    @staticmethod
    def merge_withdrawals(db, markers):
        """Apply validated withdrawal markers in the caller's restore transaction."""
        removed = 0
        if markers:
            db.execute(WITHDRAWAL_TABLE)
            for namespace, sid, mid, date in markers:
                removed += _apply_withdrawal(db, (namespace, sid, mid), date)
            if db.execute('PRAGMA user_version').fetchone()[0] < 3:
                db.execute('PRAGMA user_version=3')
        return {'markers_checked': len(markers), 'turns_removed': removed}

    @staticmethod
    def write_turns(db, rows, *, native_namespace=None, collection_namespace=None):
        added = updated = unchanged = withdrawn = 0
        checked_namespaces = {}
        for row in rows:
            fields = ('namespace', 'session_id', 'turn_id', 'ordinal', 'observed_at', 'speaker', 'content')
            if (not isinstance(row, dict) or any(key not in row for key in fields)
                or any(not isinstance(row[key], str) for key in fields if key != 'ordinal')
                or type(row['ordinal']) is not int or row['ordinal'] < 0
                or any(not row[key].strip() for key in ('namespace', 'session_id', 'turn_id'))):
                raise ValueError('Invalid session turn')
            namespace = row['namespace']
            if collection_namespace is not None and namespace != collection_namespace:
                raise ValueError('Transcript row does not belong to its collection namespace')
            if namespace not in checked_namespaces:
                if namespace != native_namespace and db.execute(
                        'SELECT 1 FROM hermes_sync WHERE namespace=?', (namespace,)).fetchone():
                    raise ValueError('Namespace already belongs to a Hermes sync')
                if namespace != collection_namespace and db.execute(
                        'SELECT 1 FROM session_collections WHERE namespace=?', (namespace,)).fetchone():
                    raise ValueError('Namespace already belongs to an automatic transcript collection')
                checked_namespaces[namespace] = db.execute(
                    'SELECT 1 FROM session_withdrawals WHERE namespace=? LIMIT 1', (namespace,)).fetchone() is not None
            if checked_namespaces[namespace] and db.execute(
                'SELECT 1 FROM session_withdrawals WHERE namespace=? AND session_id=? '
                "AND turn_id IN ('',?) LIMIT 1", (namespace, row['session_id'], row['turn_id'])
            ).fetchone():
                withdrawn += 1
                continue
            old = db.execute('SELECT * FROM turns WHERE namespace=? AND session_id=? AND turn_id=?',
                             (row['namespace'], row['session_id'], row['turn_id'])).fetchone()
            if old and all(old[key] == row[key] for key in fields):
                unchanged += 1
                continue
            revision = old['revision'] + 1 if old else 1
            index_text = ('' if row['speaker'] == ARCHIVE_SOURCE_CHANGED
                          else ' '.join(terms(row['content'] + ' ' + row['speaker'])))
            if old:
                db.execute('INSERT INTO turn_revisions VALUES(?,?,?)',
                           (old['id'], old['revision'], json.dumps(dict(old), ensure_ascii=False)))
                db.execute('UPDATE turns SET ordinal=?,observed_at=?,speaker=?,content=?,index_text=?,revision=? WHERE id=?',
                           (row['ordinal'], row['observed_at'], row['speaker'], row['content'],
                            index_text, revision, old['id']))
                updated += 1
            else:
                db.execute('INSERT INTO turns(id,namespace,session_id,turn_id,ordinal,observed_at,speaker,content,index_text,revision) '
                           'VALUES(1+max(coalesce((SELECT max(id) FROM turns),0),'
                           'coalesce((SELECT max(turn_key) FROM turn_revisions),0)),?,?,?,?,?,?,?,?,?)',
                           tuple(row[key] for key in fields) + (index_text, revision))
                added += 1
        counts = {'added': added, 'updated': updated, 'unchanged': unchanged}
        if withdrawn:
            counts['withdrawn'] = withdrawn
        return counts

    def turns(self, namespace, session_id=None):
        with self.connect() as db:
            where, values = 'namespace=? AND speaker<>?', [namespace, ARCHIVE_SOURCE_CHANGED]
            if session_id is not None:
                where += ' AND session_id=?'
                values.append(session_id)
            return [dict(row) for row in db.execute('SELECT * FROM turns WHERE ' + where +
                                                   ' ORDER BY session_id,ordinal,turn_id', values)]

    def rank(self, namespace, query, *, limit=100):
        with self.connect() as db:
            db.execute('BEGIN')
            return self._rank(db, namespace, query, limit)

    @staticmethod
    def _rank(db, namespace, query, limit):
        return [dict(row) for row in SessionMemory._rank_rows(db, namespace, query, limit)]

    @staticmethod
    def _rank_rows(db, namespace, query, limit):
        namespaces = session_scope(namespace)
        if not query.strip() or not 1 <= limit <= 500:
            raise ValueError('Explicit query and a 1–500 candidate limit are required')
        words = terms(query)[:64]
        if not words:
            return []
        match = ' OR '.join('"' + word.replace('"', '""') + '"' for word in words)
        placeholders = ','.join('?' for _ in namespaces)
        statement = (
            'SELECT t.*,bm25(turns_fts) AS rank_score FROM turns_fts '
            f'JOIN turns t ON t.id=turns_fts.rowid WHERE turns_fts MATCH ? AND t.namespace IN ({placeholders}) ')
        order = 'ORDER BY rank_score,t.session_id,t.ordinal,t.namespace,t.turn_id LIMIT ?'
        headroom = limit + 20
        prefix = db.execute(statement + order, (match, *namespaces, headroom)).fetchall()
        if not prefix:
            return []
        slots = ','.join('?' for _ in prefix)
        excluded = {row[0] for row in db.execute(
            f'SELECT t.id FROM turns t WHERE t.id IN ({slots}) AND {TURN_HAS_CREDENTIAL}',
            [row['id'] for row in prefix])}
        clean = [row for row in prefix if row['id'] not in excluded]
        if len(clean) >= limit or len(prefix) < headroom:
            return clean[:limit]
        return db.execute(statement + f'AND NOT {TURN_HAS_CREDENTIAL} ' + order, (match, *namespaces, limit))

    def context(self, namespace, query, *, budget_chars=6000, strategy='bm25', ranked=None, excerpts=False):
        if strategy not in ('bm25', 'session', 'window') or not 100 <= budget_chars <= 200000:
            raise ValueError('Invalid strategy or character budget')
        namespaces = session_scope(namespace)
        federated = len(namespaces) > 1
        groups = {}
        windows = {}
        scan_capped = False
        with self.connect() as db:
            db.execute('BEGIN')
            hits = ranked if ranked is not None else self._rank(db, namespaces, query, CONTEXT_CANDIDATES)
            if (ranked is None and federated and strategy == 'bm25' and len(hits) == CONTEXT_CANDIDATES
                    and len({copied_passage(row) for row in hits}) < CONTEXT_CANDIDATES):
                distinct, hits = {}, []
                for raw in self._rank_rows(db, namespaces, query, FEDERATED_SCAN_LIMIT):
                    row = dict(raw)
                    original = distinct.setdefault(copied_passage(row), row)
                    row['content'], row['index_text'] = original['content'], original['index_text']
                    hits.append(row)
                    if len(distinct) == CONTEXT_CANDIDATES:
                        break
                scan_capped = len(hits) == FEDERATED_SCAN_LIMIT and len(distinct) < CONTEXT_CANDIDATES
            # Evaluation may supply pre-ranked candidates from its fixed input corpus.
            if any(row['namespace'] not in namespaces for row in hits):
                raise ValueError('Ranked candidate namespace mismatch')
            if ranked is not None:
                ids = list(dict.fromkeys(row['id'] for row in hits))
                current = {}
                for start in range(0, len(ids), 500):
                    batch = ids[start:start + 500]
                    placeholders = ','.join('?' for _ in batch)
                    current.update((row['id'], dict(row)) for row in db.execute(
                        f'SELECT t.* FROM turns t WHERE t.id IN ({placeholders}) AND NOT {TURN_HAS_CREDENTIAL}', batch))
                identity = ('namespace', 'session_id', 'turn_id', 'revision')
                hits = [current[hit['id']] for hit in hits if hit['id'] in current and
                        current[hit['id']]['speaker'] != ARCHIVE_SOURCE_CHANGED and
                        all(hit[key] == current[hit['id']][key] for key in identity)]
            if strategy == 'window':
                # Boundary lookups reuse turns_scope and only read the nearest
                # eligible row in either direction for each ranked hit.
                base = (f'SELECT t.* FROM turns t WHERE t.namespace=? AND t.session_id=? AND t.speaker<>?'
                        f' AND NOT {TURN_HAS_CREDENTIAL}')
                neighbors = [base + f' AND (t.ordinal,t.turn_id){operator}(?,?)'
                             f' ORDER BY t.ordinal {order},t.turn_id {order} LIMIT 1'
                             for operator, order in (('<', 'DESC'), ('>', 'ASC'))]
                for hit in hits:
                    anchor = (hit['namespace'], hit['session_id'], ARCHIVE_SOURCE_CHANGED, hit['ordinal'], hit['turn_id'])
                    windows[hit['id']] = [row for sql in neighbors if (row := db.execute(sql, anchor).fetchone())]
            elif strategy == 'session' and hits:
                session_keys = dict.fromkeys((row['namespace'], row['session_id']) for row in hits)
                placeholders = ','.join('(?,?)' for _ in session_keys)
                for row in db.execute(f'SELECT t.* FROM turns t WHERE speaker<>? AND (namespace,session_id) IN (VALUES {placeholders})'
                                      f' AND NOT {TURN_HAS_CREDENTIAL}'
                                      ' ORDER BY namespace,session_id,ordinal,turn_id',
                                      [ARCHIVE_SOURCE_CHANGED, *(part for key in session_keys for part in key)]):
                    groups.setdefault((row['namespace'], row['session_id']), []).append(row)
        candidates, seen = [], set()
        for hit in hits:
            if strategy == 'session':
                expansion = groups[hit['namespace'], hit['session_id']]
            elif strategy == 'window':
                expansion = [hit, *windows[hit['id']]]
            else:
                expansion = [hit]
            for row in expansion:
                if row['id'] not in seen:
                    candidates.append(row)
                    seen.add(row['id'])
        if strategy == 'window' and 6000 <= budget_chars <= 12000:
            # Give high-ranked matches room before loading less direct context.
            priorities = {}
            for rank, hit in enumerate(hits):
                ident = hit['id']
                priorities[ident] = min(rank, priorities.get(ident, rank))
                neighbor_rank = rank + WINDOW_NEIGHBOR_DELAY
                for neighbor in windows[ident]:
                    key = neighbor['id']
                    priorities[key] = min(neighbor_rank, priorities.get(key, neighbor_rank))
            candidates.sort(key=lambda row: priorities[row['id']])
        kept, text, omitted = [], '', []
        represented = set()
        duplicate_count = 0
        for row in candidates:
            key = copied_passage(row) if federated else None
            if key in represented:
                duplicate_count += 1
                continue
            label = header(row, federated)
            content = row['content']
            passage = label + content + '\n'
            reference = turn_reference(row, federated)
            remaining = budget_chars - len(text)
            if excerpts and len(passage) > remaining:
                # Use part of the remaining room for oversized matching turns.
                size = min(1200, remaining - len(label) - 3)
                span = matching_excerpt(content, query, size)
                if span is not None:
                    start, end = span
                    passage = label + ('…' if start else '') + content[start:end]
                    passage += ('…' if end < len(content) else '') + '\n'
                    reference.update(content_start=start, content_end=end, excerpt=True)
            if len(passage) <= remaining:
                kept.append(reference)
                text += passage
                if federated:
                    represented.add(key)
            else:
                omitted.append(row)
        id_lists = {'candidate_ids': hits, 'budget_omitted_ids': omitted, 'expanded_ids': candidates}
        keys = {field: [turn_reference(row, True) if federated else row['turn_id'] for row in rows]
                for field, rows in id_lists.items()}
        result = {'context': text, 'returned_chars': len(text), 'budget_chars': budget_chars,
                'references': kept, **keys,
                'strategy': strategy, 'content_is_reference_data': True}
        if federated:
            result['namespaces'] = list(namespaces)
            result['deduplicated_count'] = duplicate_count
            result['candidate_scan_capped'] = scan_capped
        else:
            result['namespace'] = namespaces[0]
        return result
