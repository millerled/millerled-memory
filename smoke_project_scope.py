"""Verify project-bound stdio launch and rejection of unrelated projects."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from memory_mcp import add_engine_path, create_server
from memoryctl import launch_config
from memory_snapshot import FILE_LIMIT, snapshot_bytes
from session_memory import SessionMemory
from smoke_test import call


async def smoke_snapshot(root, hub, engine, config, vault):
    project = '项目甲'
    notes = {
        'approved': '橡木入库采用双签。',
        'unapproved': '未批准的入库草案。',
        'unlisted': '未选择的内部审批。',
        'stale': '撤销的旧交接办法。',
        'future': '下一周期的授权审批。',
        'bad-window': '错误的期限字段。',
        'blank': '原陈述将被清空。',
        'credential': '备用钥匙柜的密码改成SyntheticOnly_Remote27。',
    }
    for name, text in notes.items():
        (vault / 'alpha' / f'{name}.md').write_text(text + f' RAW_{name.upper()}_CANARY', encoding='utf-8')
    hub.scan()

    def extract(batch):
        source = Path(batch['source']['path']).stem
        unit = batch['units'][0]
        return {'entities': [], 'records': [{'kind': 'decision', 'title': source, 'statement': notes[source],
                                             'claim_type': 'reported', 'entities': [],
                                             'evidence': [{'unit_id': unit['id'], 'quote': unit['content'].strip()}]}]}
    analysis = hub.analyze(20, extract)
    assert analysis['completed_batches'] == len(notes) and not analysis['errors'], analysis
    with hub.read_connect() as db:
        ids = {Path(row['path']).stem: row['id'] for row in db.execute(
            "SELECT r.id,s.path FROM records r JOIN sources s ON s.id=r.source_id WHERE r.kind='decision'")}
        beta = db.execute('SELECT id FROM records WHERE project=?', ('项目乙',)).fetchone()['id']
    for name, ident in ids.items():
        if name != 'unapproved':
            hub.confirm(ident, 'synthetic explicit confirmation')
    hub.confirm(beta, 'synthetic other-project confirmation')
    with hub.connect() as db:
        for name, field, value in (
            ('future', 'valid_from', (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()),
            ('bad-window', 'valid_to', 0), ('blank', 'statement', '   '),
            ('credential', 'statement', 'SyntheticOnly_Remote27'),
        ):
            rid = ids[name]
            payload = json.loads(db.execute('SELECT payload FROM records WHERE id=?', (rid,)).fetchone()[0])
            payload[field] = value
            db.execute('UPDATE records SET payload=? WHERE id=?', (json.dumps(payload), rid))
        db.execute('UPDATE records SET title=? WHERE id=?', ('备用密码：', ids['credential']))
    (vault / 'alpha' / 'stale.md').write_text('原始证据已修改。', encoding='utf-8')

    output = root / 'network-copy' / 'project.json'
    output.parent.mkdir()
    command = [sys.executable, str(Path(__file__).with_name('memoryctl.py')), '--engine', str(engine),
               '--config', str(config), 'snapshot-export', str(output), '--project', project]
    for value in (ids['approved'], beta, ids['unapproved'], ids['stale'], ids['future'], ids['bad-window'],
                  ids['blank'], ids['credential']):
        command.extend(('--record-id', value))
    before = hub.database.read_bytes()
    result = subprocess.run(command, check=True, capture_output=True, encoding='utf-8', timeout=15)
    summary = json.loads(result.stdout)
    assert summary['records'] == 1 and summary['omitted'] == {
        beta: 'unavailable_in_project', ids['unapproved']: 'unavailable_in_project',
        ids['stale']: 'unverified_source', ids['future']: 'outside_validity_period',
        ids['bad-window']: 'invalid_validity_period', ids['blank']: 'invalid_record_fields',
        ids['credential']: 'credential_in_record'}
    blob = output.read_text(encoding='utf-8')
    snapshot = json.loads(blob)
    assert hub.database.read_bytes() == before
    assert [row['id'] for row in snapshot['records']] == [ids['approved']]
    assert all(value not in blob for value in (str(vault), beta, 'CANARY', '隔离测试交接', ids['unlisted'],
                                               'SyntheticOnly_Remote27'))

    def export(destination, *selection, scope=project, ok=True):
        prefix = command[:command.index(str(output))]
        result = subprocess.run([*prefix, str(destination), '--project', scope, *selection],
                                capture_output=True, encoding='utf-8', timeout=15)
        assert result.returncode == (0 if ok else 1), result.stderr
        return json.loads(result.stdout)

    name = '入库复核流程'
    workflow = hub.learn_workflow(name, project, [ids['approved']], '先双签，再入库。', 'synthetic confirmed')['id']
    selected = output.with_name('reviewed.json')
    assert export(selected, '--record-id', ids['approved'], '--record-id', workflow)['records'] == 2
    changed = hub.learn_workflow(name, project, [ids['approved']], '先登记 PRIVATE_WORKFLOW_CANARY。',
                                 'synthetic confirmed, local only')['id']
    assert workflow == changed
    unreviewed = output.with_name('id-only.json')
    assert export(unreviewed, '--record-id', workflow)['records'] == 1
    assert 'PRIVATE_WORKFLOW_CANARY' in unreviewed.read_text(encoding='utf-8')

    reviewed = json.loads(selected.read_bytes())
    now = datetime.now(timezone.utc)
    reviewed.update(exported_at=(now - timedelta(days=2)).isoformat(),
                    expires_at=(now - timedelta(days=1)).isoformat())
    selected.write_bytes(snapshot_bytes(reviewed))
    refreshed = output.with_name('refreshed.json')
    result = export(refreshed, '--approved-snapshot', str(selected))
    assert result['records'] == 1 and result['omitted'] == {workflow: 'changed_since_approval'}
    assert 'PRIVATE_WORKFLOW_CANARY' not in refreshed.read_text(encoding='utf-8')
    wrong = output.with_name('wrong.json')
    assert export(wrong, '--approved-snapshot', str(selected), scope='项目乙', ok=False)['status'] == 'error'
    assert not wrong.exists()

    server = ['-I', '-B', str(Path(__file__).with_name('memory_snapshot.py'))]
    from memory_entry_ledger import classify, key_of

    profile_text = '称呼：合成杏树读者'
    storage = hub.home / 'memories'
    storage.mkdir()
    (storage / 'USER.md').write_text(profile_text, encoding='utf-8')
    (storage / '.entry_ledger.jsonl').write_text(json.dumps({
        'key': key_of(profile_text), 'source': 'user', 'op': 'added', 'at': datetime.now().date().isoformat(),
        'kind': classify(profile_text),
    }) + '\n', encoding='utf-8')
    manifest = root / 'remote-profile.json'
    manifest.write_text(json.dumps([{'source': 'USER', 'sha256': sha256(profile_text.encode()).hexdigest(),
                                     'removals': 0}]), encoding='utf-8')
    reviewed_for_reader = output.with_name('reviewed-for-reader.json')
    result = export(reviewed_for_reader, '--approved-snapshot', str(refreshed), '--profile-reader', 'muse',
                    '--profile-manifest', str(manifest))
    assert result['records'] == result['profile_entries'] == 1
    with_profile = [*server, str(output.with_name('served-for-reader.json')), '--project', project,
                    '--reader', 'muse', '--with-profile', '--clock-state', str(output.with_name('reader-clock.json'))]
    published = subprocess.run([sys.executable, '-S', *with_profile, '--install'], input=reviewed_for_reader.read_bytes(),
                               capture_output=True, timeout=15)
    assert published.returncode == 0, published.stderr
    grant = output.with_name('muse-grant.json')
    grant.write_text(json.dumps({'project': project, 'reader': 'muse', 'generation': uuid4().hex}), encoding='utf-8')
    connect = StdioServerParameters(command=sys.executable, args=[*with_profile, '--reader-grant', str(grant)])
    async with stdio_client(connect) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            assert (await call(client, 'profile'))['entries'] == [{'text': profile_text, 'valid_to': None}]
            assert (await call(client, 'recall', text='双签'))['records'] == snapshot['records']
            assert str(manifest) not in str(await call(client, 'profile'))
            assert not (await call(client, 'recall', text=profile_text))['records']

    publish_destination = output.with_name('served.json')
    args = [*server, str(publish_destination), '--project', f' {project} ']

    def install(data, *, target=publish_destination, expect=None):
        result = subprocess.run([sys.executable, '-S', *server, str(target), '--project', project, '--install'],
                                input=data, capture_output=True, timeout=15)
        value = json.loads(result.stdout)
        if expect:
            assert value['status'] == expect, value
            assert result.returncode == (1 if expect == 'error' else 0), result.stderr
        return value

    async with stdio_client(StdioServerParameters(command=sys.executable, args=args, cwd=output.parent)) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            assert {tool.name for tool in (await client.list_tools()).tools} == {'health', 'recall'}
            assert (await call(client, 'health'))['snapshot_status'] == 'unavailable'
            missing = await client.call_tool('recall', {})
            assert missing.is_error and 'Project snapshot is unavailable' in str(missing.content)
            assert str(publish_destination) not in str(missing.content)
            assert install(blob.encode(), expect='installed')['records'] == 1
            health = await call(client, 'health')
            assert health['snapshot_status'] == 'ok' and health['records'] == 1
            found = await call(client, 'recall', text='双签')
            assert found['records'][0]['statement'] == notes['approved']
            assert found['lookup_status'] == 'matched' and not found['related_topics']
            assert (await call(client, 'recall', text='双签？'))['records'] == found['records']
            topic = await call(client, 'recall', text='橡木入库什么时候更换门锁？')
            assert topic['lookup_status'] == 'related_only' and not topic['records']
            assert topic['related_topics'] == [{'id': ids['approved'], 'title': 'approved'}]
            by_id = await call(client, 'recall', text=topic['related_topics'][0]['id'])
            assert by_id['records'] == found['records']
            assert not (await call(client, 'recall', text='RAW_APPROVED_CANARY'))['records']
            assert (await client.call_tool('recall', {'project': '项目乙'})).is_error
            old_bytes = publish_destination.read_bytes()
            install(snapshot_bytes({**snapshot, 'project': '项目乙'}), expect='error')
            now = datetime.now(timezone.utc)
            install(snapshot_bytes({**snapshot, 'exported_at': (now + timedelta(hours=1)).isoformat(),
                                     'expires_at': (now + timedelta(hours=2)).isoformat()}), expect='error')
            install(b'{', expect='error')
            install(b' ' * (FILE_LIMIT + 1), expect='error')
            assert publish_destination.read_bytes() == old_bytes
            assert install(blob.encode(), expect='unchanged')['records'] == 1
            secret = {**snapshot['records'][0], 'id': ids['credential'], 'title': '备用密码：',
                      'statement': 'SyntheticOnly_Remote27'}
            legacy = snapshot_bytes({**snapshot, 'records': [*snapshot['records'], secret]})
            install(legacy, target=output.with_name('sensitive-publish.json'), expect='error')
            assert not (output.with_name('sensitive-publish.json')).exists()
            publish_destination.write_bytes(legacy)
            assert (await call(client, 'health'))['records'] == 1
            assert not (await call(client, 'recall', text=secret['id']))['records']
            assert (await call(client, 'recall'))['records'] == found['records']
            assert publish_destination.read_bytes() == legacy
            publish_destination.write_bytes(old_bytes)

            # Produce a later, empty publication after the confirmed source changes.
            (vault / 'alpha' / 'approved.md').write_text('已撤回该审批原文。', encoding='utf-8')
            new_output = output.with_name('withdrawn.json')
            assert export(new_output, '--approved-snapshot', str(selected))['records'] == 0
            newer = new_output.read_bytes()
            assert install(newer, expect='installed')['records'] == 0
            assert (await call(client, 'health'))['records'] == 0
            assert not (await call(client, 'recall', text='双签'))['records']
            empty_output = output.with_name('refreshed-empty.json')
            (vault / 'alpha' / 'approved.md').write_text(notes['approved'] + ' RAW_APPROVED_CANARY', encoding='utf-8')
            assert export(empty_output, '--approved-snapshot', str(new_output))['records'] == 0
            same_timestamp_different = {**json.loads(newer), 'records': snapshot['records']}
            install(snapshot_bytes(same_timestamp_different), expect='error')
            install(blob.encode(), expect='error')
            assert publish_destination.read_bytes() == newer

            concurrent = output.with_name('parallel.json')
            with ThreadPoolExecutor(2) as pool:
                cases = [pool.submit(install, data, target=concurrent) for data in (blob.encode(), newer)]
                assert cases[1].result()['status'] == 'installed'
                assert cases[0].result()['status'] in ('installed', 'error')
            assert concurrent.read_bytes() == newer

            publish_destination.write_text(json.dumps({**snapshot, 'project': '项目乙'}), encoding='utf-8')
            assert (await call(client, 'health'))['snapshot_status'] == 'invalid'
            assert (await client.call_tool('recall', {})).is_error
            now = datetime.now(timezone.utc)
            expired = snapshot_bytes({**snapshot, 'exported_at': (now - timedelta(hours=2)).isoformat(),
                                      'expires_at': (now - timedelta(hours=1)).isoformat()})
            install(expired, target=output.with_name('no-expired-install.json'), expect='error')
            publish_destination.write_bytes(expired)
            assert (await call(client, 'health'))['snapshot_status'] == 'expired'
            assert (await client.call_tool('recall', {})).is_error


async def smoke_snapshot_clock(root, module, baseline=None):
    """Exercise clock steps on one retained stdio reader with a synthetic clock."""
    project = '合成时钟项目'
    start = datetime(2030, 1, 1, tzinfo=timezone.utc)
    destination, clock = root / 'clock-snapshot.json', root / 'clock-fixture.json'

    def tick(wall_seconds, elapsed):
        clock.write_text(json.dumps([(start + timedelta(seconds=wall_seconds)).isoformat(), elapsed]),
                         encoding='utf-8')

    def payload(exported, expires, rows):
        return snapshot_bytes({'version': 1, 'project': project,
            'exported_at': (start + timedelta(seconds=exported)).isoformat(),
            'expires_at': (start + timedelta(seconds=expires)).isoformat(), 'records': rows})

    def publish(exported, expires, rows):
        destination.write_bytes(payload(exported, expires, rows))

    initial = {'id': 'one', 'title': '临时合成通行决定', 'kind': 'decision', 'statement': '前期试用纸牌。',
               'status': 'confirmed', 'observed_at': None, 'occurred_at': None,
               'valid_to': (start + timedelta(seconds=10)).isoformat()}
    stable = {**initial, 'id': 'two', 'title': '持续合成通行决定', 'statement': '随身带检查表。', 'valid_to': None}
    code = """from contextlib import ExitStack
from datetime import datetime
import json, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import memory_snapshot as snapshot
clock = Path(sys.argv[2])
target, project = Path(sys.argv[3]), sys.argv[4]
options = {'clock_state': Path(sys.argv[5])} if len(sys.argv) >= 6 else {}
action = sys.argv[6] if len(sys.argv) >= 7 else 'read'
def read_clock():
    return json.loads(clock.read_bytes())
class WallTime(datetime):
    @classmethod
    def now(cls, zone=None):
        return datetime.fromisoformat(read_clock()[0]).astimezone(zone)
with ExitStack() as stack:
    stack.enter_context(patch.object(snapshot, 'datetime', WallTime))
    if hasattr(snapshot, 'monotonic'):
        snapshot.monotonic = lambda: read_clock()[1]
    if action in ('install','install-crash'):
        if action == 'install-crash':
            import os
            sys.path.insert(0, str(Path(sys.argv[1])/'engine/scripts'))
            import memory_io
            write = memory_io.atomic_text
            def interrupt(path, content, **kwargs):
                if Path(path) == target:
                    os._exit(75)
                return write(path, content, **kwargs)
            stack.enter_context(patch.object(memory_io, 'atomic_text', side_effect=interrupt))
        try:
            result = snapshot.install_snapshot(target, sys.stdin.buffer.read(), project, **options)
        except (OSError, ValueError, RuntimeError):
            sys.exit(1)
        print(json.dumps(result))
    else:
        if action == 'fail-pin':
            sys.path.insert(0, str(Path(sys.argv[1])/'engine/scripts'))
            stack.enter_context(patch('memory_io.atomic_text', side_effect=OSError('simulated clock write failure')))
        snapshot.create_snapshot_server(target, project, **options).run(transport='stdio')
"""
    @asynccontextmanager
    async def read(target=destination, *, release=module, state=None, action='read', fixture=clock):
        command = ['-I','-B','-c',code,str(release),str(fixture),str(target),project]
        if state is not None:
            command.extend((str(state), action))
        launch = StdioServerParameters(command=sys.executable,args=command)
        async with stdio_client(launch) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                yield client

    tick(0, 0)
    publish(-60, 20, [initial, stable])
    async with read() as client:
        assert (await call(client, 'health'))['records'] == 2
        tick(10, 10)
        assert [row['id'] for row in (await call(client, 'recall'))['records']] == ['two']
        tick(4, 11)
        health, recalled = await asyncio.gather(call(client, 'health'), call(client, 'recall'))
        assert health['records'] == 1 and [row['id'] for row in recalled['records']] == ['two']
        tick(5, 20)
        assert (await call(client, 'health'))['snapshot_status'] == 'expired'
        tick(4, 21)
        assert (await client.call_tool('recall', {})).is_error
        publish(22, 90, [stable])
        tick(26, 22)
        assert (await call(client, 'health'))['snapshot_status'] == 'ok'
        assert [row['id'] for row in (await call(client, 'recall'))['records']] == ['two']
        tick(100, 25)
        assert (await call(client, 'health'))['snapshot_status'] == 'expired'
        tick(28, 26)
        assert (await client.call_tool('recall', {})).is_error

    target, state = root / 'persistent.json', root / 'project-clock.json'
    old = payload(-60, 20, [initial, stable])

    def install(data, *, expected=0, state_path=state, release=module, action='install'):
        command = [sys.executable,'-I','-B','-c',code,str(release),str(clock),str(target),project,
                   str(state_path),action]
        result = subprocess.run(command,input=data,capture_output=True,timeout=15)
        assert result.returncode == expected, result.stderr
        return json.loads(result.stdout) if not expected else None

    def floor():
        return datetime.fromisoformat(json.loads(state.read_bytes())['not_before'])

    tick(0, 0)
    install(b'{', expected=1)
    assert not state.exists() and not target.exists()
    assert install(old)['status'] == 'installed' and floor() == start
    original_state = state.read_bytes()
    async with read(target, state=state) as client:
        assert (await call(client,'health'))['records'] == 2
        assert state.read_bytes() == original_state
        tick(10,10)
        assert (await call(client,'health'))['records'] == 1
        assert floor() == start + timedelta(seconds=10)
    tick(4,12)
    async with read(target, release=baseline or module) as previous:
        assert (await call(previous,'health'))['records'] == 2
    async with read(target, state=state) as reconnected:
        assert [row['id'] for row in (await call(reconnected,'recall'))['records']] == ['two']
        tick(4,22)
        assert (await call(reconnected,'health'))['snapshot_status'] == 'expired'
    assert floor() == start + timedelta(seconds=20)
    tick(4,24)
    async with read(target, state=state) as reconnected:
        assert (await call(reconnected,'health'))['snapshot_status'] == 'expired'
        assert (await reconnected.call_tool('recall',{})).is_error
    async with read(target, release=baseline or module) as previous:
        assert (await call(previous,'health'))['snapshot_status'] == 'ok'
    install(old, expected=1)
    newer = payload(21,45,[stable])
    tick(22,25)
    assert install(newer)['status'] == 'installed' and target.read_bytes() == newer

    end_fixture = root / 'later-clock.json'
    end_fixture.write_text(json.dumps([(start+timedelta(seconds=60)).isoformat(),30]), encoding='utf-8')
    async with read(target,state=state,action='fail-pin',fixture=end_fixture) as unavailable:
        assert (await call(unavailable,'health'))['snapshot_status'] == 'unavailable'
        assert (await unavailable.call_tool('recall',{})).is_error
    assert floor() == start + timedelta(seconds=22)

    async with read(target,state=state,fixture=end_fixture) as forward:
        async with read(target,state=state) as earlier:
            persisted, _ = await asyncio.gather(call(forward,'health'),call(earlier,'health'))
            assert persisted['snapshot_status'] == 'expired'
            assert (await call(earlier,'health'))['snapshot_status'] == 'expired'
    assert floor() == start + timedelta(seconds=45)

    missing = state.with_name('missing-clock.json')
    async with read(target,state=missing) as unavailable:
        assert (await call(unavailable,'health'))['snapshot_status'] == 'unavailable'
        assert (await unavailable.call_tool('recall',{})).is_error
    install(newer, expected=1, state_path=missing)
    assert not missing.exists() and target.read_bytes() == newer
    for corrupt in ('{', '{"project":"其他项目","not_before":"2030-01-01T00:00:00+00:00"}',
                    json.dumps({'project':project,'not_before':'2030-01-01T00:00:00'})):
        state.write_text(corrupt, encoding='utf-8')
        async with read(target,state=state) as invalid:
            assert (await call(invalid,'health'))['snapshot_status'] == 'invalid'
            assert (await invalid.call_tool('recall',{})).is_error

    tick(5,40)
    revoked = payload(1,19,[])
    if baseline is not None:
        target, journal = root / 'legacy-revocation.json', root / 'legacy-clock.json'
        assert install(old,state_path=journal,release=baseline)['status'] == 'installed'
        assert install(revoked,state_path=journal,release=baseline)['status'] == 'installed'
        target.write_bytes(old)
        async with read(target,state=journal,release=baseline) as previous:
            assert (await call(previous,'health'))['records'] == 2

    target, journal = root / 'revocation.json', root / 'publication-clock.json'
    # Start with an existing clock file created by the previous release.
    assert install(old,state_path=journal,release=baseline or module)['status'] == 'installed'
    if baseline is not None:
        assert 'publication' not in json.loads(journal.read_bytes())
    async with read(target,state=journal) as migrated:
        assert (await call(migrated,'health'))['records'] == 2
    assert install(old,state_path=journal)['status'] == 'unchanged'
    assert 'publication' in json.loads(journal.read_bytes())
    install(revoked,state_path=journal,expected=75,action='install-crash')
    assert target.read_bytes() == old
    async with read(target,state=journal) as interrupted:
        assert (await call(interrupted,'health'))['snapshot_status'] == 'invalid'
        assert (await interrupted.call_tool('recall',{})).is_error
    install(old,state_path=journal,expected=1)
    install(payload(1,19,[stable]),state_path=journal,expected=1)
    assert install(revoked,state_path=journal)['status'] == 'installed'
    journal_before = journal.read_bytes()
    target.write_bytes(old)
    async with read(target,state=journal) as restored:
        assert (await call(restored,'health'))['snapshot_status'] == 'invalid'
        assert (await restored.call_tool('recall',{})).is_error
    target.unlink()
    install(old,state_path=journal,expected=1)
    assert not target.exists() and journal.read_bytes() == journal_before
    assert install(revoked,state_path=journal)['status'] == 'installed'
    # A different JSON object key order represents the same publication.
    reordered = json.dumps(json.loads(revoked),sort_keys=True,ensure_ascii=False).encode('utf-8')
    assert install(reordered,state_path=journal)['status'] == 'unchanged'
    async with read(target,state=journal) as repaired:
        assert (await call(repaired,'health'))['records'] == 0
        assert (await call(repaired,'recall'))['records'] == []


async def smoke_reader_grants(root):
    stage = Path(__file__).resolve().parent
    project = '授权合成项目'
    now = datetime.now(timezone.utc)
    snapshot = root / 'reader-snapshot.json'
    snapshot.write_bytes(snapshot_bytes({'version':1,'project':project,'exported_at':now.isoformat(),
        'expires_at':(now + timedelta(hours=1)).isoformat(),'records':[{
            'id':'one','kind':'decision','status':'confirmed','title':'合成决定','statement':'读端授权隔离。',
            'observed_at':None,'occurred_at':None,'valid_to':None}]}))
    grant_a, grant_b = root / 'reader-a.json', root / 'reader-b.json'

    def grant(path, reader, scope=project):
        content = json.dumps({'project':scope,'reader':reader,'generation':uuid4().hex},ensure_ascii=False)
        replacement = path.with_suffix('.tmp')
        replacement.write_text(content,encoding='utf-8')
        replacement.replace(path)
        return content

    @asynccontextmanager
    async def connect_reader(reader, path, *, during_read=False):
        common = [str(snapshot),'--project',project,'--reader',reader,'--reader-grant',str(path)]
        args = ['-I','-B',str(stage/'memory_snapshot.py'),*common]
        if during_read:
            code = """import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import memory_snapshot as m
path, project, grant = Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4])
original = m.snapshot_file_bytes
def load(path):
    result = original(path)
    grant.unlink()
    return result
m.snapshot_file_bytes = load
m.create_snapshot_server(path,project,reader='a',reader_grant=grant).run(transport='stdio')
"""
            args = ['-I','-B','-c',code,str(stage),str(snapshot),project,str(path)]
        async with stdio_client(StdioServerParameters(command=sys.executable,args=args)) as (incoming,outgoing):
            async with ClientSession(incoming,outgoing) as client:
                await client.initialize()
                yield client

    async def denied(client):
        assert await call(client,'health') == {'snapshot_status':'access_denied'}
        response = await client.call_tool('recall',{})
        assert response.is_error and 'not authorized' in str(response.content)
        assert project not in str(response.content) and str(grant_a) not in str(response.content)

    original = grant(grant_a,'a')
    grant(grant_b,'b')
    async with connect_reader('a',grant_a) as first, connect_reader('b',grant_b) as second:
        assert (await call(first,'recall'))['records'] == (await call(second,'recall'))['records']
        grant_a.unlink()
        await denied(first)
        assert (await call(second,'health'))['records'] == 1
        grant_a.write_text(original,encoding='utf-8')
        await denied(first)
        grant(grant_a,'a')
        async with connect_reader('a',grant_a) as renewed:
            assert (await call(renewed,'health'))['records'] == 1
            grant(grant_a,'a')
            await denied(renewed)
        await denied(first)
        assert (await call(second,'health'))['records'] == 1
    async with connect_reader('a',grant_b) as wrong:
        await denied(wrong)
    grant(grant_a,'a','其他项目')
    async with connect_reader('a',grant_a) as wrong:
        await denied(wrong)
    for broken in ('{','x'*5000):
        grant_a.write_text(broken,encoding='utf-8')
        async with connect_reader('a',grant_a) as invalid:
            await denied(invalid)
    grant_a.unlink()
    async with connect_reader('a',grant_a) as missing:
        grant(grant_a,'a')
        await denied(missing)
    async with connect_reader('a',grant_a,during_read=True) as interrupted:
        response = await interrupted.call_tool('recall',{})
        assert response.is_error and 'not authorized' in str(response.content)
        await denied(interrupted)


async def smoke(engine, baseline=None):
    add_engine_path(engine)
    from memory_hub import MemoryHub

    with TemporaryDirectory(prefix='memory-project-scope-') as directory:
        root = Path(directory)
        await smoke_reader_grants(root)
        await smoke_snapshot_clock(root, Path(__file__).resolve().parent, baseline)
        vault = root / 'vault'
        source_names = [('alpha', '项目甲', '苹果验收'), ('beta', '项目乙', '橘子验收')]
        for folder, _, statement in source_names:
            inbox = vault / folder
            inbox.mkdir(parents=True)
            (inbox / 'note.md').write_text(f'角色标记{folder}完成了{statement}。', encoding='utf-8')
        config = root / 'config.json'
        config.write_text(json.dumps({
            'vault': str(vault), 'hermes_home': str(root),
            'inputs': [{'kind': 'work', 'path': folder, 'project': project}
                       for folder, project, _ in source_names]
        }, ensure_ascii=False), encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        hub.scan()

        def extract(batch):
            quote = batch['units'][0]['content'].strip()
            person = quote.split('完成了', 1)[0]
            return {'entities': [{'key': 'p', 'name': person, 'type': 'person'}],
                    'records': [{'kind': 'event', 'title': quote, 'statement': quote,
                                 'claim_type': 'reported', 'entities': ['p'], 'occurred_at': None,
                                 'evidence': [{'unit_id': batch['units'][0]['id'], 'quote': quote}]}]}
        result = hub.analyze(2, extract)
        assert result['records'] == 2 and not result['errors']
        hub.handoff('项目甲', '甲的隔离测试交接')
        hub.handoff('项目乙', '乙的隔离测试交接')
        cmd = launch_config(engine, config, False, project_scope='项目甲')
        assert '--project-scope' in cmd['args']
        async with stdio_client(StdioServerParameters(**cmd)) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                tools = {tool.name for tool in (await client.list_tools()).tools}
                assert tools == {'health', 'recall', 'search_sources', 'person_graph'}
                assert (await call(client, 'health'))['project_scope'] == '项目甲'
                result = await call(client, 'recall')
                assert result['scope']['project'] == '项目甲' and result['handoff']['content'] == '甲的隔离测试交接'
                assert [row['project'] for row in result['categories']['event']] == ['项目甲']
                assert (await call(client, 'search_sources', text='苹果验收'))['references']
                assert not (await call(client, 'search_sources', text='橘子验收', search_mode='literal'))['references']
                assert (await call(client, 'person_graph', person='角色标记alpha'))['records']
                assert not (await call(client, 'person_graph', person='角色标记beta'))['records']
                for tool, params in (('recall', {}), ('search_sources', {'text': '橘子验收'}),
                                     ('person_graph', {'person': '角色标记beta'})):
                    rejected = await client.call_tool(tool, {**params, 'project': '项目乙'})
                    assert rejected.is_error
        await smoke_bound_sessions(root, engine, config)
        await smoke_snapshot(root, hub, engine, config, vault)
    print('PASS: scoped stdio, exact approved refresh, independent MCP, publication validation, '
          'scoped session bindings, live revocation, atomic replacement, replay ordering and expiry')


async def smoke_bound_sessions(root, engine, config):
    database = root / 'combined.sqlite'
    alternative = root / 'alternative.sqlite'
    alias = root / 'linked-session.sqlite'
    alpha = ['alpha/codex', 'alpha/claude']
    beta = 'beta/codex'
    rows = [{'namespace': namespace, 'session_id': 'shared', 'turn_id': 'same', 'ordinal': 1,
             'observed_at': '2026-01-12', 'speaker': 'user', 'content': f'交接 {marker}'}
            for namespace, marker in zip([*alpha, beta], ('CODEX_OK', 'CLAUDE_OK', 'OUTSIDE_CANARY'))]
    SessionMemory(database).ingest(rows)
    SessionMemory(alternative).ingest(rows)
    alias.hardlink_to(database)

    settings = json.loads(config.read_text(encoding='utf-8'))
    settings['archive_sessions'] = {'项目甲': {'database': str(database), 'namespaces': alpha},
                                    '项目乙': {'database': str(database), 'namespaces': [beta]}}
    config.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
    for target, namespaces in ((alternative, alpha), (database, [*alpha, beta])):
        try:
            create_server(engine, config, session_database=target,
                          session_namespace=namespaces, project_scope='项目甲')
        except ValueError as exc:
            assert 'not assigned' in str(exc)
        else:
            raise AssertionError('Project-bound startup accepted an unauthorized database or namespace')

    cmd = launch_config(engine, config, False, session_db=alias,
                        session_namespace=alpha, project_scope='项目甲')
    with closing(sqlite3.connect(database)) as publisher:
        assert publisher.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
        with publisher:
            publisher.execute("UPDATE turns SET content='交接 CODEX_WAL_OK' WHERE namespace=?", (alpha[0],))
        before = database.read_bytes()
        assert (root / 'combined.sqlite-wal').stat().st_size > 0
        async with stdio_client(StdioServerParameters(**cmd)) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                available = {tool.name for tool in (await client.list_tools()).tools}
                assert available == {'health', 'recall', 'search_sources', 'person_graph', 'session_recall'}
                health = await call(client, 'health')
                assert health['project_scope'] == '项目甲' and health['session_turns'] == 2
                packet = await call(client, 'session_recall', text='交接')
                assert {ref['namespace'] for ref in packet['references']} == set(alpha)
                assert 'CODEX_WAL_OK' in packet['context'] and 'CLAUDE_OK' in packet['context']
                assert 'OUTSIDE_CANARY' not in packet['context']
                assert (await client.call_tool('recall', {'project': '项目乙'})).is_error

                settings['archive_sessions']['项目甲']['namespaces'] = [alpha[0]]
                config.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
                assert (await client.call_tool('session_recall', {'text': '交接'})).is_error
                boundary = await call(client, 'health')
                assert boundary['index_readable'] and not boundary['session_readable'] and 'session_turns' not in boundary
                current = await call(client, 'recall', project='项目甲')
                assert current['scope']['project'] == '项目甲' and current['categories']['event']
        assert database.read_bytes() == before


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', required=True, type=Path)
    parser.add_argument('--baseline', type=Path, help='Unpacked v0.53 or v0.54 for clock and publication replay comparison')
    args = parser.parse_args()
    asyncio.run(smoke(args.engine.resolve(), args.baseline.resolve() if args.baseline else None))
