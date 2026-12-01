"""Approve one reviewed quote into the existing source-backed Memory Hub."""

from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import unicodedata

from memory_quote_context import conditional_preference
from memory_sensitive import contains_credential
from session_distillation import review_proposals
from session_memory import SessionMemory, session_scope


def _normalized_text(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def _current_title_matches(hub, project, kind, title, statement, candidate_id, instant):
    from memory_freshness import FreshnessChecker

    checker = FreshnessChecker(hub, validity_at=instant)
    normalized_title = _normalized_text(title)
    normalized_statement = _normalized_text(statement)
    matches = []
    incomplete = False
    with hub.read_connect() as db:
        db.execute('BEGIN')
        rows = db.execute("SELECT * FROM records WHERE project=? AND kind=? AND id<>? "
                          "AND status IN ('confirmed','superseded') "
                          "ORDER BY COALESCE(observed_at,occurred_at) DESC,id", (project, kind, candidate_id))
        for row in rows:
            if _normalized_text(row['title']) != normalized_title:
                continue
            try:
                payload = json.loads(row['payload'])
            except (TypeError, ValueError):
                payload = None
            if not isinstance(payload, dict):
                incomplete = True
                continue
            related_statement = payload.get('statement')
            if (not isinstance(related_statement, str) or not related_statement.strip()
                    or contains_credential(related_statement) or payload.get('claim_type') in ('feeling', 'inference')
                    or payload.get('event_status') == 'planned'
                    or not checker.verify_record(db, row, payload)['current']):
                continue
            if len(matches) == 5:
                return matches, True
            matches.append({'record_id': row['id'], 'statement': related_statement,
                            'observed_at': row['observed_at'], 'valid_from': payload.get('valid_from'),
                            'valid_to': payload.get('valid_to'),
                            'same_statement': _normalized_text(related_statement) == normalized_statement})
    return matches, incomplete or checker.snapshot()['budget_exhausted']


def _source_directory(hub, directory, project):
    directory = Path(directory).resolve(strict=True)
    if (not directory.is_dir() or not directory.is_relative_to(hub.vault) or
        directory.is_relative_to(hub.output) or any(p.startswith('.') for p in directory.relative_to(hub.vault).parts)):
        raise ValueError('Approval requires a visible work input directory inside the vault')
    origins = [item for item in hub.config['inputs']
               if directory.is_relative_to((hub.vault / item['path']).resolve())]
    if not origins or any(item['kind'] != 'work' or item.get('project') not in (None, project)
                          for item in origins):
        raise ValueError('Input directory is not configured for this project')
    return directory


def _approval(hub, session, proposals, namespaces, project, directory, title, *, apply, confirmation_source, valid_to,
              native):
    from memory_archive_sources import NOTE_SOURCE, archive_note_header
    from memory_freshness import FreshnessChecker, validity_bound
    from memory_hub import ZONE, stamp, uid
    from memory_io import atomic_text
    from memory_semantics import statement_grounded

    if contains_credential(title):
        raise ValueError('Approval title contains a credential pattern')
    instant = datetime.now(ZONE)
    today = instant.date()
    accepted, rejected = review_proposals(session, proposals, namespaces, None, '0001-01-01',
                                          today.isoformat(), ZONE, today, 180)
    if len(accepted) != 1:
        raise ValueError('Approval citation did not verify: ' + ', '.join(sorted(rejected)))
    item = accepted[0]
    if item.get('temporal_scope') == 'temporary' and valid_to is None:
        raise ValueError('Temporary archived statements require an explicit --valid-to')
    cutoff = validity_bound(valid_to)
    observation = validity_bound(item['observed_at'])
    if cutoff is not None and cutoff <= observation:
        raise ValueError('The expiration must be later than the original observation')
    approved_cutoff = cutoff.isoformat() if cutoff is not None else None
    quote = item['quote']
    origin = {**item['source'], 'observed_at': item['observed_at']}
    # The path is reserved by the original citation, so the same approval cannot silently create siblings.
    token = uid(json.dumps([project, origin], ensure_ascii=False, sort_keys=True))
    if native:
        origin['native_source'] = 'hermes'
    path = directory / f'approved-session-{item["observed_day"]}-{token}.md'
    if path.is_symlink():
        raise ValueError('The approved source cannot be a symbolic link')
    with hub.read_connect() as db:
        registered = db.execute('SELECT id FROM sources WHERE path=?', (str(path),)).fetchone()
    source_id = registered['id'] if registered else uid(os.path.normcase(str(path)))
    unit_id = uid(f'{source_id}:1:0:0')
    record_id = uid('approved-session:' + token)
    start = archive_note_header(project)
    body = start + quote + NOTE_SOURCE + json.dumps(origin, ensure_ascii=False, sort_keys=True) + '\n'
    if 'generated_by: memory-hub' in body[:1000] or len(body) > 6000:
        raise ValueError('Quoted material is incompatible with a standalone archived source')
    data = body.encode('utf-8')
    statement = item.get('proposed_statement', quote)
    if conditional_preference(quote) and statement != quote:
        raise ValueError('Conditional preferences require the original statement with its condition and reason')
    if not statement_grounded(statement, [quote], quote):
        raise ValueError('The proposed statement is not grounded in the cited user text')
    extract = {'entities': [], 'records': [{'kind': item['kind'], 'title': title, 'statement': statement,
                                          'claim_type': 'reported', 'entities': [],
                                          'evidence': [{'unit_id': unit_id, 'quote': quote, 'start': len(start)}]}]}
    unit = {'id': unit_id, 'content': body, 'observed_at': item['observed_day']}
    plan = hub.validate(extract, {'source': {'format': 'markdown'}, 'units': [unit]})
    payload = plan['records'][0]
    if payload['claim_type'] != 'reported' or payload.get('event_status') == 'planned':
        raise ValueError('Subjective, inferred or planned statements need independent review')
    payload.update(session_evidence=origin)
    if approved_cutoff is not None:
        payload.update(valid_from=observation.isoformat(), valid_to=approved_cutoff, approved_valid_to=approved_cutoff)
    summary = {'record_id': record_id, 'project': project, 'title': title, 'statement': statement,
               'kind': item['kind'], 'source': origin, 'observed_day': item['observed_day'], 'path': str(path),
               'model_calls': 0}
    if approved_cutoff is not None:
        summary['valid_to'] = approved_cutoff
    if not apply:
        if path.exists() and not _matches_note(path, data):
            raise ValueError('The existing archived source differs from the approved citation')
        related, incomplete = _current_title_matches(hub, project, item['kind'], title, statement, record_id, instant)
        return {'status': 'preview', **summary, 'age_days': item['age_days'], 'review_due': item['review_due'],
                'current_title_matches': related, 'current_title_matches_incomplete': incomplete}

    with _write_approval(hub, path, data) as db:
        existing = db.execute('SELECT * FROM records WHERE id=?', (record_id,)).fetchone()
        indexed = db.execute('SELECT * FROM sources WHERE path=? OR id=?', (str(path), source_id)).fetchone()
        if path.exists() and not _matches_note(path, data):
            raise ValueError('The existing archived source differs from the approved citation')
        if indexed:
            revision = db.execute('SELECT content FROM revisions WHERE source_id=? AND revision=1',
                                  (source_id,)).fetchone()
            if (indexed['id'], indexed['path'], indexed['kind'], indexed['project'], indexed['revision']) != (
                source_id, str(path), 'work', project, 1
            ) or not revision or revision['content'] != body or not path.is_file():
                raise ValueError('The archived source was replaced or revised')
        if existing:
            stored = json.loads(existing['payload'])
            if (not indexed or existing['status'] not in ('confirmed', 'superseded') or
                existing['source_id'] != source_id or existing['revision'] != 1 or existing['project'] != project or
                existing['kind'] != item['kind'] or existing['title'] != title or
                stored.get('statement') != statement or stored.get('session_evidence') != origin or
                stored.get('approved_valid_to') != approved_cutoff):
                raise ValueError('This citation already has a different approval')
            verified = FreshnessChecker(hub).verify_record(db, existing, stored)
            if not verified['current'] and verified['reason'] != 'historical_superseded':
                raise ValueError('The existing approval evidence does not verify')
            return {'status': 'unchanged', 'record_status': existing['status'], **summary}
        if indexed and db.execute('SELECT 1 FROM records WHERE source_id=? LIMIT 1', (source_id,)).fetchone():
            raise ValueError('This archive has already been extracted; review its existing record')
        if not path.exists():
            atomic_text(path, body, expected=b'')
        stat = path.stat()
        if not _matches_note(path, data):
            raise ValueError('The archived source changed before approval')
        now = stamp()
        if indexed:
            db.execute('UPDATE sources SET mtime_ns=?,size=?,present=1 WHERE id=?',
                       (stat.st_mtime_ns, stat.st_size, source_id))
            db.execute('UPDATE plans SET applied=-1 WHERE source_id=? AND applied=0', (source_id,))
        else:
            db.execute('INSERT INTO sources VALUES(?,?,?,?,?,?,?,?,1)',
                       (source_id, str(path), 'work', project, 1, stat.st_mtime_ns, stat.st_size, 'markdown'))
            db.execute('INSERT INTO revisions VALUES(?,?,?,?)', (source_id, 1, body, now))
        db.execute('INSERT OR IGNORE INTO units VALUES(?,?,?,?,?,?,?,?,?,?,1)',
                   (unit_id, source_id, 1, 0, body, None, None, None, item['observed_day'], 0))
        db.execute('UPDATE units SET processed=1 WHERE id=?', (unit_id,))
        payload.update(confirmation_source=confirmation_source, confirmed_at=now)
        db.execute('INSERT INTO records VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                   (record_id, source_id, 1, item['kind'], title, json.dumps(payload, ensure_ascii=False), 'confirmed',
                    payload.get('occurred_at'), item['observed_day'], now, project))
        record = db.execute('SELECT * FROM records WHERE id=?', (record_id,)).fetchone()
        if not FreshnessChecker(hub).verify_record(db, record, payload)['current']:
            raise ValueError('Approved record failed source verification')
    return {'status': 'approved', 'record_status': 'confirmed', **summary}


def _matches_note(path, data):
    return not path.is_symlink() and path.is_file() and path.stat().st_size == len(data) and path.read_bytes() == data


@contextmanager
def _write_approval(hub, path, data):
    was_missing = not path.exists()
    try:
        with hub.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            yield db
    except BaseException as exc:
        # Remove only a note belonging to this failed operation. A complete note
        # left by process death can be reconciled on the next explicit attempt.
        try:
            if was_missing and _matches_note(path, data):
                path.unlink()
        except OSError as cleanup:
            exc.add_note(f'Archive note cleanup failed: {type(cleanup).__name__}')
        raise


def approve_session(hub, database, proposals, *, namespace, project, input_dir, title,
                    apply=False, confirmation_source=None, valid_to=None, harvest=None):
    from memory_archive_sources import archive_source
    from memory_io import FileLock

    namespaces = session_scope(namespace)
    project, title = project.strip(), title.strip()
    if (not project or len(project) > 200 or not title or len(title) > 120 or
        any(c in project + title for c in '\r\n') or (proposals is None) == (harvest is None)
        or harvest is not None and len(namespaces) != 1):
        raise ValueError('Approval requires a project, a short title and one candidate input')
    if (apply and not (isinstance(confirmation_source, str) and 1 <= len(confirmation_source.strip()) <= 4000)
        or not apply and confirmation_source is not None):
        raise ValueError('Writing requires --apply and explicit confirmation')
    directory = _source_directory(hub, input_dir, project)
    store = SessionMemory(database)
    if not hub.database.is_file() or not store.path.is_file() or hub.database.samefile(store.path):
        raise ValueError('Approval requires distinct existing knowledge and session databases')
    configured_database, allowed = archive_source(hub, project)
    if not configured_database.samefile(store.path) or not set(namespaces) <= allowed:
        raise ValueError('Session database or namespace is not bound to the target project')

    def approve(session):
        candidates = proposals
        if harvest is not None:
            from harvest_audit import indexed_harvest_proposal

            candidates = indexed_harvest_proposal(hub.config_path, session, namespaces[0], *harvest)
        if (not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict)
                or candidates[0].get('kind') not in ('preference', 'decision')):
            raise ValueError('Approval needs one decision or preference. Reusable workflows require confirmed working evidence')
        return _approval(hub, session, candidates, namespaces, project, directory, title,
                         apply=apply, confirmation_source=confirmation_source, valid_to=valid_to,
                         native=harvest is not None)

    if apply:
        with FileLock(hub.root / 'hub.lock', timeout=0), store.connect(write=True) as session:
            session.execute('BEGIN IMMEDIATE')
            return approve(session)
    with store.connect() as session:
        session.execute('BEGIN')
        return approve(session)
