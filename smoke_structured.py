"""Compare both read paths on fictional Chinese records over real MCP."""

import argparse
import asyncio
import json
from pathlib import Path
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from memory_mcp import add_engine_path
from smoke_test import call, connect


PROJECT = '青竹演示'
FACTS = [
    ('验收单', '验收单采用双签。'),
    ('回滚点', '回滚点保留五天。'),
    ('验收线', '验收线定为九十分。'),
    ('归档包', '归档包按交付日期命名。'),
    ('复核表', '复核表由两人交叉填写。'),
    ('发布窗', '发布窗定在星期三下午。'),
    ('迁移序', '迁移序按样例、演示、正式顺序。'),
    ('备件箱', '备件箱放在二号柜。'),
    ('接力牌', '接力牌交给现场协调员。'),
    ('复盘周', '复盘周安排在演示后第二周。'),
    ('整理卡', '整理卡只保留结论和待办。'),
    ('数据尺', '数据尺统一使用毫米单位。'),
]


async def run(engine):
    add_engine_path(engine)
    from memory_hub import MemoryHub

    with TemporaryDirectory(prefix='structured-memory-') as directory:
        root = Path(directory)
        vault = root / 'vault'
        main, other = vault / 'project', vault / 'other'
        main.mkdir(parents=True)
        other.mkdir()
        config = root / 'config.json'
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root),
            'inputs': [{'kind': 'work', 'path': 'project', 'project': PROJECT},
                       {'kind': 'work', 'path': 'other', 'project': '烟雨演示'}]}, ensure_ascii=False),
            encoding='utf-8')
        sources = {}
        cases = [(*item, main) for item in FACTS] + [
            ('旧验收单', '验收单此前只需单签。', main),
            ('旧素材', '校对蓝印使用五号纸。', main),
            ('异组规则', '外组轮班表每周更新。', other),
            ('异组验收单', '验收单采用四签。', other),
        ]
        for title, statement, folder in cases:
            path = folder / f'{title}.md'
            path.write_text(statement + '\n\nEVIDENCE-CONTEXT-ONLY\n', encoding='utf-8')
            sources[path.stem] = path, statement
        hub = MemoryHub(config, track_references=False)
        hub.scan()

        def extract(batch):
            title = Path(batch['source']['path']).stem
            _, statement = sources[title]
            unit = next(u for u in batch['units'] if statement in u['content'])
            return {'entities': [], 'records': [{'kind': 'decision', 'title': title, 'statement': statement,
                'claim_type': 'reported', 'entities': [], 'occurred_at': None,
                'evidence': [{'unit_id': unit['id'], 'quote': statement}]}]}

        result = hub.analyze(max_batches=30, extractor=extract)
        assert result['records'] == len(cases) and not result['errors'], result
        with hub.read_connect() as db:
            ids = {Path(row['path']).stem: row['id'] for row in db.execute(
                'SELECT r.id,s.path FROM records r JOIN sources s ON r.source_id=s.id')}
        hub.supersede(ids['旧验收单'], ids['验收单'], 'Fictional test correction')
        hub.handoff(PROJECT, '合成项目通用交接正文。' * 320)
        hub.publish()
        sources['旧素材'][0].write_text('已经更改，原规则作废。', encoding='utf-8')
        questions = []
        for i, (title, _) in enumerate(FACTS):
            questions.append(('short', title, title))
            frame = ['请你帮我回忆一下{}是什么样的来着？',
                     '能不能帮我确认一下{}是怎么定的呢？',
                     '可以帮我查一下{}是什么来着？'][i % 3]
            questions.append(('spoken', frame.format(title), title))
        questions += [('negative', question, None) for question in (
            '请你帮我回忆一下外组轮班表是什么样的来着？',
            '能不能帮我确认一下校对蓝印是怎么定的呢？',
            '请你帮我回忆一下那个问题是什么样的来着？',
            '请你帮我回忆一下停车规是什么样的来着？',
        )]

        database_before = hub.database.read_bytes()
        measurements = []
        async with connect(engine, config) as client:
            brief = await call(client, 'recall', text='验收单', project=PROJECT, categories=['decision'],
                               include_handoff=False, budget_chars=4200)
            assert brief['handoff'] is None and brief['meta']['serialized_chars'] <= 4200
            assert brief['categories']['decision'][0]['id'] == ids['验收单']
            default = await call(client, 'recall', text='麻烦帮我查一下验收单是怎么定的呢？', project=PROJECT,
                                 categories=['decision'], budget_chars=4200)
            assert default['handoff'] is None and default['categories']['decision'][0]['id'] == ids['验收单']
            requested = await call(client, 'recall', text='验收单', project=PROJECT, categories=['decision'],
                                   include_handoff=True)
            assert requested['handoff']['content'].startswith('合成项目通用交接正文。')
            standard = await call(client, 'recall', project=PROJECT, categories=['decision'])
            assert standard['handoff']['content'].startswith('合成项目通用交接正文。')
            for category, question, title in questions:
                evidence = ids.get(title)
                record = {'type': category, 'query': question, 'expected_id': evidence}
                for strategy in ('lexical', 'lexical-zh'):
                    started = perf_counter()
                    response = await call(client, 'recall', text=question, project=PROJECT,
                                          categories=['decision'], search_mode=strategy)
                    records = response['categories']['decision']
                    assert response['scope']['query'] == question and response['meta']['model_calls'] == 0
                    assert all(r['project'] == PROJECT and r['source_freshness']['current'] for r in records)
                    assert all(r['id'] not in {ids['旧验收单'], ids['旧素材']} for r in records)
                    record[strategy] = {'ids': [r['id'] for r in records],
                        'ok': bool(records and records[0]['id'] == evidence) if evidence else not records,
                        'fallback': any('question_frame_fallback' in r['retrieval_match']['channels'] for r in records),
                        'ms': (perf_counter() - started) * 1000}
                if record['lexical']['ids']:
                    assert record['lexical-zh']['ids'] == record['lexical']['ids']
                measurements.append(record)
        assert hub.database.read_bytes() == database_before

        command = [sys.executable, str(Path(__file__).with_name('memoryctl.py')), '--engine', str(engine),
                   '--config', str(config), 'obsidian-structured', '--project', PROJECT]
        published = json.loads(subprocess.check_output(command, encoding='utf-8'))
        assert published['records'] == len(FACTS)
        note = Path(published['note'])
        content = note.read_text(encoding='utf-8')
        assert '采用双签' in content and '已确认' in content and '记录与依据' in content
        assert all(value not in content for value in ('EVIDENCE-CONTEXT-ONLY', '单签', '校对蓝印', '四签'))
        note.write_text(content + '\n人工补充仍在\n', encoding='utf-8')
        subprocess.check_output(command, encoding='utf-8')
        assert note.read_text(encoding='utf-8').endswith('人工补充仍在\n')
        assert hub.database.read_bytes() == database_before

        from memory_rumination import inspect_memory
        audit = inspect_memory(hub, project=PROJECT)
        assert audit['historical_records'] == 1
        assert audit['issue_counts'] == {'source_unverified': 1}, audit
        # Simulate a title collision and a correction pointing outside scope.
        with hub.connect() as db:
            db.execute("UPDATE records SET title='回滚点' WHERE id=?", (ids['验收线'],))
            old = db.execute('SELECT payload FROM records WHERE id=?', (ids['旧验收单'],)).fetchone()
            bad = {**json.loads(old['payload']), 'superseded_by': ids['异组验收单']}
            db.execute('UPDATE records SET payload=? WHERE id=?', (json.dumps(bad), ids['旧验收单']))
        before_audit = hub.database.read_bytes()
        changed = inspect_memory(hub, project=PROJECT)
        assert changed['issue_counts'] == {'broken_correction_link': 2, 'possible_conflict': 1,
                                          'source_unverified': 1}, changed
        assert all(ids['异组验收单'] not in issue['record_ids'] for issue in changed['issues'])
        assert changed['writes'] == 0 and hub.database.read_bytes() == before_audit
        cli = [*command[:6], 'ruminate', '--project', PROJECT, '--limit', '1']
        bounded = json.loads(subprocess.check_output(cli, encoding='utf-8'))
        assert len(bounded['issues']) == 1 and bounded['issues_omitted'] == 3

    summary = {}
    for category in ('short', 'spoken', 'negative'):
        items = [row for row in measurements if row['type'] == category]
        summary[category] = {'questions': len(items),
            **{mode: sum(r[mode]['ok'] for r in items) for mode in ('lexical', 'lexical-zh')}}
    improved = sum(r['lexical-zh']['ok'] and not r['lexical']['ok'] for r in measurements)
    regressed = sum(r['lexical']['ok'] and not r['lexical-zh']['ok'] for r in measurements)
    assert improved and not regressed, summary
    assert summary['negative']['lexical-zh'] == summary['negative']['questions'], summary
    return {'summary': summary, 'improved': improved, 'regressed': regressed,
            'median_ms': {mode: statistics.median(r[mode]['ms'] for r in measurements)
                          for mode in ('lexical', 'lexical-zh')},
            'model_calls': 0, 'data': 'fictional Chinese project records', 'cases': measurements}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', required=True, type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    report = asyncio.run(run(args.engine.resolve()))
    if args.output:
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({key: value for key, value in report.items() if key != 'cases'}, ensure_ascii=False))
