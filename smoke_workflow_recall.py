"""Verify confirmed workflow reuse and explicit review over CLI and MCP."""

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from memory_mcp import add_engine_path
from smoke_test import call, connect


async def smoke(engine):
    add_engine_path(engine)
    from memory_hub import MemoryHub

    with TemporaryDirectory(prefix='workflow-recall-') as temp:
        root = Path(temp)
        vault = root / 'vault'
        work = vault / 'work'
        work.mkdir(parents=True)
        source = work / '验收.md'
        statement = '例行验收时由两人签字后才停机。'
        source.write_text(statement, encoding='utf-8')
        config = root / 'config.json'
        project = '隔离流程测试'
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root),
            'inputs': [{'kind': 'work', 'path': 'work', 'project': project}]},
            ensure_ascii=False), encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        hub.scan()
        result = hub.analyze(1, lambda batch: {'entities': [], 'records': [{
            'kind': 'decision', 'title': '验收确认', 'statement': statement,
            'claim_type': 'reported', 'entities': [], 'occurred_at': None,
            'evidence': [{'unit_id': batch['units'][0]['id'], 'quote': statement}]}]})
        assert result['records'] == 1 and not result['errors']
        with hub.read_connect() as db:
            base = dict(db.execute('SELECT * FROM records').fetchone())
        parent = base['id']
        hub.confirm(parent, 'Explicit synthetic confirmation')
        approved = hub.learn_workflow('正式验收', project, [parent], statement, 'Synthetic workflow approval')['id']
        with hub.connect() as db:
            fields = list(base)
            sql = f"INSERT INTO records({','.join(fields)}) VALUES({','.join('?' for _ in fields)})"
            for i in range(24):
                candidate = {**base, 'id': f'candidate-{i:02d}', 'kind': 'workflow',
                             'title': f'临时做法 {i}', 'status': 'source',
                             'recorded_at': '2090-01-01T00:00:00+00:00'}
                db.execute(sql, [candidate[key] for key in fields])
            blocked = {**base, 'id': 'blocked', 'kind': 'workflow', 'title': '依据失效流程',
                       'status': 'confirmed', 'source_id': None,
                       'payload': json.dumps({**json.loads(base['payload']), 'based_on': ['missing']})}
            db.execute(sql, [blocked[key] for key in fields])

        def workflows(result):
            return result['categories']['workflow']

        db_before = hub.database.read_bytes()
        async with connect(engine, config) as client:
            scoped = {'project': project, 'categories': ['workflow']}
            default = await call(client, 'recall', **scoped)
            assert [row['id'] for row in workflows(default)] == [approved]
            review = await call(client, 'recall', **scoped, include_workflow_material=True, text='临时做法')
            assert workflows(review) and all(row['status'] == 'source' for row in workflows(review))
            candidate_question = '请你帮我回忆一下临时做法是什么来着？'
            assert not workflows(await call(client, 'recall', **scoped, text=candidate_question,
                                            search_mode='lexical-zh'))

        ctl = [sys.executable, str(Path(__file__).with_name('memoryctl.py')), '--config', str(config),
               '--engine', str(engine)]
        command = [*ctl, 'hub', 'packet', '--project', project, '--categories', 'workflow',
                   '--per-category', '1']
        cli = json.loads(subprocess.check_output(command, encoding='utf-8'))
        assert [row['id'] for row in workflows(cli)] == [approved]
        review = json.loads(subprocess.check_output([*command, '--include-workflow-material'], encoding='utf-8'))
        assert workflows(review)[0]['status'] == 'source'
        published = json.loads(subprocess.check_output([*ctl, 'obsidian-structured', '--project', project],
                                                       encoding='utf-8'))
        note = Path(published['note']).read_text(encoding='utf-8')
        approved_section, candidate_section = note.split('## 待确认的工作流材料', 1)
        assert '## 可复用工作流' in approved_section and '正式验收' in approved_section
        assert '临时做法' not in approved_section and '正式验收' not in candidate_section
        assert '依据失效流程' not in note and hub.database.read_bytes() == db_before
    print('PASS: approved workflow survives candidate crowding, invalid workflow excluded, '
          'explicit review available, CLI and MCP agree, Obsidian sections separated')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', required=True, type=Path)
    asyncio.run(smoke(parser.parse_args().engine.resolve()))
