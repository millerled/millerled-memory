"""Exercise opt-in resident memory through the supported local client entry points."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from memory_mcp import add_engine_path


APPROVED = '称呼：合成橡木用户'
PRIVATE = '偏好：喜欢 PRIVATE_RESIDENT_CANARY'
OBSERVED = '编号：样例旧编号'
CREDENTIALS = ('测试服务 API key: fixture_generated_key_4207',
               '测试端点密码：\nfixture-generated-4207!')


async def smoke_remote_profile(root, cli, manifest, second_selection, ledger, aged):
    project = 'Synthetic'
    aged_selection, first_seen = aged
    module = Path(__file__).with_name('memory_snapshot.py')

    def settings(reader):
        return [str(module), str(root / f'{reader}.snapshot.json'), '--project', project,
                '--clock-state', str(root / f'{reader}.clock.json'), '--with-profile', '--reader', reader]

    def install(reader, packet, *, args=None):
        return subprocess.run([sys.executable, *(settings(reader) if args is None else args), '--install'],
                              input=packet, capture_output=True, timeout=20)

    def export(name, reader, selection, *args):
        path = root / f'{name}.json'
        receipt = json.loads(cli('snapshot-export', path, '--project', project, '--profile-reader', reader,
                                 '--profile-manifest', selection, *args).stdout)
        raw = path.read_bytes()
        assert receipt['reader'] == reader and receipt['profile_entries'] == len(json.loads(raw)['profile'])
        return path, raw

    second = root / 'second-manifest.json'
    second.write_text(json.dumps([second_selection]), encoding='utf-8')
    first, first_raw = export('first-export', 'first', manifest)
    _, second_raw = export('second-export', 'second', second)
    first_packet = json.loads(first_raw)
    assert {e['text'] for e in first_packet['profile']} == {APPROVED, OBSERVED}
    assert first_packet['profile'][0]['valid_to'] is None
    assert datetime.fromisoformat(first_packet['profile'][1]['valid_to']).astimezone().date() == first_seen + timedelta(days=181)
    assert all(token not in first_raw for token in (b'sha256', b'removals', b'USER.md', b'PRIVATE_', b'4207'))
    assert install('second', first_raw).returncode == 1
    assert install('first', first_raw, args=settings('first')[:-3]).returncode == 1
    assert install('first', first_raw).returncode == 0
    assert install('second', second_raw).returncode == 0
    shared = {key: value for key, value in first_packet.items() if key not in ('profile', 'reader')}
    assert install('first', json.dumps({**shared, 'version': 1}).encode()).returncode == 1
    assert cli('snapshot-export', root / 'wrong.json', '--project', project, '--profile-reader', 'second',
               '--profile-manifest', second, '--approved-snapshot', first, check=False).returncode == 1
    assert cli('snapshot-export', root / 'no-manifest.json', '--project', project,
               '--approved-snapshot', first, check=False).returncode == 1

    async def connect(stack, reader, args=None):
        grant = root / f'{reader}.grant.json'
        grant.write_text(json.dumps({'project': project, 'reader': reader, 'generation': 'a' * 32}), encoding='utf-8')
        streams = await stack.enter_async_context(stdio_client(StdioServerParameters(
            command=sys.executable, args=[*(settings(reader) if args is None else args), '--reader-grant', str(grant)])))
        client = await stack.enter_async_context(ClientSession(*streams))
        await client.initialize()
        return client, grant

    async def entries(client):
        reply = await client.call_tool('profile', {})
        assert not reply.is_error, reply
        return [entry['text'] for entry in reply.structured_content['entries']]

    async with AsyncExitStack() as stack:
        a, grant = await connect(stack, 'first')
        b, _ = await connect(stack, 'second')
        assert {tool.name for tool in (await a.list_tools()).tools} == {'health', 'recall', 'profile'}
        assert await entries(a) == [APPROVED, OBSERVED]
        assert await entries(b) == [PRIVATE]
        assert (await a.call_tool('recall', {})).structured_content['records'] == []
        assert (await a.call_tool('recall', {'project': 'other'})).is_error

        # Connections have fixed reader authorization even if given a different publication or clock.
        wrong_settings = settings('second')
        wrong_settings[1] = settings('first')[1]
        wrong, _ = await connect(stack, 'second', args=wrong_settings)
        assert (await wrong.call_tool('profile', {})).is_error
        wrong_settings = settings('second')
        wrong_settings[5] = settings('first')[5]
        wrong, _ = await connect(stack, 'second', args=wrong_settings)
        assert (await wrong.call_tool('profile', {})).is_error

        # Taking a selection off the current manifest changes the already connected reader.
        manifest.write_text('[]', encoding='utf-8')
        _, replacement = export('replacement', 'first', manifest, '--approved-snapshot', first)
        assert install('first', replacement).returncode == 0
        assert await entries(a) == []
        assert await entries(b) == [PRIVATE]
        assert install('first', first_raw).returncode == 1
        assert install('second', replacement).returncode == 1

        # A later live selection still has to pass the source ledger on refresh.
        manifest.write_text(json.dumps([aged_selection]), encoding='utf-8')
        with ledger.open('a', encoding='utf-8') as stream:
            earlier = (first_seen - timedelta(days=190)).isoformat()
            from memory_entry_ledger import key_of
            stream.write(json.dumps({'op': 'history', 'key': key_of(OBSERVED), 'at': earlier,
                                     'first_seen': earlier}) + '\n')
        _, refreshed = export('aged-out', 'first', manifest, '--approved-snapshot', first)
        assert json.loads(refreshed)['profile'] == []

        grant.unlink()
        assert (await a.call_tool('profile', {})).is_error
        assert (await a.call_tool('recall', {})).is_error
        assert (await a.call_tool('health', {})).structured_content == {'snapshot_status': 'access_denied'}
        assert await entries(b) == [PRIVATE]

        # Add an already-crossed expiry to a newer publication for the still-authorized reader.
        timed = json.loads(second_raw)
        boundary = datetime.now(timezone.utc)
        timed['exported_at'] = (boundary - timedelta(milliseconds=100)).isoformat()
        timed['profile'][0]['valid_to'] = boundary.isoformat()
        assert install('second', json.dumps(timed).encode()).returncode == 0
        assert await entries(b) == []


async def run(engine):
    add_engine_path(engine)
    from memory_entry_ledger import classify, key_of
    from memory_hub import MemoryHub

    with TemporaryDirectory(prefix='memory-resident-profile-') as directory:
        root = Path(directory)
        vault = root / 'vault'
        vault.mkdir()
        home = root / 'data'
        memories = home / 'memories'
        memories.mkdir(parents=True)
        config = root / 'hub.json'
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(home)}), encoding='utf-8')
        MemoryHub(config)
        user, memory = memories / 'USER.md', memories / 'MEMORY.md'
        ledger = memories / '.entry_ledger.jsonl'
        manifest = root / 'profile.local.json'
        (home / 'SOUL.md').write_text('PRIVATE_SOUL_CANARY', encoding='utf-8')

        def note(path, *entries):
            path.write_text('\n§\n'.join(entries), encoding='utf-8')

        def event(text, *, source='user', op='added', days_ago=0):
            with ledger.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'key': key_of(text), 'source': source, 'op': op,
                                         'at': (date.today() - timedelta(days=days_ago)).isoformat(),
                                         'kind': classify(text)}) + '\n')

        def cli(*args, check=True):
            command = Path(__file__).with_name('memoryctl.py')
            return subprocess.run([sys.executable, str(command), '--engine', str(engine),
                                   '--config', str(config), *map(str, args)],
                                  check=check, capture_output=True, encoding='utf-8', timeout=20)

        def select(*values):
            manifest.write_text(json.dumps(values), encoding='utf-8')

        def preview(source, position):
            return json.loads(cli('profile-preview', source, position).stdout)

        def specification(client, *args):
            launch = cli('client', client, *args).stdout
            if client == 'codex':
                return tomllib.loads(launch)['mcp_servers']['personal_memory']
            return json.loads(launch)['mcpServers']['personal_memory']

        async def read(client):
            result = await client.call_tool('profile', {})
            assert not result.is_error, result
            return result.structured_content

        long = '记录：' + '长' * 318
        note(user, APPROVED, PRIVATE)
        note(memory, OBSERVED, long, *CREDENTIALS)
        event(APPROVED)
        event(PRIVATE)
        event(OBSERVED, source='memory')
        event(long, source='memory')
        for text in CREDENTIALS:
            event(text, source='memory')
        approval = preview('USER', 1)
        assert approval['entry']['text'] == APPROVED
        assert approval['selection']['sha256'] == sha256(APPROVED.encode()).hexdigest()
        assert cli('profile-preview', 'MEMORY', 2, check=False).returncode == 1
        assert cli('client', 'codex', '--resident-profile', manifest, '--allow-handoff-write',
                   check=False).returncode == 1
        fixed = approval['selection']
        aged = preview('MEMORY', 1)['selection']
        previous_selections = [{'source': 'MEMORY', 'sha256': sha256(text.encode()).hexdigest(), 'removals': 0}
                               for text in CREDENTIALS]
        select(fixed, aged, *previous_selections)

        async with stdio_client(StdioServerParameters(**specification('codex'))) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                assert 'profile' not in {tool.name for tool in (await client.list_tools()).tools}

        for name in ('claude', 'codex'):
            launch = specification(name, '--project-scope', 'Synthetic', '--resident-profile', manifest)
            async with stdio_client(StdioServerParameters(**launch)) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    result = await read(client)
                    assert [row['text'] for row in result['entries']] == [APPROVED, OBSERVED], len(result['entries'])
                    assert result['unavailable_entries'] == len(CREDENTIALS)
                    assert 'PRIVATE_' not in json.dumps(result)
                    if name == 'claude':
                        continue

                    assert all(cli('profile-preview', 'MEMORY', position, check=False).returncode == 1
                               for position in (3, 4))
                    select(fixed, aged)
                    note(user, APPROVED + '。', PRIVATE)
                    assert [row['text'] for row in (await read(client))['entries']] == [OBSERVED]
                    note(user, APPROVED, PRIVATE)
                    note(memory, OBSERVED, long, APPROVED)
                    assert [row['text'] for row in (await read(client))['entries']] == [OBSERVED]
                    note(user, PRIVATE)
                    assert [row['text'] for row in (await read(client))['entries']] == [OBSERVED]
                    note(memory, OBSERVED, long)
                    event(APPROVED, op='removed')
                    note(user, APPROVED, PRIVATE)
                    assert (await read(client))['unavailable_entries'] == 1
                    event(APPROVED, op='present')
                    assert (await read(client))['unavailable_entries'] == 1
                    updated = preview('USER', 1)['selection']
                    assert updated['removals'] == fixed['removals'] + 1
                    select(updated, aged)
                    with ledger.open('a', encoding='utf-8') as stream:
                        earned = (date.today() - timedelta(days=190)).isoformat()
                        stream.write(json.dumps({'op': 'history', 'key': key_of(OBSERVED), 'at': earned,
                                                 'first_seen': earned}) + '\n')
                    assert [row['text'] for row in (await read(client))['entries']] == [APPROVED]
                    select(updated, updated)
                    assert (await read(client)) == {'status': 'unavailable', 'entries': []}
                    health = await client.call_tool('health', {})
                    assert health.structured_content['index_readable'] and not health.structured_content['profile_readable']
                    select({**updated, 'source': 'SOUL'})
                    assert (await read(client))['status'] == 'unavailable'
                    select()
                    assert (await read(client)) == {'status': 'available', 'entries': [], 'unavailable_entries': 0}
                    select(updated)
                    with ledger.open('a', encoding='utf-8') as stream:
                        stream.write('invalid ledger data\n')
                    assert (await read(client))['status'] == 'unavailable'
                    manifest.unlink()
                    assert (await read(client))['status'] == 'unavailable'
                    assert cli('check', '--resident-profile', manifest, check=False).returncode == 1

        # Restore the synthetic sources before running the independent publication path.
        ledger.write_text('', encoding='utf-8')
        note(user, APPROVED, PRIVATE)
        note(memory, OBSERVED, long, *CREDENTIALS)
        event(APPROVED)
        event(PRIVATE)
        event(OBSERVED, source='memory')
        for text in CREDENTIALS:
            event(text, source='memory')
        select(fixed, aged, *previous_selections)
        await smoke_remote_profile(root, cli, manifest, preview('USER', 2)['selection'], ledger, (aged, date.today()))

    print('PASS: local and reader-specific remote profiles; exact selection, expiry, exclusions and live revocation')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    asyncio.run(run(parser.parse_args().engine.resolve()))
