"""Verify session revisions, scope, rollback, and the real MCP transport."""

import argparse
import asyncio
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from session_memory import ARCHIVE_SOURCE_CHANGED, SessionMemory


ARCHIVE_LANGUAGE_CASES = (
    ('preference', '我更喜欢先把花名写在卡片上。'),
    ('preference', '我习惯先核对纸质座位号。'),
    ('preference', '我偏好用冷水浸泡红茶。'),
    ('preference', '我通常用临时安排表登记访客。'),
    ('workflow', '从今以后，每次排练结束都检查布景。'),
    ('workflow', '从现在起，每次晨练先检查护具。'),
    ('workflow', '往后每次归还借书都盖章。'),
    ('workflow', '今后，每次换桶都把日期记在标签上。'),
    ('workflow', '以后每次复盘都保留原稿。'),
    ('rule', '记住：换卡时要交回旧卡。'),
    ('temporary', '决定：换成小馆的入场券，仅用于本次。'),
    ('temporary', '记住：备用钥匙挂在侧门本周有效。'),
    ('temporary', '更正：借阅先走江边门，有效至2026-04-15。'),
    ('temporary', '决定：希望使用手写票，仅限这轮开放日。'),
    ('temporary', 'Decision: use the paper map, valid only this week.'),
    ('temporary', 'Remember: check the side entrance, valid until 2026-04-15.'),
    ('temporary', '决定：仅本轮使用旧门牌。'),
    ('omit', '我更喜欢早场吗？'),
    ('omit', '我习惯了这里的噪音。'),
    ('omit', '我习惯性地点错了按钮。'),
    ('omit', '队长说我偏好手写票。'),
    ('omit', '> 记住：图纸放入废纸箱。'),
    ('omit', '~~~text\n决定：归档前先删掉手写签名。\n~~~'),
    ('omit', '这次先改用绿色卡片。'),
    ('omit', '如果有空，我更喜欢先练合唱。'),
    ('workflow', '每次看望邻居，我都先问哪天方便。'),
    ('preference', 'I usually prefer checking the paper timetable at the station.'),
    ('preference', '我习惯把每周一到周五的开放时间写在同一张卡上。'),
    ('temporary', '决定：车棚只采用临时门锁到周五。'),
    ('temporary', '记住：访客仅使用北门通行到六月底。'),
    ('temporary', 'Decision: use the outside entry only until the door is repaired.'),
    ('omit', '每次线路停运，我都特别焦虑。'),
    ('decision', '决定：每周只开放北门到周五，周末使用西门。'),
    ('workflow', '我每次清点箱子都先贴标签，再更新台账。'),
    ('workflow', '我习惯先核对样品编号，再登记问题。'),
    ('workflow', '我处理旧票据一般先按店铺分组，然后标出重复项。'),
    ('workflow', '每月三号我都会检查工具柜：先核对清单，再登记需要更换的东西。'),
    ('workflow', '我收拾工具一直按这个顺序来：先归还量具，再整理台面。'),
    ('workflow', '我每次整理材料时，都会先登记来源，再给盒子编号。'),
    ('rule', '所有对外交付的附件都用统一编号。'),
    ('rule', '以后每次导出明细，金额单位都用人民币元。'),
    ('rule', '之后交付的清单，编号字段统一用六位数。'),
    ('rule', '我交付样品表时，长度统一用厘米。'),
    ('temporary', '我整理票据时通常先写编号，再标注金额。\n这项安排本周有效。'),
    ('omit', '后续要不要统一格式，等团队确认。'),
    ('omit', '我组长一直先标卡号，再给票据编号。'),
    ('omit', '我以前整理灯具时一直先贴编号，再核对型号。'),
    ('omit', '同事说所有对外交付的附件都用统一编号。'),
)


async def smoke_native(root, engine, config):
    database = root / 'native.sqlite'
    store = SessionMemory(database)
    source = root / 'rollout.jsonl'
    timestamp = '2026-11-23T19:05:00+08:00'
    shared = 'shared-test-session'
    marker = '龙门验收'
    long_text = '前置材料。' * 900 + marker + '后续讨论。' * 900

    def event(kind, role, ident, message, **extra):
        return {'timestamp': timestamp, 'type': 'event_msg', 'payload': {'type': 'item_completed',
                'item': {'type': kind, 'id': ident, 'content': [{'type': role, 'text': message}], **extra}}}

    def line(record):
        return json.dumps(record, ensure_ascii=False) + '\n'

    def cli(*arguments, check=True):
        ctl = Path(__file__).with_name('memoryctl.py')
        return subprocess.run([sys.executable, str(ctl), *map(str, arguments)], capture_output=True,
                              encoding='utf-8', check=check, timeout=15)

    def write(file, records):
        file.write_text(''.join(map(line, records)), encoding='utf-8')

    write(source, [
        {'type': 'session_meta', 'payload': {'id': shared}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': 'INJECTED_HISTORY'}},
        event('UserMessage', 'text', 'm1', long_text),
        event('AgentMessage', 'Text', 'c2', 'PROGRESS_CANARY', phase='commentary'),
        event('AgentMessage', 'Text', 'c3', '龙门验收使用双签。', phase='final_answer'),
        event('CommandExecution', 'Text', 'c4', 'TOOL_CANARY'),
    ])
    codex_import = ('session-import', database, source, '--format', 'codex', '--namespace', 'team/codex')
    unrelated = root / 'unrelated.sqlite'
    db = sqlite3.connect(unrelated)
    db.execute('CREATE TABLE unrelated(id INTEGER)')
    db.close()
    previous = unrelated.read_bytes()
    refused = cli('session-import', unrelated, source, '--format', 'codex', '--namespace', 'team/codex', check=False)
    assert refused.returncode == 1 and unrelated.read_bytes() == previous
    assert json.loads(cli(*codex_import).stdout)['added'] == 2
    assert json.loads(cli(*codex_import).stdout)['unchanged'] == 2
    codex_rows = store.turns('team/codex')
    assert {row['turn_id'] for row in codex_rows} == {'m1', 'c3'}
    assert codex_rows[0]['observed_at'] == '2026-11-23T11:05:00+00:00'

    claude = root / 'claude.jsonl'
    user = {'type': 'user', 'uuid': 'm1', 'sessionId': shared, 'timestamp': timestamp,
            'message': {'content': '龙门验收的复核人是甲。'}}
    write(claude, [
        {'type': 'summary', 'summary': 'OLD_SUMMARY'},
        user,
        {**user, 'uuid': 'tool', 'message': {'content': [{'type': 'tool_result', 'content': 'TOOL_CANARY'}]}},
        {**user, 'uuid': 'side', 'isSidechain': True, 'message': {'content': 'SIDE_CANARY'}},
        {**user, 'uuid': 'a2', 'type': 'assistant', 'message': {'content': [
            {'type': 'thinking', 'thinking': 'THINKING_CANARY'}, {'type': 'text', 'text': '复核完后留档。'},
            {'type': 'tool_use', 'name': 'TOOL_CANARY'}]}},
    ])
    claude_import = ('session-import', database, claude, '--format', 'claude', '--namespace', 'team/claude')
    assert json.loads(cli(*claude_import).stdout)['added'] == 2
    assert {row['turn_id'] for row in store.turns('team/claude')} == {'m1', 'a2'}
    with claude.open('a', encoding='utf-8') as stream:
        stream.write(line({**user, 'uuid': 'new', 'message': {'content': 'cannot commit'}}))
        stream.write('{invalid}\n')
    assert cli(*claude_import, check=False).returncode == 1
    assert len(store.turns('team/claude')) == 2
    store.ingest([{**codex_rows[0], 'namespace': 'other', 'content': '龙门验收 PRIVATE_CANARY'}])
    trace = store.context(['team/codex', 'team/claude'], marker, budget_chars=120)
    assert {r['namespace'] for r in trace['candidate_ids'] if r['turn_id'] == 'm1'} == {'team/codex', 'team/claude'}
    assert {'namespace': 'team/codex', 'session_id': shared, 'turn_id': 'm1', 'revision': 1} in trace['budget_omitted_ids']

    args = ['-I', '-B', str(Path(__file__).with_name('memory_mcp.py')), '--engine', str(engine),
            '--config', str(config), '--session-db', str(database),
            '--session-namespace', 'team/codex', '--session-namespace', 'team/claude']
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            for strategy in ('bm25', 'window', 'session'):
                found = await client.call_tool('session_recall', {'text': marker, 'budget_chars': 1800,
                                                                 'strategy': strategy, 'excerpts': True})
                packet = found.structured_content
                assert not found.is_error and packet['returned_chars'] == len(packet['context']) <= 1800, packet
                assert 'PRIVATE_CANARY' not in packet['context'] and 'TOOL_CANARY' not in packet['context']
                assert {ref['namespace'] for ref in packet['references']} == {'team/codex', 'team/claude'}
            found = await client.call_tool('session_recall', {'text': '前置材料', 'budget_chars': 500, 'excerpts': True})
            packet = found.structured_content
            excerpt = next(ref for ref in packet['references'] if ref.get('excerpt'))
            assert long_text[excerpt['content_start']:excerpt['content_end']] in packet['context']
            other = await client.call_tool('session_recall', {'text': 'PRIVATE_CANARY'})
            assert not other.structured_content['references']
            one_source = await client.call_tool('session_recall', {'text': marker, 'namespace': 'team/claude'})
            assert not one_source.is_error and one_source.structured_content['namespace'] == 'team/claude'
            assert one_source.structured_content['references']
            assert (await client.call_tool('session_recall', {'text': marker, 'namespace': 'other'})).is_error

    async def await_turn(ident):
        deadline = monotonic() + 12
        while monotonic() < deadline:
            if any(row['turn_id'] == ident for row in store.turns('team/codex')):
                return
            await asyncio.sleep(.1)
        raise AssertionError(f'Watch did not import {ident}')

    watch = subprocess.Popen([sys.executable, str(Path(__file__).with_name('memoryctl.py')),
                              *map(str, codex_import), '--watch', '1'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        candidate = line(event('UserMessage', 'text', 'c5', '分段追加。'))
        with source.open('a', encoding='utf-8') as stream:
            stream.write(candidate[:-7])
            stream.flush()
            await asyncio.sleep(1.2)
            assert watch.poll() is None and all(row['turn_id'] != 'c5' for row in store.turns('team/codex'))
            stream.write(candidate[-7:])
        await await_turn('c5')
        assert len(store.turns('team/codex')) == 3
    finally:
        watch.terminate()
        watch.communicate(timeout=5)

    base = {**codex_rows[0], 'ordinal': 50, 'content': '决定：蓝本交给复核人。'}
    store.ingest([
        {**base, 'turn_id': 'p1', 'observed_at': '2025-10-01'},
        {**base, 'turn_id': 'p2', 'observed_at': '2025-12-01'},
        {**base, 'turn_id': 'p3', 'observed_at': '2025-12-01T18:30:00-05:00',
         'content': '  我通常使用本地文本。\n附录不用重复输出。'},
        {**base, 'turn_id': 'p4', 'observed_at': '2025-12-01', 'speaker': 'assistant'},
        {**base, 'turn_id': 'p5', 'observed_at': '2025-12-01', 'namespace': 'other',
         'content': '记住：PRIVATE_CANARY'},
    ])
    distill = ('session-distill', database, '--namespace', 'team/codex', '--session-id', shared,
               '--since', '2025-10-01', '--until', '2025-12-01', '--as-of', '2026-11-27')
    before = database.read_bytes()
    candidates = json.loads(cli(*distill).stdout)
    assert candidates['candidate_counts'] == {'decision': 1, 'preference': 1}
    assert candidates['user_turns_scanned'] == 3 and candidates['duplicates'] == 1
    assert candidates['candidates'][0]['source']['content_start'] == 2
    assert candidates['candidates'][0]['kind'] == 'preference' and not candidates['candidates'][0]['review_due']
    decision = candidates['candidates'][1]
    assert decision['status'] == 'needs_review' and decision['review_due'] and decision['source']['turn_id'] == 'p2'
    assert database.read_bytes() == before
    counts = cli(*distill, '--counts-only').stdout
    assert json.loads(counts)['candidates'] == [] and all(x not in counts for x in ('蓝本', '本地文本', 'PRIVATE_CANARY'))
    store.ingest([{**base, 'turn_id': 'p6', 'observed_at': '2025-11-30T16:10:00+00:00',
                   'content': '最终决定：跨午夜的记录按本地日复核。'}])
    local = json.loads(cli('session-distill', database, '--namespace', 'team/codex',
                           '--since', '2025-12-01', '--until', '2025-12-01', '--as-of', '2025-12-02',
                           '--utc-offset=+08:00').stdout)
    assert {candidate['source']['turn_id'] for candidate in local['candidates']} == {'p2', 'p6'}
    assert all(c['observed_day'] == '2025-12-01' and c['age_days'] == 1 for c in local['candidates'])

    remark = '我希望归档封面保留读者熟悉的页眉。'
    content = '📚 已完成。\n 2. ' + remark
    row = {**base, 'turn_id': 'p7', 'observed_at': '2025-11-01', 'content': content}
    store.ingest([row])
    start = content.index(remark)
    ref = {'namespace': 'team/codex', 'session_id': shared, 'turn_id': 'p7', 'revision': 1,
           'content_start': start, 'content_end': start + len(remark)}
    proposal = {'kind': 'preference', 'quote': remark, 'source': ref, 'proposed_statement': '归档封面保留熟悉的页眉。'}
    plan = root / 'historical-proposals.json'
    plan.write_text(json.dumps([proposal, proposal,
                                {**proposal, 'source': {**ref, 'namespace': 'other'}},
                                {**proposal, 'source': {**ref, 'revision': 3}},
                                {**proposal, 'source': {**ref, 'turn_id': 'p4'}},
                                {**proposal, 'source': {**ref, 'content_start': start - 1}}], ensure_ascii=False),
                    encoding='utf-8')
    before_review = database.read_bytes()
    reviewed = json.loads(cli(*distill, '--proposal-file', plan).stdout)
    assert reviewed['candidate_counts'] == {'preference': 1}
    assert reviewed['rejected'] == {'duplicate_proposal': 1, 'outside_scope': 1,
                                    'missing_or_changed_user_turn': 2, 'quote_mismatch': 1}
    assert reviewed['candidates'][0]['status'] == 'needs_review' and reviewed['candidates'][0]['source'] == ref
    assert reviewed['candidates'][0]['quote'] == remark and database.read_bytes() == before_review
    store.ingest([{**row, 'content': content + '\n撤回这条偏好。'}])
    rechecked = json.loads(cli(*distill, '--proposal-file', plan, '--counts-only').stdout)
    assert rechecked['candidate_counts'] == {} and rechecked['rejected']['missing_or_changed_user_turn'] == 5


async def smoke(engine):
    sys.path.insert(0, str(engine / 'memory-hub'))
    from memory_hub import MemoryHub

    with tempfile.TemporaryDirectory(prefix='session-memory-test-') as temporary:
        root = Path(temporary)
        smoke_cross_source_budget(root)
        smoke_window_neighbors(root)
        database = root / 'sessions.sqlite'
        memory = SessionMemory(database)
        rows = [{'namespace': 'project-a', 'session_id': 's1', 'turn_id': 'm1', 'ordinal': 0,
                 'observed_at': '2026-11-23', 'speaker': 'user', 'content': '旧计划在周五交付。'},
                {'namespace': 'project-b', 'session_id': 's1', 'turn_id': 'm1', 'ordinal': 0,
                 'observed_at': '2026-11-23', 'speaker': 'user', 'content': 'PRIVATE-NAMESPACE-CANARY'}]
        assert memory.ingest(rows)['added'] == 2
        assert memory.ingest(rows)['unchanged'] == 2
        blank = {**rows[0], 'namespace': 'blank-message', 'content': ''}
        assert memory.ingest([blank])['added'] == 1
        assert memory.turns('blank-message')[0]['content'] == ''
        revised = {**rows[0], 'content': '旧计划取消，改为周日交付。'}
        assert memory.ingest([revised])['updated'] == 1
        with memory.connect() as db:
            old = json.loads(db.execute('SELECT payload FROM turn_revisions').fetchone()[0])
            assert old['content'] == rows[0]['content']
        assert not memory.rank('project-a', '周五')
        assert memory.rank('project-a', '周日')[0]['revision'] == 2
        assert not memory.rank('project-a', 'PRIVATE-NAMESPACE-CANARY')
        try:
            memory.ingest([{**revised, 'turn_id': 'new'}, {'invalid': True}])
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid turn was accepted')
        assert len(memory.turns('project-a')) == 1
        for strategy in ('bm25', 'session', 'window'):
            result = memory.context('project-a', '周日', budget_chars=100, strategy=strategy)
            assert result['returned_chars'] <= 100 and result['references'][0]['revision'] == 2

        vault = root / 'vault'
        vault.mkdir()
        config = root / 'hub' / 'config.json'
        config.parent.mkdir()
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root), 'inputs': []}), encoding='utf-8')
        MemoryHub(config)
        args = ['-I', '-B', str(Path(__file__).with_name('memory_mcp.py')), '--engine', str(engine),
                '--config', str(config), '--session-db', str(database), '--session-namespace', 'project-a']
        async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                assert 'session_recall' in {tool.name for tool in (await client.list_tools()).tools}
                found = await client.call_tool('session_recall', {'text': '周日'})
                assert not found.is_error and found.structured_content['references'][0]['revision'] == 2
                assert 'PRIVATE-NAMESPACE' not in str(found.structured_content)
                wrong = await client.call_tool('session_recall', {'text': 'PRIVATE-NAMESPACE-CANARY'})
                assert not wrong.structured_content['references']
        raw = root / 'input.jsonl'
        raw.write_text(json.dumps(revised), encoding='utf-8')
        ctl = Path(__file__).with_name('memoryctl.py')
        imported = subprocess.run([sys.executable, str(ctl), 'session-import', str(database), str(raw)],
                                  capture_output=True, encoding='utf-8', check=True)
        assert json.loads(imported.stdout)['unchanged'] == 1
        copied = root / 'backup'
        recovered = root / 'restored'
        subprocess.run([sys.executable, str(ctl), '--engine', str(engine), '--config', str(config),
                        'backup', str(copied), '--session-db', str(database)],
                       capture_output=True, encoding='utf-8', check=True)
        subprocess.run([sys.executable, str(ctl), '--engine', str(engine), 'restore', str(copied), str(recovered)],
                       capture_output=True, encoding='utf-8', check=True)
        snapshot = SessionMemory(recovered / 'session-memory/sessions.sqlite')
        assert snapshot.turns('project-a')[0]['content'] == revised['content']
        with snapshot.connect() as db:
            assert db.execute('SELECT COUNT(*) FROM turn_revisions').fetchone()[0] == 1
        nearby = dict(revised, turn_id='neighbor', ordinal=1, content='复核锚点 ANCHOR')
        memory.ingest([nearby])
        ranked_before = memory.rank('project-a', '周日')
        assert memory.withdraw('project-a', 's1', 'm1')['turns'] == 1
        with memory.connect(write=True) as db:
            db.execute("CREATE TRIGGER fail_withdrawal BEFORE DELETE ON turns "
                       "BEGIN SELECT RAISE(ABORT,'fixture deletion failure'); END")
        try:
            memory.withdraw('project-a', 's1', 'm1', apply=True)
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError('Injected failure did not roll back withdrawal')
        assert memory.rank('project-a', '周日')[0]['revision'] == 2
        with memory.connect(write=True) as db:
            assert db.execute('SELECT COUNT(*) FROM session_withdrawals').fetchone()[0] == 0
            assert db.execute('SELECT COUNT(*) FROM turn_revisions').fetchone()[0] == 1
            db.execute('DROP TRIGGER fail_withdrawal')
        assert memory.withdraw('project-a', 's1', 'm1', apply=True)['status'] == 'withdrawn'
        assert memory.ingest([revised])['withdrawn'] == 1
        assert not memory.rank('project-a', '周日')
        for strategy in ('bm25', 'session', 'window'):
            assert not memory.context('project-a', '周日', ranked=ranked_before, strategy=strategy)['references']
            packet = memory.context('project-a', 'ANCHOR', strategy=strategy)
            assert [r['turn_id'] for r in packet['references']] == ['neighbor']
        assert memory.rank('project-b', 'PRIVATE-NAMESPACE-CANARY')
        async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                health = (await client.call_tool('health', {})).structured_content
                assert health['session_turns'] == 1
                packet = (await client.call_tool('session_recall', {'text': 'ANCHOR', 'strategy': 'window'})).structured_content
                assert [r['turn_id'] for r in packet['references']] == ['neighbor']
        assert memory.withdraw('project-a', 's1', apply=True)['turns'] == 1
        assert memory.ingest([dict(nearby, turn_id='future')])['withdrawn'] == 1
        assert not memory.turns('project-a')
        new = dict(revised, session_id='s2', turn_id='new')
        assert memory.ingest([new])['added'] == 1
        assert memory.ingest([dict(new, content='新版内容')])['updated'] == 1
        reconciled = root / 'reconciled-older-backup'
        before_reconcile = database.read_bytes(), (copied / 'session-memory/sessions.sqlite').read_bytes()
        result = subprocess.run([sys.executable, str(ctl), '--engine', str(engine), 'restore', str(copied),
                                 str(reconciled), '--session-withdrawals-from', str(database)],
                                capture_output=True, encoding='utf-8', check=True)
        assert json.loads(result.stdout)['session_withdrawals'] == {'markers_checked': 2, 'turns_removed': 1}
        assert before_reconcile == (database.read_bytes(), (copied / 'session-memory/sessions.sqlite').read_bytes())
        reconciled_store = SessionMemory(reconciled / 'session-memory/sessions.sqlite')
        assert not reconciled_store.turns('project-a') and len(reconciled_store.turns('project-b')) == 1
        assert reconciled_store.ingest([revised])['withdrawn'] == 1
        copied = root / 'post-withdrawal'
        subprocess.run([sys.executable, str(ctl), '--engine', str(engine), '--config', str(config),
                        'backup', str(copied), '--session-db', str(database)],
                       capture_output=True, encoding='utf-8', check=True)
        restored = root / 'post-withdrawal-restore'
        subprocess.run([sys.executable, str(ctl), '--engine', str(engine), 'restore', str(copied), str(restored)],
                       capture_output=True, encoding='utf-8', check=True)
        snapshot = SessionMemory(restored / 'session-memory/sessions.sqlite')
        assert snapshot.ingest([revised])['withdrawn'] == 1
        assert not snapshot.context('project-a', '周日')['references']
        with snapshot.connect() as db:
            archived = [json.loads(row['payload'])['content'] for row in db.execute('SELECT payload FROM turn_revisions')]
            assert revised['content'] in archived
        await smoke_native(root, engine, config)
        await smoke_credentials(root, engine, config)
        smoke_compressed_archive(root)
        smoke_archive_lists(root)
        smoke_archive_dates(root)
        smoke_archive_pagination(root)
        smoke_archive_language(root)
    print('PASS: session import, replay, revision retention, FTS update, namespace isolation, '
          'transaction rollback, budgets, CLI, native live append, federated MCP recall, excerpts, '
          'historical candidate citations, withdrawal, replay and backup/restore')


async def smoke_credentials(root, engine, config):
    from datetime import date
    from memory_sensitive import contains_credential, contains_credential_pair, starts_credential_value
    from session_distillation import distill_sessions

    secret = 'SyntheticOnly_Alpha19'
    values = (f'入口密码改成{secret}。', f'"DB_PASSWORD": "{secret}"',
              f'ｐａｓｓｗｏｒｄ＝{secret}', '密码设置为“虚构口令值”。',
              f'Authorization: Bearer {secret}', f'postgresql://tester:{secret}@example.invalid/demo',
              '-----BEGIN OPENSSH PRIVATE KEY-----', 'ghp_' + 'x' * 36)
    wrapped = (f'入口密码：\n{secret}', f'"DB_PASSWORD":\n  "{secret}",',
               f'Authorization: Bearer\r\n  {secret}', '密码设置为\n“虚构口令值”。',
               'Authorization: Basic\n  SyntheticBasic99==', 'ＡＰＩ＿ＫＥＹ：\n　Ｔｅｓｔ９９；')
    safe = '决定：轮换密码使用纸质清单，API key 通过环境变量注入。'
    assert all(map(contains_credential, (*values, *wrapped)))
    for pair in wrapped:
        label, value = pair.split('\n')
        assert starts_credential_value(value) and contains_credential_pair(label, value)
    assert not any(map(contains_credential, (safe, 'db_password: ${APP_PASSWORD}',
                                            '密码是由系统动态生成的。', 'api_key: "REDACTED"',
                                            'API_KEY=\n  ${APP_KEY}', 'api_key:\n  "REDACTED"',
                                            'Password:\nRefer to the approved guide.',
                                            '密码：\n每周更新记录。', 'password:\n\nSYNTHETIC-HEADING')))
    database = root / 'credentials.sqlite'
    store = SessionMemory(database)
    base = {'namespace': 'credentials', 'session_id': 's', 'speaker': 'user', 'observed_at': '2026-04-09'}
    quote = '决定：备用锁统一登记。'
    mixed = quote + '\n' + wrapped[0]
    store.ingest([{**base, 'turn_id': 'safe', 'ordinal': 1, 'content': safe},
                  {**base, 'turn_id': 'mixed', 'ordinal': 2, 'content': mixed}])
    original = database.read_bytes()
    raw = store.turns('credentials')
    assert raw[-1]['content'] == mixed and not store.rank('credentials', '备用锁')
    for strategy in ('bm25', 'session', 'window'):
        packet = store.context('credentials', '纸质清单', strategy=strategy, excerpts=True)
        assert secret not in json.dumps(packet) and packet['expanded_ids'] == ['safe']
        assert [ref['turn_id'] for ref in packet['references']] == ['safe']
    assert not store.context('credentials', '备用锁', ranked=raw[-1:])['references']

    scope = dict(since=date(2026, 4, 9), until=date(2026, 4, 9), as_of=date(2026, 11, 29))
    report = distill_sessions(database, 'credentials', **scope)
    assert report['credential_turns_omitted'] == 1 and [r['quote'] for r in report['candidates']] == [safe]
    proposal = {'kind': 'decision', 'quote': quote, 'source': {'namespace': 'credentials', 'session_id': 's',
                'turn_id': 'mixed', 'revision': 1, 'content_start': 0, 'content_end': len(quote)}}
    review = distill_sessions(database, 'credentials', proposals=[proposal], **scope)
    assert review['rejected'] == {'credential_in_source': 1} and not review['candidates']

    args = ['-I', '-B', str(Path(__file__).with_name('memory_mcp.py')), '--engine', str(engine), '--config', str(config),
            '--session-db', str(database), '--session-namespace', 'credentials']
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            packet = await client.call_tool('session_recall', {'text': '纸质清单', 'strategy': 'session'})
            assert not packet.is_error and secret not in str(packet.content)
            assert [r['turn_id'] for r in packet.structured_content['references']] == ['safe']
    assert database.read_bytes() == original
    crowded = {**base, 'namespace': 'crowded'}
    store.ingest([{**crowded, 'turn_id': str(i), 'ordinal': i, 'content': 'HEADROOMKEY\n' + values[0]}
                  for i in range(25)] + [{**crowded, 'turn_id': 'clean', 'ordinal': 26,
                                          'content': 'HEADROOMKEY ' + '普通项目说明。' * 60}])
    assert [row['turn_id'] for row in store.rank('crowded', 'HEADROOMKEY', limit=1)] == ['clean']

    split = {**base, 'namespace': 'split'}
    marker = 'SyntheticSplitRecall99'
    store.ingest([
        {**split, 'turn_id': 'label', 'ordinal': 1, 'speaker': 'assistant', 'content': '入口密码：'},
        {**split, 'turn_id': 'pair-value', 'ordinal': 4, 'content': marker},
        {**split, 'turn_id': 'anchor', 'ordinal': 5, 'content': '独立台账有双签。'},
        {**split, 'session_id': 'other', 'turn_id': 'other-value', 'ordinal': 2, 'content': marker},
        {**split, 'session_id': 'prose', 'turn_id': 'label', 'ordinal': 1, 'content': 'Password:'},
        {**split, 'session_id': 'prose', 'turn_id': 'explanation', 'ordinal': 2,
         'content': f'Use the printed guide for {marker}.'},
        {**split, 'session_id': 'rewound', 'turn_id': 'label', 'ordinal': 1, 'content': 'API key:'},
        {**split, 'session_id': 'rewound', 'turn_id': 'rewound', 'ordinal': 2,
         'speaker': ARCHIVE_SOURCE_CHANGED, 'content': ''},
        {**split, 'session_id': 'rewound', 'turn_id': 'unrelated', 'ordinal': 3, 'content': marker},
    ])
    before = database.read_bytes()
    assert {row['turn_id'] for row in store.rank('split', marker)} == {'other-value', 'explanation', 'unrelated'}
    original_pair = next(row for row in store.turns('split', 's') if row['turn_id'] == 'pair-value')
    for strategy in ('bm25', 'session', 'window'):
        packet = store.context('split', '独立台账', strategy=strategy, excerpts=True)
        assert marker not in packet['context'] and 'pair-value' not in packet['expanded_ids']
        assert not store.context('split', marker, strategy=strategy, ranked=[original_pair])['references']
    report = distill_sessions(database, 'split', session_id='s', **scope)
    assert report['credential_turns_omitted'] == 1
    proposal = {'kind': 'decision', 'quote': marker, 'source': {'namespace': 'split', 'session_id': 's',
                'turn_id': 'pair-value', 'revision': 1, 'content_start': 0, 'content_end': len(marker)}}
    review = distill_sessions(database, 'split', proposals=[proposal], **scope)
    assert review['rejected'] == {'credential_in_source': 1}
    args[-1] = 'split'
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            packet = await client.call_tool('session_recall', {'text': '独立台账', 'strategy': 'session'})
            assert not packet.is_error and marker not in str(packet.content)
    assert database.read_bytes() == before


def smoke_compressed_archive(root):
    from backports.zstd import compress
    from session_jsonl import iter_agent_turns

    project, outside = root / 'scoped-source', root / 'other-source'
    project.mkdir()
    outside.mkdir()
    meta = {'type': 'session_meta', 'payload': {'id': 'archived-session', 'cwd': str(project)}}
    context = {'type': 'turn_context', 'payload': {'turn_id': 't1', 'cwd': str(project)}}
    text = '决定：每周复核靛蓝色合成台账。'
    user = {'type': 'event_msg', 'timestamp': '2026-04-09T00:00:00Z', 'payload': {
        'type': 'item_completed', 'turn_id': 't1', 'item': {'type': 'UserMessage', 'content': text}}}
    injected = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': 'PROMPT_ONLY'}}
    foreign_context = {'type': 'turn_context', 'payload': {'turn_id': 'foreign', 'cwd': str(outside)}}
    foreign = {**user, 'payload': {**user['payload'], 'turn_id': 'foreign'}}
    final = {**user, 'payload': {**user['payload'], 'item': {
        'type': 'AgentMessage', 'phase': 'final_answer', 'id': 'answer', 'content': '合成答复。'}}}

    def encode(*records):
        return ''.join(json.dumps(record, ensure_ascii=False) + '\n' for record in records).encode('utf-8')

    body = encode(meta, context, injected, user, final, foreign_context, foreign)
    raw = root / 'original.jsonl'
    raw.write_bytes(body)
    archive = root / 'original.jsonl.zst'
    split = body.index(text.encode('utf-8')) + 1
    encoded = compress(body[:split]) + compress(body[split:])
    archive.write_bytes(encoded)
    database = root / 'archive-zstd.sqlite'
    store = SessionMemory(database)

    def run(file, *args, code=0, scope=True):
        command = [sys.executable, str(Path(__file__).with_name('memoryctl.py')), 'session-import', str(database),
                   str(file), '--format', 'codex', '--namespace', 'compressed']
        if scope:
            command.extend(['--project-root', str(project)])
        result = subprocess.run([*command, *map(str, args)], capture_output=True, encoding='utf-8', timeout=15)
        assert result.returncode == code, (result.returncode, result.stdout, result.stderr)
        return json.loads(result.stdout) if result.stdout else None

    assert run(archive)['added'] == 2
    rows = store.turns('compressed')
    assert [(row['turn_id'], row['content']) for row in rows] == [('line:4', text), ('answer', '合成答复。')]
    assert run(raw)['unchanged'] == run(archive)['unchanged'] == 2
    assert run(archive, '--project-root', outside, '--namespace', 'other-scope')['added'] == 0
    assert run(archive, '--project-root', outside, code=1)['status'] == 'error'
    assert run(raw, scope=False, code=1)['status'] == 'error'
    assert run(archive, '--watch', 1, code=2) is None and run(archive, scope=False, code=2) is None
    metadata_only = root / 'metadata.jsonl.zst'
    metadata_only.write_bytes(compress(encode(meta)))
    assert run(metadata_only)['added'] == 0
    before = database.read_bytes()
    broken = root / 'broken.jsonl.zst'
    fresh = {**user, 'payload': {**user['payload'], 'item': {**user['payload']['item'], 'id': 'must-rollback'}}}
    padding = encode({'type': 'world_state', 'payload': 'x' * 1200}) * 180
    broken.write_bytes(compress(encode(meta, context, fresh) + padding) + compress(encode(final))[:-1])
    turns = iter_agent_turns(broken, 'codex', 'compressed', project=project)
    assert next(turns)['turn_id'] == 'must-rollback'
    turns.close()
    assert run(broken, code=1)['detail'] == 'Invalid or incomplete compressed Codex transcript'
    empty = root / 'empty.jsonl.zst'
    empty.write_bytes(compress(b''))
    assert run(empty, code=1)['detail'] == 'Compressed Codex transcript has no session metadata'
    assert database.read_bytes() == before and store.turns('compressed') == rows and archive.read_bytes() == encoded


def smoke_archive_lists(root):
    from datetime import date
    from session_distillation import distill_sessions

    wishes = ('我希望使用本地文本同步。', '决定：固定每周三复核。', '我通常使用本地归档页。')
    too_long = '记住：' + '长' * 301
    body = ('📚 任务完成。\r\n 1. 后续约定' + wishes[0] + '\r\n- ' + wishes[1] + '\r\n' + wishes[2] + '\r\n'
            '> 资料示例\r\n记住：不可采集引用续行。\r\n\r\n> - 决定：不可采集引用列表。\r\n\r\n'
            '2. ~~~md\r\n- 决定：不可采集代码段。\r\n~~~\r\n'
            '    记住：不可采集缩进代码。\r\n3. 我希望这次使用文件同步。\r\n'
            '4. 我希望以后保持中文吗？\r\n' + too_long)
    database = root / 'lists.sqlite'
    store = SessionMemory(database)
    base = {'namespace': 'archive', 'session_id': 's1', 'turn_id': 'new', 'ordinal': 2,
            'observed_at': '2025-02-03', 'speaker': 'user', 'content': body}
    store.ingest([base, dict(base, turn_id='old', ordinal=1, observed_at='2025-01-01', content=wishes[1]),
                  dict(base, turn_id='assistant', speaker='assistant', content='记住：不可采集助手正文。'),
                  dict(base, turn_id='foreign', namespace='other', content='记住：不可采集其他来源。')])
    before = database.read_bytes()
    scope = dict(since=date(2025, 1, 1), until=date(2025, 12, 31), as_of=date(2026, 11, 28))
    report = distill_sessions(database, 'archive', **scope)
    assert report['candidate_counts'] == {'preference': 2, 'decision': 1}
    assert report['duplicates'] == 1 and report['user_turns_scanned'] == 2
    assert [item['quote'] for item in report['candidates']] == list(wishes)
    for item in report['candidates']:
        source = item['source']
        assert source['turn_id'] == 'new' and source['revision'] == 1
        assert body[source['content_start']:source['content_end']] == item['quote']
        assert item['status'] == 'needs_review' and item['review_due'] == (item['kind'] == 'decision')
    limited = distill_sessions(database, 'archive', **scope, limit=1, counts_only=True)
    assert not limited['candidates'] and limited['omitted_for_limit'] == 2
    assert database.read_bytes() == before


def smoke_archive_language(root):
    from datetime import date
    from session_distillation import distill_sessions

    database = root / 'language.sqlite'
    store = SessionMemory(database)
    base = {'namespace': 'archive', 'session_id': 'language', 'observed_at': '2026-04-09', 'speaker': 'user'}
    cases = (*ARCHIVE_LANGUAGE_CASES,
             ('temporary', '决定：下车先刷临时通行卡。\r\n这项安排本周有效。'),
             ('temporary', 'Decision: transfer the archive at the side counter.\nThis decision is valid through 2026-04-15.'),
             ('temporary', '- 我习惯走后门取还书单。\n  仅用于本次。'),
             ('temporary', '记住：临时访客走东门。\n有效期：周五。'),
             ('decision', '决定：每次按固定纸质清单填表。\n\n仅用于本次。'),
             ('decision', '1. 决定：按固定标准登记座位。\n2. 仅用于本次演练。'),
             ('decision', '决定：旧图书封套全部保留。\n> 上述决定本周有效。'),
             ('decision', '决定：按日期核对访客门票。\n    仅用于本次。'),
             ('decision', '决定：障碍物统一归到侧门。\n这条规则仅用于本次吗？'),
             ('decision', '决定：使用入口登记板。\n这项安排本周已登记。'),
             ('rule', '这一次先发便签。以后都用固定目录保留原件。'),
             ('temporary', '以后都用青色小卡片。此安排仅用于本次。'))
    store.ingest([{**base, 'turn_id': str(i), 'ordinal': i, 'content': body}
                  for i, (_, body) in enumerate(cases)])
    original = database.read_bytes()
    scope = dict(since=date(2026, 4, 9), until=date(2026, 4, 9), as_of=date(2026, 11, 1))
    report = distill_sessions(database, 'archive', limit=100, **scope)
    assert not report['omitted_for_limit']
    found = {int(item['source']['turn_id']): item for item in report['candidates']}
    expected = {i: kind for i, (kind, _) in enumerate(cases) if kind not in ('omit', 'temporary')}
    assert {i: item['kind'] for i, item in found.items()} == expected
    assert report['temporary_declarations'] == sum(kind == 'temporary' for kind, _ in cases)
    for i, item in found.items():
        text, source = cases[i][1], item['source']
        assert text[source['content_start']:source['content_end']] == item['quote']
        assert item['status'] == 'needs_review' and item['review_due'] == (item['kind'] in ('decision', 'workflow'))

    text = ARCHIVE_LANGUAGE_CASES[10][1]
    snippet = '换成小馆的入场券'
    start = text.index(snippet)
    proposals = [{'kind': 'decision', 'quote': snippet, 'source': {
        'namespace': 'archive', 'session_id': 'language', 'turn_id': '10', 'revision': 1,
        'content_start': start, 'content_end': start + len(snippet)}}]
    verified = distill_sessions(database, 'archive', **scope, proposals=proposals)
    assert verified['candidates'][0]['temporal_scope'] == 'temporary'
    span = '用青色小卡片'
    begin = cases[-1][1].index(span)
    follow_up = {'kind':'rule','quote':span,'source':{
        'namespace':'archive','session_id':'language','turn_id':str(len(cases)-1),'revision':1,
        'content_start':begin,'content_end':begin+len(span)}}
    checked = distill_sessions(database, 'archive', **scope, proposals=[follow_up])
    assert checked['candidates'][0]['temporal_scope'] == 'temporary'
    assert database.read_bytes() == original


def smoke_archive_dates(root):
    from datetime import date
    from session_distillation import distill_sessions
    from session_jsonl import iter_agent_turns

    database = root / 'dated.sqlite'
    store = SessionMemory(database)
    before_midnight = '决定：提前一分钟登记甲班交接。'
    midnight = '决定：每周固定登记乙班交接。'
    temporary = '决定：仅本轮使用手写交接单。'
    dated_note = '我通常使用固定纸质核对清单。'
    cases = [('before', '2026-04-09T15:59:59.999999Z', before_midnight),
             ('exact', '2026-04-09T16:00:00Z', midnight),
             ('later-first', '2026-04-09T16:00:00.000002Z', '决定：采用重复核对表。'),
             ('later-second', '2026-04-09T16:00:00.000001Z', '决定：采用重复核对表。'),
             ('dated', '2026-04-09', dated_note),
             ('bad-day', '2026-02-30', '决定：不应接受无效日期。'),
             ('bad-time', '2026-02-30T12:00:00+08:00', '决定：不应接受无效日期。'),
             ('naive', '2026-04-09T16:23:00', '决定：不应猜测时区。'),
             ('unknown', '', '决定：不应补写观察时间。'),
             ('temporary', '2026-04-09T16:03:00Z', temporary),
             ('durable', '2026-04-09T16:05:00Z', '决定：以后每次临时发布都要双签。')]
    base = {'namespace': 'archive', 'session_id': 'history', 'speaker': 'user'}
    store.ingest([{**base, 'turn_id': name, 'ordinal': index, 'observed_at': observed, 'content': text}
                  for index, (name, observed, text) in enumerate(cases)])
    looks = dict(utc_offset='+08:00', as_of=date(2026, 11, 1))
    original = database.read_bytes()
    previous = distill_sessions(database, 'archive', since=date(2026, 4, 9), until=date(2026, 4, 9), **looks)
    assert [row['quote'] for row in previous['candidates']] == [before_midnight, dated_note]
    assert previous['candidates'][1]['observed_at'] == '2026-04-09'
    current = distill_sessions(database, 'archive', since=date(2026, 4, 10), until=date(2026, 4, 10), **looks)
    assert current['temporary_declarations'] == 1 and current['unusable_observed_at'] == 4
    assert [row['source']['turn_id'] for row in current['candidates']] == ['durable', 'later-first', 'exact']
    clipped = '使用手写交接单。'
    proposals = [{'kind': 'decision', 'quote': snippet, 'source': {
        'namespace': 'archive', 'session_id': 'history', 'turn_id': name, 'revision': 1,
        'content_start': body.index(snippet), 'content_end': body.index(snippet) + len(snippet)}}
        for name, body, snippet in (('temporary', temporary, clipped), ('bad-day', cases[5][2], cases[5][2]))]
    review = distill_sessions(database, 'archive', since=date(2026, 2, 1), until=date(2026, 4, 10),
                              proposals=proposals, **looks)
    assert review['candidates'][0]['temporal_scope'] == 'temporary'
    assert review['rejected'] == {'unusable_observed_at': 1} and database.read_bytes() == original

    transcript = root / 'archive-dates.jsonl'
    transcript.write_text('\n'.join(json.dumps({'type': 'user', 'sessionId': 'history', 'uuid': name,
        'timestamp': observed, 'message': {'content': text}}) for name, observed, text in (cases[0], cases[4], cases[7])),
        encoding='utf-8')
    rows = list(iter_agent_turns(transcript, 'claude', 'archive'))
    assert [row['observed_at'] for row in rows] == ['2026-04-09T15:59:59.999999+00:00', '2026-04-09', cases[7][1]]


def smoke_archive_pagination(root):
    database = root / 'archive-pages.sqlite'
    store = SessionMemory(database)
    row = {'namespace': 'archive', 'session_id': 'many', 'speaker': 'user', 'observed_at': '2026-04-09'}
    rows = [{**row, 'turn_id': str(i), 'ordinal': i, 'content': f'决定：核对合成台账第 {i} 项。'}
            for i in range(205)]
    copy = {**rows[100], 'ordinal': 500, 'turn_id': 'copy-newer'}
    store.ingest([*rows, copy, {**rows[0], 'session_id': 'outside', 'content': '决定：不可纳入其他会话。'}])
    original = database.read_bytes()
    ctl = Path(__file__).with_name('memoryctl.py')
    command = [sys.executable, '-B', str(ctl), 'session-distill', str(database), '--namespace', 'archive',
               '--session-id', 'many', '--since', '2026-04-09', '--until', '2026-04-09',
               '--as-of', '2026-11-01', '--limit', '100']

    def page(offset, *options):
        completed = subprocess.run([*command, '--offset', str(offset), *options], capture_output=True, encoding='utf-8',
                                   check=offset >= 0, timeout=12)
        return json.loads(completed.stdout)

    reports = [page(0)]
    for _ in range(2):
        assert reports[-1]['next_offset'] is not None
        reports.append(page(reports[-1]['next_offset']))
    assert reports[-1]['next_offset'] is None
    assert [r['offset'] for r in reports] == [0, 100, 200]
    assert [len(r['candidates']) for r in reports] == [100, 100, 5]
    assert [r['omitted_for_limit'] for r in reports] == [105, 5, 0]
    assert all(r['candidate_counts'] == {'decision': 205} and r['duplicates'] == 1 for r in reports)
    recovered = [item for r in reports for item in r['candidates']]
    assert [item['source']['turn_id'] for item in recovered] == [
        'copy-newer', *(str(i) for i in range(204, -1, -1) if i != 100)]
    counts = page(100, '--counts-only')
    assert counts == {**reports[1], 'candidates': []}
    assert page(205)['next_offset'] is None and not page(205)['candidates']
    assert page(-1)['status'] == 'error'

    proposals = root / 'archive-page-proposals.json'
    proposals.write_text(json.dumps([{key: item[key] for key in ('kind', 'source', 'quote')}
        for item in [recovered[0], recovered[0], *recovered[-2:]]]), encoding='utf-8')
    result = page(1, '--limit', '1', '--proposal-file', str(proposals))
    assert result['rejected'] == {'duplicate_proposal': 1} and result['candidate_counts'] == {'decision': 3}
    assert result['next_offset'] == 2 and result['candidates'] == recovered[-2:-1]
    assert database.read_bytes() == original


def smoke_cross_source_budget(root):
    from session_memory import header

    store = SessionMemory(root / 'federated-budget.sqlite')
    namespaces = ('project/codex', 'project/claude', 'project/hermes')
    observed = '2026-11-20T08:00:00Z'

    def message(i, content, **changes):
        return {'namespace': namespaces[i % 3], 'session_id': f's{i:03}', 'turn_id': '1',
                'ordinal': 1, 'observed_at': observed, 'speaker': 'user', 'content': content, **changes}

    older = 'BOXCHANGE 橡木入库采用单人签字。'
    newer = 'BOXCHANGE 更正，橡木入库改两人复核。一次性授权和审计日志仍按规定执行。'
    copies = [message(i, older) for i in range(120)]
    correction = message(120, newer, observed_at='2026-11-25T08:00:00Z')
    store.ingest([*copies, correction])
    found = store.context(namespaces, 'BOXCHANGE', budget_chars=270)
    assert found['context'].count(older) == found['context'].count(newer) == 1
    assert found['deduplicated_count'] == 119 and not found['candidate_scan_capped']
    for ref in found['references']:
        rows = store.turns(ref['namespace'], ref['session_id'])
        assert len(rows) == 1 and rows[0]['content'] in found['context'] and rows[0]['revision'] == ref['revision']

    store.ingest([message(i + 1000, 'ALLCOPIES repeated.') for i in range(520)])
    capped = store.context(namespaces, 'ALLCOPIES')
    assert capped['candidate_scan_capped'] and len(capped['candidate_ids']) == 500
    assert capped['deduplicated_count'] == 499 and len(capped['references']) == 1

    exact = 'KEEPDISTINCT example.'
    variants = [message(i + 2000, exact, **changes) for i, changes in enumerate((
        {}, {'speaker': 'assistant'}, {'observed_at': '2026-11-21T08:00:00Z'},
        {'observed_at': '2026-11-20'}, {'observed_at': '2026-11-20'},
        {'observed_at': ''}, {'observed_at': ''}))]
    store.ingest(variants)
    distinct = store.context(namespaces, 'KEEPDISTINCT')
    assert len(distinct['references']) == len(variants) and distinct['deduplicated_count'] == 0

    seeds = [message(i, 'NEIGHBORKEY shared.') for i in range(3100, 3102)]
    store.ingest(seeds + [{**row, 'content': f'Follow-up from {row["session_id"]}.', 'ordinal': 2, 'turn_id': '2'}
                         for row in seeds])
    for strategy in ('window', 'session'):
        packet = store.context(namespaces, 'NEIGHBORKEY', strategy=strategy)
        assert packet['context'].count('NEIGHBORKEY') == 1
        assert all(f'Follow-up from {row["session_id"]}.' in packet['context'] for row in seeds)

    large_header = 'long/' + 'x' * 140
    regular = namespaces[1]
    identical = 'HEADROOMKEY shared.'
    store.ingest([message(3200, identical, namespace=large_header), message(3201, identical, namespace=regular)])
    ordered = store.rank(large_header, 'HEADROOMKEY') + store.rank(regular, 'HEADROOMKEY')
    fits = store.context([large_header, regular], 'HEADROOMKEY', budget_chars=100, ranked=ordered)
    assert fits['deduplicated_count'] == 0 and [ref['namespace'] for ref in fits['references']] == [regular]

    excerpt_query = 'ANCHORWORD'
    source = namespaces[0]
    body = '📚 ' + '材料前缀' * 10 + excerpt_query + '证据内容' * 16
    store.ingest([message(3300, excerpt_query + ' concise route.'), message(3303, body)])
    all_hits = sorted(store.rank(source, excerpt_query), key=lambda row: row['session_id'])
    first, second = all_hits
    budget = len(header(first)) + len(first['content']) + 1 + len(header(second)) + 65
    assert len(header(second)) + len(body) + 1 <= budget
    full = store.context(source, excerpt_query, budget_chars=budget, ranked=all_hits)
    assert len(full['references']) == 1
    trimmed = store.context(source, excerpt_query, budget_chars=budget, ranked=all_hits, excerpts=True)
    assert len(trimmed['references']) == 2 and len(trimmed['context']) <= budget
    ref = trimmed['references'][-1]
    assert ref['excerpt'] and excerpt_query in body[ref['content_start']:ref['content_end']]
    assert body[ref['content_start']:ref['content_end']] in trimmed['context']


def smoke_window_neighbors(root):
    store = SessionMemory(root / 'window-neighbors.sqlite')
    base = {'namespace': 'project', 'session_id': 'a', 'observed_at': '2026-12-01', 'speaker': 'user'}
    hidden = 'SyntheticGap99'
    items = (
        (0, 'start', 'FIRSTHIT anchor.'),
        (1, 'gap', f'Password: {hidden}'),
        (4, 'aardvark', 'Prior sibling in same ordinal.'),
        (4, 'middle', 'WINDOWHIT primary anchor.'),
        (4, 'removed', ''),
        (4, 'zebra', 'Next sibling in same ordinal.'),
        (6, 'follow', 'WINDOWHIT second anchor.'),
        (7, 'last', 'LASTHIT endpoint.'),
    )
    turns = [{**base, 'ordinal': ordinal, 'turn_id': key, 'content': body,
              'speaker': ARCHIVE_SOURCE_CHANGED if key == 'removed' else 'user'}
             for ordinal, key, body in items]
    store.ingest([*turns, {**turns[2], 'session_id': 'outside', 'content': 'OUTSIDE SESSION'},
                  {**turns[2], 'namespace': 'other', 'content': 'OUTSIDE NAMESPACE'}])
    cases = {'FIRSTHIT': ['start', 'aardvark'], 'LASTHIT': ['last', 'follow'],
             'sparse no matches': []}
    for query, expected in cases.items():
        result = store.context(('project', 'other'), query, strategy='window')
        assert [ref['turn_id'] for ref in result['references']] == expected, result
        assert all(ref['namespace'] == 'project' and ref['session_id'] == 'a' for ref in result['references'])
    ranks = store.rank('project', 'WINDOWHIT')
    assert [row['turn_id'] for row in ranks] == ['middle', 'follow']
    packet = store.context('project', 'WINDOWHIT', strategy='window', ranked=ranks)
    assert packet['expanded_ids'] == ['middle', 'follow', 'aardvark', 'zebra', 'last']
    small = store.context('project', 'WINDOWHIT', strategy='window', ranked=ranks, budget_chars=2000)
    assert small['expanded_ids'] == ['middle', 'aardvark', 'zebra', 'follow', 'last']
    assert hidden not in packet['context'] and 'OUTSIDE' not in packet['context']

    needed = {**base, 'namespace': 'packing'}
    store.ingest([
        {**needed, 'ordinal': 1, 'turn_id': 'direct', 'content': 'PACKINGFIXTURE useful initial evidence.'},
        {**needed, 'ordinal': 2, 'turn_id': 'neighbor', 'content': '无关上下文。' * 850},
        {**needed, 'session_id': 'b', 'ordinal': 1, 'turn_id': 'later',
         'content': 'PACKINGFIXTURE revised evidence. ' * 35},
    ])
    hits = sorted(store.rank('packing', 'PACKINGFIXTURE'), key=lambda row: row['session_id'])
    for budget in (6000, 12000):
        result = store.context('packing', 'PACKINGFIXTURE', strategy='window', ranked=hits, budget_chars=budget)
        assert result['expanded_ids'] == ['direct', 'later', 'neighbor']
        assert [ref['turn_id'] for ref in result['references'][:2]] == ['direct', 'later']
        assert result['returned_chars'] <= budget
    result = store.context('packing', 'PACKINGFIXTURE', strategy='window', ranked=hits, budget_chars=6000)
    assert result['budget_omitted_ids'] == ['neighbor']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    asyncio.run(smoke(parser.parse_args().engine.resolve()))
