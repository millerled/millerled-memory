"""Application backup checks and isolated, lossless telemetry quarantine."""

from contextlib import closing
import hashlib
from itertools import chain
import json
from pathlib import Path
import sqlite3
import sys


class SessionReconciliationError(ValueError):
    """Report a safe diagnostic code without exposing local paths or evidence."""


SESSION_REVISION_FIELDS = ('revision', 'namespace', 'session_id', 'turn_id', 'ordinal',
                           'observed_at', 'speaker', 'content')


def load_operations(engine):
    sys.path.insert(0, str(engine / 'scripts'))
    sys.path.insert(0, str(engine / 'memory-hub'))
    import memory_ops

    return memory_ops


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def repair_session_search_index(path):
    with closing(sqlite3.connect(path)) as db:
        issues = [row[0] for row in db.execute('PRAGMA quick_check')]
        allowed = 'malformed inverted index for FTS5 table main.messages_fts_trigram'
        if issues != [allowed]:
            raise ValueError('Session snapshot has defects outside the supported derived index')
        count = db.execute('SELECT COUNT(*) FROM messages').fetchone()[0]
        with db:
            db.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('rebuild')")
        if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('Session search index rebuild did not restore integrity')
        if db.execute('SELECT COUNT(*) FROM messages').fetchone()[0] != count:
            raise ValueError('Session message count changed during search index rebuild')
    return {'table': 'messages_fts_trigram', 'action': 'rebuild_snapshot_only', 'messages_preserved': count}


def backup(engine, home, config, destination, *, session_history=False, workbench=None,
           repair_session_index=False, session_database=None, review_queue=False):
    ops = load_operations(engine)
    queue = None
    if review_queue:
        from memory_hub import MemoryHub
        from memory_review_queue import queue_path

        queue = queue_path(MemoryHub(config, initialize=False, track_references=False))
        if not queue.is_file():
            raise ValueError('Review queue does not exist')
    repairs = []
    original_snapshot = ops.sqlite_snapshot

    def snapshot(source, target):
        try:
            original_snapshot(source, target)
        except ValueError:
            if not repair_session_index or Path(source).resolve() != (home / 'state.db').resolve():
                raise
            repairs.append(repair_session_search_index(target))

    # Reuse the existing backup locks and file selection with a per-call snapshot adapter.
    ops.sqlite_snapshot = snapshot
    try:
        result = ops.backup(home, config, destination, active_only=True,
                            session_history=session_history, workbench=workbench)
    finally:
        ops.sqlite_snapshot = original_snapshot
    manifest_path = destination / 'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    # Cover file corruption before restoration, in addition to SQLite integrity checks.
    manifest['status'] = 'incomplete'
    ops.atomic_json(manifest_path, manifest)
    if session_database is not None:
        relative = 'session-memory/sessions.sqlite'
        original_snapshot(session_database, destination / relative)
        manifest['databases'].append(relative)
        manifest['files'].append(relative)
        manifest['session_database_origin'] = str(session_database.resolve())
        backup_config = json.loads((destination / 'memory-hub/config.json').read_text(encoding='utf-8-sig'))
        configured = backup_config.get('archive_sessions', {})
        if configured:
            from memory_archive_sources import archive_source
            from memory_hub import MemoryHub

            hub = MemoryHub(config, initialize=False, track_references=False)
            hub.config = backup_config
            projects = []
            for project in configured:
                path, _ = archive_source(hub, project)
                if path.is_file() and path.samefile(session_database):
                    projects.append(project)
            manifest['archive_session_projects'] = sorted(projects)
    if queue is not None:
        relative = 'memory-hub/rumination.sqlite'
        original_snapshot(queue, destination / relative)
        manifest['databases'].append(relative)
        manifest['files'].append(relative)
    manifest['sha256'] = {name: digest(destination / name) for name in manifest['files']}
    manifest['snapshot_repairs'] = repairs
    manifest['status'] = 'complete'
    ops.atomic_json(manifest_path, manifest)
    result['content_hashes'] = len(manifest['sha256'])
    result['snapshot_repairs'] = repairs
    result['databases'] = len(manifest['databases'])
    result['files'] = len(manifest['files'])
    return result


def quarantine_usage(target):
    """Move orphan telemetry only inside the new restore, preserving every column."""
    source = target / 'state.db'
    if not source.is_file():
        return 0
    archive = target / 'recovery-quarantine.sqlite'
    with closing(sqlite3.connect(source)) as db:
        db.execute('ATTACH DATABASE ? AS quarantine', (str(archive),))
        with db:
            db.execute('CREATE TABLE quarantine.session_model_usage AS '
                       'SELECT rowid AS original_rowid,* FROM main.session_model_usage WHERE '
                       'session_id IS NOT NULL AND session_id NOT IN (SELECT id FROM main.sessions)')
            count = db.execute('SELECT COUNT(*) FROM quarantine.session_model_usage').fetchone()[0]
        # Commit the complete archive before changing the restored state database.
        # An interruption may leave a duplicate archive, but cannot lose the telemetry.
        with db:
            original = db.execute('SELECT rowid AS original_rowid,* FROM main.session_model_usage WHERE '
                                  'rowid IN (SELECT original_rowid FROM quarantine.session_model_usage) '
                                  'ORDER BY rowid').fetchall()
            archived = db.execute('SELECT * FROM quarantine.session_model_usage ORDER BY original_rowid').fetchall()
            if original != archived:
                raise ValueError('Quarantine readback differs from restored telemetry')
            db.execute('DELETE FROM main.session_model_usage WHERE rowid IN '
                       '(SELECT original_rowid FROM quarantine.session_model_usage)')
            if list(db.execute('PRAGMA main.foreign_key_check')):
                raise ValueError('Session foreign keys remain invalid after quarantine')
    return count


def _legacy_session_history_matches(backup_index, newer_index):
    fields = ('id', *SESSION_REVISION_FIELDS)
    turns = backup_index.execute('SELECT * FROM turns')
    revisions = (json.loads(row[0]) for row in backup_index.execute('SELECT payload FROM turn_revisions'))
    checked = False
    for previous in chain(turns, revisions):
        key = (previous['id'], previous['revision'])
        same = newer_index.execute('SELECT * FROM turns WHERE id=? AND revision=?', key).fetchone()
        if same is None:
            saved = newer_index.execute('SELECT payload FROM turn_revisions WHERE turn_key=? AND revision=?',
                                        key).fetchone()
            if saved is None:
                return False
            same = json.loads(saved[0])
        if any(previous[field] != same[field] for field in fields):
            return False
        checked = True
    return checked


def _hermes_reconciliation(baseline, newer):
    from session_memory import ARCHIVE_SOURCE_CHANGED

    bindings = 'SELECT namespace,source_path,file_identity,selector FROM hermes_sync'
    older_bindings = {row['namespace']: tuple(row) for row in baseline.execute(bindings)}
    matching = {row['namespace'] for row in newer.execute(bindings) if older_bindings.get(row['namespace']) == tuple(row)}
    suspensions = []
    for row in newer.execute('SELECT t.* FROM turns t JOIN hermes_sync h USING(namespace) '
                             "WHERE t.speaker=? AND t.content=''", (ARCHIVE_SOURCE_CHANGED,)):
        if row['namespace'] not in matching:
            continue
        key = row['namespace'], row['session_id'], row['turn_id']
        older = baseline.execute('SELECT * FROM turns WHERE namespace=? AND session_id=? AND turn_id=?', key).fetchone()
        if older is None or older['speaker'] == ARCHIVE_SOURCE_CHANGED:
            continue
        proof = newer.execute('SELECT payload FROM turn_revisions WHERE turn_key=? AND revision=?',
                              (row['id'], older['revision'])).fetchone()
        previous = json.loads(proof[0]) if proof else {}
        if (row['revision'] <= older['revision'] or not isinstance(previous, dict)
                or any(previous.get(field) != older[field] for field in SESSION_REVISION_FIELDS)):
            raise SessionReconciliationError('hermes_suspension_history_mismatch')
        # Only the proven inactive state moves to the restored copy.
        suspensions.append((key, row['ordinal'], row['observed_at'], row['revision']))
    hidden = []
    if newer.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hermes_hidden_sessions'").fetchone():
        hidden = [(namespace, sid) for namespace, sid in newer.execute(
            'SELECT namespace,session_id FROM hermes_hidden_sessions') if namespace in matching]
    return suspensions, hidden


def _apply_hermes_suspensions(db, suspensions):
    from session_memory import ARCHIVE_SOURCE_CHANGED, SessionMemory

    count = 0
    for (namespace, session_id, turn_id), ordinal, observed_at, revision in suspensions:
        row = db.execute('SELECT id FROM turns WHERE namespace=? AND session_id=? AND turn_id=?',
                         (namespace, session_id, turn_id)).fetchone()
        if row is None:  # Explicit withdrawals are applied first.
            continue
        change = {'namespace': namespace, 'session_id': session_id, 'turn_id': turn_id, 'ordinal': ordinal,
                  'observed_at': observed_at, 'speaker': ARCHIVE_SOURCE_CHANGED, 'content': ''}
        count += SessionMemory.write_turns(db, [change], native_namespace=namespace)['updated']
        db.execute('UPDATE turns SET revision=? WHERE id=? AND revision<?', (revision, row['id'], revision))
    return count


def _session_recovery_evidence(backup_path, newer_path, original_path, confirm_legacy):
    from session_app_archive import read_archive_history
    from session_memory import SESSION_SCHEMAS, SESSION_TABLES, SessionMemory

    older, newer = SessionMemory(backup_path), SessionMemory(newer_path)
    if older.path.samefile(newer.path):
        raise SessionReconciliationError('newer_session_index_must_be_separate')
    with older.connect() as baseline, newer.connect() as source:
        table_sets = []
        for db in (baseline, source):
            db.execute('BEGIN')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not SESSION_TABLES <= tables or db.execute('PRAGMA user_version').fetchone()[0] not in SESSION_SCHEMAS:
                raise SessionReconciliationError('unsupported_session_index')
            table_sets.append(tables)
        baseline_id, source_id = (SessionMemory.index_identity(db) for db in (baseline, source))
        if baseline_id is not None:
            if source_id != baseline_id:
                raise SessionReconciliationError('session_index_identity_mismatch')
            basis = 'session_index_identity'
        else:
            if not confirm_legacy:
                raise SessionReconciliationError('legacy_session_origin_confirmation_required')
            if (not original_path or Path(original_path) != newer.path
                    or not _legacy_session_history_matches(baseline, source)):
                raise SessionReconciliationError('legacy_session_origin_or_history_mismatch')
            basis = 'legacy_original_and_history'
        markers = source.execute('SELECT namespace,session_id,turn_id,withdrawn_at FROM session_withdrawals '
                                 'ORDER BY namespace,session_id,turn_id').fetchall() if 'session_withdrawals' in table_sets[1] else []
        hermes = _hermes_reconciliation(baseline, source) if all('hermes_sync' in tables for tables in table_sets) else ([], [])
        return baseline_id, source_id, basis, markers, read_archive_history(source), hermes


def restore(engine, source, destination, *, quarantine_orphan_usage=False, session_withdrawals_from=None,
            confirm_legacy_session_origin=False):
    ops = load_operations(engine)
    manifest = json.loads((source / 'manifest.json').read_text(encoding='utf-8'))
    session_relative = 'session-memory/sessions.sqlite'
    if session_withdrawals_from is not None and (session_relative not in manifest['databases']
                                                 or not session_withdrawals_from.is_file()):
        raise SessionReconciliationError('backup_or_newer_session_index_missing')
    if confirm_legacy_session_origin and session_withdrawals_from is None:
        raise SessionReconciliationError('newer_session_index_required_for_legacy_confirmation')
    hashes = manifest.get('sha256')
    if hashes is not None:
        if set(hashes) != set(manifest['files']):
            raise ValueError('Backup file hash inventory differs from manifest')
        for relative, expected in hashes.items():
            path = (source / relative).resolve()
            if not path.is_relative_to(source) or digest(path) != expected:
                raise ValueError('Backup content failed integrity verification')
    evidence = None
    if session_withdrawals_from is not None:
        evidence = _session_recovery_evidence(source / session_relative, session_withdrawals_from,
                                              manifest.get('session_database_origin'), confirm_legacy_session_origin)
    archive_bindings = {'included': [], 'unavailable': []}
    reconciled = {}
    original_relocation = ops.relocate_knowledge

    def relocate(target, receipt_manifest):
        config = target / 'memory-hub/config.json'
        cfg = json.loads(config.read_text(encoding='utf-8-sig'))
        if cfg.get('archive_sessions'):
            included = receipt_manifest.get('archive_session_projects', [])
            if (not isinstance(included, list) or any(not isinstance(item, str) for item in included)
                or included and (session_relative not in receipt_manifest['databases']
                                 or not (target / session_relative).is_file())):
                raise ValueError('Invalid archive session recovery inventory')
            restored = {}
            for project, binding in cfg['archive_sessions'].items():
                if project in included:
                    restored[project] = {**binding, 'database': '../' + session_relative}
                else:
                    archive_bindings['unavailable'].append(project)
            archive_bindings['included'] = sorted(restored)
            cfg['archive_sessions'] = restored
            ops.atomic_json(config, cfg)
        if evidence is not None:
            from hermes_session_sync import HIDDEN_SESSION_TABLE, RESET_HIDDEN_SESSION
            from session_app_archive import reconcile_archive_history
            from session_memory import SessionMemory

            baseline_id, source_id, basis, markers, history, hermes = evidence
            suspensions, hidden_sessions = hermes
            session_path = target / session_relative
            with SessionMemory(session_path).connect(write=True) as db:
                db.execute('BEGIN IMMEDIATE')
                if SessionMemory.index_identity(db) != baseline_id:
                    raise SessionReconciliationError('restored_session_index_changed_after_validation')
                if baseline_id is None and source_id is not None:
                    SessionMemory.set_identity(db, source_id)
                reconciled.update(session_reconciliation_basis=basis,
                                  session_withdrawals=SessionMemory.merge_withdrawals(db, markers),
                                  session_archive_recheck=reconcile_archive_history(db, history),
                                  hermes_suspensions_applied=_apply_hermes_suspensions(db, suspensions),
                                  hermes_visibility_sessions_queued=len(hidden_sessions))
                if hidden_sessions:
                    # The donor may have replayed turns that were never in this backup.
                    db.execute(HIDDEN_SESSION_TABLE)
                    db.executemany(RESET_HIDDEN_SESSION, hidden_sessions)
        return original_relocation(target, receipt_manifest)

    ops.relocate_knowledge = relocate
    try:
        receipt = ops.verify_backup(source, destination)
    finally:
        ops.relocate_knowledge = original_relocation
    # Leave an interrupted audit visibly incomplete rather than trusting the older receipt.
    receipt['status'] = 'incomplete'
    receipt['archive_sessions'] = archive_bindings
    receipt.update(reconciled)
    ops.atomic_json(destination / 'restore-check.json', receipt)
    if quarantine_orphan_usage and receipt['orphaned_session_usage_rows']:
        receipt['quarantined_session_usage_rows'] = quarantine_usage(destination)
    from memory_diagnostics import source_audit
    from memory_hub import MemoryHub

    hub = MemoryHub(destination / 'memory-hub/config.json', initialize=False)
    receipt['source_quality'] = source_audit(hub)
    receipt['source_backup'] = str(source)
    remaining = receipt['orphaned_session_usage_rows'] - receipt.get('quarantined_session_usage_rows', 0)
    receipt['remaining_orphaned_session_usage_rows'] = remaining
    receipt['backup_content_integrity'] = 'verified' if hashes is not None else 'unknown_legacy_backup'
    receipt['restoration_status'] = 'ok' if not remaining else 'degraded'
    reasons = []
    if remaining:
        reasons.append('orphaned_session_usage')
    if hashes is None:
        reasons.append('legacy_backup_without_content_hashes')
    if receipt['source_quality']['status'] != 'ok':
        reasons.append('source_quality_requires_review')
    if receipt.get('session_archive_recheck', {}).get('version_conflicts'):
        reasons.append('archive_source_version_conflict')
    if receipt['knowledge']['missing_sources_at_backup']:
        reasons.append('missing_sources_at_backup')
    receipt['status'] = 'degraded' if reasons else 'ok'
    receipt['issues'] = reasons
    ops.atomic_json(destination / 'restore-check.json', receipt)
    return receipt
