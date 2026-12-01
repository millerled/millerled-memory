"""Run project-scoped transcript discovery against synthetic native files."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tempfile import TemporaryDirectory
from unittest.mock import patch

from session_collect import SessionCollector
from session_jsonl import iter_agent_turns
from session_memory import SessionMemory


ROOT = Path(__file__).resolve().parent
STAMP = '2026-11-27T09:00:00Z'


def codex(kind, **payload):
    return {'type': kind, 'timestamp': STAMP, 'payload': payload}


def codex_user(turn_id, text):
    return codex('event_msg', type='user_message', turn_id=turn_id, message=text)


def claude(cwd, text, uuid, **flags):
    return {'type': 'user', 'sessionId': 'shared', 'uuid': uuid, 'timestamp': STAMP,
            'cwd': cwd, 'message': {'content': text}, **flags}


def append(path, *values):
    with path.open('ab') as stream:
        for value in values:
            stream.write((json.dumps(value) + '\n').encode())


def check(root):
    project, other = root / 'agent A', root / 'agent B'
    codex_root, claude_root = root / 'codex', root / 'claude'
    live_dir = codex_root / '2026/11/27'
    for directory in (project, other, live_dir, claude_root / 'subagents'):
        directory.mkdir(parents=True)
    selected, foreign = str(project), str(other)
    first = live_dir / 'rollout-first.jsonl'
    append(first, codex('session_meta', id='shared', cwd=selected),
           codex('turn_context', turn_id='a', cwd=selected), codex_user('a', '工作区首条'),
           codex('turn_context', turn_id='b', cwd=foreign), codex_user('b', 'LEAK_CONTEXT'),
           codex('turn_context', turn_id='c', cwd=selected), codex_user('b', 'LEAK_WRONG_TURN'),
           codex('event_msg', type='agent_message', turn_id='c', phase='commentary', message='LEAK_COMMENTARY'))
    append(live_dir / 'rollout-foreign.jsonl', codex('session_meta', id='shared', cwd=foreign),
           codex('turn_context', turn_id='a', cwd=foreign), codex_user('a', 'LEAK_SESSION'))
    append(claude_root / 'selected.jsonl', claude(selected, '工作区 Claude', '1'),
           claude(foreign, 'LEAK_ROW_CWD', '2'), claude(None, 'LEAK_MISSING_CWD', '3'),
           claude(selected, 'LEAK_SIDECHAIN', '4', isSidechain=True))
    append(claude_root / 'subagents' / 'helper.jsonl', claude(selected, 'LEAK_SUBAGENT', '5'))
    outside_link = root / 'outside.jsonl'
    append(outside_link, claude(selected, 'LEAK_LINK', '6'))
    try:
        (claude_root / 'link.jsonl').symlink_to(outside_link)
    except OSError as exc:
        if sys.platform != 'win32' or getattr(exc, 'winerror', None) not in (5, 1314):
            raise
        print('SKIP: filesystem symlink fixture requires Windows privilege')
    if sys.platform == 'win32':
        append(root / 'rollout-junction.jsonl', codex('session_meta', id='junction', cwd=selected),
               codex('turn_context', turn_id='j', cwd=selected), codex_user('j', 'LEAK_JUNCTION'))
        junction_env = dict(os.environ, MILLER_TEST_JUNCTION=str(live_dir.parent / '28'),
                            MILLER_TEST_LINK_DEST=str(root))
        subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command',
                        'New-Item -ItemType Junction -Path $env:MILLER_TEST_JUNCTION '
                        '-Target $env:MILLER_TEST_LINK_DEST -ErrorAction Stop | Out-Null'],
                       env=junction_env, capture_output=True, timeout=10, check=True)

    store = SessionMemory(root / 'sessions.sqlite')
    def native(db=store):
        return SessionCollector(db, codex_root, project, 'codex', 'A/codex')

    collector = native()
    initial = collector.poll()
    assert initial['added'] == initial['files_outside_project'] == 1 and not initial['errors'], initial
    command = [sys.executable, str(ROOT / 'memoryctl.py'), 'session-collect', str(store.path), str(claude_root),
               '--format', 'claude', '--project-root', selected, '--namespace', 'A/claude']
    run = subprocess.run(command, capture_output=True, encoding='utf-8', check=True, timeout=10)
    assert json.loads(run.stdout)['added'] == 1, run.stdout

    tail = json.dumps(codex_user('c', '工作区追加')).encode()
    with first.open('ab') as stream:
        stream.write(tail[:10])
    assert native().poll()['added'] == 0
    assert native().poll()['bytes_consumed'] == 0
    with first.open('ab') as stream:
        stream.write(tail[10:] + b'\n')
    new_file = live_dir / 'rollout-new.jsonl'
    append(new_file, codex('session_meta', id='later', cwd=selected),
           codex('turn_context', turn_id='d', cwd=selected), codex_user('d', '工作区新文件'))
    assert native().poll()['added'] == 2

    damaged = live_dir / 'rollout-damaged.jsonl'
    append(damaged, codex('session_meta', id='repair', cwd=selected),
           codex('turn_context', turn_id='e', cwd=selected), codex_user('e', '工作区等待修复'))
    with damaged.open('ab') as stream:
        stream.write(b'invalid\n')
    still_live = live_dir / 'rollout-independent.jsonl'
    append(still_live, codex('session_meta', id='independent', cwd=selected),
           codex('turn_context', turn_id='f', cwd=selected), codex_user('f', '工作区独立导入'))
    partial = collector.poll()
    assert len(partial['errors']) == 1 and partial['added'] == 1, partial
    assert not store.turns('A/codex', 'repair')
    damaged.write_bytes(damaged.read_bytes().removesuffix(b'invalid\n'))
    assert collector.poll()['added'] == 1

    replay = native().poll()
    assert replay['added'] == replay['updated'] == replay['unchanged'] == replay['bytes_consumed'] == 0, replay
    assert replay['files_skipped'] == 5 and not replay['errors']

    racing = live_dir / 'rollout-racing.jsonl'
    append(racing, codex('session_meta', id='racing', cwd=selected),
           codex('turn_context', turn_id='g', cwd=selected), codex_user('g', '工作区提交尚未完成'))

    def grow_while_reading(path, *args, **kwargs):
        for row in iter_agent_turns(path, *args, **kwargs):
            if path == racing:
                append(racing, codex_user('g', '工作区在读入期间追加'))
            yield row

    with patch('session_collect.iter_agent_turns', grow_while_reading):
        transient = native().poll()
    assert transient['files_deferred'] == 1 and transient['added'] == 0 and not transient['errors']
    assert not store.turns('A/codex', 'racing')
    assert native().poll()['added'] == 2

    overlapping = live_dir / 'rollout-overlap.jsonl'
    append(overlapping, codex('session_meta', id='overlap', cwd=selected),
           codex('turn_context', turn_id='h', cwd=selected), codex_user('h', '工作区重叠进程只收一次'))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: native().poll(), range(2)))
    assert sum(row['added'] for row in results) == 1 and not any(row['errors'] for row in results)
    assert len(store.turns('A/codex', 'overlap')) == 1

    copied = SessionMemory(root / 'copied.sqlite')
    with store.connect() as source, closing(sqlite3.connect(copied.path)) as target:
        source.backup(target)
    recovered = native(copied).poll()
    assert recovered['files_skipped'] == 7 and not recovered['errors'] and not recovered['bytes_consumed']

    wrong = SessionCollector(store, codex_root, other, 'codex', 'A/codex').poll()
    assert wrong['added'] == 0 and wrong['errors']
    foreign_turn = dict(store.turns('A/codex')[0], turn_id='manual', content='LEAK_MANUAL')
    try:
        store.ingest([foreign_turn])
    except ValueError as exc:
        assert 'automatic transcript collection' in str(exc)
    else:
        raise AssertionError('Manual import accepted a bound namespace')
    replacement = root / 'replacement.jsonl'
    append(replacement, codex('session_meta', id='later', cwd=selected),
           codex('turn_context', turn_id='d', cwd=selected), codex_user('d', 'LEAK_REPLACEMENT'))
    replacement.replace(new_file)
    assert len(collector.poll()['errors']) == 1
    assert len(native().poll()['errors']) == 1
    first.write_bytes(first.read_bytes().replace(json.dumps('工作区首条').encode(), b'"LEAK_IN_PLACE"', 1)
                      + (json.dumps(codex_user('c', 'LEAK_REGROW')) + '\n').encode())
    rewritten = native().poll()
    assert len(rewritten['errors']) == 2 and any('boundary changed' in item['error'] for item in rewritten['errors'])
    recall = store.context(['A/codex', 'A/claude'], '工作区')
    assert {row['namespace'] for row in recall['references']} == {'A/codex', 'A/claude'}
    assert 'LEAK' not in str(store.turns('A/codex') + store.turns('A/claude'))
    assert store.withdraw('A/codex', 'repair', apply=True)['turns'] == 1
    append(damaged, codex_user('e', 'LEAK_WITHDRAWN_SESSION'))
    replay = native().poll()
    assert replay['withdrawn'] == 1 and len(replay['errors']) == 2 and not store.turns('A/codex', 'repair')
    with store.connect() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5

    legacy_root = root / 'legacy'
    legacy_root.mkdir()
    legacy_file = legacy_root / 'previously-indexed.jsonl'
    prior_row = claude(selected, '工作区先前已采集', 'legacy-id')
    append(legacy_file, prior_row)
    legacy_db = SessionMemory(root / 'legacy.sqlite')
    legacy = SessionCollector(legacy_db, legacy_root, project, 'claude', 'A/legacy')
    legacy_db.ingest(iter_agent_turns(legacy_file, 'claude', legacy.namespace, project=project),
                     collection=legacy.binding)
    old_bytes = legacy_file.read_bytes()
    legacy_file.write_bytes((json.dumps(claude(selected, 'LEAK_LEGACY_REWRITE', 'legacy-id')) + '\n').encode())
    migration = legacy.poll()
    assert len(migration['errors']) == 1 and 'indexed messages' in migration['errors'][0]['error']
    assert legacy_db.turns(legacy.namespace)[0]['content'] == prior_row['message']['content']
    legacy_file.write_bytes(old_bytes)
    append(legacy_file, claude(selected, '工作区后来明确追加的更正', 'legacy-id'))
    assert legacy.poll()['updated'] == 1
    assert legacy_db.turns(legacy.namespace)[0]['revision'] == 2

    append(overlapping, codex_user('h', '工作区等待下一次提交'))
    race_replacement = root / 'during-open.jsonl'
    race_replacement.write_bytes(overlapping.read_bytes().replace(b'overlap', b'intrude', 1))
    open_source = Path.open

    def replace_on_open(path, *args, **kwargs):
        if path == overlapping and race_replacement.exists():
            race_replacement.replace(path)
        return open_source(path, *args, **kwargs)

    with patch.object(Path, 'open', replace_on_open):
        swapped = native().poll()
    assert swapped['files_deferred'] == 1 and len(swapped['errors']) == 2
    assert len(store.turns('A/codex', 'overlap')) == 1 and not store.turns('A/codex', 'intrude')
    assert len(native().poll()['errors']) == 3


def check_codex_sources(root):
    from backports.zstd import compress

    project, transcripts = root / 'project', root / 'sessions'
    project.mkdir()
    transcripts.mkdir()
    sources = (('primary', {}), ('other-shape', {'source': {'client': 'fixture'}}),
               ('child-object', {'source': {'subagent': {'thread_spawn': {}}}}),
               ('child-string', {'source': 'subagent'}))
    for name, metadata in sources:
        path = transcripts / f'rollout-{name}.jsonl'
        append(path, codex('session_meta', id=name, cwd=str(project), **metadata),
               codex('turn_context', turn_id='turn', cwd=str(project)),
               codex_user('turn', f'Fixture {name}'),
               codex('event_msg', type='agent_message', turn_id='turn', phase='final_answer',
                     message=f'Fixture response {name}'))

    db = SessionMemory(root / 'origins.sqlite')
    collector = SessionCollector(db, transcripts, project, 'codex', 'project/codex')
    first = collector.poll()
    assert first['files_outside_project'] == 2 and first['added'] == 4 and not first['errors'], first
    expected = {'primary', 'other-shape'}
    hits = db.context(collector.namespace, 'Fixture')['references']
    assert {ref['session_id'] for ref in hits} == expected
    child = transcripts / 'rollout-child-object.jsonl'
    append(child, codex_user('turn', 'New child event'))
    assert collector.poll()['added'] == 0
    assert not db.turns(collector.namespace, 'child-object')

    path = root / 'child.jsonl.zst'
    path.write_bytes(compress(child.read_bytes()))
    assert not list(iter_agent_turns(path, 'codex', 'archive', project=project))
    assert not list(iter_agent_turns(child, 'codex', 'archive', project=project))
    assert len(list(iter_agent_turns(child, 'codex', 'manual'))) == 3


def check_origin_review(root):
    project, logs = root / 'review-project', root / 'review-logs'
    project.mkdir()
    logs.mkdir()
    store = SessionMemory(root / 'origin-review.sqlite')
    collector = SessionCollector(store, logs, project, 'codex', 'old-codex')

    def create(label, sid=None, *, source='subagent'):
        path = logs / f'rollout-{label}.jsonl'
        append(path, codex('session_meta', id=sid or label, cwd=str(project), source=source),
               codex('turn_context', turn_id='turn', cwd=str(project)), codex_user('turn', 'PRIVATE_BODY_CANARY'))
        return path

    child = create('child')
    create('primary', source='cli')
    create('missing')
    create('ambiguous')
    create('ambiguous-copy', sid='ambiguous')
    replaced = create('replaced')
    changed = create('changed')
    with patch('session_jsonl._codex_subagent', return_value=False):
        old = collector.poll()
    assert old['added'] == 6 and not old['errors']
    store.ingest([{**store.turns(collector.namespace, 'child')[0], 'namespace': 'other'}])
    store.ingest([{**store.turns(collector.namespace, 'child')[0], 'session_id': 'no-checkpoint'}],
                 collection=collector.binding)

    append(child, codex_user('turn', 'Additional unindexed dialog'))
    (logs / 'rollout-missing.jsonl').rename(logs / 'moved.jsonl')
    replacement = logs / 'next.jsonl'
    replacement.write_bytes(replaced.read_bytes())
    replacement.replace(replaced)
    changed.write_bytes(changed.read_bytes().replace(b'PRIVATE_BODY_CANARY', b'REPLACED_BODY_DATAA'))
    index_bytes = store.path.read_bytes()
    command = [sys.executable, str(ROOT / 'memoryctl.py'), 'session-collect', str(store.path), str(logs),
               '--format', 'codex', '--project-root', str(project), '--namespace', collector.namespace,
               '--review-origins']
    result = subprocess.run(command, encoding='utf-8', capture_output=True, timeout=10)
    assert result.returncode == 2 and 'PRIVATE_BODY_CANARY' not in result.stdout, result
    report = json.loads(result.stdout)
    assert report == collector.review_codex_origins() and report['indexed_sessions'] == 7
    assert report['subagents'] == [{'session_id': 'child', 'turns': 1}]
    assert {row['session_id']: row['reason'] for row in report['unverified']} == {
        'ambiguous': 'ambiguous_checkpoint', 'changed': 'source_not_verified', 'missing': 'transcript_unavailable',
        'no-checkpoint': 'missing_checkpoint', 'replaced': 'source_not_verified'}
    mismatch = SessionCollector(store, logs, root, 'codex', collector.namespace)
    try:
        mismatch.review_codex_origins()
    except ValueError as exc:
        assert 'Collection source, project or format changed' in str(exc)
    else:
        raise AssertionError('Origin review accepted an unrelated workspace')
    assert store.path.read_bytes() == index_bytes
    assert store.withdraw(collector.namespace, 'child', apply=True)['turns'] == 1
    assert not collector.review_codex_origins()['subagents']
    assert len(store.turns('other', 'child')) == 1


if __name__ == '__main__':
    with TemporaryDirectory(prefix='miller-auto-collection-') as directory:
        check(Path(directory))
        check_codex_sources(Path(directory))
        check_origin_review(Path(directory))
    print('PASS: Codex and Claude discovery, durable offsets, incomplete lines, transactions, overlapping collectors, recovery and replay protections')
