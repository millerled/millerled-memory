"""Resolve approved project-to-session bindings and recheck indexed quotes."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from hermes_origins import verify_hermes_turn
from memory_sensitive import TURN_HAS_CREDENTIAL, register_credential_checks
from memory_quote_context import quote_context_issue


NOTE_HEADER = '\n---\n\n## 原始会话摘录\n\n'
NOTE_SOURCE = '\n\n## 归档来源\n\n'


def archive_note_header(project):
    return '---\nproject: ' + json.dumps(project, ensure_ascii=False) + NOTE_HEADER


def verify_archive_note(hub, path, project, text):
    """Check a generated extract before treating it as ordinary source material."""
    reserved = path.suffix == '.md' and path.name.startswith('approved-session-')
    _, _, body = text.partition('\n---\n') if text.startswith('---\nproject: ') else ('', '', '')
    if not (reserved or body.startswith('\n## 原始会话摘录\n\n')):
        return None
    header = archive_note_header(project)
    if not text.startswith(header) or NOTE_SOURCE not in text[len(header):]:
        return 'archive_reference_invalid'
    quote, raw_reference = text[len(header):].rsplit(NOTE_SOURCE, 1)
    try:
        reference = json.loads(raw_reference)
    except ValueError:
        return 'archive_reference_invalid'
    return verify_archive_quote(hub, project, reference, quote)


def archive_source(hub, project):
    config = hub.config.get('archive_sessions', {})
    if not isinstance(config, dict) or project not in config:
        raise ValueError('Project has no configured archive session source')
    bindings = {}
    assignments = set()
    for name, entry in config.items():
        if (not isinstance(name, str) or not name.strip() or not isinstance(entry, dict)
            or set(entry) != {'database', 'namespaces'} or not isinstance(entry['database'], str)
            or not entry['database'].strip() or not isinstance(entry['namespaces'], list)
            or not 1 <= len(entry['namespaces']) <= 16
            or any(not isinstance(value, str) or not value.strip() for value in entry['namespaces'])
            or len(set(entry['namespaces'])) != len(entry['namespaces'])):
            raise ValueError('Invalid archive session source configuration')
        path = (hub.root / Path(entry['database'])).resolve()
        try:
            info = path.stat()
            identity = (info.st_dev, info.st_ino) if info.st_ino else path
        except FileNotFoundError:
            identity = path
        aliases = {(identity, namespace) for namespace in entry['namespaces']}
        if aliases & assignments:
            raise ValueError('An archive session namespace is assigned to multiple projects')
        assignments.update(aliases)
        bindings[name] = path, set(entry['namespaces'])
    return bindings[project]


def verify_archive_quote(hub, project, reference, quote):
    try:
        path, namespaces = archive_source(hub, project)
        if not isinstance(reference, dict) or not path.is_file():
            return 'archive_source_unavailable'
        namespace, sid, mid, observed = (reference.get(key) for key in
                                         ('namespace', 'session_id', 'turn_id', 'observed_at'))
        rev, start, end = (reference.get(key) for key in ('revision', 'content_start', 'content_end'))
        if (not all(isinstance(value, str) and value.strip() for value in (namespace, sid, mid, observed))
            or namespace not in namespaces or any(type(value) is not int for value in (rev, start, end))
            or rev < 1 or start < 0 or not isinstance(quote, str) or end != start + len(quote)
            or 'native_source' in reference and reference['native_source'] != 'hermes'):
            return 'archive_reference_invalid'
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
            db.execute('BEGIN')
            register_credential_checks(db)
            row = db.execute(f"SELECT t.content,{TURN_HAS_CREDENTIAL} FROM turns t WHERE namespace=? AND session_id=? "
                             "AND turn_id=? AND revision=? AND observed_at=? AND speaker='user'",
                             (namespace, sid, mid, rev, observed)).fetchone()
            if (row and not row[1] and reference.get('native_source') == 'hermes'
                    and not verify_hermes_turn(db, namespace, sid, mid, observed, row[0])):
                return 'archive_native_source_changed'
            if row is None and db.execute("SELECT 1 FROM sqlite_master WHERE name='session_withdrawals' "
                                          "AND type='table'").fetchone() and db.execute(
                    'SELECT 1 FROM session_withdrawals WHERE namespace=? AND session_id=? '
                    "AND turn_id IN ('',?) LIMIT 1", (namespace, sid, mid)).fetchone():
                return 'archive_turn_withdrawn'
    except (OSError, sqlite3.Error, ValueError):
        return 'archive_source_unavailable'
    if row and row[1]:
        return 'archive_credential_in_source'
    if not row or row[0][start:end] != quote:
        return 'archive_revision_or_quote_changed'
    if quote_context_issue(row[0], start, end):
        return 'archive_unasserted_context'
    return None
