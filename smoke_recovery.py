"""Exercise recovery and diagnostic failures using an isolated source-backed fixture."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
from shutil import copyfile
import sqlite3
import subprocess
import sys
import tempfile


def smoke(engine):
    sys.path.insert(0, str(engine / 'memory-hub'))
    from memory_hub import MemoryHub

    ctl = Path(__file__).with_name('memoryctl.py')

    def cli(config, *arguments, expected=0):
        run = subprocess.run([sys.executable, '-B', str(ctl), '--engine', str(engine),
                              '--config', str(config), *map(str, arguments)],
                             capture_output=True, text=True, encoding='utf-8', timeout=30)
        assert run.returncode == expected, (arguments, run.stderr, run.stdout)
        return json.loads(run.stdout)

    with tempfile.TemporaryDirectory(prefix='memory-recovery-') as temporary:
        root = Path(temporary)
        home, vault = root / 'home', root / 'vault'
        config = home / 'memory-hub/config.json'
        config.parent.mkdir(parents=True)
        source = vault / 'diary/2026-11-23.md'
        source.parent.mkdir(parents=True)
        statement = '合成项目完成一次恢复验证。'
        source.write_text(statement, encoding='utf-8')
        config.write_text(json.dumps({'hermes_home': str(home), 'vault': str(vault),
                                     'inputs': [{'kind': 'diary', 'path': 'diary', 'project': '合成项目'}]}),
                          encoding='utf-8')
        hub = MemoryHub(config)
        hub.scan()
        hub.analyze(1, lambda batch: {'entities': [], 'records': [{
            'kind': 'event', 'title': statement, 'statement': statement, 'claim_type': 'reported',
            'entities': [], 'evidence': [{'unit_id': batch['units'][0]['id'], 'quote': statement}]}]})
        hub.handoff('合成项目', '合成项目交接 CANARY-RECOVERY')
        with closing(sqlite3.connect(home / 'state.db')) as db, db:
            db.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,hidden INTEGER DEFAULT 0)')
            db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT)')
            db.execute("INSERT INTO messages VALUES(1,'current','user','合成消息')")
            db.execute("INSERT INTO sessions VALUES('current',1)")
            db.execute('CREATE TABLE session_model_usage(session_id TEXT REFERENCES sessions(id),tokens INTEGER)')
            db.execute("INSERT INTO session_model_usage VALUES('missing',42)")
            db.execute("CREATE VIRTUAL TABLE messages_fts_trigram USING fts5(content, tokenize='trigram')")
            db.execute("INSERT INTO messages_fts_trigram(rowid,content) VALUES(1,'synthetic session message')")
            db.execute('DELETE FROM messages_fts_trigram_docsize WHERE id=1')
        before = hub.database.read_bytes()
        names = {str(p.relative_to(home)) for p in home.rglob('*')}
        report = cli(config, 'doctor', '--verify-sources', '--verify-session-index', expected=2)
        assert report['checks']['sources']['status'] == 'ok'
        assert report['checks']['maintenance']['status'] == 'unknown'
        assert report['checks']['session_integrity']['snapshot_index_rebuild_supported']
        assert before == hub.database.read_bytes()
        assert names == {str(p.relative_to(home)) for p in home.rglob('*')}
        absent = root / 'absent/config.json'
        report = cli(absent, 'doctor', expected=1)
        assert report['checks']['index']['error_type'] == 'FileNotFoundError'
        assert not absent.parent.exists()
        (home / 'memory').mkdir(exist_ok=True)
        (home / 'memory/daily_status.json').write_text('{', encoding='utf-8')
        report = cli(config, 'doctor', expected=1)
        assert report['checks']['maintenance']['status'] == 'error'

        snapshot, restored = root / 'snapshot', root / 'restored'
        logs = home / 'logs'
        logs.mkdir(exist_ok=True)
        timestamp = datetime.now().replace(microsecond=0).isoformat()
        (logs / 'nightly-receipt.json').write_text(json.dumps({
            'status': 'ok', 'finished': timestamp, 'harvest_queue': {'status': 'drained'},
            'steps': [{'step': 'decay', 'rc': 0}]}), encoding='utf-8')
        (logs / 'nightly-progress.json').write_text(json.dumps({
            'status': 'running', 'started': timestamp + '.500000', 'active_step': 'promote-extract'}),
            encoding='utf-8')
        (home / 'memory/daily_status.json').write_text(json.dumps({
            'status': 'ok', 'finished_at': datetime.now(timezone.utc).isoformat(),
            'phases': {'hermes': {'status': 'pending'}, 'knowledge': {'status': 'ok'}}}), encoding='utf-8')
        report = cli(config, 'doctor', expected=2)
        assert report['checks']['maintenance']['status'] == 'degraded'
        assert report['checks']['nightly']['recorded_status'] == 'running'
        assert report['checks']['nightly']['active_step'] == 'promote-extract'
        (home / 'memory/daily_status.json').write_text(json.dumps({
            'status': 'ok', 'finished_at': datetime.now(timezone.utc).isoformat(), 'phases': {}}), encoding='utf-8')
        harvest = home / 'memory/harvest_state.json'
        harvest.write_text(json.dumps({'last_msg_id': 1, 'last_job_id': 'fixture',
                                       'deferred': {'1': ['current', 0]}}), encoding='utf-8')
        result = cli(config, 'backup', snapshot, '--with-session-history', '--repair-session-search-index')
        assert result['content_hashes'] > 0
        assert result['snapshot_repairs'][0]['messages_preserved'] == 1
        result = cli(config, 'restore', snapshot, restored, '--quarantine-orphan-usage')
        assert result['status'] == 'ok' and result['quarantined_session_usage_rows'] == 1
        assert result['source_quality']['status'] == 'ok'
        assert (restored / 'memory/harvest_state.json').read_bytes() == harvest.read_bytes()
        for path in (home / 'state.db', snapshot / 'state.db'):
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("SELECT tokens FROM session_model_usage WHERE session_id='missing'").fetchone() == (42,)
        with closing(sqlite3.connect(restored / 'recovery-quarantine.sqlite')) as db:
            assert db.execute('SELECT tokens FROM session_model_usage').fetchone() == (42,)
        recovered_config = restored / 'memory-hub/config.json'
        packet = cli(recovered_config, 'hub', 'packet', '--project', '合成项目')
        assert packet['handoff']['content'] == '合成项目交接 CANARY-RECOVERY'
        cli(recovered_config, 'check')
        report = cli(config, 'doctor', '--backup-root', root, expected=2)
        assert report['checks']['recovery']['status'] == 'ok'
        cli(config, 'backup', root / 'not-yet-restored')
        report = cli(config, 'doctor', '--backup-root', root, expected=2)
        assert report['checks']['recovery']['status'] == 'degraded'
        assert not report['checks']['recovery']['latest_backup_restore_pair_matches']

        # Older verification ignored invalid source evidence in its overall status.
        with hub.connect() as db:
            row = dict(db.execute('SELECT * FROM records LIMIT 1').fetchone())
            payload = json.loads(row['payload'])
            payload['based_on'] = [row['id']]
            row.update(id='invalid-workflow', source_id=None, status='confirmed', kind='workflow',
                       payload=json.dumps(payload))
            columns = list(row)
            db.execute('INSERT INTO records (' + ','.join(columns) + ') VALUES ('
                       + ','.join('?' for _ in columns) + ')', [row[key] for key in columns])
        flawed = root / 'flawed'
        cli(config, 'backup', flawed)
        result = cli(config, 'restore', flawed, root / 'flawed-restore', expected=2)
        assert result['source_quality']['reasons'] == {'based_on_not_confirmed_same_project': 1}
        assert result['issues'] == ['source_quality_requires_review']

        copied_config = snapshot / 'memory-hub/config.json'
        copied_config.write_text('{}', encoding='utf-8')
        run = subprocess.run([sys.executable, str(ctl), '--engine', str(engine), 'restore',
                              str(snapshot), str(root / 'corrupted-restore')], capture_output=True, timeout=20)
        assert run.returncode != 0 and not (root / 'corrupted-restore').exists()
    smoke_session_reconciliation(cli, MemoryHub)
    smoke_hermes_reconciliation(cli, MemoryHub)
    print('PASS: read-only diagnostics, missing index, corrupt receipts, full recovery, lossless orphan '
          'quarantine, source-quality degradation, corruption refusal, session identity, offline Hermes rewind, MCP and recall')


def smoke_session_reconciliation(cli, hub_class):
    from session_memory import SessionMemory

    with tempfile.TemporaryDirectory(prefix='memory-session-recovery-') as temporary:
        root = Path(temporary)
        vault, home = root / 'vault', root / 'home'
        vault.mkdir()
        config = home / 'memory-hub/config.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(home), 'inputs': []}), encoding='utf-8')
        hub_class(config)
        original = SessionMemory(root / 'original.sqlite')
        foreign = SessionMemory(root / 'foreign.sqlite')
        turn = {'namespace': 'codex', 'session_id': 'same-session', 'turn_id': 'same-turn', 'ordinal': 1,
                'observed_at': '2026-01-02', 'speaker': 'user', 'content': 'original synthetic turn'}
        original.ingest([turn])
        foreign.ingest([{**turn, 'content': 'unrelated synthetic turn'}])
        foreign.withdraw('codex', 'same-session', apply=True)
        backup = root / 'backup'
        before = original.path.read_bytes()
        cli(config, 'backup', backup, '--session-db', original.path)
        rejected = root / 'rejected'
        result = cli(config, 'restore', backup, rejected, '--session-withdrawals-from', foreign.path, expected=1)
        assert result['reason'] == 'session_index_identity_mismatch' and not rejected.exists()
        copy = SessionMemory(root / 'moved-copy.sqlite')
        copyfile(original.path, copy.path)
        copy.withdraw('codex', 'same-session', apply=True)
        newer = copy.path.read_bytes()
        restored = root / 'true-copy'
        result = cli(config, 'restore', backup, restored, '--session-withdrawals-from', copy.path)
        assert result['session_reconciliation_basis'] == 'session_index_identity'
        assert result['session_withdrawals'] == {'markers_checked': 1, 'turns_removed': 1}
        restored_index = SessionMemory(restored / 'session-memory/sessions.sqlite')
        assert restored_index.ingest([turn])['withdrawn'] == 1
        assert original.path.read_bytes() == before and copy.path.read_bytes() == newer

        # Simulate a pre-identity database at its original path, then migrate it on first write.
        with original.connect(write=True) as db:
            db.execute('DROP TABLE session_index_identity')
        legacy = root / 'legacy-backup'
        cli(config, 'backup', legacy, '--session-db', original.path)
        cli(config, 'restore', legacy, root / 'legacy-plain')
        original.withdraw('codex', 'same-session', apply=True)
        before = original.path.read_bytes()
        args = ['--session-withdrawals-from', original.path]
        result = cli(config, 'restore', legacy, root / 'legacy-unconfirmed', *args, expected=1)
        assert result['reason'] == 'legacy_session_origin_confirmation_required'
        assert not (root / 'legacy-unconfirmed').exists()
        legacy_restored = root / 'legacy-confirmed'
        result = cli(config, 'restore', legacy, legacy_restored, *args, '--confirm-legacy-session-origin')
        assert result['session_reconciliation_basis'] == 'legacy_original_and_history'
        assert result['session_withdrawals']['turns_removed'] == 1
        with original.connect() as source, SessionMemory(legacy_restored / 'session-memory/sessions.sqlite').connect() as db:
            assert SessionMemory.index_identity(source) == SessionMemory.index_identity(db) is not None
        assert original.path.read_bytes() == before

        # Reusing the correct filename alone cannot let a different database through.
        copyfile(foreign.path, original.path)
        result = cli(config, 'restore', legacy, root / 'legacy-wrong-source', *args,
                     '--confirm-legacy-session-origin', expected=1)
        assert result['reason'] == 'legacy_session_origin_or_history_mismatch'
        assert not (root / 'legacy-wrong-source').exists()


def smoke_hermes_reconciliation(cli, hub_class):
    from hermes_session_sync import sync_hermes
    from session_memory import ARCHIVE_SOURCE_CHANGED, SessionMemory

    with tempfile.TemporaryDirectory(prefix='memory-hermes-recovery-') as temporary:
        root = Path(temporary)
        vault, home = root / 'vault', root / 'home'
        vault.mkdir()
        config = home / 'memory-hub/config.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'vault':str(vault),'hermes_home':str(home),'inputs':[]}),encoding='utf-8')
        hub_class(config)
        source = root / 'native.sqlite'
        with closing(sqlite3.connect(source)) as db:
            db.executescript('''
                CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,hidden INTEGER);
                INSERT INTO sessions VALUES('s','desktop',0);
                CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT,session_id TEXT,role TEXT,content TEXT,
                  timestamp REAL,active INTEGER DEFAULT 1,compacted INTEGER DEFAULT 0,
                  display_kind TEXT,_compressed_summary INTEGER DEFAULT 0);
                INSERT INTO messages(session_id,role,content,timestamp) VALUES
                  ('s','user','回退的红色备忘。',1730000000),('s','assistant','原有蓝色索引。',1730000001),
                  ('s','user','明确撤回的绿色记录。',1730000002);
            ''')
            donor = SessionMemory(root/'donor.sqlite')
            fork = root/'fork.sqlite'
            backup, fork_backup = root/'before', root/'fork-backup'
            assert sync_hermes(donor.path,source,'hermes',session_id='s')['added'] == 3
            cli(config,'backup',backup,'--session-db',donor.path)
            copyfile(donor.path,fork)
            with db:
                db.execute("UPDATE messages SET content='独立分支中的改写。' WHERE id=1")
            assert sync_hermes(fork,source,'hermes',session_id='s',replay_after_id=0)['updated'] == 1
            cli(config,'backup',fork_backup,'--session-db',fork)
            with db:
                db.execute("UPDATE messages SET active=0,content='回退的红色备忘。' WHERE id=1")
                db.execute("UPDATE messages SET content='供体更新的蓝色索引。' WHERE id=2")
                db.execute("INSERT INTO messages(session_id,role,content,timestamp) "
                           "VALUES('s','user','只有新供体才有的记录。',1730000003)")
            assert sync_hermes(donor.path,source,'hermes',session_id='s')['rewound_suspended'] == 1
            assert sync_hermes(donor.path,source,'hermes',session_id='s',replay_after_id=0)['updated'] == 1
            donor.withdraw('hermes','s','3',apply=True)
        source.rename(root/'offline-native.sqlite')
        before_donor = donor.path.read_bytes()
        before_backup = (backup/'session-memory/sessions.sqlite').read_bytes()
        old = root/'old-alone'
        cli(config,'restore',backup,old)
        assert len(SessionMemory(old/'session-memory/sessions.sqlite').turns('hermes')) == 3

        for i in range(2):
            recovered = root/f'recovered-{i}'
            result = cli(config,'restore',backup,recovered,'--session-withdrawals-from',donor.path)
            assert result['hermes_suspensions_applied'] == 1 and result['session_withdrawals']['turns_removed'] == 1
            restored = SessionMemory(recovered/'session-memory/sessions.sqlite')
            assert [row['content'] for row in restored.turns('hermes')] == ['原有蓝色索引。']
            with restored.connect() as db:
                row = db.execute("SELECT speaker,revision,content FROM turns WHERE turn_id='1'").fetchone()
                assert tuple(row) == (ARCHIVE_SOURCE_CHANGED,2,'')
                revision = db.execute("SELECT payload FROM turn_revisions WHERE turn_key="
                                      "(SELECT id FROM turns WHERE turn_id='1') AND revision=1").fetchone()
                assert json.loads(revision[0])['content'] == '回退的红色备忘。'

        foreign = SessionMemory(root/'new-binding.sqlite')
        copyfile(donor.path,foreign.path)
        with foreign.connect(write=True) as db:
            db.execute("UPDATE hermes_sync SET file_identity='different-origin' WHERE namespace='hermes'")
        other = root/'unmatched-binding'
        result = cli(config,'restore',backup,other,'--session-withdrawals-from',foreign.path)
        assert result['hermes_suspensions_applied'] == 0
        assert [r['turn_id'] for r in SessionMemory(other/'session-memory/sessions.sqlite').turns('hermes')] == ['1','2']

        conflict = root/'conflicting-branch'
        result = cli(config,'restore',fork_backup,conflict,'--session-withdrawals-from',donor.path,expected=1)
        assert result['reason'] == 'hermes_suspension_history_mismatch' and not conflict.exists()
        corrupted = SessionMemory(root/'history-mismatch.sqlite')
        copyfile(donor.path,corrupted.path)
        with corrupted.connect(write=True) as db:
            db.execute("UPDATE turn_revisions SET payload=json_set(payload,'$.content','different evidence') "
                       "WHERE turn_key=(SELECT id FROM turns WHERE turn_id='1') AND revision=1")
        mismatch = root/'mismatched-history'
        result = cli(config,'restore',backup,mismatch,'--session-withdrawals-from',corrupted.path,expected=1)
        assert result['reason'] == 'hermes_suspension_history_mismatch' and not mismatch.exists()

        paused = root/'paused-backup'
        cli(config,'backup',paused,'--session-db',donor.path)
        later = SessionMemory(root/'reactivated.sqlite')
        copyfile(donor.path,later.path)
        with later.connect(write=True) as db:
            row = dict(db.execute("SELECT * FROM turns WHERE turn_id='1'").fetchone())
            later.write_turns(db,[{**row,'speaker':'user','content':'恢复后才出现的新正文。'}],native_namespace='hermes')
        recovered = root/'paused-still'
        result = cli(config,'restore',paused,recovered,'--session-withdrawals-from',later.path)
        assert result['hermes_suspensions_applied'] == 0
        assert [r['turn_id'] for r in SessionMemory(recovered/'session-memory/sessions.sqlite').turns('hermes')] == ['2','4']
        assert donor.path.read_bytes() == before_donor and (backup/'session-memory/sessions.sqlite').read_bytes() == before_backup

        offline = root/'offline-native.sqlite'
        offline.rename(source)
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE sessions SET hidden=1 WHERE id='s'")
        assert sync_hermes(donor.path,source,'hermes',session_id='s')['hidden_suspended'] == 2
        source.rename(offline)
        before_hidden = donor.path.read_bytes()
        recovered = root/'hidden-restore'
        result = cli(config,'restore',backup,recovered,'--session-withdrawals-from',donor.path)
        assert result['hermes_suspensions_applied'] == 2 and result['hermes_visibility_sessions_queued'] == 1
        restored = SessionMemory(recovered/'session-memory/sessions.sqlite')
        assert restored.turns('hermes') == [] and donor.path.read_bytes() == before_hidden

        offline.rename(source)
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE sessions SET hidden=0 WHERE id='s'")
        result = sync_hermes(restored.path,source,'hermes',session_id='s')
        assert result['visibility_replay']['updated'] == 1 and not result['more']
        assert [r['turn_id'] for r in restored.turns('hermes')] == ['2','4']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    smoke(parser.parse_args().engine.resolve())
