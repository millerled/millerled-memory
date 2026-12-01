"""Exercise the native importer, including atomic cursor recovery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from hermes_origins import RUNTIME_USER_NOTICES, verify_hermes_turn
from hermes_session_sync import HermesSyncError, file_identity, sync_hermes
from session_memory import SessionMemory


def smoke(root):
    source = root / 'Hermes 状态.db'
    database = root / 'sessions.sqlite'
    memory = SessionMemory(database)
    ctl = Path(__file__).with_name('memoryctl.py')

    def sync(**kwargs):
        return sync_hermes(database, source, 'capture', **{'session_id': 'allowed', **kwargs})

    # Open a v1-format destination that already has a manually imported turn.
    manual = {'namespace': 'manual', 'session_id': 's', 'turn_id': '1', 'ordinal': 1,
              'observed_at': '', 'speaker': 'user', 'content': 'manual note'}
    memory.ingest([manual])
    with memory.connect(write=True) as db:
        db.executescript('DROP TABLE hermes_sync; PRAGMA user_version=1;')

    with closing(sqlite3.connect(source)) as writer:
        writer.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, hidden INTEGER);
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
                                  timestamp REAL, content TEXT, display_kind TEXT,
                                  _compressed_summary INTEGER DEFAULT 0);
            INSERT INTO sessions VALUES('allowed','desktop',0),('other','desktop',0),('hidden','desktop',1);
            INSERT INTO messages(session_id, role, timestamp, content, display_kind, _compressed_summary) VALUES
              ('other','user',1730000000,'OTHER_SESSION_CANARY',NULL,0),
              ('allowed','tool',1730000000,'TOOL_CANARY',NULL,0),
              ('allowed','user',1730000000,'项目交付时间是周五',NULL,0),
              ('allowed','user',1730000000,'INTERNAL_CANARY','internal_notification',0),
              ('allowed','assistant',1730000000,'SUMMARY_CANARY',NULL,1),
              ('hidden','user',1730000000,'HIDDEN_SESSION_CANARY',NULL,0),
              ('allowed','user',1730000000,'允许导入用户追加说明','steer',0);
        ''')
        empty = sync(batch_size=2)
        assert empty['added'] == 0 and empty['checkpoint'] == 2 and empty['more']
        assert memory.rank('manual', 'note')[0]['revision'] == 1
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: sync(batch_size=2), range(2)))
        assert sorted(r['checkpoint'] for r in results) == [4, 6]
        assert sum(r['added'] for r in results) == 1
        args = [str(ctl), 'session-sync-hermes', str(database), '--source', str(source),
                '--namespace', 'capture', '--session-id', 'allowed']
        native = subprocess.run([sys.executable, *args], capture_output=True, encoding='utf-8', check=True)
        assert json.loads(native.stdout)['checkpoint'] == 7
        assert sync()['added'] == 0
        assert [r['turn_id'] for r in memory.turns('capture')] == ['3', '7']

        with writer:
            writer.execute("UPDATE messages SET content='项目交付时间是周日' WHERE id=3")
        assert sync()['updated'] == 0
        replay = sync(replay_after_id=2, batch_size=1)
        assert replay['updated'] == 1 and replay['checkpoint'] == 7 and replay['more']
        assert not memory.rank('capture', '周五')
        assert memory.rank('capture', '周日')[0]['revision'] == 2

        with writer:
            writer.execute("INSERT INTO messages(session_id,role,timestamp,content) "
                           "VALUES('allowed','assistant',1730000001,'复核凭据'),"
                           "('allowed','user','bad-timestamp','INVALID_CANARY')")
        try:
            sync()
        except HermesSyncError:
            pass
        else:
            raise AssertionError('Invalid source batch was accepted')
        assert not memory.rank('capture', '复核凭据')
        with memory.connect() as db:
            assert db.execute('SELECT last_id FROM hermes_sync').fetchone()[0] == 7
        with writer:
            writer.execute('UPDATE messages SET timestamp=1730000002 WHERE id=9')
        assert sync()['added'] == 2
        assert memory.rank('capture', '复核凭据')[0]['turn_id'] == '8'

        by_channel = sync_hermes(database, source, 'desktop', channel='desktop')
        assert by_channel['added'] == 5
        assert not memory.rank('desktop', 'HIDDEN_SESSION_CANARY')
        assert not memory.rank('capture', 'OTHER_SESSION_CANARY')

        with closing(sqlite3.connect(root / 'restored.sqlite')) as restored:
            with memory.connect() as db:
                db.backup(restored)
        with writer:
            writer.execute("INSERT INTO messages(session_id,role,timestamp,content) "
                           "VALUES('allowed','user',1730000003,'backupsentinel')")
        receipt = sync_hermes(root / 'restored.sqlite', source, 'capture', session_id='allowed')
        assert receipt['scanned_after_id'] == 9 and receipt['added'] == 1

        with subprocess.Popen([sys.executable, *args, '--watch', '1'], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding='utf-8') as watcher:
            try:
                deadline = monotonic() + 10
                while not memory.rank('capture', 'backupsentinel') and monotonic() < deadline:
                    assert watcher.poll() is None
                    sleep(0.1)
                assert memory.rank('capture', 'backupsentinel')[0]['turn_id'] == '10'
                with writer:
                    writer.execute("INSERT INTO messages(session_id,role,timestamp,content) "
                                   "VALUES('allowed','user',1730000004,'watcherpollsentinel')")
                deadline = monotonic() + 10
                while not memory.rank('capture', 'watcherpollsentinel') and monotonic() < deadline:
                    assert watcher.poll() is None
                    sleep(0.1)
                assert memory.rank('capture', 'watcherpollsentinel')[0]['turn_id'] == '11'
            finally:
                watcher.terminate()
                watcher.communicate(timeout=5)

    for attempt in (lambda: sync(session_id='other'),
                    lambda: sync_hermes(source, source, 'capture', session_id='allowed'),
                    lambda: memory.ingest([memory.turns('capture')[0]])):
        try:
            attempt()
        except ValueError:
            pass
        else:
            raise AssertionError('Write or rebind outside the configured source was accepted')
    assert memory.withdraw('capture', 'allowed', '3', apply=True)['turns'] == 1
    replay = sync(replay_after_id=2, batch_size=1)
    assert replay['withdrawn'] == 1 and replay['checkpoint'] == 11
    assert not memory.rank('capture', '周日') and memory.rank('desktop', '周日')
    source.rename(root / 'original.db')
    with closing(sqlite3.connect(source)) as replacement:
        replacement.execute('CREATE TABLE unrelated(key)')
    try:
        sync()
    except HermesSyncError as exc:
        assert 'Source file or selector changed' in str(exc)
    else:
        raise AssertionError('Replaced source was accepted')


def smoke_automation(root):
    source = root / 'automated-source.db'
    database = root / 'origin-test.sqlite'
    store = SessionMemory(database)
    with closing(sqlite3.connect(source)) as writer:
        writer.executescript('''
            CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, hidden INTEGER);
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
                                  timestamp REAL, content TEXT, display_kind TEXT,
                                  _compressed_summary INTEGER DEFAULT 0);
            INSERT INTO sessions VALUES('cron-run','cron',0),('worker','kanban',0),
                ('delegated','subagent',0),('tool-run','tool',0),('human','desktop',0),('unknown',NULL,0);
            INSERT INTO messages(session_id,role,timestamp,content) VALUES
                ('cron-run','user',1730000000,'决定：重复巡检专用提示。'),
                ('cron-run','assistant',1730000001,'重复巡检结果。'),
                ('worker','user',1730000002,'BOARD_NOISE'),
                ('delegated','user',1730000003,'DELEGATED_NOISE'),
                ('tool-run','user',1730000004,'TOOL_NOISE'),
                ('human','user',1730000005,'人类正式决定。'),
                ('unknown','user',1730000006,'旧来源保留。');
        ''')

    before = source.read_bytes()
    for index, (channel, session_id) in enumerate((('cron','cron-run'), ('kanban','worker'),
                                                  ('subagent','delegated'), ('tool','tool-run'))):
        for args in ({'session_id': session_id}, {'channel': channel}):
            namespace = f"excluded-{index}-{next(iter(args))}"
            result = sync_hermes(database, source, namespace, batch_size=1, **args)
            assert result['excluded_origin'] == channel and not result['more']
            assert result['added'] == result['updated'] == 0 and result['checkpoint'] == 7
            assert not store.turns(namespace)

    assert sync_hermes(database, source, 'interactive', channel='desktop')['added'] == 1
    assert sync_hermes(database, source, 'unknown', session_id='unknown')['added'] == 1
    ctl = Path(__file__).with_name('memoryctl.py')
    watch = subprocess.run([sys.executable, str(ctl), 'session-sync-hermes', str(database), '--source', str(source),
                            '--namespace', 'excluded-0-channel', '--channel', 'cron', '--watch', '1'],
                           capture_output=True, encoding='utf-8', check=True, timeout=5)
    assert json.loads(watch.stdout)['excluded_origin'] == 'cron'
    human = store.turns('interactive')
    identity = file_identity(source)
    with store.connect(write=True) as target:
        target.execute('INSERT INTO hermes_sync VALUES(?,?,?,?,?,?)',
                       ('legacy', str(source.resolve()), identity, json.dumps(('id', 'cron-run')), 2, ''))
        for turn, speaker, content in (('1', 'user', '决定：重复巡检专用提示。'),
                                       ('2', 'assistant', '重复巡检结果。')):
            store.write_turns(target, [{'namespace': 'legacy', 'session_id': 'cron-run', 'turn_id': turn,
                'ordinal': int(turn), 'observed_at': '2024-10-27', 'speaker': speaker, 'content': content}],
                native_namespace='legacy')
        target.execute('CREATE TRIGGER cancel_checkpoint BEFORE UPDATE ON hermes_sync '
                       "WHEN new.namespace='legacy' BEGIN SELECT RAISE(ABORT,'synthetic rollback'); END")

    assert store.rank('legacy', '重复巡检')
    try:
        sync_hermes(database, source, 'legacy', session_id='cron-run')
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError('A failed checkpoint committed its turn changes')
    assert len(store.turns('legacy')) == 2 and store.rank('legacy', '重复巡检')
    with store.connect(write=True) as target:
        assert target.execute('SELECT count(*) FROM turn_revisions').fetchone()[0] == 0
        assert target.execute("SELECT last_id FROM hermes_sync WHERE namespace='legacy'").fetchone()[0] == 2
        target.execute('DROP TRIGGER cancel_checkpoint')
    restored = sync_hermes(database, source, 'legacy', session_id='cron-run')
    assert restored['updated'] == 2 and restored['added'] == 0 and restored['checkpoint'] == 7
    assert restored['excluded_origin'] == 'cron' and not store.turns('legacy') and not store.rank('legacy', '重复巡检')
    replay = sync_hermes(database, source, 'legacy', session_id='cron-run', replay_after_id=0)
    assert replay['updated'] == replay['added'] == 0 and replay['checkpoint'] == 7
    assert store.turns('interactive') == human and source.read_bytes() == before
    with store.connect() as target:
        revisions = [json.loads(row[0])['content'] for row in target.execute('SELECT payload FROM turn_revisions')]
        assert revisions == ['决定：重复巡检专用提示。', '重复巡检结果。']


def smoke_rewind(root):
    source = root / 'native-rewind.db'
    database = root / 'rewind-index.sqlite'
    store = SessionMemory(database)

    def sync(**options):
        return sync_hermes(database, source, 'selected', session_id='main', **options)

    with closing(sqlite3.connect(source)) as writer:
        writer.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT,hidden INTEGER);
            INSERT INTO sessions VALUES('main','desktop',0),('elsewhere','desktop',0);
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT,session_id TEXT,role TEXT,
              content TEXT,timestamp REAL,active INTEGER DEFAULT 1,compacted INTEGER DEFAULT 0,
              display_kind TEXT,_compressed_summary INTEGER DEFAULT 0);
            INSERT INTO messages(session_id,role,content,timestamp,active,compacted) VALUES
              ('main','user','旧撤回内容不可补录',1730000000,0,0),
              ('main','user','仍有效的压缩归档',1730000001,0,1),
              ('main','user','稍后撤回的旧稿',1730000002,1,0),
              ('elsewhere','user','不同范围的旧稿',1730000003,1,0),
              ('main','user','随后压缩的历史说明',1730000004,1,0),
              ('main','assistant','稍后在监听期间撤回',1730000005,1,0);
        ''')
        assert sync()['added'] == 4
        assert [r['turn_id'] for r in store.turns('selected')] == ['2','3','5','6']
        assert sync_hermes(database, source, 'other', session_id='elsewhere')['added'] == 1
        before = store.turns('other')
        backup = root / 'before-native-rewind.sqlite'
        with closing(sqlite3.connect(backup)) as copy, store.connect() as current:
            current.backup(copy)

        with writer:
            writer.execute('UPDATE messages SET active=0 WHERE id IN (3,4,5)')
            writer.execute('UPDATE messages SET compacted=1 WHERE id=5')
            writer.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES('main','user','时刻无效','bad')")
        try:
            sync()
        except HermesSyncError:
            pass
        else:
            raise AssertionError('Invalid append succeeded after rewind recheck')
        assert store.rank('selected','撤回的旧稿')
        with store.connect() as db:
            assert db.execute('SELECT count(*) FROM turn_revisions').fetchone()[0] == 0
            assert db.execute("SELECT last_id FROM hermes_sync WHERE namespace='selected'").fetchone()[0] == 6
        with writer:
            writer.execute("UPDATE messages SET timestamp=1730000006,content='采用有效的新稿' WHERE id=7")
        result = sync()
        assert result['rewound_suspended'] == result['updated'] == result['added'] == 1
        assert result['checkpoint'] == 7 and store.turns('other') == before
        assert [r['turn_id'] for r in store.turns('selected')] == ['2','5','6','7']
        assert '稍后撤回的旧稿' not in store.context('selected','旧稿',strategy='session')['context']
        assert sync(replay_after_id=0)['added'] == 0 and sync()['updated'] == 0
        assert sync_hermes(backup,source,'selected',session_id='main')['rewound_suspended'] == 1

        ctl = Path(__file__).with_name('memoryctl.py')
        args = [sys.executable,str(ctl),'session-sync-hermes',str(database),'--source',str(source),
                '--namespace','selected','--session-id','main','--watch','1']
        watch_log = root / 'rewind-watch.jsonl'
        with watch_log.open('wb') as output, subprocess.Popen(
                args,stdout=output,stderr=subprocess.PIPE,encoding='utf-8') as watcher:
            try:
                deadline = monotonic() + 10
                while not watch_log.stat().st_size and monotonic() < deadline:
                    assert watcher.poll() is None
                    sleep(0.1)
                assert watch_log.stat().st_size > 0
                with writer:
                    writer.execute('UPDATE messages SET active=0 WHERE id=6')
                deadline = monotonic() + 10
                while any(r['turn_id']=='6' for r in store.turns('selected')) and monotonic() < deadline:
                    assert watcher.poll() is None
                    sleep(0.1)
                assert [r['turn_id'] for r in store.turns('selected')] == ['2','5','7']
                with store.connect() as db:
                    assert db.execute("SELECT last_id FROM hermes_sync WHERE namespace='selected'").fetchone()[0] == 7
                    assert db.execute('SELECT count(*) FROM turn_revisions').fetchone()[0] == 2
                assert writer.execute('SELECT count(*) FROM messages').fetchone()[0] == 7
            finally:
                watcher.terminate()
                watcher.communicate(timeout=5)
        with writer:
            writer.execute('INSERT INTO messages(session_id,role,content,timestamp,active,compacted) '
                           "VALUES('main','user','旧版未填归档状态的记录',1730000007,0,NULL)")
        assert sync()['added'] == 1 and sync()['updated'] == 0
        assert [r['turn_id'] for r in store.turns('selected')] == ['2','5','7','8']


def smoke_visibility(root):
    source, database = (root / name for name in ('native-visibility.db', 'visibility-index.sqlite'))
    store = SessionMemory(database)

    def sync():
        return sync_hermes(database, source, 'desktop', channel='desktop', batch_size=2)

    def visible_ids():
        return sorted(int(row['turn_id']) for row in store.turns('desktop'))

    with closing(sqlite3.connect(source)) as writer:
        writer.executescript('''
            CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,hidden INTEGER);
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT,session_id TEXT,role TEXT,content TEXT,
                timestamp INTEGER,display_kind TEXT,_compressed_summary INTEGER DEFAULT 0,
                active INTEGER DEFAULT 1,compacted INTEGER DEFAULT 0);
            INSERT INTO sessions VALUES ('initially-visible','desktop',0),('initially-hidden','desktop',1),
                ('excluded-channel','cli',1);
            INSERT INTO messages(session_id,role,content,timestamp,active) VALUES
                ('initially-visible','user','同步后再次隐藏的证据 HIDEAFTERSYNC',1730000000,1),
                ('initially-hidden','user','此前隐藏的第一条',1730000001,1),
                ('initially-hidden','user','已回退的旧原文',1730000002,0),
                ('initially-hidden','assistant','此前隐藏的第二条',1730000003,1),
                ('initially-visible','user','显式撤回的旧原文',1730000004,1),
                ('excluded-channel','user','其他渠道的旧原文',1730000005,1);
        ''')
        for checkpoint in (2, 4, 6):
            result = sync()
            assert result['checkpoint'] == checkpoint and result['more'] == (checkpoint < 6)
        assert visible_ids() == [1, 5]
        store.withdraw('desktop', 'initially-visible', '5', apply=True)
        with writer:
            writer.execute('UPDATE sessions SET hidden=1-hidden')
            writer.execute("INSERT INTO messages(session_id,role,content,timestamp) "
                           "VALUES('initially-hidden','user','解除隐藏后的新消息',1730000006)")
        original = source.read_bytes()
        change = sync()
        assert change['hidden_suspended'] == 1 and change['visibility_replay']['added'] == 1
        assert change['checkpoint'] == 7 and change['more'] and visible_ids() == [2, 7]
        assert not store.rank('desktop', 'HIDEAFTERSYNC')
        assert source.read_bytes() == original

        with writer:
            writer.execute("UPDATE sessions SET hidden=1 WHERE id='initially-hidden'")
        hidden_again = sync()
        assert hidden_again['hidden_suspended'] == 2 and not hidden_again['more'] and visible_ids() == []
        with writer:
            writer.execute('UPDATE sessions SET hidden=0')
            writer.execute("UPDATE messages SET timestamp='invalid' WHERE id=4")
        partial = sync()
        assert partial['more'] and visible_ids() == [2]
        try:
            sync()
        except HermesSyncError:
            pass
        else:
            raise AssertionError('Invalid timestamp during visibility replay succeeded')
        assert visible_ids() == [2]
        with writer:
            writer.execute('UPDATE messages SET timestamp=1730000003 WHERE id=4')
        for _ in range(5):
            result = sync()
            if not result['more']:
                break
        assert not result['more'] and result['checkpoint'] == 7
        assert visible_ids() == [1, 2, 4, 7]
        assert {row['turn_id']: row['revision'] for row in store.turns('desktop')} == {'1': 3, '2': 3, '4': 1, '7': 3}
        assert sync()['added'] == sync()['updated'] == 0


def smoke_runtime_notices(root):
    source, database = root / 'runtime-source.sqlite', root / 'runtime-index.sqlite'
    store = SessionMemory(database)
    notice, *compression = RUNTIME_USER_NOTICES
    similar = notice + ' 用户在讨论这条提示。'
    stamp = '2024-10-27T03:33:20+00:00'
    with closing(sqlite3.connect(source)) as native, native:
        native.executescript('''CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, hidden INTEGER);
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
              timestamp REAL, content TEXT, display_kind TEXT, _compressed_summary INTEGER DEFAULT 0);
            INSERT INTO sessions VALUES ('s','desktop',0);''')
        native.executemany("INSERT INTO messages(session_id,role,timestamp,content) VALUES ('s',?,1730000000,?)",
                           [('user', notice), ('user', similar), ('assistant', notice),
                            *(('user', text) for text in compression)])

    def sync(**options):
        return sync_hermes(database, source, 'native', session_id='s', **options)

    assert sync()['checkpoint'] == 5
    assert [r['turn_id'] for r in store.turns('native')] == ['2', '3']
    with store.connect(write=True) as db:
        indexed = {'namespace': 'native', 'session_id': 's', 'turn_id': '1', 'ordinal': 1,
                   'observed_at': stamp, 'speaker': 'user', 'content': notice}
        store.write_turns(db, [indexed, {**indexed, 'session_id': 'unverified'}], native_namespace='native')
    with store.connect() as db:
        assert not verify_hermes_turn(db, 'native', 's', '1', stamp, notice)
        assert verify_hermes_turn(db, 'native', 's', '2', stamp, similar)
    repaired = sync()
    assert repaired['checkpoint'] == 5 and repaired['runtime_notices_suspended'] == repaired['updated'] == 1
    assert sorted((r['session_id'], r['turn_id']) for r in store.rank('native', 'tool-calling iterations')) == [
        ('s', '2'), ('s', '3'), ('unverified', '1')]
    replay = sync(replay_after_id=0)
    assert replay['added'] == replay['updated'] == 0 and replay['checkpoint'] == 5
    assert 'runtime_notices_suspended' not in sync()


if __name__ == '__main__':
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        smoke(root)
        smoke_automation(root)
        smoke_rewind(root)
        smoke_visibility(root)
        smoke_runtime_notices(root)
    print('PASS: native WAL, v1 migration, scoped filtering, concurrent writers, replay, rollback, '
          'restore/resume, watch, source binding, automation cleanup, rewind and visibility reconciliation')
