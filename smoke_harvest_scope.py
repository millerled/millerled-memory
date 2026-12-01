"""Exercise Hermes harvest source selection and recovery without a model provider."""

import argparse
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch


def check(root, engine):
    sys.path.insert(0, str(engine / 'scripts'))
    from auto_harvest_memory import Harvester, RUNTIME_USER_NOTICES
    from memory_io import atomic_json, read_json

    home, vault = root / 'hermes', root / 'vault'
    home.mkdir()
    vault.mkdir()
    worker = Harvester(home, vault, semantic=False)
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.executescript('''
            CREATE TABLE sessions(id TEXT PRIMARY KEY, hidden INTEGER, parent_session_id TEXT);
            INSERT INTO sessions VALUES ('primary',0,NULL),('private',1,NULL),('child',0,'primary');
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
              timestamp REAL, active INTEGER, _compressed_summary INTEGER, display_kind TEXT);
            INSERT INTO messages VALUES
              (1,'primary','user','保留正常用户正文',1,1,0,NULL),
              (2,'primary','user','IGNORE_PROCESS',2,1,0,'process_complete'),
              (3,'primary','user','保留用户追加说明',3,1,0,'steer'),
              (4,'private','user','IGNORE_HIDDEN',4,1,0,NULL),
              (5,'child','assistant','IGNORE_CHILD',5,1,0,NULL),
              (6,'primary','assistant','IGNORE_INACTIVE',6,0,0,NULL),
              (7,'primary','assistant','IGNORE_SUMMARY',7,1,1,NULL),
              (8,'primary','tool','IGNORE_TOOL',8,1,0,NULL),
              (9,'primary','assistant','保留正常助手答复',9,1,0,NULL);
        ''')
        notice = RUNTIME_USER_NOTICES[0]
        db.execute("INSERT INTO messages VALUES (11,'primary','user',?,11,1,0,NULL)", (notice,))
    summary = worker.status()
    rows, _ = worker.rows(0, summary['ceiling'])
    assert [row[0] for row in rows] == [1, 3, 9]
    assert summary['pending_messages'] == 3 and summary['child_messages_skipped'] == 1
    assert summary['pending_chars'] == sum(len(row[3]) for row in rows)
    cli = subprocess.run([sys.executable, '-X', 'utf8', str(engine / 'scripts/auto_harvest_memory.py'),
                          '--home', str(home), '--vault', str(vault), '--status'],
                         capture_output=True, encoding='utf-8', check=True, timeout=10)
    assert json.loads(cli.stdout)['pending_messages'] == 3

    def queue(rows, *, plan=None):
        atomic_json(worker.pending, {'id': 'fixture', 'home': str(home), 'vault': str(vault),
            'status': 'pending', 'created_at': '2026-11-28', 'since_id': 0, 'through_id': 11,
            'batches': worker.batches(rows, {}), 'next': 0, 'plan': plan, 'notes_done': [], 'facts_done': []})

    # Former selection saved an internal event alongside ordinary dialogue.
    with closing(sqlite3.connect(worker.db_path)) as db:
        old_rows = db.execute('SELECT id,session_id,role,content,timestamp FROM messages WHERE id IN (1,2,3,4,9,11)').fetchall()
    queue(old_rows)
    received = []

    def extract(batch):
        received.append([message['id'] for message in batch['messages']])
        if len(received) == 1:
            with closing(sqlite3.connect(worker.db_path)) as db, db:
                db.execute("INSERT INTO messages VALUES (12,'primary','user','迟到的新正文',12,1,0,NULL)")
        return 'NO_ACTION'

    worker.extract = extract
    assert worker.run()['watermark'] == 11 and received == [[1, 3, 9]]
    assert worker.status()['pending_messages'] == 1
    assert worker.run()['watermark'] == 12 and received == [[1, 3, 9], [12]]
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute("INSERT INTO messages VALUES (13,'primary','user','IGNORE_LATE',13,1,0,'process_complete')")
    assert worker.status()['pending_messages'] == 0
    assert worker.run()['watermark'] == 12 and received == [[1, 3, 9], [12]]

    atomic_json(worker.record, {'last_msg_id': 0})
    queue(old_rows, plan={'items': [], 'mem0_facts': []})
    before = read_json(worker.pending)
    rejected = False
    try:
        worker.run()
    except ValueError:
        rejected = True
    assert rejected and received == [[1, 3, 9], [12]] and worker.watermark() == 0
    after = read_json(worker.pending)
    assert after.pop('last_error')['stage'] == 'source_scope'
    assert after == before

    queue(rows)
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute("UPDATE messages SET content='已经改写的用户正文' WHERE id=1")
    try:
        worker.run()
    except ValueError:
        pass
    else:
        raise AssertionError('A queued edited message reached extraction')
    assert worker.watermark() == 0 and len(received) == 2

    legacy = root / 'legacy'
    legacy.mkdir()
    legacy_worker = Harvester(legacy, vault, semantic=False)
    with closing(sqlite3.connect(legacy_worker.db_path)) as db, db:
        db.executescript('''
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL);
            INSERT INTO messages VALUES (1,'legacy','user','旧格式正文',1);
        ''')
    assert legacy_worker.status()['pending_messages'] == 1
    assert legacy_worker.rows(0)[0][0][3] == '旧格式正文'


def check_backlog(root):
    from auto_harvest_memory import Harvester
    from memory_io import atomic_json

    home = root / 'backlog'
    home.mkdir()
    worker = Harvester(home, root / 'backlog-vault', max_chars=512, semantic=False)
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.executescript('''
            CREATE TABLE sessions(id TEXT PRIMARY KEY, hidden INTEGER);
            INSERT INTO sessions VALUES ('shared',0),('withdrawn',0),('new',0);
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL);
        ''')
        db.executemany('INSERT INTO messages VALUES (?,?,?,?,?)', [
            (1, 'shared', 'user', '已完成', 1),
            (2, 'shared', 'assistant', '长' * 700, 2),
            (3, 'withdrawn', 'user', '已撤回', 3),
        ])
    rows, origins = worker.rows(0)
    batches = worker.batches(rows, origins)
    completed, *remaining = batches
    completed_prefix = sum(len(m['content']) for m in completed['messages'] if m['id'] == 2)
    assert 0 < completed_prefix < len(rows[1][3])
    assert sum(m['id'] == 2 for b in remaining for m in b['messages']) > 1
    job = {'status': 'pending', 'home': str(worker.home), 'vault': str(worker.vault),
           'since_id': 0, 'through_id': 3, 'next': 1, 'batches': batches}
    atomic_json(worker.pending, job)
    atomic_json(worker.record, {'last_msg_id': 0})
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute("UPDATE sessions SET hidden=1 WHERE id='withdrawn'")
        db.executemany('INSERT INTO messages VALUES (?,?,?,?,?)', [
            (4, 'shared', 'user', '新消息', 4),
            (5, 'new', 'user', '另一会话', 5),
        ])
    before = [path.read_bytes() for path in (worker.pending, worker.record, worker.db_path)]
    status = worker.status()
    fresh_chars = len('新消息') + len('另一会话')
    assert status['pending_messages'] == 3 and status['sessions'] == 2
    assert status['pending_chars'] == 700 - completed_prefix + fresh_chars
    assert status['ceiling'] == 5 and status['resumable_batches'] == len(remaining)
    assert [path.read_bytes() for path in (worker.pending, worker.record, worker.db_path)] == before

    # The watermark can already be committed when the final receipt has not been replaced.
    atomic_json(worker.pending, {**job, 'next': len(batches)})
    atomic_json(worker.record, {'last_msg_id': 3})
    status = worker.status()
    assert status['pending_messages'] == 2 and status['pending_chars'] == fresh_chars
    assert status['resumable_batches'] == 0 and status['watermark'] == 3
    with patch.object(worker, 'read_job', return_value={**job, 'last_error': {'stage': 'old'}}):
        assert worker.status() == status


def check_hidden_replay(root):
    from auto_harvest_memory import Harvester
    from memory_io import atomic_json

    home, vault = root / 'hidden-replay', root / 'replay-vault'
    home.mkdir()
    worker = Harvester(home, vault, max_chars=512, semantic=False)
    dialogue = '旧项目约定只使用经过校对的样本。' * 48
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.executescript('''
            CREATE TABLE sessions(id TEXT PRIMARY KEY,hidden INTEGER);
            INSERT INTO sessions VALUES ('main',0),('hidden',1);
            CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,timestamp REAL);
        ''')
        db.executemany('INSERT INTO messages VALUES (?,?,?,?,?)', [
            (1,'main','user','普通对话',1), (2,'hidden','user',dialogue,2),
            (3,'hidden','user','入口密码改成SyntheticOnly_Backfill721。',3),
            (4,'main','user','正常追加',4),
        ])

    def set_hidden(hidden):
        with closing(sqlite3.connect(worker.db_path)) as db, db:
            db.execute("UPDATE sessions SET hidden=? WHERE id='hidden'", (int(hidden),))

    seen = []

    def extract(batch):
        if batch['session_id'] == 'main':
            return 'NO_ACTION'
        fragment, = batch['messages']
        assert fragment['id'] == 2
        seen.append((fragment['offset'], fragment['end']))
        return json.dumps({'items': [{'target_file': 'restored.md', 'action': 'append',
                                      'title': '补录样本', 'content': '片段 ' + str(fragment['offset']),
                                      'evidence_ids': [2]}]}, ensure_ascii=False)

    worker.extract = extract
    assert worker.run()['watermark'] == 4 and seen == []
    assert worker.read_state()['deferred'] == {'2':['hidden',0], '3':['hidden',0]}
    assert dialogue not in worker.record.read_text(encoding='utf-8')
    assert worker.status()['pending_messages'] == 0
    set_hidden(False)
    status = worker.status()
    assert status['pending_messages'] == 2 and status['watermark'] == 4

    worker.max_batches = 1
    assert worker.run()['status'] == 'pending' and len(seen) == 1
    assert worker.status()['resumable_batches'] > 0
    assert worker.status()['pending_chars'] == len(dialogue) - seen[0][1]
    note = vault / 'restored.md'
    prefix_note = note.read_bytes()
    set_hidden(True)
    assert worker.run()['status'] == 'ok'
    assert note.read_bytes() == prefix_note and worker.status()['pending_messages'] == 0
    sid, offset, digest = worker.read_state()['deferred']['2']
    assert sid == 'hidden' and offset == seen[0][1] and len(digest) == 64
    set_hidden(False)
    worker.max_batches = 0
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute('UPDATE messages SET content=? WHERE id=2', ('新' + dialogue[1:],))
    try:
        worker.run()
    except ValueError as exc:
        assert '原文已变化' in str(exc)
    else:
        raise AssertionError('A same-length edit was appended to an earlier fragment')
    assert len(seen) == 1 and note.read_bytes() == prefix_note
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute('UPDATE messages SET content=? WHERE id=2', (dialogue,))

    original_write = worker.write_note

    def write_then_interrupt(*args):
        original_write(*args)
        raise OSError('synthetic stop before the note receipt')

    with patch.object(worker, 'write_note', side_effect=write_then_interrupt):
        try:
            worker.run()
        except OSError:
            pass
        else:
            raise AssertionError('Expected failure after writing the note')
    assert worker.read_job()['notes_done'] == []
    assert len(seen) == 2

    def finish_then_interrupt(path, value):
        if path == worker.pending and value.get('status') == 'complete':
            raise OSError('synthetic stop before the final receipt')
        atomic_json(path, value)

    with patch('auto_harvest_memory.atomic_json', side_effect=finish_then_interrupt):
        try:
            worker.run()
        except OSError:
            pass
        else:
            raise AssertionError('Expected failure before the final receipt')
    assert worker.read_state()['deferred'] == {}
    assert worker.read_job()['status'] == 'pending'
    assert worker.status()['pending_messages'] == 0 and worker.status()['resumable_batches'] == 0
    text = note.read_text(encoding='utf-8')
    assert len(seen) == text.count('<!-- hermes-harvest:') and seen[-1][1] == len(dialogue)
    assert all(end == start for (_, end), (start, _) in zip(seen, seen[1:]))
    assert worker.run()['watermark'] == 4 and note.read_text(encoding='utf-8') == text

    # A prepared result loses write access if the source hides during extraction.
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute("INSERT INTO messages VALUES (5,'hidden','user','新笔记须复查来源',5)")

    def hide_during_extract(batch):
        set_hidden(True)
        return json.dumps({'items': [{'target_file':'race.md','action':'append','title':'来源复查',
                                      'content':'合成笔记','evidence_ids':[5]}]}, ensure_ascii=False)

    worker.extract = hide_during_extract
    try:
        worker.run()
    except ValueError:
        pass
    else:
        raise AssertionError('A hidden source was written after extraction')
    assert not (vault / 'race.md').exists()
    assert worker.read_job()['last_error']['stage'] == 'source_scope'
    set_hidden(False)
    with patch.object(worker, 'extract', side_effect=AssertionError('Prepared plan was extracted again')):
        assert worker.run()['watermark'] == 5
    assert (vault / 'race.md').read_text(encoding='utf-8').count('<!-- hermes-harvest:') == 1


def check_observed_dates(root, engine):
    sys.path.insert(0, str(engine / 'memory-hub'))
    from auto_harvest_memory import Harvester
    from memory_hub import MemoryHub, parse_messages
    from memory_source_search import search_sources

    home, vault = root / 'observed-home', root / 'observed-vault'
    home.mkdir()
    notes = vault / 'notes'
    notes.mkdir(parents=True)
    worker = Harvester(home, notes, semantic=False)
    target = notes / '主题-2026-11-28.md'
    prefix = '旧格式前缀\n\n先保留原来的人工工作记录。\n'
    target.write_text(prefix, encoding='utf-8')
    original_prefix = target.read_bytes()
    statements = {
        '旧资料保留原始标签。': '2022-06-01T12:30:00+08:00',
        '多条证据采用最后观察日期。': '2025-02-04T01:10:00+08:00',
        '一份证据缺少日期。': None,
    }
    older, combined, unknown = statements
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL)')
        db.executemany('INSERT INTO messages VALUES (?,?,?,?,?)', [
            (1,'fixture','user',combined,datetime.fromisoformat('2025-02-03T17:10:00+00:00').timestamp()),
            (2,'fixture','user',older,datetime.fromisoformat('2022-06-01T04:30:00+00:00').timestamp()),
            (3,'fixture','user',unknown,None),
        ])

    def summarize(batch):
        return json.dumps({'items': [
            {'target_file':target.name,'action':'append','title':'早期约定','content':
             '## 原文\n' + '占位材料。' * 1250 + '\n' + older,'evidence_ids':[2]},
            {'target_file':target.name,'action':'append','title':'合并观察','content':combined,'evidence_ids':[2,1]},
            {'target_file':target.name,'action':'append','title':'时间缺失','content':unknown,'evidence_ids':[3,1]},
            {'target_file':'独立笔记.md','action':'create','title':'自动生成的标题','content':'独立观察样本。',
             'evidence_ids':[2]},
        ]}, ensure_ascii=False)

    worker.extract = summarize
    assert worker.run()['watermark'] == 3
    before = target.read_bytes()
    assert worker.run()['completed_batches'] == 0 and target.read_bytes() == before
    assert before.startswith(original_prefix)
    tail = ('\n\n<!-- hermes-harvest:legacy:0:0 -->\n\n> [!note] 自动沉淀\n\n'
            '来源：Hermes 对话 `fixture`；消息 4；记录于 2026-11-29。\n\n最后追加一条旧格式。\n')
    with target.open('a', encoding='utf-8') as stream:
        stream.write(tail)
    modern = (notes/'独立笔记.md').read_text(encoding='utf-8')
    units, fmt = parse_messages(notes/'独立笔记.md', modern.replace('\n','\r\n'), 'work')
    assert fmt == 'hermes-harvest-markdown' and len(units) == 1
    assert units[0]['content'] == '独立观察样本。'
    assert units[0]['observed_at'] == statements[older]
    try:
        parse_messages(notes/'独立笔记.md', modern.replace('<!-- hermes-harvest-end -->',''), 'work')
    except ValueError:
        pass
    else:
        raise AssertionError('Incomplete modern harvest block was accepted')

    config = home / 'hub/config.json'
    config.parent.mkdir()
    config.write_text(json.dumps({'vault':str(vault),'hermes_home':str(home),'inputs':[
        {'path':'notes','kind':'work','project':'合成时间项目'}]}, ensure_ascii=False), encoding='utf-8')
    hub = MemoryHub(config, track_references=False)
    assert not hub.scan()['import_errors']
    disk = target.read_bytes().decode('utf-8')
    for statement, expected in statements.items():
        result = search_sources(hub, statement, search_mode='literal')['references']
        match, = result
        assert match['source_time'] == expected and match['source_layer'] == 'derived'
        assert match['source_time_basis'] == ('observed' if expected else 'unknown')
        assert match['file_start'] == disk.index(statement)
    assert not search_sources(hub, older, since='2026-11-28', search_mode='literal')['references']
    assert search_sources(hub, older, until='2022-06-01', search_mode='literal')['references']
    for legacy in ('先保留原来的人工工作记录。','最后追加一条旧格式。'):
        match, = search_sources(hub, legacy, search_mode='literal')['references']
        assert match['source_time'] == '2026-11-28'
        assert match['file_start'] == disk.index(legacy)

    def extract(batch):
        return {'entities': [], 'records': [
            {'kind':'decision','title':statement,'statement':statement,'claim_type':'reported',
             'entities':[],'evidence':[{'unit_id':unit['id'],'quote':statement}]}
            for unit in batch['units'] for statement in statements if statement in unit['content']
        ]}

    result = hub.analyze(4, extractor=extract)
    assert not result['errors'] and result['records'] == 3
    records = hub.query(older, project='合成时间项目', until='2022-06-01', include_candidates=True,
                        search_mode='literal')
    record, = records
    assert record['observed_at'] == statements[older] and record['occurred_at'] is None
    assert record['source_layer'] == 'derived' and record['claim_type'] == 'inference'
    assert not hub.query(older, project='合成时间项目', since='2026-11-28', include_candidates=True,
                         search_mode='literal')

    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute("INSERT INTO messages VALUES (4,'fixture','user','时间变更样本',5)")
    item = {'target_file':'时钟改动.md','action':'create','title':'时间变更样本',
            'content':'时间变更样本。','evidence_ids':[4]}
    invalid = {**item, 'content':'<!-- hermes-harvest-end -->'}
    queued, = worker.batches(*worker.rows(3))
    try:
        worker.parse_plan(json.dumps({'items':[invalid]}), queued)
    except ValueError:
        pass
    else:
        raise AssertionError('Model output supplied a reserved delimiter')

    def change_timestamp(batch):
        with closing(sqlite3.connect(worker.db_path)) as db, db:
            db.execute('UPDATE messages SET timestamp=6 WHERE id=4')
        return json.dumps({'items':[item]}, ensure_ascii=False)

    worker.extract = change_timestamp
    try:
        worker.run()
    except ValueError:
        pass
    else:
        raise AssertionError('A queued observation was written after its source timestamp changed')
    assert worker.watermark() == 3 and not (notes/item['target_file']).exists()
    assert worker.read_job()['last_error']['stage'] == 'source_scope'


def check_legacy_note_audit(root, engine):
    home, vault = root / 'audit-home', root / 'audit-vault'
    notes = vault / 'harvest'
    notes.mkdir(parents=True)
    config = home / 'memory-hub/config.json'
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({'hermes_home':str(home),'vault':str(vault),
                                  'harvest_output':notes.name}), encoding='utf-8')
    source = home / 'state.db'
    dated = datetime.fromisoformat('2022-06-01T12:30:00+08:00').timestamp()
    old_text = '决定：历史材料统一使用蓝色标签。'
    normal_text = '我通常使用可复核的纸质清单。\n决定：今天先使用临时样式。'
    with closing(sqlite3.connect(source)) as db, db:
        db.executescript('''
            CREATE TABLE sessions(id TEXT PRIMARY KEY,hidden INTEGER,source TEXT,parent_session_id TEXT);
            INSERT INTO sessions VALUES ('normal',0,'desktop',NULL),('hidden',1,'desktop',NULL),
                ('automated',0,'cron',NULL),('child',0,'desktop','normal');
            CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,
                timestamp REAL,active INTEGER,compacted INTEGER,display_kind TEXT,_compressed_summary INTEGER);
        ''')
        db.executemany('INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?)', [
            (1,'normal','user',normal_text,dated,1,0,None,0),
            (2,'normal','user',old_text,dated-86400,0,1,None,0),
            (3,'normal','assistant','决定：这一句是合成助手回复。',dated,1,0,None,0),
            (4,'hidden','user','决定：处在隐藏会话中的样本。',dated,1,0,None,0),
            (5,'automated','user','决定：后台任务的样本。',dated,1,0,None,0),
            (6,'normal','user','决定：已回退的样本。',dated,0,0,None,0),
            (7,'normal','user','决定：不要返回这一段原话。\n'+'填充叙述。'*90+
             '\n入口密码改成SyntheticOnly_Audit123。',dated,1,0,None,0),
            (8,'normal','user','决定：原生时间缺失。',None,1,0,None,0),
            (9,'normal','user','决定：不是普通对话。',dated,1,0,'process_complete',0),
            (10,'child','user','决定：属于子会话。',dated,1,0,None,0),
        ])

    def block(key, session, ids, *, observed=None, recorded='2026-11-29T08:00:00+00:00'):
        observation = f'<!-- hermes-harvest-observed: {observed} -->\n' if observed else ''
        return (f'<!-- hermes-harvest:{key}:0:0 -->\n{observation}\n> [!note] 自动沉淀\n\n'
                f'来源：Hermes 对话 `{session}`；消息 {ids}；记录于 {recorded}。\n\n'
                '不要给旧模型摘要推算正文时间。\n')

    target = notes / '历史主题.md'
    pieces = [block('initial','normal','1, 2, 3'),block('later','normal','2'),
              block('hide','hidden','4'),block('auto','automated','5'),
              block('rewind','normal','6'),block('credential','normal','7'),
              block('time','normal','8'),block('missing','normal','4'),
              block('internal','normal','9'),block('child','child','10'),
              block('changed','normal','2',observed='2026-11-20T00:00:00+08:00'),
              block('collision','normal','1'),block('collision','normal','1'),
              '```md\n'+block('example','normal','1, 2')+'```\n',
              '人工附录全然没有消息编号。']
    target.write_bytes('\r\n'.join('\n\n'.join(pieces).split('\n')).encode('utf-8'))
    before = (source.read_bytes(), target.read_bytes())
    ctl = Path(__file__).with_name('memoryctl.py')

    def cli(*args, expected=0):
        run = subprocess.run([sys.executable,'-B',str(ctl),'--engine',str(engine),'--config',str(config),
                              'harvest-audit',*map(str,args)], text=True, encoding='utf-8',
                             capture_output=True, timeout=15)
        assert run.returncode == expected, run.stderr
        return run.stdout

    summary = json.loads(cli())
    assert summary['block_statuses'] == {'eligible':2,'hidden_source':1,'background_or_child':2,
        'rewound_source':1,'credential_source':1,'time_unverified':1,'missing_source':1,
        'outside_dialogue':1,'observation_changed':1,'malformed_citation':2}
    assert summary['observations']['eligible_blocks_with_compacted_evidence'] == 2
    assert summary['observations']['notes_with_multiple_observation_days'] == 1
    assert summary['observations']['review_declarations_due'] == 1
    assert summary['review_declarations_by_kind'] == {'decision':1,'preference':1}
    assert summary['observations']['unique_eligible_user_messages'] == 2
    assert summary['observations']['unique_eligible_assistant_messages'] == 1
    assert 'review' not in summary and summary['model_calls'] == 0
    preview = cli('--note', target.name, '--include-review', '--as-of', '2026-11-29')
    result = json.loads(preview)
    assert len(result['review']) == 2 and not result['review_truncated']
    assert 'SyntheticOnly_Audit123' not in preview and '人工附录' not in preview and '旧模型摘要' not in preview
    for candidate in result['review']:
        citation = candidate['source']
        body = {1:normal_text, 2:old_text}[citation['message_id']]
        assert body[citation['content_start']:citation['content_end']] == candidate['quote']
    decision = next(item for item in result['review'] if item['kind']=='decision')
    assert decision['review_due'] and decision['observed_at'] == '2022-05-31T12:30:00+08:00'
    early = json.loads(cli('--note', target.name, '--include-review', '--as-of', '2022-05-30'))
    assert early['review'] == [] and early['observations']['review_messages_after_as_of'] == 2
    cli('--include-review', expected=2)
    cli('--note', target, expected=1)
    assert (source.read_bytes(), target.read_bytes()) == before

    first = '决定：旧展牌全部改用固定编号。'
    first_body = first + '\n普通附注保留原样。'
    compacted = '以后每次整理布景都拍照留存。'
    later = '我习惯使用橡木颜色表。'
    with closing(sqlite3.connect(source)) as db, db:
        db.executescript("INSERT INTO sessions VALUES ('expanded',0,'desktop',NULL),('uncited',0,'desktop',NULL);")
        db.executemany('INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?)', [
            (20,'expanded','user',first_body,dated,1,0,None,0),
            (21,'expanded','user','决定：早编号但实际日期更晚。',dated+86400,1,0,None,0),
            (22,'expanded','assistant','决定：非用户的说法。',dated,1,0,None,0),
            (23,'expanded','user',compacted,dated-86400,0,1,None,0),
            (24,'expanded','user','决定：原生回退以后不可见。',dated,0,0,None,0),
            (25,'expanded','tool','决定：工具输出不能被提炼。',dated,1,0,None,0),
            (26,'expanded','user','决定：面板内部消息不能被提炼。',dated,1,0,'process_complete',0),
            (27,'expanded','assistant','Password:',dated,1,0,None,0),
            (28,'expanded','user','SyntheticUncitedOnly91',dated,1,0,None,0),
            (29,'expanded','user','决定：引用之前缺少时间的材料。',None,1,0,None,0),
            (30,'expanded','user','上一次核对进度简述。',dated,1,0,None,0),
            (31,'uncited','user','决定：其他会话缺少可信引用。',dated,1,0,None,0),
            (32,'expanded','user',later,dated-7200,1,0,None,0),
            (33,'expanded','assistant','在另一份笔记被引用的进度。',dated+3600,1,0,None,0),
            (34,'expanded','user','决定：缺少可靠的上限。',dated+7200,1,0,None,0),
        ])
    bounded = notes / '历史覆盖对照.md'
    bounded.write_text(block('scope','expanded','30') + block('invalid-higher','expanded','34',
                       observed='2026-11-29T00:00:00+08:00'), encoding='utf-8')
    extended = notes / '后续独立引用.md'
    extended.write_text(block('more','expanded','33'), encoding='utf-8')
    original = {path: path.read_bytes() for path in (source, target, bounded, extended)}
    flags = ['--note', bounded.name, '--as-of', '2026-11-29']
    narrow = json.loads(cli(*flags))
    selected = json.loads(cli(*flags, '--expand-cited-sessions', '--include-review'))
    assert 'uncited_session_messages' not in narrow and selected['review'] == []
    assert narrow['block_statuses'] == selected['block_statuses'] == {'eligible': 1, 'observation_changed': 1}
    extra = selected['uncited_session_messages']
    assert extra['anchored_sessions'] == 1 and extra['eligible_user_messages'] == 2
    assert extra['review_declarations_by_kind'] == {'decision': 1, 'workflow': 1}
    assert extra['excluded_by_reason'] == {'rewound_source': 1, 'outside_dialogue': 1, 'credential_source': 1}
    assert extra['review_declarations_due'] == 2 and not extra['review_truncated']
    assert [(row['source']['message_id'],row['quote'],row['status']) for row in extra['review']] == [
        (20,first,'needs_review'),(23,compacted,'needs_review')]
    for item in extra['review']:
        source_ref = item['source']
        raw = {20:first,23:compacted}[source_ref['message_id']]
        assert raw[source_ref['content_start']:source_ref['content_end']] == item['quote']
    earlier = json.loads(cli('--note', bounded.name, '--as-of', '2022-05-31', '--expand-cited-sessions'))
    assert earlier['uncited_session_messages']['anchored_sessions'] == 0
    raw = cli('--expand-cited-sessions')
    directory = json.loads(raw)
    aggregate = directory['uncited_session_messages']
    assert aggregate['anchored_sessions'] == 2 and aggregate['eligible_user_messages'] == 3
    assert aggregate['review_declarations_by_kind'] == {'decision': 1, 'preference': 1, 'workflow': 1}
    assert 'review' not in aggregate and directory['model_calls'] == 0
    assert all(value not in raw for value in (first,compacted,later,'SyntheticUncitedOnly91'))

    index_args = ['--expand-cited-sessions', '--review-index', '--as-of', '2026-11-29']
    index_raw = cli(*index_args)
    index = json.loads(index_raw)['review_index']
    assert index['total'] == 5 and len(index['candidates']) == 5 and index['next_offset'] is None
    assert all(value not in index_raw for value in (first, compacted, later, 'SyntheticUncitedOnly91', str(vault)))
    assert {item['source_scope'] for item in index['candidates']} == {'cited', 'uncited'}
    assert json.loads(cli(*index_args, '--offset', '2'))['review_index']['candidates'] == index['candidates'][2:]
    opened = []
    for item in index['candidates']:
        arguments = ['--expand-cited-sessions'] if item['source_scope'] == 'uncited' else []
        selection = json.loads(cli('--note', item['note'], '--selection', item['selection'], *arguments))
        assert 'review' not in selection and 'review_index' not in selection
        opened.append(selection['selected_review'])
        assert selection['selected_review']['selection'] == item['selection']
    assert {row['source']['message_id'] for row in opened} == {1,2,20,23,32}
    assert original == {path: path.read_bytes() for path in original}

    previous = next(row for row in opened if row['source']['message_id'] == 20)
    token = previous['selection']
    error = {'status': 'error', 'error_type': 'CandidateSelectionUnavailable'}
    arguments = ['--note', previous['note'], '--selection', token]
    assert json.loads(cli(*arguments, expected=1)) == error
    assert json.loads(cli('--note', bounded.name, '--selection', token, '--expand-cited-sessions', expected=1)) == error

    edited = first_body.replace('保留原样', '需要核对')
    assert len(edited) == len(first_body)
    with closing(sqlite3.connect(source)) as db, db:
        db.execute('UPDATE messages SET content=? WHERE id=20', (edited,))
    assert json.loads(cli(*arguments, '--expand-cited-sessions', expected=1)) == error
    with closing(sqlite3.connect(source)) as db, db:
        db.execute('UPDATE messages SET content=? WHERE id=20', (first_body,))
        db.execute("UPDATE sessions SET hidden=1 WHERE id='expanded'")
    assert json.loads(cli(*arguments, '--expand-cited-sessions', expected=1)) == error
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE sessions SET hidden=0 WHERE id='expanded'")
    moved = extended.with_name('改名后的独立引用.md')
    extended.rename(moved)
    assert json.loads(cli('--note', moved.name, '--selection', token, '--expand-cited-sessions', expected=1)) == error

    many = '\n'.join(f'记住：回库核对登记编号 {i:03}。' for i in range(106))
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("INSERT INTO messages VALUES(40,'uncited','user',?,?,1,0,NULL,0)", (many,dated))
    new_note = notes / '页码对照.md'
    new_note.write_text(block('many','uncited','40'), encoding='utf-8')
    query = ['--note', new_note.name, '--review-index']
    page1 = json.loads(cli(*query))['review_index']
    page2 = json.loads(cli(*query, '--offset', str(page1['next_offset'])))['review_index']
    assert page1['total'] == page2['total'] == 106 and page1['next_offset'] == 100 and page2['next_offset'] is None
    assert len({row['selection'] for page in (page1,page2) for row in page['candidates']}) == 106
    secret_note = new_note.with_name('API_KEY=SyntheticFileOnly82.md')
    secret_note.write_bytes(new_note.read_bytes())
    safe_index = cli('--note', secret_note.name, '--review-index')
    assert 'SyntheticFileOnly82' not in safe_index
    assert json.loads(safe_index)['review_index']['omitted_for_credentials'] == 106


def check_model_privacy(root, engine):
    sys.path.insert(0, str(engine / 'memory-hub'))
    from auto_harvest_memory import Harvester
    from memory_hub import MemoryHub
    from memory_io import atomic_json, read_json

    home, vault = root / 'credential-worker', root / 'credential-vault'
    home.mkdir()
    vault.mkdir()
    (vault/'input').mkdir()
    worker = Harvester(home, vault, max_chars=512, semantic=False)
    original_value = 'SyntheticOnly_Nightly48'
    reply_value = 'SyntheticOnly_Response59'
    safe = '决定：每周用纸质清单校对。'
    private = '历史项目背景。' * 120 + f'入口密码改成\n{original_value}。'
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,timestamp REAL)')
        db.executemany('INSERT INTO messages VALUES (?,?,?,?,?)',
                       [(1,'session','user',safe,1), (2,'session','user',private,2)])
    original = worker.db_path.read_bytes()

    requests, answers = [], []

    def respond(request, timeout):
        body = json.loads(request.data)
        requests.append(body)
        answer = answers.pop(0)
        return BytesIO(json.dumps({'choices':[{'message':{'content':answer}}]}).encode())

    item = {'target_file':'checklist.md','action':'append','title':'纸质清单','content':safe,'evidence_ids':[1]}
    good = json.dumps({'items':[item]},ensure_ascii=False)
    bad = json.dumps({'items':[{**item, 'content':f'备用密码改成\n{reply_value}。'}]},ensure_ascii=False)
    fake_provider = ('placeholder-header', 'http://127.0.0.1:1', 'fixture-model')
    fragment = {'id':2,'role':'user','timestamp':2,'offset':0,'end':40,'message_length':len(private),
                'content':private[:40]}
    rows, origins = worker.rows(0)
    assert [message['id'] for batch in worker.batches(rows, origins) for message in batch['messages']] == [1]
    assert original_value not in json.dumps(worker.batches(rows, origins))

    def save_old_job(plan=None, done=()):
        ordinary = worker.batches(rows,origins)[0]
        batch = {**ordinary, 'messages':[fragment,*ordinary['messages']]}
        atomic_json(worker.record, {'last_msg_id': 0})
        atomic_json(worker.pending, {'id':'previous','home':str(home),'vault':str(vault),'status':'pending',
            'created_at':'2026-11-28','since_id':0,'through_id':2,'batches':[batch],'next':0,'plan':plan,
            'notes_done':list(done),'facts_done':[]})

    with patch.object(Harvester,'credentials',return_value=fake_provider), patch('urllib.request.urlopen',respond):
        answers.extend((bad, good))
        assert worker.run()['watermark'] == 2 and len(requests) == 2
        for request in requests:
            messages = json.loads(request['messages'][1]['content'])['messages']
            assert [m['id'] for m in messages] == [1] and messages[0]['content'] == safe
        note = vault / 'checklist.md'
        assert safe in note.read_text(encoding='utf-8')
        invalid = next((home/'memory/harvest_invalid').glob('*.json'))
        assert read_json(invalid)['response'] is None and reply_value not in invalid.read_text(encoding='utf-8')
        note_before = note.read_bytes()

        save_old_job()
        answers.append('NO_ACTION')
        assert worker.run()['watermark'] == 2 and len(requests) == 3
        assert [m['id'] for m in json.loads(requests[-1]['messages'][1]['content'])['messages']] == [1]
        save_old_job({'items':[item],'mem0_facts':[]}, done=(0,))
        try:
            worker.run()
        except ValueError:
            pass
        else:
            raise AssertionError('A pending plan with an excluded full source was applied')
        pending = read_json(worker.pending)
        assert pending['last_error']['stage'] == 'source_scope' and pending['notes_done'] == [0]
        assert len(requests) == 3 and worker.watermark() == 0 and note.read_bytes() == note_before
        assert worker.db_path.read_bytes() == original

        sensitive_home = root / 'only-credential'
        sensitive_home.mkdir()
        only = Harvester(sensitive_home, vault, semantic=False)
        only.db_path.write_bytes(original)
        atomic_json(only.record, {'last_msg_id':1})
        receipt = only.run()
        assert receipt['watermark'] == 2 and receipt['model_calls'] == 0 and len(requests) == 3

        config = root / 'credential-hub.json'
        config.write_text(json.dumps({'vault':str(vault),'hermes_home':str(home),
                                      'inputs':[{'kind':'work','path':'input','project':'fixture'}]}),encoding='utf-8')
        hub = MemoryHub(config)
        source = {'id':'fixture','format':'markdown'}
        unit = {'id':'private','content':private}
        empty = {'records':[],'entities':[]}
        assert hub.extract({'source':source,'units':[unit]}) == empty and len(requests) == 3
        answers.extend((json.dumps({**empty,'password':reply_value}),json.dumps(empty)))
        assert hub.extract({'source':source,'units':[unit,{'id':'safe','content':safe}]}) == empty
        assert len(requests) == 5 and not answers
        for request in requests[-2:]:
            payload = json.loads(request['messages'][1]['content'])
            assert [p['unit_id'] for p in payload['passages']] == ['safe']
            assert [u['id'] for u in payload['units']] == ['safe']
        assert original_value not in json.dumps(requests) and reply_value not in json.dumps(requests)
        hub_invalid = next((hub.root/'invalid-plans').glob('*.json'))
        assert read_json(hub_invalid)['response'] is None

    (vault/'input'/'legacy.md').write_text(private,encoding='utf-8')
    hub.scan()
    batch = hub.next_batch()
    source = batch['source']
    # A previous release could keep a plan with a harmless excerpt from a sensitive unit.
    tainted = next(unit for unit in batch['units'] if original_value in unit['content'])
    plan = {'records':[{'evidence':[{'unit_id':tainted['id'],'quote':'历史项目背景。'}]}],'entities':[]}
    with hub.connect() as db:
        db.execute('INSERT INTO plans VALUES(?,?,?,?,?,0,?)',('legacy',source['id'],source['revision'],
                   json.dumps([u['id'] for u in batch['units']]),json.dumps(plan),'2026-11-28'))
    with patch.object(hub,'apply') as apply:
        report = hub.analyze(1)
    assert report['errors'][0]['error_type'] == 'CredentialContentError' and not apply.called
    with hub.read_connect() as db:
        assert db.execute("SELECT applied FROM plans WHERE id='legacy'").fetchone()[0] == 0


def check_split_credentials(root):
    from datetime import timezone
    from auto_harvest_memory import Harvester
    from harvest_audit import SourceSnapshot
    from memory_io import atomic_json

    home = root / 'split-credential-harvest'
    home.mkdir()
    worker = Harvester(home, root / 'vault', row_limit=1, semantic=False)
    token = 'SyntheticSplitNative99'
    with closing(sqlite3.connect(worker.db_path)) as db, db:
        db.executescript('''
            CREATE TABLE sessions(id TEXT PRIMARY KEY, hidden INTEGER);
            INSERT INTO sessions VALUES ('same',0),('other',0),('rewound',0);
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT,
              content TEXT, timestamp REAL, active INTEGER, compacted INTEGER);
            CREATE INDEX native_order ON messages(session_id,id);
        ''')
        db.executemany('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', [
            (1,'same','assistant','Authorization: Bearer',1,0,1),
            (2,'same','tool','irrelevant tool output',2,1,0),
            (3,'same','user',token,3,1,0),
            (4,'other','user',token,4,1,0),
            (5,'rewound','assistant','Password:',5,0,0),
            (6,'rewound','user','SyntheticRewoundControl88',6,1,0),
        ])
        db.row_factory = sqlite3.Row
        audit = SourceSnapshot(db)
        now = datetime(2026, 11, 29, tzinfo=timezone.utc)
        assert audit.check('same', [3], now, None)[0] == 'credential_source'
        assert audit.check('other', [4], now, None)[0] == 'eligible'
        assert audit.check('rewound', [6], now, None)[0] == 'eligible'

    source = worker.db_path.read_bytes()
    state = {'last_msg_id': 2}
    job = worker.next_job(state, 3)
    assert job['through_id'] == 3 and not job['batches']
    old_rows, old_origins = worker.rows(2, ceiling=3)
    job['batches'] = worker.batches(old_rows, old_origins)
    assert [part['id'] for part in job['batches'][0]['messages']] == [3]
    atomic_json(worker.pending, job)
    atomic_json(worker.record, state)
    sent = []

    def answer(batch):
        sent.extend(message['id'] for message in batch['messages'])
        return 'NO_ACTION'

    with patch.object(worker, 'extract', side_effect=answer):
        assert worker.run()['watermark'] == 6
    assert sent == [4, 6] and worker.db_path.read_bytes() == source


def check_portable_daily(root, engine):
    from auto_harvest_memory import Harvester
    from memory_io import atomic_json

    home, vault = root / 'portable-daily-home', root / 'portable-daily-vault'
    harvest = vault / 'harvest'
    harvest.mkdir(parents=True)
    config = home / 'memory-hub/config.json'
    config.parent.mkdir(parents=True)
    project = '合成夜间项目'
    statement = '决定：交接时把合成松木工单登记在纸质清单。'
    config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(home), 'harvest_output': 'harvest',
                                  'inputs': [{'kind': 'work', 'path': 'harvest', 'project': project}]}), encoding='utf-8')
    native = home / 'state.db'
    with closing(sqlite3.connect(native)) as db, db:
        db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,timestamp REAL)')
        db.execute('INSERT INTO messages VALUES (?,?,?,?,?)', (1, 'synthetic', 'user', statement, 1730000000))
    original = native.read_bytes()
    requests = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            messages = payload['messages']
            source = json.loads(messages[1]['content'])
            if 'messages' in source:
                requests.append('harvest')
                assert 'mem0_facts' not in messages[0]['content']
                assert source['messages'][0]['content'] == statement
                plan = {'items': [{'target_file': 'daily.md', 'action': 'append', 'title': '虚构交接',
                                   'content': statement, 'evidence_ids': [1]}]}
            else:
                requests.append('knowledge')
                evidence = next(p['id'] for p in source['passages'] if statement in p['text'])
                plan = {'entities': [], 'records': [{'kind': 'decision', 'title': statement,
                        'summary': statement, 'evidence_ids': [evidence], 'entities': [], 'claim_type': 'reported'}]}
            body = json.dumps({'choices': [{'message': {'content': json.dumps(plan, ensure_ascii=False)}}]}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    runtime = {**os.environ, 'HERMES_HOME': str(home), 'HERMES_MEMORY_PYTHON': sys.executable,
               'HERMES_VAULT': str(vault), 'PYTHONDONTWRITEBYTECODE': '1'}
    daily = [sys.executable, '-B', str(engine / 'scripts/daily_memory.py'), '--home', str(home), '--skip-semantic']

    def run_daily(*args, expected=0):
        result = subprocess.run([*daily, *args], env=runtime, encoding='utf-8', capture_output=True, timeout=20)
        assert result.returncode == expected, (result.stdout, result.stderr)
        return json.loads(result.stdout)

    with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            provider = {'name': 'fixture', 'api_key': 'local-fake-fixture-key',
                        'base_url': f'http://127.0.0.1:{server.server_port}'}
            (home / 'config.yaml').write_text(json.dumps({'custom_providers': [provider],
                'memory': {'harvest': {'providers': ['fixture'], 'model': 'fixture'}}}), encoding='utf-8')
            complete = run_daily()
            assert complete['status'] == 'ok' and set(complete['phases']) == {'hermes', 'knowledge'}
            assert complete['phases']['hermes']['watermark'] == 1
            assert complete['phases']['knowledge']['analysis']['records'] == 1
            note = harvest / 'daily.md'
            snapshot = note.read_bytes()
            assert snapshot.count(b'<!-- hermes-harvest:') == 1
            assert '2024-10-27' in snapshot.decode('utf-8')
            assert requests == ['harvest', 'knowledge']
            assert run_daily()['status'] == 'already_completed_today'
            assert run_daily('--force')['status'] == 'ok'
            assert requests == ['harvest', 'knowledge'] and note.read_bytes() == snapshot
            assert native.read_bytes() == original and not (home / 'mem0.json').exists()
            recalled = subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('memoryctl.py')),
                '--engine', str(engine), '--config', str(config), 'hub', 'packet', '--project', project,
                '--categories', 'decision', 'candidates'], capture_output=True, encoding='utf-8', timeout=15, check=True)
            lanes = json.loads(recalled.stdout)['categories']
            assert not lanes['decision']
            records = lanes['candidates']
            assert len(records) == 1 and records[0]['statement'] == statement, records
            assert records[0]['observed_at'].startswith('2024-10-27') and records[0]['source_layer'] == 'derived'

            with closing(sqlite3.connect(native)) as db, db:
                db.execute('INSERT INTO messages VALUES (?,?,?,?,?)', (2, 'synthetic', 'user', statement, 1730000010))
            worker = Harvester(home, harvest)
            job = worker.next_job({'last_msg_id': 1}, 2)
            job['plan'] = {'items': [], 'mem0_facts': [{'text': statement, 'evidence_ids': [2]}]}
            atomic_json(worker.pending, job)
            pending = worker.pending.read_bytes()
            backlog = run_daily('--force', expected=2)
            assert backlog['status'] == 'backlog' and backlog['phases']['hermes']['reason'] == 'pending_semantic_plan'
            assert worker.watermark() == 1 and worker.pending.read_bytes() == pending
            assert requests == ['harvest', 'knowledge']
        finally:
            server.shutdown()


def check_automatic_origins(root):
    from auto_harvest_memory import Harvester
    from memory_io import atomic_json, read_json

    home, vault = root / 'origin-worker', root / 'origin-vault'
    home.mkdir()
    vault.mkdir()
    worker = Harvester(home, vault, semantic=False)
    with closing(sqlite3.connect(worker.db_path)) as db:
        db.executescript('''
            CREATE TABLE sessions(id TEXT PRIMARY KEY, hidden INTEGER, parent_session_id TEXT, source TEXT);
            INSERT INTO sessions VALUES ('human',0,NULL,'desktop'),('legacy',0,NULL,NULL),
                ('schedule',0,NULL,'cron'),('queue',0,NULL,'kanban'),('child',0,NULL,'subagent'),
                ('tool',0,NULL,'tool'),('linked',0,'human','desktop');
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL);
            INSERT INTO messages VALUES (1,'schedule','user','自动巡检的模板指令',1),
                (2,'human','user','我在桌面聊天中提到 cron 调度',2),
                (3,'queue','user','看板子任务输入',3),(4,'child','user','子代理交接',4),
                (5,'tool','assistant','工具自动响应',5),(6,'linked','user','附属会话',6),
                (7,'legacy','user','兼容来源缺失的旧会话',7),(8,'schedule','assistant','自动巡检结果',8);
        ''')
        old_rows = db.execute('SELECT * FROM messages WHERE id!=6 ORDER BY id').fetchall()
    status = worker.status()
    assert status['pending_messages'] == 2 and status['sessions'] == 2 and status['child_messages_skipped'] == 1
    rows, origins = worker.rows(0, status['ceiling'])
    assert [r[0] for r in rows] == [2,7]
    assert origins['human']['source'] == 'desktop' and origins['legacy']['source'] is None
    assert not worker.batches([old_rows[0]], {'schedule':{'source':'cron'}})

    def save_old_job(rows, *, through, since=0, plan=None, notes=()):
        atomic_json(worker.pending, {'id':'old-origin','home':str(home),'vault':str(vault),'status':'pending',
            'created_at':'2026-11-28','since_id':since,'through_id':through,'batches':worker.batches(rows,{}),
            'next':0,'plan':plan,'notes_done':list(notes),'facts_done':[]})

    sent = []

    def extract(batch):
        sent.append([m['id'] for m in batch['messages']])
        if len(sent) == 1:
            with closing(sqlite3.connect(worker.db_path)) as db, db:
                db.executemany('INSERT INTO messages VALUES (?,?,?,?,?)',
                               [(9,'human','user','夜间运行中才到达的对话',9),(10,'schedule','user','新巡检模板',10)])
        return 'NO_ACTION'

    worker.extract = extract
    save_old_job(old_rows,through=8)
    assert worker.run()['watermark'] == 8 and sent == [[2],[7]]
    assert worker.status()['pending_messages'] == 1
    assert worker.run()['watermark'] == 9 and sent == [[2],[7],[9]]
    assert worker.status()['pending_messages'] == 0 and worker.run()['completed_batches'] == 0
    with closing(sqlite3.connect(worker.db_path)) as db:
        last_background = db.execute('SELECT * FROM messages WHERE id=10').fetchall()
    original = worker.db_path.read_bytes()
    note = vault / 'old-report.md'
    note.write_text('旧版已经写入的巡检结果。',encoding='utf-8')
    note_before = note.read_bytes()
    saved = {'items':[{'target_file':note.name,'action':'append','title':'巡检结果','content':'旧版巡检',
                       'evidence_ids':[10]}], 'mem0_facts':[]}
    save_old_job(last_background,through=10,since=9,plan=saved,notes=(0,))
    before = read_json(worker.pending)
    try:
        worker.run()
    except ValueError:
        pass
    else:
        raise AssertionError('A previously saved background plan reached apply')
    after = read_json(worker.pending)
    assert after.pop('last_error')['stage'] == 'source_scope' and after == before
    assert worker.watermark() == 9 and sent == [[2],[7],[9]]
    assert worker.db_path.read_bytes() == original and note.read_bytes() == note_before


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='miller-harvest-scope-') as directory:
        check(Path(directory), args.engine.resolve())
        check_backlog(Path(directory))
        check_hidden_replay(Path(directory))
        check_observed_dates(Path(directory), args.engine.resolve())
        check_legacy_note_audit(Path(directory), args.engine.resolve())
        check_model_privacy(Path(directory), args.engine.resolve())
        check_split_credentials(Path(directory))
        check_portable_daily(Path(directory), args.engine.resolve())
        check_automatic_origins(Path(directory))
    print('PASS: harvest selection, resumable backlog, hidden replay, observed dates, legacy note audit, automation origins, legacy schema, new dialogue and model privacy')
