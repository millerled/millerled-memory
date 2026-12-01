"""Verify handoff version checks, atomic history, and recovery on a temporary index."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def smoke(engine):
    sys.path.insert(0, str(engine / 'memory-hub'))
    from memory_hub import MemoryHub

    ctl = Path(__file__).with_name('memoryctl.py')
    project = '合成交接'

    def cli(config, *arguments, expected=0):
        result = subprocess.run(
            [sys.executable, '-I', '-B', str(ctl), '--engine', str(engine), '--config',
             str(config), *map(str, arguments)],
            capture_output=True, text=True, encoding='utf-8', timeout=30,
        )
        assert result.returncode == expected, (arguments, result.stderr, result.stdout)
        return json.loads(result.stdout)

    with TemporaryDirectory(prefix='memory-handoff-') as temporary:
        root = Path(temporary)
        home, vault = root / 'home', root / 'vault'
        vault.mkdir()
        config = home / 'memory-hub/config.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'hermes_home': str(home), 'vault': str(vault),
                                      'inputs': []}), encoding='utf-8')
        hub = MemoryHub(config)
        original = '旧版交接。\n\n保留完整换行。\n'
        newer = '这份交接在草案审核期间由另一客户端提交。'
        old = hub.handoff(project, original)
        draft = root / 'draft.md'
        draft.write_bytes('经过复核的交接草案。\r\n'.encode('utf-8'))
        update = ('handoff-update', '--project', project, '--file', draft)
        history = ('handoff-history', '--project', project)
        apply = ('--apply', '--expected-updated-at')

        before = hub.database.read_bytes()
        preview = cli(config, *update)
        assert preview['status'] == 'preview' and preview['updated_at'] == old['updated_at']
        assert preview['current_chars'] == len(original) and preview['changed']
        assert cli(config, *history)['history'] == []
        assert hub.database.read_bytes() == before and not (hub.root / 'hub.lock').exists()

        latest = hub.handoff(project, newer)
        before = hub.database.read_bytes()
        stale = cli(config, *update, *apply, old['updated_at'], expected=2)
        assert stale['status'] == 'conflict' and stale['updated_at'] == latest['updated_at']
        assert hub.handoff(project) == latest and hub.database.read_bytes() == before

        # If changing the active version fails, creating and writing history must roll back.
        with hub.connect() as db:
            db.execute("CREATE TRIGGER refuse_handoff BEFORE UPDATE ON handoffs "
                       "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END")
        assert cli(config, *update, *apply, latest['updated_at'], expected=1)['status'] == 'error'
        assert hub.handoff(project) == latest and cli(config, *history)['history'] == []
        with hub.connect() as db:
            db.execute("DROP TRIGGER refuse_handoff")

        applied = cli(config, *update, *apply, latest['updated_at'])
        assert applied['status'] == 'updated' and applied['archived_updated_at'] == latest['updated_at']
        current = hub.handoff(project)
        assert current['content'] == draft.read_bytes().decode('utf-8')
        assert current['updated_at'] == applied['updated_at']
        assert cli(config, *history)['history'] == [{
            'updated_at': latest['updated_at'], 'archived_at': current['updated_at'], 'chars': len(newer),
        }]
        assert cli(config, *update, *apply, current['updated_at'])['status'] == 'unchanged'

        snapshot, recovered = root / 'backup', root / 'recovered'
        cli(config, 'backup', snapshot)
        assert cli(config, 'restore', snapshot, recovered)['status'] == 'ok'
        config_copy = recovered / 'memory-hub/config.json'
        rollback = ('handoff-update', '--project', project, '--from-version', latest['updated_at'])
        assert cli(config_copy, *rollback)['proposed_chars'] == len(newer)
        restored = cli(config_copy, *rollback, *apply, current['updated_at'])
        assert restored['archived_updated_at'] == current['updated_at']
        assert MemoryHub(config_copy, initialize=False).handoff(project)['content'] == newer
        assert len(cli(config_copy, *history)['history']) == 2
        assert hub.handoff(project) == current

        create = ('handoff-update', '--project', '新项目', '--file', draft)
        assert cli(config, *create, *apply, 'absent')['status'] == 'updated'
        assert cli(config, *create, *apply, 'absent', expected=2)['status'] == 'conflict'
    print('PASS: read-only preview, stale draft rejection, atomic rollback, private history, '
          'backup and recovery, and create-only version check')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    smoke(parser.parse_args().engine.resolve())
