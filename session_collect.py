"""Discover and incrementally collect native transcripts for one explicit workspace."""

from collections import defaultdict
from hashlib import sha256
import json
from itertools import chain
import os
from pathlib import Path
import sqlite3
import stat

from session_jsonl import TranscriptCursor, _codex_subagent, _project_matches, iter_agent_turns
from session_memory import ARCHIVE_SOURCE_CHANGED


CHECKPOINT_TABLE = '''CREATE TABLE IF NOT EXISTS session_transcript_checkpoints(
    namespace TEXT NOT NULL, path TEXT NOT NULL, identity TEXT NOT NULL,
    size INTEGER NOT NULL, modified INTEGER NOT NULL, position INTEGER NOT NULL,
    ordinal INTEGER NOT NULL, session_id TEXT, project_turn TEXT, outside_project INTEGER NOT NULL,
    anchor TEXT NOT NULL, PRIMARY KEY(namespace,path)) WITHOUT ROWID'''
ANCHOR_BYTES = 4096
MAX_METADATA_BYTES = 1024 * 1024


class TranscriptChangedDuringRead(Exception):
    pass


def _is_unlinked(info):
    return (not stat.S_ISLNK(info.st_mode)
            and not (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _mark(info):
    return json.dumps([info.st_dev, info.st_ino]), info.st_size, info.st_mtime_ns


def _stored_mark(row):
    return row['identity'], row['size'], row['modified']


def _anchor(stream, position):
    first = min(position, ANCHOR_BYTES)
    last = max(first, position - ANCHOR_BYTES)
    stream.seek(0)
    head = stream.read(first)
    stream.seek(last)
    tail = stream.read(position - last)
    if len(head) != first or len(tail) != position - last:
        raise TranscriptChangedDuringRead
    return sha256(head + tail).hexdigest()


def _establish_rows(db, rows, namespace):
    """On a first scan, replay known IDs only from their last indexed occurrence."""
    first = next(rows, None)
    if first is None:
        return
    known = {row['turn_id']: row for row in db.execute('SELECT * FROM turns WHERE namespace=? AND session_id=?',
                                                     (namespace, first['session_id']))}
    matched, earlier = set(), set()
    for row in chain((first,), rows):
        identity = row['turn_id']
        previous = known.get(identity)
        if previous is None or identity in matched:
            yield row
        elif all(previous[key] == value for key, value in row.items()):
            matched.add(identity)
            yield row
        else:
            earlier.add(identity)
    if earlier - matched:
        raise ValueError('Transcript disagrees with indexed messages before a checkpoint can be established')


class SessionCollector:
    def __init__(self, store, source_root, workspace, format, namespace):
        if format not in ('codex', 'claude') or not isinstance(namespace, str) or not namespace.strip():
            raise ValueError('Select format codex/claude and a non-empty namespace')
        self.store = store
        self.source = Path(source_root).resolve(strict=True)
        self.workspace = Path(workspace).resolve(strict=True)
        if not self.source.is_dir() or not self.workspace.is_dir():
            raise ValueError('Source root and project root must be existing directories')
        self.format = format
        self.namespace = namespace
        self.binding = (namespace, os.path.normcase(str(self.source)), os.path.normcase(str(self.workspace)), format)

    def checkpoints(self):
        if not self.store.path.is_file():
            return {}
        with self.store.connect() as db:
            return self._checkpoints(db)

    def _checkpoints(self, db, *, require_binding=False):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        bound = None
        if 'session_collections' in tables:
            bound = db.execute('SELECT * FROM session_collections WHERE namespace=?', (self.namespace,)).fetchone()
        if bound and tuple(bound) != self.binding:
            raise ValueError('Collection source, project or format changed. Use a new namespace')
        if require_binding and not bound:
            raise ValueError('Origin review needs a namespace bound to this transcript directory and project')
        if 'session_transcript_checkpoints' not in tables:
            return {}
        return {row['path']: row for row in db.execute(
            'SELECT * FROM session_transcript_checkpoints WHERE namespace=?', (self.namespace,))}

    def _codex_checkpoint_origin(self, path, row):
        if not path.resolve().is_relative_to(self.source):
            raise TranscriptChangedDuringRead
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not _is_unlinked(info):
            raise TranscriptChangedDuringRead
        mark = _mark(info)
        if (mark[0] != row['identity'] or mark[1] < row['position']
                or (mark[1] == row['position'] == row['size'] and mark != _stored_mark(row))):
            raise TranscriptChangedDuringRead
        with path.open('rb') as stream:
            if _mark(os.fstat(stream.fileno())) != mark or _anchor(stream, row['position']) != row['anchor']:
                raise TranscriptChangedDuringRead
            stream.seek(0)
            remaining = min(row['position'], MAX_METADATA_BYTES)
            line = stream.readline(remaining)
            while line and not line.strip():
                remaining -= len(line)
                line = stream.readline(remaining)
            if not line.endswith(b'\n'):
                raise ValueError('Incomplete session metadata')
            record = json.loads(line)
            metadata = record.get('payload') if isinstance(record, dict) and record.get('type') == 'session_meta' else None
            if (not isinstance(metadata, dict) or metadata.get('id') != row['session_id']
                    or not _project_matches(metadata.get('cwd'), self.workspace)):
                raise ValueError('Session metadata does not match the stored checkpoint')
            current = path.lstat()
            if _mark(os.fstat(stream.fileno())) != mark or _mark(current) != mark or not _is_unlinked(current):
                raise TranscriptChangedDuringRead
        return _codex_subagent(metadata)

    def review_codex_origins(self):
        """Locate already-indexed subagents without changing files or checkpoints."""
        if self.format != 'codex':
            raise ValueError('Origin review is available for Codex directory collections')
        with self.store.connect() as db:
            db.execute('BEGIN')
            saved = self._checkpoints(db, require_binding=True)
            indexed = db.execute('SELECT session_id,COUNT(*) AS turns FROM turns WHERE namespace=? AND speaker<>? '
                                 'GROUP BY session_id ORDER BY session_id', (self.namespace, ARCHIVE_SOURCE_CHANGED)).fetchall()
        by_session = defaultdict(list)
        for row in saved.values():
            by_session[row['session_id']].append(row)
        walk_errors = []
        paths = {os.path.normcase(str(path.relative_to(self.source))): path for path in self.transcript_paths(walk_errors)}
        found, unverified = [], []
        for entry in indexed:
            item = dict(entry)
            checkpoints = by_session[entry['session_id']]
            if len(checkpoints) != 1:
                reason = 'ambiguous_checkpoint' if checkpoints else 'missing_checkpoint'
                unverified.append({**item, 'reason': reason})
                continue
            checkpoint = checkpoints[0]
            path = paths.get(checkpoint['path'])
            if path is None:
                unverified.append({**item, 'reason': 'transcript_unavailable'})
                continue
            try:
                if self._codex_checkpoint_origin(path, checkpoint):
                    found.append(item)
            except (OSError, ValueError, RuntimeError, TranscriptChangedDuringRead):
                unverified.append({**item, 'reason': 'source_not_verified'})
        return {'status': 'degraded' if unverified or walk_errors else 'ok', 'namespace': self.namespace,
                'indexed_sessions': len(indexed), 'subagents': found, 'unverified': unverified,
                'directory_errors': len(walk_errors)}

    def transcript_paths(self, walk_errors):
        # Codex uses calendar directories under sessions. Claude has one selected
        # per-project directory and stores subagents below it in separate folders.
        for directory, subdirs, filenames in os.walk(self.source, onerror=walk_errors.append):
            base = Path(directory)
            for name in list(subdirs):
                item = base / name
                try:
                    native_day = name.isascii() and name.isdecimal() and len(name) in (2, 4)
                    if self.format != 'codex' or not native_day or not _is_unlinked(item.lstat()):
                        subdirs.remove(name)
                except FileNotFoundError:
                    subdirs.remove(name)
                except OSError as exc:
                    subdirs.remove(name)
                    walk_errors.append(exc)
            for name in filenames:
                if name.endswith('.jsonl') and (self.format == 'claude' or name.startswith('rollout-')):
                    yield base / name

    def collect(self, path, relative):
        # Serialize cursor selection and row writes, including when two watchers overlap.
        with self.store.connect(write=True) as db:
            self.store.initialize(db)
            db.execute('BEGIN IMMEDIATE')
            self.store.bind_collection(db, self.binding)
            db.execute(CHECKPOINT_TABLE)
            prior = db.execute('SELECT * FROM session_transcript_checkpoints WHERE namespace=? AND path=?',
                               (self.namespace, relative)).fetchone()
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or not _is_unlinked(info):
                raise TranscriptChangedDuringRead
            mark = _mark(info)
            if prior and mark == _stored_mark(prior):
                return None
            if path == self.store.path or path.samefile(self.store.path):
                raise ValueError('Source and target must be separate files')
            cursor = TranscriptCursor(identity=(info.st_dev, info.st_ino))
            if prior:
                if mark[0] != prior['identity'] or mark[1] < prior['position']:
                    raise ValueError('Transcript was replaced or truncated after its saved checkpoint')
                if prior['size'] == prior['position'] and mark[1] == prior['position']:
                    raise ValueError('Transcript content changed without an append')
                cursor.position, cursor.ordinal = prior['position'], prior['ordinal']
                cursor.session_id, cursor.project_turn = prior['session_id'], prior['project_turn']
                cursor.outside_project = bool(prior['outside_project'])
            start, outside = cursor.position, cursor.outside_project
            with path.open('rb') as source:
                if _mark(os.fstat(source.fileno())) != mark:
                    raise TranscriptChangedDuringRead
                if prior and _anchor(source, start) != prior['anchor']:
                    raise ValueError('Previously collected transcript boundary changed')
                rows = iter_agent_turns(path, self.format, self.namespace, cursor=cursor, live=True,
                                        project=self.workspace, source=source, through=mark[1])
                if not prior:
                    rows = _establish_rows(db, rows, self.namespace)
                counts = self.store.write_turns(db, rows, collection_namespace=self.namespace)
                anchor = _anchor(source, cursor.position)
                current = path.lstat()
                if (_mark(os.fstat(source.fileno())) != mark or _mark(current) != mark
                        or not _is_unlinked(current)):
                    raise TranscriptChangedDuringRead
            db.execute('INSERT OR REPLACE INTO session_transcript_checkpoints VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (self.namespace, relative, *mark, cursor.position, cursor.ordinal, cursor.session_id,
                        cursor.project_turn, int(cursor.outside_project), anchor))
            if db.execute('PRAGMA user_version').fetchone()[0] < 5:
                db.execute('PRAGMA user_version=5')
            return counts, cursor.position - start, cursor.outside_project, outside

    def poll(self):
        errors = []
        result = {'files_updated': 0, 'files_outside_project': 0, 'added': 0, 'updated': 0,
                  'unchanged': 0, 'withdrawn': 0, 'files_skipped': 0, 'files_deferred': 0,
                  'bytes_consumed': 0, 'errors': []}
        try:
            saved = self.checkpoints()
        except (OSError, ValueError, sqlite3.Error) as exc:
            result['errors'].append({'error': str(exc)})
            return result
        for path in self.transcript_paths(errors):
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or not _is_unlinked(info):
                    continue
                relative = os.path.normcase(str(path.relative_to(self.source)))
                prior = saved.get(relative)
                if prior and _mark(info) == _stored_mark(prior):
                    result['files_skipped'] += 1
                    continue
                collected = self.collect(path, relative)
                if collected is None:
                    result['files_skipped'] += 1
                    continue
                counts, consumed, outside, was_outside = collected
                result['bytes_consumed'] += consumed
                if outside:
                    result['files_outside_project'] += not was_outside
                    continue
                result['files_updated'] += consumed > 0
                for key in ('added', 'updated', 'unchanged', 'withdrawn'):
                    result[key] += counts.get(key, 0)
            except (FileNotFoundError, TranscriptChangedDuringRead):
                result['files_deferred'] += 1
            except (OSError, ValueError, sqlite3.Error) as exc:
                result['errors'].append({'source': str(path.relative_to(self.source)), 'error': str(exc)})
        result['errors'].extend({'error': str(exc)} for exc in errors)
        return result
