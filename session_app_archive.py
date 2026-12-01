"""Preview a Codex app archive page and capture one explicitly selected quotation."""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path

from memory_sensitive import contains_credential
from session_distillation import declarations, temporary_context
from session_memory import ARCHIVE_SOURCE_CHANGED, SessionMemory, session_scope


PAGE_LIMIT = 2_000_000
PREVIEW_LIMIT = 100
DISPLAY_ZONE = timezone(timedelta(hours=8))
CONFLICT_DIGEST = ''  # Observed digests are non-empty SHA-256 values.
VERSION_TABLE = '''CREATE TABLE IF NOT EXISTS session_app_item_versions(
    namespace TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL, item_id TEXT NOT NULL,
    updated_at INTEGER NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(namespace,session_id,turn_id,item_id)) WITHOUT ROWID'''


@dataclass
class ArchivePage:
    host: str
    thread_id: str
    workspace: Path
    updated_at: int | None
    items: dict
    report: dict

    def binding(self, namespace):
        return namespace, f'codex-app:{self.host}', str(self.workspace), 'codex-app'


def read_page(stream):
    raw = stream.read(PAGE_LIMIT + 1)
    if len(raw) > PAGE_LIMIT:
        raise ValueError('Archive page exceeds the size limit')
    return json.loads(raw)


def identifier(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 200


def inspect_page(page, workspace, *, selection=None, now=None):
    if not isinstance(page, dict) or type(page.get('schemaVersion')) is not int or page['schemaVersion'] != 1:
        raise ValueError('Expected a Codex app read_thread schema 1 page')
    thread, pagination, turns = (page.get(key) for key in ('thread', 'page', 'turns'))
    workspace = Path(workspace).resolve(strict=True)
    if (not workspace.is_dir() or not isinstance(thread, dict) or thread.get('kind') != 'codex'
            or not all(identifier(thread.get(key)) for key in ('id', 'hostId'))
            or not isinstance(thread.get('cwd'), str) or not thread['cwd'].strip()):
        raise ValueError('Archive thread identity or project path is unavailable')
    cwd = Path(thread['cwd'])
    if not cwd.is_absolute() or cwd.resolve() != workspace:
        raise ValueError('Archive belongs to a different project directory')
    if (not isinstance(pagination, dict) or type(pagination.get('hasMore')) is not bool
            or not isinstance(turns, list)):
        raise ValueError('Invalid archive pagination')
    now = now or datetime.now(timezone.utc)
    as_of = now.astimezone(DISPLAY_ZONE).date()
    updated_at = thread.get('updatedAt')
    if type(updated_at) is not int or not 0 < updated_at <= now.timestamp():
        updated_at = None
    counts = Counter()
    candidates = []
    seen_turns = set()
    items = {}
    for turn in turns:
        if (not isinstance(turn, dict) or not identifier(turn.get('id'))
                or turn['id'] in seen_turns or not isinstance(turn.get('items'), list)):
            raise ValueError('Invalid or duplicate archive turn')
        seen_turns.add(turn['id'])
        started = turn.get('startedAt')
        observed = None
        if type(started) is int and 0 < started <= now.timestamp():
            observed = datetime.fromtimestamp(started, timezone.utc)
        seen_items = set()
        for item in turn['items']:
            if not isinstance(item, dict) or item.get('type') != 'userMessage':
                continue
            counts['user_items'] += 1
            if (not identifier(item.get('id')) or item['id'] in seen_items
                    or not isinstance(item.get('content'), list)):
                raise ValueError('Invalid or duplicate archive user item')
            seen_items.add(item['id'])
            if observed is None:
                counts['unknown_time'] += 1
                continue
            parts, offsets, sections = [], [], []
            position = 0
            incomplete = 0
            for number, part in enumerate(item['content']):
                if not isinstance(part, dict) or part.get('type') != 'text':
                    continue
                text = part.get('text')
                if (not isinstance(text, str) or part.get('truncated') or item.get('truncated')
                        or text.rstrip().endswith('[truncated]')):
                    incomplete += 1
                    continue
                if parts:
                    previous_number, previous_text = parts[-1]
                    # An attachment must also break the one-blank-line deadline check.
                    gap = '\n\n\n' if number != previous_number + 1 else '\n'
                    if gap == '\n' and (previous_text.endswith(('\r', '\n')) or text.startswith(('\r', '\n'))):
                        gap = ''
                    sections.append(gap)
                    position += len(gap)
                offsets.append(position)
                parts.append((number, text))
                sections.append(text)
                position += len(text)
            if incomplete:
                counts['unavailable_text_parts'] += incomplete
                continue
            observed_at = observed.isoformat()
            digest = sha256(json.dumps([started, parts], ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()
            quotes = {}
            items[turn['id'], item['id']] = (digest, observed_at, quotes, {number for number, _ in parts})
            body = ''.join(sections)
            if contains_credential(body):
                counts['credential_items_omitted'] += 1
                continue
            for kind, quote, joined_start in declarations(body, include_temporary=True):
                if temporary_context(body, joined_start, joined_start + len(quote)):
                    counts['temporary_declarations'] += 1
                    continue
                index = bisect_right(offsets, joined_start) - 1
                start = joined_start - offsets[index]
                quotes[parts[index][0], start] = quote
                counts['candidates'] += 1
                if selection is None and len(candidates) >= PREVIEW_LIMIT:
                    continue
                source = {'thread_id': thread['id'], 'turn_id': turn['id'], 'item_id': item['id'],
                          'part': parts[index][0], 'content_start': start, 'content_end': start + len(quote)}
                encoded = json.dumps([thread['hostId'], str(workspace), source, updated_at, digest, quote],
                                     ensure_ascii=True, sort_keys=True).encode('utf-8')
                token = sha256(encoded).hexdigest()
                if selection is not None and token != selection:
                    continue
                age = (as_of - observed.astimezone(DISPLAY_ZONE).date()).days
                candidates.append({'selection': token, 'kind': kind, 'quote': quote,
                                   'source': source, 'observed_at': observed_at, 'age_days': age,
                                   'review_due': kind in ('decision', 'workflow') and age >= 180})
    report = {'status': 'preview', 'turns': len(turns), 'has_more': pagination['hasMore'],
              'source_version_available': updated_at is not None,
              'user_items': counts['user_items'], 'unknown_time': counts['unknown_time'],
              'unavailable_text_parts': counts['unavailable_text_parts'],
              'candidate_count': counts['candidates'], 'candidates': candidates}
    for field in ('temporary_declarations', 'credential_items_omitted'):
        if counts[field]:
            report[field] = counts[field]
    return ArchivePage(thread['hostId'], thread['id'], workspace, updated_at, items, report)


def compare(page, item, previous):
    if item is None:
        return 'not_observed'
    if page.updated_at is None or page.updated_at < datetime.fromisoformat(item[1]).timestamp():
        return 'unknown_version'
    if previous is None:
        return 'unversioned'
    if page.updated_at < previous['updated_at']:
        return 'older_page'
    if page.updated_at == previous['updated_at'] and item[0] != previous['digest']:
        return 'version_conflict'
    return 'current'


def remember_version(db, key, timestamp, digest):
    db.execute('INSERT INTO session_app_item_versions VALUES(?,?,?,?,?,?) '
               'ON CONFLICT(namespace,session_id,turn_id,item_id) DO UPDATE '
               'SET updated_at=excluded.updated_at,digest=excluded.digest '
               'WHERE excluded.updated_at>session_app_item_versions.updated_at OR '
               '(excluded.updated_at=session_app_item_versions.updated_at AND excluded.digest=? '
               'AND session_app_item_versions.digest<>?)',
               (*key, timestamp, digest, CONFLICT_DIGEST, CONFLICT_DIGEST))


def versions(db, namespace, session_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_app_item_versions'").fetchone():
        return {}
    return {(row['turn_id'], row['item_id']): row for row in db.execute(
        'SELECT * FROM session_app_item_versions WHERE namespace=? AND session_id=?', (namespace, session_id))}


def slot_parts(turn_id):
    return json.loads(turn_id.removeprefix('codex-app:'))


def _active_quotes(db, namespace, session_id):
    return db.execute("SELECT * FROM turns WHERE namespace=? AND session_id=? AND speaker='user' ORDER BY id",
                      (namespace, session_id))


def _observes_quote(item, row, part, start):
    return item[1] == row['observed_at'] and item[2].get((part, start)) == row['content']


def _suspended_quote(row):
    return {**dict(row), 'speaker': ARCHIVE_SOURCE_CHANGED, 'content': ''}


def capture(database, namespace, page, candidate):
    namespace, = session_scope(namespace)
    locator = candidate['source']
    item_key = locator['turn_id'], locator['item_id']
    item = page.items[item_key]
    if compare(page, item, None) == 'unknown_version':
        return {'status': 'unknown_version', 'proposals': []}
    slot = 'codex-app:' + json.dumps([locator[key] for key in ('turn_id', 'item_id', 'part', 'content_start')],
                                    ensure_ascii=False, separators=(',', ':'))
    row = {'namespace': namespace, 'session_id': locator['thread_id'], 'turn_id': slot,
           'speaker': 'user', 'ordinal': locator['part'], 'observed_at': candidate['observed_at'],
           'content': candidate['quote']}
    with SessionMemory(database).connect(write=True) as db:
        SessionMemory.initialize(db)
        db.execute('BEGIN IMMEDIATE')
        previous = versions(db, namespace, page.thread_id).get(item_key)
        state = compare(page, item, previous)
        if state not in ('current', 'unversioned'):
            return {'status': state, 'proposals': []}
        SessionMemory.bind_collection(db, page.binding(namespace))
        changes = SessionMemory.write_turns(db, [row], collection_namespace=namespace)
        if changes.get('withdrawn'):
            return {'status': 'withdrawn', 'proposals': []}
        changed = []
        for prior in _active_quotes(db, namespace, page.thread_id):
            prior_turn, prior_item, part, start = slot_parts(prior['turn_id'])
            if ((prior_turn, prior_item) == item_key and prior['turn_id'] != slot
                    and part in item[3] and not _observes_quote(item, prior, part, start)):
                changed.append(_suspended_quote(prior))
        if changed:
            SessionMemory.write_turns(db, changed, collection_namespace=namespace)
        db.execute(VERSION_TABLE)
        remember_version(db, (namespace, page.thread_id, *item_key), page.updated_at, item[0])
        if db.execute('PRAGMA user_version').fetchone()[0] < 4:
            db.execute('PRAGMA user_version=4')
        revision = db.execute('SELECT revision FROM turns WHERE namespace=? AND session_id=? AND turn_id=?',
                              (namespace, row['session_id'], slot)).fetchone()['revision']
    source = {'namespace': namespace, 'session_id': row['session_id'], 'turn_id': slot,
              'revision': revision, 'content_start': 0, 'content_end': len(row['content'])}
    return {'status': 'captured', 'changes': changes, 'app_source': locator, 'quotes_suspended': len(changed),
            'proposals': [{'kind': candidate['kind'], 'quote': row['content'], 'source': source}]}


def recheck(database, namespace, page, *, apply=False):
    namespace, = session_scope(namespace)
    if not Path(database).is_file():
        raise ValueError('Session database is unavailable')
    counts = Counter()
    entries = []
    changed = []
    with SessionMemory(database).connect(write=apply) as db:
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        binding = db.execute('SELECT * FROM session_collections WHERE namespace=?', (namespace,)).fetchone()
        if not binding or tuple(binding) != page.binding(namespace):
            raise ValueError('Archive project or host does not match the captured namespace')
        previous = versions(db, namespace, page.thread_id)
        observed = {}
        for row in _active_quotes(db, namespace, page.thread_id):
            turn_id, item_id, part, start = slot_parts(row['turn_id'])
            key = turn_id, item_id
            item = page.items.get(key)
            state = compare(page, item if item and part in item[3] else None, previous.get(key))
            if state in ('current', 'version_conflict'):
                observed[key] = CONFLICT_DIGEST if state == 'version_conflict' else item[0]
                matches = _observes_quote(item, row, part, start)
                if state == 'current':
                    state = 'unchanged' if matches else ('changed' if apply else 'would_suspend')
                if not matches:
                    changed.append(_suspended_quote(row))
            counts[state] += 1
            if len(entries) < PREVIEW_LIMIT:
                entries.append({'turn_id': row['turn_id'], 'revision': row['revision'], 'status': state})
        if apply and observed:
            if SessionMemory.index_identity(db) is None:
                SessionMemory.set_identity(db)
            SessionMemory.write_turns(db, changed, collection_namespace=namespace)
            for key, digest in observed.items():
                remember_version(db, (namespace, page.thread_id, *key), page.updated_at, digest)
    return {'status': 'rechecked' if apply else 'preview', 'counts': dict(counts), 'references': entries,
            'quotes_suspended' if apply else 'quotes_to_suspend': len(changed), 'has_more': page.report['has_more']}


def _archive_bindings(db):
    return {row['namespace']: tuple(row) for row in db.execute(
        "SELECT * FROM session_collections WHERE format='codex-app'")}


def _item_versions(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_app_item_versions'").fetchone():
        return {}
    return {tuple(row)[:4]: row for row in db.execute('SELECT * FROM session_app_item_versions')}


def _quote_rows(db):
    return db.execute("SELECT t.* FROM turns t JOIN session_collections c ON c.namespace=t.namespace "
                      "WHERE c.format='codex-app'")


def read_archive_history(db):
    known = _item_versions(db)
    if not known:
        return {}, {}, {}
    return known, _archive_bindings(db), {
        (row['namespace'], row['session_id'], row['turn_id']): row for row in _quote_rows(db)}


def reconcile_archive_history(db, history):
    """Carry forward validated source evidence barriers in the caller's restore transaction."""
    result = {'versions_updated': 0, 'quotes_suspended': 0, 'version_conflicts': 0}
    known, origins, live = history
    if not known or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_collections'").fetchone():
        return result
    scopes = {namespace for namespace, binding in _archive_bindings(db).items() if origins.get(namespace) == binding}
    old_versions = _item_versions(db)
    marked = {}
    conflicts = set()
    for key, current in known.items():
        if key[0] not in scopes:
            continue
        previous = old_versions.get(key)
        timestamp, digest = current['updated_at'], current['digest']
        if previous and timestamp < previous['updated_at']:
            continue
        same_time = previous is not None and timestamp == previous['updated_at']
        if digest == CONFLICT_DIGEST or (same_time and digest != previous['digest']):
            digest = CONFLICT_DIGEST
            conflicts.add(key)
        if not same_time or digest != previous['digest']:
            marked[key] = timestamp, digest

    advances = []
    for row in _quote_rows(db):
        scope = row['namespace'], row['session_id'], row['turn_id']
        if scope[0] not in scopes:
            continue
        turn_id, item_id, _, _ = slot_parts(scope[2])
        key = (scope[0], scope[1], turn_id, item_id)
        previous, current = old_versions.get(key), known.get(key)
        if current is None or previous and current['updated_at'] < previous['updated_at']:
            continue
        successor = live.get(scope)
        if successor is None:
            unverified = key in conflicts or previous is None or current['digest'] != previous['digest']
            revision = row['revision']
        else:
            revision = successor['revision']
            unverified = revision > row['revision'] or any(
                successor[field] != row[field] for field in ('speaker', 'observed_at', 'content'))
        if unverified:
            advances.append((_suspended_quote(row), revision))
            result['quotes_suspended'] += row['speaker'] != ARCHIVE_SOURCE_CHANGED
    for row, revision in advances:
        SessionMemory.write_turns(db, [row], collection_namespace=row['namespace'])
        db.execute('UPDATE turns SET revision=? WHERE id=? AND revision<?', (revision, row['id'], revision))
    if marked:
        db.execute(VERSION_TABLE)
        for key, (timestamp, digest) in marked.items():
            remember_version(db, key, timestamp, digest)
        if db.execute('PRAGMA user_version').fetchone()[0] < 4:
            db.execute('PRAGMA user_version=4')
    result['versions_updated'] = len(marked)
    result['version_conflicts'] = len(conflicts)
    return result
